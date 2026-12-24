# Run two callers on one Ruby object in every order that a bounded number of forced switches allows.
#
# Only one caller runs at a time. Before each line, call and return of the application, a schedule may hand over to the
# other caller. A caller that waits for a lock, sleeps or ends hands over for free. Ruby itself never switches inside
# one of these steps.
#
# Time only passes when a sleep or a time limit ends. A caller may be slow at any step, so a sleep may end at any later step
# of the other caller, and so may a time limit that `may_expire?` allows.
#
# What the application makes once and keeps, it makes in one schedule only. So its own data is put back after every
# schedule, and all schedules of a row start from each state that earlier ones left, the first one included. A copy of the
# process as it was right after loading shows whether anything else was kept, where Proof Harness cannot look.
module ProofHarness
  # Ruby's own queue, which really blocks. It gives a caller its turn.
  class Gate < Thread::Queue
    %i[initialize push pop].each { |name| define_method(name, Thread::Queue.instance_method(name)) }
  end

  class Schedules
    MOST = 200_000 # Schedules for one row, from one start.
    POINTS = 100_000 # Points in one schedule.
    COPIES = 4 # Copies of the process that run at the same time.
    STATES = 8 # States of the application's own data from which every row is explored.
    NOISE = 1e-7 # Seconds. More than adding to a clock's reading loses, after three years without a restart too.
    LONG = 1 # Seconds. The other caller's steps take less than a time limit from here on.
    WAIT = 3 # Seconds without a step or any work until a wait is one that nothing here can end.
    FORKS = Process.respond_to?(:fork)
    # What these return depends on nothing that another caller can change.
    FIXED = [Integer, Float, Symbol, NilClass, TrueClass, FalseClass].to_h { |kind| [kind, true] }.compare_by_identity

    # Ruby does not always report a call of these.
    ALIKE = { class: true, frozen?: true }.freeze

    # What can wait besides the locks and sleeps below. A wait that never ends is an error of its own, see `guard`.
    WAITS = %i[select flock system ` spawn popen wait wait2 waitpid waitpid2 waitall detach stop join value getch getaddrinfo take
               receive].to_h { |name| [name, true] }
    STREAMS = [$stdin, $stdout, $stderr, STDIN, STDOUT, STDERR].freeze

    # Unwinds a caller whose schedule has already ended.
    class Stopped < Exception; end # rubocop:disable Lint/InheritException

    # The rule cannot be explored for this application.
    class Unsupported < Exception; end # rubocop:disable Lint/InheritException

    # The same schedule took another path.
    class Diverged < Unsupported
      def initialize(*) = super("the application did not take the same path twice, so its schedules cannot be repeated")
    end

    # The application's data cannot be put back.
    class Adrift < StandardError; end

    # One of the two callers within one schedule.
    class Caller
      attr_reader :name, :gate, :replies, :frames
      attr_accessor :ended, :waits, :limit, :due, :raced, :quiet, :idle, :begun, :place, :thread

      def initialize(name)
        @name = name
        @gate = Gate.new
        @replies = []
        @quiet = @idle = true
        @place = "its start"
        @frames = [true]
      end

      # Whether it can go on without a time limit that runs out.
      def ready? = !ended && (waits.nil? || waits.call)
    end

    def initialize
      RubyVM::InstructionSequence.compile_option = { specialized_instruction: false } # So `+` is a call as well.
      @files, @entered, @loaded = {}, {}, []
      @notes = {} # What the result does not cover, and whether that makes it a sample.
      @path = []
      @states = []
      @played = 0
      @since = @today = @passed = 0.0 # What the clocks showed when this schedule began, and the time since.
      @reads = @moved = 0
      @joined = {} # Lines in which Ruby may switch where it reports nothing, and the data around those places.
      @written = {} # Names of the data that the application sets after its start.
      TracePoint.new(:script_compiled) { |event| (code = event.instruction_sequence) && inside?(code.path) && examine(code) }.enable
      @trace = TracePoint.new(:line, :call, :return, :c_call, :c_return, :b_call, :b_return) { |event| reach(event) }
    end

    attr_reader :stopping, :notes, :usual, :free, :path, :states
    attr_writer :begin, :give_up

    def listen(&) = @trace.enable(&)

    # Whether this is a file of the application, not of an installed gem or of Ruby. Code made at run time belongs to the
    # file that made it, which Ruby names from version 3.3 on.
    def inside?(file)
      @files.fetch(file) do
        maker = file && file[/\A\(eval at (.*):\d+\)\z/, 1]
        @files[file] = Kept.own?(maker || file)
      end
    end

    # Say which gem ran as one step. Ruby comes with bigdecimal, whose methods only calculate.
    def outside(file)
      @entered.fetch(file) do
        gem = file && Kept.origin(file[/\A\(eval at (.*):\d+\)\z/, 1] || file)
        @entered[file] = true
        next if gem.to_s.empty? || gem.match?(/\Abigdecimal\b/)

        @notes["code of the installed gem #{gem} ran as one step, so nothing interrupted it"] = true
      end
    end

    COMPILED = %r{\A/.*\.(so|bundle|dll)\z}

    # The date library asks the system for the time, so its own methods are replaced as soon as it is there.
    def follow_dates
      return if @dated || !Object.const_defined?(:DateTime)

      @dated = true
      Date.singleton_class.prepend(Today)
      DateTime.singleton_class.prepend(Now)
    end

    module Today
      def today(start = Date::ITALY)
        return super unless SCHEDULES.wall

        now = Time.now
        civil(now.year, now.month, now.day, start)
      end
    end

    module Now
      def now(start = Date::ITALY)
        return super unless SCHEDULES.wall

        now = Time.now
        civil(now.year, now.month, now.day, now.hour, now.min, now.sec + now.subsec, Rational(now.utc_offset, 86_400), start)
      end
    end

    # Say which loaded libraries are not Ruby's own compiled code. Nobody sees when it runs, or whether it waits then.
    def compiled(except: [])
      @loaded.concat(except)
      return if @loaded.size == $LOADED_FEATURES.size

      new = $LOADED_FEATURES - @loaded
      @loaded = $LOADED_FEATURES.dup
      new.grep(COMPILED).each do |file|
        gem, name = Kept.origin(file).to_s, File.basename(file, ".*")
        next if name == "bigdecimal" || (Kept.origin(file) == "" && name != "fiddle")

        @notes["compiled code of #{gem.empty? ? name : gem} runs as one step, also when it waits"] = true
      end
    end

    # This action is under proof, also when it is not in a file of the application.
    def proves(label, method)
      file, = method.source_location
      if file.nil? then @notes["#{label} is not written in Ruby, so nothing could interrupt it"] = true
      elsif !inside?(file)
        gem = Kept.origin(file)
        Kept.own |= [gem.empty? ? file : gem]
        @files.clear
      end
    end

    # What the application calls, on the one caller that runs.

    def me = @now && @now.thread == Thread.current ? @now : nil

    # Hand over until the block may be true. False when the time limit has run out.
    def wait(limit = nil, &free)
      return true if free.call
      raise Stopped if stopping

      me = self.me
      unless me
        raise Stopped, "something that never happens" unless limit

        pass_until(later(limit))
        return false
      end
      me.waits, me.limit, me.due, me.raced = free, limit, limit && later(limit), false
      other = other(me)
      loop do
        if other.ready?
          over = me.due.nil? || me.due > @passed
          over = choose(me, over, !over || may_expire?(me, other))
        elsif me.due.nil? && (other.ended || other.due.nil?)
          @stuck = "#{me.name} waits at #{me.place}, " +
                   (other.ended ? "after #{other.name} ended" : "#{other.name} waits at #{other.place}")
          stop
        elsif other.ended || other.due.nil? then over = false
        else
          over = me.due.nil? || other.due <= me.due
          over = choose(me, over, me.due && (over ? may_expire?(me, other) : may_expire?(other, me)))
        end
        if over
          hand(me, other)
          return true if free.call
          next unless me.due # The other caller has ended.
        end
        pass_until(me.due)
        return false
      end
    ensure
      if me
        me.waits = me.due = nil
        me.idle = false # It got what it waited for or gave up.
      end
    end

    # Let the other caller run.
    def sleep(seconds)
      fault "the application sleeps until something wakes it, which a threads rule cannot do" unless seconds
      raise ArgumentError, "time interval must not be negative" if seconds.negative?

      me = self.me
      return Kernel.proof_harness_sleep(seconds) unless me || @active
      raise Stopped if stopping

      due = later(seconds)
      if me
        me.due = due
        other = other(me)
        if other.waits.nil? || other.ended
          step(me, :sleep, nil, nil)
          over = !other.ended
        elsif other.ready? then over = choose(me, true, true)
        else
          first = !other.due.nil? && other.due <= due
          over = choose(me, first, first || may_expire?(other, me))
        end
        hand(me, other, idle: false) if over
        me.due = nil
      end
      pass_until(due)
    end

    # Time.

    # This much later, in whole milliseconds and never too early, because whoever then finds a rest waits again.
    def later(seconds)
      due = @passed + seconds
      return due if seconds <= 0 || due == Float::INFINITY

      [((due - NOISE) * 1000).ceil, (@passed * 1000).round + 1].max / 1000.0
    end

    def pass_until(due)
      @passed, @moved = due, @moved + 1 if due > @passed
    end

    # A little ahead each time that time has passed, so no sum with an earlier reading is still to come.
    def clock = @since + @passed + (@moved * 2 * NOISE)

    # Whether the time limit of this waiting caller can run out although the other one can go on.
    def may_expire?(me, other)
      return false unless me.due

      may = me.limit < LONG || me.due <= @passed || me.raced || !other.begun || (other.due && me.due <= other.due)
      unless may
        @notes["the time limit of #{me.limit.to_s.delete_suffix(".0")} s at #{me.place} was taken to be longer than the other caller needs for its " \
               "steps"] = true
      end
      may
    end

    # Time stands still during a schedule until a sleep or a time limit ends. Nil outside one.
    def monotonic = @active ? clock : nil

    # In whole microseconds.
    def wall
      return unless @active

      @reads += 1 # Two readings differ, as in reality.
      (@today * 1_000_000) + (@passed * 1e6).round + @reads
    end

    def fault(reason)
      ProofHarness.stop(reason) unless @settled # The application is being loaded.
      @broken ||= reason
      stop
    end

    # Turns.

    def other(me) = @callers[me.equal?(@callers[0]) ? 1 : 0]

    # Whether to hand over. When both callers can go on, the other way costs a forced switch.
    def choose(me, over, both)
      index = step(me, :wait, nil, nil)
      return over unless both

      @free << index
      return over unless @forced.include?(index)

      force(me, over ? me : other(me), index)
      !over
    end

    def force(me, other, index)
      @names << @last if @names.empty? && me.name != @last # It waited or ended before this first switch.
      @names << "#{me.name} to #{me.place} (#{index})"
      @last = other.name
      @last += " after its time limit" if other.waits && !other.waits.call
      @left -= 1
    end

    # Let the other go on. When it slept, or its time limit runs out, it moves the time first.
    def hand(me, other, idle: true)
      moves = other.due && other.due > @passed && !(other.waits && other.ready?)
      me.quiet = true # Ruby reports the end of the gate's `pop` as this caller's, but not its beginning.
      @now = other
      other.idle = idle && !moves
      other.gate.push(nil)
      me.gate.pop
      raise Stopped if stopping

      me.quiet = false
    end

    # End this schedule. The other caller unwinds when it next gets a turn.
    def stop
      @stopping = true
      raise Stopped
    end

    # Follow the parent schedule up to the last switch both share.
    def step(me, event, path, line)
      index = @path.size
      fault "a call did not end within #{POINTS} steps" if index >= POINTS
      place = [me.name, event, path, line].hash
      fault Diverged.new if @strict && index < @shared && @parent[index] != place
      @path << place
      index
    end

    # Something that another caller may notice comes next, or has just happened.
    def before(me, event, path, line)
      other = other(me)
      loop do
        index = step(me, event, path, line)
        # Handing over again before doing anything would repeat a schedule with fewer switches.
        break if me.idle || !(other.ready? || may_expire?(other, me))

        @free << index
        break unless @forced.include?(index)

        force(me, other, index)
        hand(me, other)
        break if me.idle # Otherwise the other only sleeps, so this caller may stay stopped for longer.
      end
      begin_call(me)
    end

    def begin_call(me)
      me.idle = false
      return if me.begun

      me.begun = other(me).raced = true
      @history << me.name
    end

    def reach(event)
      me = @now
      return if me.nil? || me.quiet || me.thread != Thread.current

      kind = event.event
      mine = inside?(event.path)
      outside(event.path) unless mine
      waits(event) if kind == :c_call
      follow_dates if kind == :c_return && event.method_id == :require
      case kind
      when :call, :b_call
        entered = me.frames.last && !mine && kind == :call # The application calls Ruby code of a library.
        me.frames << mine
        return if !entered || ALIKE.key?(event.method_id)
      when :return, :b_return
        me.frames.pop
        return unless mine # The end of a block comes before the unlock that follows it.
      when :c_return
        return if !mine || FIXED.key?(event.defined_class)
      else
        return unless mine
      end
      raise Stopped if stopping

      if kind == :line && !@joined.empty? && @joined[[event.path, event.lineno]]&.any? { |names| names.all? { |name| @written[name] } }
        @notes["#{File.basename(event.path)}:#{event.lineno} decides and uses shared data in one line, where Ruby may switch and " \
               "Proof Harness cannot"] = true
      end
      me.place = "#{event.path.sub(%r{(\(eval at |\A).*/}, "\\1")}:#{event.lineno}" if mine
      begin_call(me) unless kind == :line # The rest of a line may have read something already.
      before(me, kind, event.path, event.lineno)
    rescue StandardError => e # The application must never seem to have raised this.
      fault("the explorer failed: #{e.class}: #{e.message}")
    end

    SHARED = /\A[gs]et(instancevariable|global|classvariable|constant)\z/
    CALLS = /\A(send|sendforward|opt_(?!getconstant)\w+|invoke\w+|leave|throw|once|defined\w*|checkmatch|define\w+)\z/

    WRITERS = %i[attr attr_writer attr_accessor instance_variable_set].freeze

    # Find the lines that use shared data, take a branch and use shared data again without a call between. Ruby can switch
    # threads when it takes a branch, and does not report that.
    def examine(code)
      code.each_child { |inner| examine(inner) }
      *, body = code.to_a
      at = body.each_with_index.select { |item, _| Symbol === item }.to_h
      line = nil
      lines = body.map { |item| Integer === item ? line = item : line }
      unless code.label.match?(/\A<|initialize\z/)
        body.each { |name, item| @written[item] = true if name.to_s.start_with?("set") }
      end
      if body.any? { |_, call| Hash === call && WRITERS.include?(call[:mid]) }
        body.each { |_, item| @written[:"@#{item.to_s.delete_prefix("@")}"] = true if Symbol === item || String === item }
      end
      body.each_index do |start|
        next unless Array === body[start] && body[start][0].match?(SHARED)

        ways, seen = [[start + 1, false]], {}
        while (way = ways.pop)
          next if seen[way]

          seen[way] = true
          i, jumped = way
          name, *given = body[i]
          case body[i]
          when :RUBY_EVENT_LINE, nil then next
          when Array
            next if name.match?(CALLS)
            (@joined[[code.path, lines[start]]] ||= []) << [body[start][1], given[0]] if jumped && name.match?(SHARED)
            ways.concat(given.flatten.filter_map { |label| [at[label], true] if at.key?(label) })
            next if name == :jump
          end
          ways << [i + 1, jumped]
        end
      end
    end

    # Say so when a caller waits in a way that lets nobody else go on here.
    def waits(event)
      name = event.method_id
      on = event.self
      stream = IO === on && !STREAMS.include?(on) && name != :initialize && !on.closed? && !on.stat.file?
      return unless stream || WAITS.key?(name)
      return if name == :select && !on.equal?(IO) && !event.defined_class.equal?(Kernel) # An array has one as well.
      return if %i[take value join].include?(name) && !(defined?(Ractor) && Ractor === on) && !(Thread === on)

      where = Module === on ? "#{on}." : "#{on.class}#"
      @notes["the application waits with #{where}#{name}, and the other caller cannot go on meanwhile"] = true
    end

    # Schedules.

    # Run one call of a caller. The block gives the result as text.
    def call(me)
      me.begun = me.quiet = false
      me.frames.replace([true])
      yield
    ensure
      me.quiet = true
    end

    def follow(me, calls)
      me.gate.pop
      return if stopping

      calls.each do |call|
        me.replies << call.call(me)
        begin_call(me)
        @history << me.name.downcase
        me.begun = false
      end
    rescue Stopped
      nil
    rescue Exception => e # rubocop:disable Lint/RescueException
      @broken ||= e.is_a?(Unsupported) ? e : "#{e.class}: #{e.message}"
      @stopping = true
    ensure
      me.quiet = me.ended = true
      other = other(me)
      if other.ended then @done.push(nil)
      else
        @now = other
        other.gate.push(nil)
      end
    end

    def check
      raise @broken if @broken.is_a?(Unsupported)
      raise Unsupported, @broken if @broken
    end

    # End the process when a call waits for what only a stopped caller could give and nothing here can see.
    def guard
      clock = ->(kind) { Process.proof_harness_clock(kind) }
      pause = Gate.new
      seen = since = worked = nil
      loop do
        pause.pop(timeout: WAIT / 6.0)
        here = [@played, @path.size]
        spent = clock.call(Process::CLOCK_PROCESS_CPUTIME_ID)
        if !@active || here != seen || spent - worked > WAIT / 30.0
          seen = here
          since = clock.call(Process::CLOCK_MONOTONIC)
          worked = spent
        elsif clock.call(Process::CLOCK_MONOTONIC) - since > WAIT
          give_up "#{@now ? "#{@now.name} waits at #{@now.place}" : "the application waits"} for something that Proof Harness " \
                  "cannot follow, such as a lock between processes, a locked file or a database"
        end
      end
    end

    def give_up(reason) = @give_up ? @give_up.call(reason) : ProofHarness.stop(reason)

    # One schedule. `begin` makes a new object and gives both callers' calls and the reads after them.
    def play(row, start, forced, parent)
      @played += 1
      @active = true
      @trace.enable # Before any call of the application. Ruby leaves out some points of code that it met without.
      @guard = Thread.proof_harness_new { guard } unless @guard&.alive?
      schedule(row, start, forced, parent)
    ensure
      @active = false
      @now = nil
    end

    def schedule(row, start, forced, parent)
      @stopping = false
      @broken = @stuck = nil
      # The clocks never go back, and start with whole seconds, so that sums with them are rounded alike in every schedule.
      @since = [Process.proof_harness_clock(Process::CLOCK_MONOTONIC), clock].max.ceil
      @today = [Process.proof_harness_clock(Process::CLOCK_REALTIME), @today + @passed + (@reads / 1e6)].max.ceil
      @passed = 0.0
      @reads = @moved = 0
      @path = []
      @free = []
      @names = []
      @history = +""
      @forced = forced
      @parent = parent
      @shared = forced.empty? ? 0 : forced.last + 1
      @left = forced.size
      @done = Gate.new
      @callers = %w[A B].map { |name| Caller.new(name) }
      @last = @callers[start].name
      begin
        works, after = @begin.call(row)
      rescue Stopped => e
        check
        raise Unsupported, "a new object waits for #{e.message}"
      end
      check
      works = @callers.zip(works).to_h
      works.each { |me, calls| me.thread = Thread.proof_harness_new { follow(me, calls) } }
      @now = @callers[start]
      @now.gate.push(nil)
      @done.pop
      @now = nil
      @names << (@names.empty? ? "#{@last} first" : @last)
      check
      raise Diverged if @strict && @left.positive?

      return [@names.join(", "), @stuck] if @stuck

      @stopping = false
      begin
        last = after.call
      rescue Stopped => e
        check
        return [@names.join(", "), "the reads after both callers wait for #{e.message}"]
      end
      check
      [@names.join(", "), nil, @history, *@callers.map(&:replies), last]
    end

    # One after another in this process.
    def each(row, schedules)
      schedules.each { |schedule| yield schedule, play(row, *schedule) }
    end

    # Every outcome, once, under its first schedule and with the number of schedules that gave it. Stop at one forced
    # switch when each schedule until then took its usual path to its usual outcome.
    def every(player, row, switches, usual = nil)
      compiled
      found = {}
      @paths = {}
      ran = 0
      waiting = [0, 1].map { |start| [start, [], []] }
      until waiting.empty? || (waiting[0][1].size > 1 && @paths == usual)
        following = []
        player.each(row, waiting) do |(start, forced), (name, *outcome)|
          if (ran += 1) > MOST
            raise Unsupported, "one row needs more than #{MOST} schedules: use fewer steps, or fewer forced switches " \
                               "as in threads 2 switches 1"
          end
          (found[outcome] ||= [name, 0])[1] += 1
          @paths[[start, *forced]] = [@path, outcome].hash if forced.size < 2
          next unless forced.size < switches

          path = @path
          @free.each { |at| following << [start, [*forced, at], path] if forced.empty? || at > forced.last }
        end
        waiting = following
      end
      found
    end

    def settle
      follow_dates
      @settled = @strict = true
    end

    # Every outcome in this process, from every known state of the application's data.
    def explore(row, switches)
      settle
      @usual = nil
      begin
        from_each(row, switches)
      rescue Adrift => e
        @states = []
        @notes["#{e.message}, so a schedule started from what earlier ones had left there"] = true
        here(self, row, switches)
      end
    ensure
      @trace.disable
      @guard&.kill&.join
    end

    # All schedules in this process. The first of them make what Proof Harness cannot see, so those need not take the same path.
    def here(player, row, switches, again: false)
      @strict = false
      first = again ? {} : every(player, row, [switches, 1].min)
      @strict = true
      begin
        found = every(player, row, switches)
      rescue Diverged
        raise unless FORKS

        @state&.enter(self) unless @states.empty?
        copies = Copies.new(self)
        found = every(copies, row, switches) # Each from what has been left until now.
        copies.close
      end
      @usual ||= @paths
      Schedules.combined(found, first, "for the first time in this process")
    end

    # All schedules from each state, also from those that they lead to. A row that comes back starts from the states that
    # are new to it.
    def from_each(row, switches)
      found = {}
      @states.each do |state| # It grows meanwhile.
        next if state.rows[row] && !(found.empty? && state.equal?(@states.last))

        enter(state)
        found = Schedules.combined(found, here(From.new(self), row, switches, again: !found.empty?), "after earlier calls")
        state.rows[row] = true
      end
      @states.empty? ? here(self, row, switches) : found
    end

    def enter(state)
      @state = state
      return if state.enter(self)

      now = Kept::Snapshot.new
      names = Kept.different(state.data.found, now.found)
      raise Adrift, "Proof Harness cannot put back what #{names.empty? ? "the application" : names.first(3).join(", ")} holds"
    end

    # Put back what this schedule changed, and keep what it left if that is new.
    def back(how)
      @trace.disable # The comparison would take several times as long.
      return if @state.data.same?

      path, free = @path, @free
      met(how)
      enter(@state)
      @path, @free = path, free
    end

    def met(how)
      return if @full

      data = nil
      2.times do |again|
        data = Kept::Snapshot.new
        return if @states.any? { |state| data.found.eql?(state.data.found) }

        GC.start if again.zero? # An object that nobody holds is no longer there.
      end
      look(data)
      return @states << State.new(data, @state, how) if @states.size < STATES

      @full = true
      names = Kept.different(data.found, @states.last.data.found)
      @notes["earlier calls leave more than #{STATES} different states of the application's data, such as in " \
             "#{names.first(3).join(", ")}, and only the first #{STATES} were explored"] = true
    end

    def look(data)
      data.unread.each do |name, reason|
        @notes["Proof Harness cannot read #{name} (#{reason}), so it does not see when earlier calls change it"] = true
      end
    end

    # The application's data as it is now, before the first object is made.
    def start
      follow_dates
      data = Kept::Snapshot.new
      look(data)
      @states << State.new(data)
    end

    # The application's own data between two schedules, and the schedule that led to it.
    State = Struct.new(:data, :before, :how, :rows) do
      def initialize(data, before = nil, how = nil) = super(data, before, how, {})

      # Make this the state of the process. False when that is not possible.
      def enter(schedules)
        return true if data.restore
        return false unless before&.enter(schedules)

        schedules.play(*how) # What cannot be put back may come again.
        now = Kept::Snapshot.new
        return false unless now.found.eql?(data.found)

        self.data = now
        true
      end
    end

    # One after another. Each finds the application's data as the first one did.
    From = Struct.new(:schedules) do
      def each(row, list)
        list.each do |schedule|
          outcome = schedules.play(row, *schedule)
          schedules.back([row, *schedule])
          yield schedule, outcome
        end
      end
    end

    # Take over what a schedule in another process found.
    def heard(free, path, notes)
      @free = free
      @path = path
      @notes.update(notes)
    end

    # Add the outcomes of other schedules. A new one says when it came.
    def self.combined(found, more, at)
      names = found.values.to_h { |name, _| [name, true] }
      more.each do |outcome, (name, times)|
        if found.key?(outcome) then found[outcome][1] += times
        else found[outcome] = [names.key?(name) ? "#{name}, #{at}" : name, times]
        end
      end
      found
    end
  end

  # Copies of this process as it is now. Each runs one schedule, a few at the same time.
  class Copies
    def initialize(schedules)
      @schedules = schedules
      @ready = nil
      @ended = []
      @seed = Random.seed # A copy would begin with random numbers of its own.
    end

    def close
      if @ready
        pid, *files = @ready
        files.each(&:close)
        @ended << pid
        @ready = nil
      end
      reap
    end

    # The outcomes in the order of the schedules.
    def each(row, list)
      waiting = list.dup
      running = []
      loop do
        while running.size < Schedules::COPIES && (schedule = waiting.shift)
          running << [schedule, *start(row, *schedule)]
        end
        break if running.empty?

        schedule, *copy = running.shift
        yield schedule, finish(*copy)
      end
    ensure
      running.each do |_, pid, tell|
        tell.close
        @ended << pid
      end
    end

    private

    def start(*request)
      reap
      pid, ask, tell = @ready || add
      ask.write(Marshal.dump(request))
      ask.close
      @ready = add
      [pid, tell]
    end

    def finish(pid, tell)
      data = tell.read
      tell.close
      if data.empty?
        Process.wait(pid)
        raise Schedules::Unsupported, "a copy of the application's process ended with #{$?.exitstatus || $?}"
      end
      @ended << pid
      kind, *found = Marshal.load(data)
      case kind
      when :diverged then raise Schedules::Diverged
      when :unsupported then raise Schedules::Unsupported, found[0]
      end
      outcome, *rest = found
      @schedules.heard(*rest)
      outcome
    end

    def reap = (Process.wait(@ended.pop) until @ended.empty?)

    def add
      asked, ask = IO.pipe(binmode: true)
      tell, told = IO.pipe(binmode: true)
      pid = Process.fork do
        [ask, tell].each(&:close)
        request = asked.read
        serve(Marshal.load(request), told) unless request.empty?
      rescue Exception => e # rubocop:disable Lint/RescueException
        warn e.full_message
      ensure
        exit!(0)
      end
      [asked, told].each(&:close)
      [pid, ask, tell]
    end

    def serve(request, told)
      answer = lambda do |*found|
        told.write(Marshal.dump(found))
        told.close
        exit!(0)
      end
      @schedules.give_up = ->(reason) { answer.call(:unsupported, reason) }
      Random.srand(@seed)
      GC.disable
      outcome = @schedules.play(*request)
      answer.call(:ran, outcome, @schedules.free, @schedules.path, @schedules.notes)
    rescue Schedules::Diverged
      answer.call(:diverged)
    rescue Schedules::Unsupported => e
      answer.call(:unsupported, e.message)
    end
  end

  # The application as it was right after loading. This process runs none of it. Its copies do.
  class Clean
    def initialize(schedules, switches, streams)
      asked, @ask = IO.pipe(binmode: true)
      @tell, told = IO.pipe(binmode: true)
      Process.fork do
        [@ask, @tell, *streams].each(&:close) # They close when the engine or the first process ends.
        Process.respond_to?(:warmup) ? Process.warmup : GC.start
        schedules.settle
        copies = Copies.new(schedules)
        until asked.eof?
          row, usual = Marshal.load(asked)
          reply =
            begin
              [:ran, schedules.every(copies, row, switches, usual), schedules.notes]
            rescue Schedules::Unsupported => e
              [:unsupported, e.message]
            end
          told.write(Marshal.dump(reply))
        end
      rescue Errno::EPIPE
        nil
      rescue Exception => e # rubocop:disable Lint/RescueException
        warn e.full_message
      ensure
        exit!(0)
      end
      [asked, told].each(&:close)
    end

    def explore(schedules, row)
      @ask.write(Marshal.dump([row, schedules.usual]))
      kind, found, notes = Marshal.load(@tell)
      raise Schedules::Unsupported, found if kind == :unsupported

      schedules.notes.update(notes)
      found
    end
  end

  SCHEDULES = Schedules.new

  # Ruby only reports calls of these if the first one in the process was made while somebody listened.
  SCHEDULES.listen do
    [1, 1.0].each { |number| [-number, number.abs, number.magnitude, number.zero?] }
    [~1, 1.bit_length, 1.even?, 1.odd?, 1.size, 1.0.positive?, 1.0.negative?]
  end
end

# What makes one thread wait for another hands over instead. The classes stay the application's own.

class Thread
  class << self
    alias proof_harness_new new

    def new(*, **)
      ProofHarness::SCHEDULES.fault("the application starts a thread of its own, which a threads rule cannot control")
    end
    alias start new
    alias fork new

    def pass = ProofHarness::SCHEDULES.sleep(0)
  end

  class Queue
    def proof_harness_items = @proof_harness_items ||= []

    def initialize(items = [])
      super()
      proof_harness_items.concat(items.to_a)
    end

    def push(item)
      raise ClosedQueueError, "queue closed" if @proof_harness_closed

      proof_harness_items << item
      self
    end
    alias << push
    alias enq push

    def pop(non_block = false, timeout: nil)
      raise ArgumentError, "can't set a timeout if non_block is enabled" if non_block && timeout

      if non_block
        raise ThreadError, "queue empty" if proof_harness_items.empty?
      else
        limit = timeout && Float(timeout)
        return proof_harness_items.shift if limit && limit <= 0 # It does not wait at all.

        ProofHarness::SCHEDULES.wait(limit) { !proof_harness_items.empty? || @proof_harness_closed }
      end
      proof_harness_items.shift
    end
    alias shift pop
    alias deq pop

    def close
      @proof_harness_closed = true
      self
    end

    def closed? = @proof_harness_closed ? true : false
    def empty? = proof_harness_items.empty?
    def size = proof_harness_items.size
    alias length size

    def clear
      proof_harness_items.clear
      self
    end
  end

  class SizedQueue
    attr_reader :max

    def initialize(max)
      raise ArgumentError, "queue size must be positive" unless max.positive?

      super()
      @max = max
    end

    def push(item, non_block = false, timeout: nil)
      raise ArgumentError, "can't set a timeout if non_block is enabled" if non_block && timeout
      raise ClosedQueueError, "queue closed" if closed?

      if size >= max
        raise ThreadError, "queue full" if non_block

        limit = timeout && Float(timeout)
        return if limit && limit <= 0

        ProofHarness::SCHEDULES.wait(limit) { size < max || closed? }
        raise ClosedQueueError, "queue closed" if closed?
        return if size >= max
      end
      super(item)
    end
    alias << push
    alias enq push

    %i[pop shift deq close clear empty? size length].each { |name| define_method(name, Queue.instance_method(name)) }
  end

  class Mutex
    def lock
      raise ThreadError, "deadlock; recursive locking" if owned?

      ProofHarness::SCHEDULES.wait { !@proof_harness_owner }
      @proof_harness_owner = Thread.current
      self
    end

    def try_lock
      return false if @proof_harness_owner

      @proof_harness_owner = Thread.current
      true
    end

    def unlock
      unless owned?
        return self if ProofHarness::SCHEDULES.stopping

        raise ThreadError, "Attempt to unlock a mutex which is #{@proof_harness_owner ? "locked by another thread" : "not locked"}"
      end
      @proof_harness_owner = nil
      self
    end

    def synchronize
      lock
      begin
        yield
      ensure
        unlock
      end
    end

    def locked? = @proof_harness_owner ? true : false
    def owned? = @proof_harness_owner == Thread.current

    def sleep(timeout = nil)
      unlock
      ProofHarness::SCHEDULES.sleep(timeout)
      lock
      nil # It ran out.
    end
  end

  class ConditionVariable
    # The rounded time that it took. Nil when the time limit ran out.
    def wait(lock, timeout = nil)
      limit = timeout && Float(timeout)
      raise ArgumentError, "time interval must not be negative" if limit&.negative?

      began = ProofHarness::SCHEDULES.monotonic.to_f
      waiter = Object.new
      waiting = (@proof_harness_waiting ||= [])
      waiting << waiter
      lock.unlock
      # Without a time limit above 0 nothing would let the other caller take the lock that this gives up.
      woken = ProofHarness::SCHEDULES.wait(limit && [limit, 1e-9].max) { !waiting.include?(waiter) }
      took = ProofHarness::SCHEDULES.monotonic.to_f - began
      waiting.delete(waiter)
      lock.lock
      took.round if woken
    end

    def signal
      @proof_harness_waiting&.shift
      self
    end

    def broadcast
      @proof_harness_waiting&.clear
      self
    end
  end
end

require "monitor"

class Monitor
  def enter
    unless mon_owned?
      ProofHarness::SCHEDULES.wait { !@proof_harness_owner }
      @proof_harness_owner = Thread.current
    end
    @proof_harness_count = @proof_harness_count.to_i + 1
    nil
  end

  def try_enter
    return false unless @proof_harness_owner.nil? || mon_owned?

    enter
    true
  end

  def exit
    unless mon_owned?
      return if ProofHarness::SCHEDULES.stopping

      raise ThreadError, "current thread not owner"
    end
    @proof_harness_owner = nil if (@proof_harness_count -= 1).zero?
    nil
  end

  def synchronize
    enter
    begin
      yield
    ensure
      self.exit
    end
  end

  def mon_locked? = @proof_harness_owner ? true : false
  def mon_owned? = @proof_harness_owner == Thread.current
  def mon_check_owner = mon_owned? ? nil : raise(ThreadError, "current thread not owner")

  def wait_for_cond(condition, timeout)
    count = @proof_harness_count
    lock = Object.new
    monitor = self
    lock.define_singleton_method(:unlock) { monitor.instance_exec { @proof_harness_owner, @proof_harness_count = nil, 0 } }
    lock.define_singleton_method(:lock) do
      monitor.enter
      monitor.instance_exec { @proof_harness_count = count }
    end
    !condition.wait(lock, timeout).nil?
  end

  alias mon_enter enter
  alias mon_exit exit
  alias mon_try_enter try_enter
  alias try_mon_enter try_enter
  alias mon_synchronize synchronize
end

module Kernel
  alias proof_harness_sleep sleep
  module_function :proof_harness_sleep

  def sleep(seconds = nil)
    ProofHarness::SCHEDULES.sleep(seconds)
    seconds.round
  end
  module_function :sleep
end

module Process
  UNITS = { float_second: 1.0, float_millisecond: 1e3, float_microsecond: 1e6, second: 1, millisecond: 1000,
            microsecond: 1_000_000, nanosecond: 1_000_000_000 }.freeze
  private_constant :UNITS

  class << self
    alias proof_harness_clock clock_gettime

    def clock_gettime(clock, unit = :float_second)
      now = case clock
            when CLOCK_MONOTONIC then ProofHarness::SCHEDULES.monotonic
            when CLOCK_REALTIME then ProofHarness::SCHEDULES.wall&.fdiv(1_000_000)
            end
      return proof_harness_clock(clock, unit) unless now && (scale = UNITS[unit])

      scale.is_a?(Float) ? now * scale : (now * scale).floor
    end
  end
end

class Time
  class << self
    alias proof_harness_new new

    def now(in: nil)
      wall = ProofHarness::SCHEDULES.wall
      wall ? at(wall / 1_000_000, wall % 1_000_000, in:) : proof_harness_new(in:)
    end

    def new(*given, **options) = given.empty? && (options.keys - [:in]).empty? ? now(**options) : proof_harness_new(*given, **options)
  end
end
