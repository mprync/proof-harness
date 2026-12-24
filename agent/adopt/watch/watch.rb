# Watch one Ruby process of a test run: which test ran what, and the calls that a test made to the product.
if ENV["PROOF_HARNESS_ADOPT"]
  require "digest"
  require "json"
  require "securerandom"

  module ProofHarnessWatch
    SETTINGS = JSON.parse(File.read(ENV["PROOF_HARNESS_ADOPT"]))
    ROOT, MODE = SETTINGS.values_at("root", "mode")
    CHOSEN = SETTINGS["select"]&.to_h { |name| [name, true] }
    SOURCES = SETTINGS["sources"].to_h { |name| [File.join(ROOT, name), name] }
    TESTS = SETTINGS["tests"].to_h { |name| [File.join(ROOT, name), name] }
    OUT = File.join(SETTINGS["out"], "#{Process.pid}-#{SecureRandom.hex}.jsonl")
    CALLS = 60 # Of one method in one test. More say nothing new.
    HIDDEN = JSON.parse(File.read(File.join(__dir__, "private.json")))
    NAMES = Regexp.new(HIDDEN["names"], Regexp::IGNORECASE)
    VALUES = HIDDEN["values"].transform_values { |pattern| Regexp.new(pattern) }
    INHERITED = ENV.to_h.values.select { |v| v.size >= 8 }.to_h { |v| [v, true] }
    SECRETS = ENV.to_h.select { |k, v| v.size >= 6 && k.match?(NAMES) }.values
    UNSEEN = SETTINGS["unseen"] # The names of programs that no watch can see into, and of the commands that start them.
    OTHERS = SETTINGS["others"].to_h { |name| [name, true] }
    LIBRARY = "#{RbConfig::CONFIG["rubylibdir"]}/"
    PASSES_ON = %w[random/formatter.rb securerandom.rb].map { |name| LIBRARY + name }
    RESCUES = RUBY_VERSION >= "3.3"
    KIND = Object.instance_method(:class)
    FIELDS = Object.instance_method(:instance_variables)
    FIELD = Object.instance_method(:instance_variable_get)

    class << self
      def clear
        @lines, @direct, @calls, @left_out = {}, {}, [], Hash.new(0)
        @drew, @used, @read = nil, {}, nil
      end

      def leave(why)
        @left_out[why] += 1
        { "left out" => why }
      end

      def named(name, value, seen, depth)
        return leave(name.to_s[0, 40]) if !value.nil? && value != true && value != false && name.to_s.match?(NAMES)
        plain(value, seen, depth)
      end

      def words(text)
        text = text.dup.force_encoding("UTF-8").scrub { |bytes| "\\x#{bytes.unpack1("H*")}" }
        return leave("a value of the environment") if INHERITED[text] || SECRETS.any? { |s| text.include?(s) }
        VALUES.each { |why, pattern| return leave(why) if text.match?(pattern) }
        text.size <= 300 ? text : { "text" => text[0, 300], "length" => text.size }
      end

      # It never runs code of the product to get a value.
      def plain(value, seen = {}.compare_by_identity, depth = 0)
        kind = KIND.bind_call(value)
        case
        when kind == NilClass, kind == TrueClass, kind == FalseClass then return value
        when kind == Integer then return value.abs >= 10**12 ? words(value.to_s) : value
        when kind == Float then return value.finite? ? value : { "Float" => value.to_s }
        when kind == String then return words(value)
        when kind == Symbol then return { "Symbol" => words(value.to_s) }
        when kind == Rational, kind.name == "BigDecimal", kind.name == "Time", kind.name == "Date", kind.name == "DateTime"
          return { kind.name => words(kind.name == "BigDecimal" ? value.to_s("F") : kind.name == "Time" ? value.inspect : value.to_s) }
        when Module === value then return { "class" => Module.instance_method(:name).bind_call(value) }
        when kind == Proc, kind == Method then return { "function" => true }
        end
        return { "same as" => seen[value] } if seen.key?(value)
        name = Module.instance_method(:name).bind_call(kind) || "object"
        return { name => "deeper" } if depth >= 5
        return leave(name) if name.match?(NAMES)
        seen[value] = "#{name}##{seen.size + 1}"
        if kind == Array
          shown = value.first(30).map { |v| plain(v, seen, depth + 1) }
          shown << { "more" => value.size - 30 } if value.size > 30
          return shown
        end
        if kind == Hash
          fields = value.first(40).to_h do |k, v|
            key = String === k || Symbol === k ? k.to_s : JSON.generate(plain(k, seen, depth + 1))
            key = JSON.generate(key) unless String === (key = words(key))
            [Symbol === k ? "#{key}:" : key, named(key, v, seen, depth + 1)]
          end
          fields["more"] = value.size - 40 if value.size > 40
          return fields
        end
        return { "Set" => value.first(30).map { |v| plain(v, seen, depth + 1) } } if name == "Set"
        fields = FIELDS.bind_call(value).first(30).to_h { |f| [f.to_s, named(f.to_s.delete("@"), FIELD.bind_call(value, f), seen, depth + 1)] }
        if Struct === value || defined?(Data) && Data === value
          members = Struct === value ? Struct.instance_method(:to_h).bind_call(value) : Data.instance_method(:to_h).bind_call(value)
          fields.merge!(members.to_h { |k, v| [k.to_s, named(k.to_s, v, seen, depth + 1)] })
        end
        { seen[value] => fields }
      end

      def write(report)
        return if report["test"].nil? && @lines.empty? && @calls.empty? && @drew.nil? && @used.empty? && @read.nil?
        report = report.merge("lines" => @lines.transform_values { |l| l.keys.sort }, "calls" => @calls, "left_out" => @left_out,
                              "direct" => @direct.map { |key, count| [*key, count] },
                              "drew" => @drew ? [[@drew[0].hexdigest, @drew[1]]] : [], "used" => @used.keys.sort,
                              "read" => @read ? [[@read[0].hexdigest, @read[1]]] : [])
        File.open(OUT, "ab") { |out| out.syswrite(JSON.generate(report) + "\n") }
        clear
      end

      # Put a call in front of methods. It takes their place, so that a test can still put a stub there and take it away.
      def around(place, names, hidden: false, &note)
        behind(place, names, hidden: hidden, before: note)
      end

      # Put a call behind methods, with their result.
      def behind(place, names, hidden: false, before: nil, &note)
        loud, $VERBOSE = $VERBOSE, nil
        names.each do |name|
          real = place.instance_method(name)
          place.define_method(name) do |*args, **named, &block|
            ProofHarnessWatch.instance_exec(args, named, &before) if before
            found = real.bind_call(self, *args, **named, &block)
            ProofHarnessWatch.instance_exec(args, found, &note) if note
            found
          end
          place.send(:private, name) if hidden
        end
      ensure
        $VERBOSE = loud
      end

      def random
        around(Kernel, %i[rand], hidden: true) { draw(Random.seed) }
        around(Kernel.singleton_class, %i[rand]) { draw(Random.seed) }
        around(Random.singleton_class, %i[rand bytes random_number]) { draw(Random.seed) }
        around(Random.singleton_class, %i[new]) { |args, _| draw(args.empty? ? Process.clock_gettime(Process::CLOCK_REALTIME, :nanosecond) : args) }
        around(Array, %i[shuffle shuffle! sample]) { |_, named| draw(Random.seed) unless named[:random] }
        around(SecureRandom.singleton_class, %i[gen_random]) { draw(Process.clock_gettime(Process::CLOCK_REALTIME, :nanosecond)) }
      end

      # The product or a test asks itself for a value of the moment. It is another in each run, unless a test sets the clock.
      def moment
        behind(Time.singleton_class, %i[now]) { |_, found| reads(found.to_r) }
        behind(Process.singleton_class, %i[clock_gettime]) { |args, found| reads(found) if args.first == Process::CLOCK_REALTIME }
        behind(Process.singleton_class, %i[pid ppid]) { |_, found| reads(found) }
        behind(SecureRandom.singleton_class, %i[uuid uuid_v4 uuid_v7].select { |name| SecureRandom.respond_to?(name) }) { |_, found| reads(found) }
        around(IO.singleton_class, %i[read binread open new foreach]) { |args, _| reads(Process.clock_gettime(Process::CLOCK_MONOTONIC, :nanosecond)) if %r{\A/dev/u?random\z}.match?(args.first.to_s) }
      end

      def dates
        return unless defined?(::Date.today) && !@dates
        @dates = true
        behind(::Date.singleton_class, %i[today]) { |_, _| reads(Time.now.to_r) }
        behind(::DateTime.singleton_class, %i[now]) { |_, _| reads(Time.now.to_r) }
      end

      def reads(value)
        at = caller_locations(2, 60).find { |l| l.absolute_path && l.absolute_path != __FILE__ && !PASSES_ON.include?(l.absolute_path) }
        place = at && (SOURCES[at.absolute_path] || TESTS[at.absolute_path]) or return
        @read ||= [Digest::SHA256.new, "#{place}:#{at.lineno}"]
        @read[0] << value.to_s
      end

      def programs
        around(IO.singleton_class, %i[read binread readlines foreach open new]) { |args, _| use(args.first) }
        around(Kernel, %i[open], hidden: true) { |args, _| use(args.first) }
        around(IO.singleton_class, %i[popen]) { |args, _| started(args) }
        around(Process.singleton_class, %i[spawn exec]) { |args, _| started(args) }
        around(Kernel, %i[system spawn exec `], hidden: true) { |args, _| started(args) }
        around(Kernel.singleton_class, %i[system spawn exec `]) { |args, _| started(args) }
      end

      # Something drew a random value. Two runs that draw the same ones have the same digest, so a fixed seed is no chance.
      def draw(value)
        above = caller_locations(2, 60).reject { |l| l.absolute_path.nil? || l.absolute_path == __FILE__ }
        return if above.any? { |l| l.base_label == "uuid" && PASSES_ON.include?(l.absolute_path) }
        first = above.find { |l| !PASSES_ON.include?(l.absolute_path) } or return
        return if first.absolute_path.start_with?(LIBRARY) # Ruby does so for names of its own.
        ours = ->(l) { SOURCES[l.absolute_path] || TESTS[l.absolute_path] }
        return if @test.nil? && !ENV["PROOF_HARNESS_ADOPT_TEST"] && !ours[first] # A library that is being loaded.
        at = above.find(&ours)
        @drew ||= [Digest::SHA256.new, at ? "#{ours[at]}:#{at.lineno}" : File.basename(first.path)]
        @drew[0] << value.to_s
      end

      def use(path)
        path = path.respond_to?(:to_path) ? path.to_path : path
        return unless String === path && (names = UNSEEN[File.basename(path)]) && File.exist?(path)
        names.each { |name| @used[name] = true if File.realpath(path) == File.realpath(File.join(ROOT, name)) }
      end

      def started(args)
        args = args.reject { |a| Hash === a }.flatten.map(&:to_s)
        args.flat_map { |a| a.split(/[\s'"`;|&()<>=,]+/) }.each { |word| UNSEEN[File.basename(word)]&.each { |name| @used[name] = true } }
        program = args.first.to_s.split.first.to_s
        return unless program.include?("/") && File.exist?(program)
        path = File.realpath(program)
        inner = path.delete_prefix("#{ROOT}/")
        return if inner == path || SOURCES[path] || TESTS[path] || inner.split("/").any? { |p| OTHERS[p] || p.start_with?(".") }
        @used[inner] = true
      end

      def begin(name, file)
        outside
        @test, @file, @began, @clock = name, file, Process.clock_gettime(Process::CLOCK_MONOTONIC), Time.now.to_f
        ENV["PROOF_HARNESS_ADOPT_TEST"] = name
      end

      def end(ok, why = "")
        ENV.delete("PROOF_HARNESS_ADOPT_TEST")
        write("test" => @test, "file" => @file, "ok" => ok, "why" => words(why.to_s[0, 300]), "when" => [@clock, Time.now.to_f],
              "seconds" => (Process.clock_gettime(Process::CLOCK_MONOTONIC) - @began).round(4))
        @test = nil
      end

      def outside = write("test" => nil, "within" => ENV["PROOF_HARNESS_ADOPT_TEST"])
      def running? = !@test.nil?
      def wanted?(name) = CHOSEN.nil? || CHOSEN.key?(name)

      def file(path)
        path = File.expand_path(path.to_s)
        TESTS[path] || path.delete_prefix("#{ROOT}/")
      end

      def called(tp)
        at = (@at ||= {})[[tp.path, tp.lineno]] ||= [SOURCES[tp.path], tp.lineno]
        above = caller_locations(3, 60).find { |l| SOURCES.key?(l.absolute_path) || TESTS.key?(l.absolute_path) }
        return unless above && TESTS.key?(above.absolute_path)
        count = @direct[at] = @direct.fetch(at, 0) + 1
        return if count > CALLS
        seen, local = {}.compare_by_identity, tp.binding
        call = { "function" => [*at, tp.method_id.to_s] }
        call["self"] = plain(tp.self, seen) unless Module === tp.self || tp.method_id == :initialize
        call["in"] = tp.parameters.filter_map { |_, name| [name.to_s, named(name, local.local_variable_get(name), seen, 0)] if name&.match?(/\A[a-z_]\w*\z/) }.to_h
        @calls << call
        [call, seen, tp.self]
      end

      def returned((call, seen, object), value, raised)
        if raised && value.nil?
          call[RESCUES ? "raises" : "raises, or returns nil after"] = KIND.bind_call(raised).name
          call["message"] = words(Exception.instance_method(:message).bind_call(raised).to_s)
        elsif call["function"][2] != "initialize"
          call["out"] = plain(value, seen)
        end
        return if Module === object
        after = plain(object)
        call["self after"] = after if after != call["self"]
      end

      def watch
        clear
        at_exit { at_exit { outside } } # After the tests, which run at the exit too.
        random
        programs unless UNSEEN.empty?
        return if MODE == "judge"
        moment
        TracePoint.new(:line, :call) do |tp|
          name = SOURCES[tp.path] or next
          (@lines[name] ||= {})[tp.lineno] = true
        end.enable
        return if MODE != "record" || SETTINGS["calls"] == false
        events = %i[call return raise] + (RESCUES ? %i[rescue] : [])
        TracePoint.new(*events) do |tp|
          now = Thread.current
          stack = now[:proof_harness_calls] ||= []
          case tp.event
          when :call then stack << called(tp) if SOURCES.key?(tp.path)
          when :raise then now[:proof_harness_raised] = tp.raised_exception
          when :rescue then now[:proof_harness_raised] = nil
          when :return
            if SOURCES.key?(tp.path)
              open = stack.pop
              returned(open, tp.return_value, now[:proof_harness_raised]) if open
              now[:proof_harness_raised] = nil if stack.empty?
            end
          end
        end.enable
      end
    end

    module Minitests
      def run
        file = ProofHarnessWatch.file(method(name).source_location&.first)
        ProofHarnessWatch.begin("#{file}::#{self.class}##{name}", file)
        result = super
        ProofHarnessWatch.end(result.skipped? ? nil : result.passed?, result.failures.first&.message)
        result
      end
    end

    module Chosen
      def runnable_methods
        super.select { |name| ProofHarnessWatch.wanted?("#{ProofHarnessWatch.file(instance_method(name).source_location&.first)}::#{self}##{name}") }
      end
    end

    module Examples
      def run(*)
        file = ProofHarnessWatch.file(file_path)
        id = "#{file}::#{full_description}"
        return true unless ProofHarnessWatch.wanted?(id)
        ProofHarnessWatch.begin(id, file)
        result = super
        done = execution_result
        ProofHarnessWatch.end(done.status == :pending ? nil : done.status == :passed, done.exception&.message)
        result
      end
    end

    module Loaded
      def require(name)
        got = super
        ProofHarnessWatch.dates if MODE != "judge"
        if defined?(::Minitest::Test) && !(::Minitest::Test < Minitests)
          ::Minitest::Test.prepend(Minitests)
          ::Minitest::Test.singleton_class.prepend(Chosen) if CHOSEN
        end
        ::RSpec::Core::Example.prepend(Examples) if defined?(::RSpec::Core::Example) && !(::RSpec::Core::Example < Examples)
        got
      end
    end

    watch
    ::Kernel.prepend(Loaded)
  end
end
