# Say which rows took a branch that no earlier row had taken, and which branches nothing took.
# Ruby only counts the branches of files that it loads from now on.
require "coverage"
Coverage.start(lines: true, branches: true, methods: true)

module ProofHarness
  class Branches
    LONGEST = 60 # Characters of source in one description.
    LIMITS = ["a comparison whose value is kept or returned", "a default value", "a second statement on one line"].freeze # What this never names.
    BARE = /\A\s*(begin|else|ensure|end)\s*(#.*)?\Z/ # A line that does nothing by itself.
    RESCUES = TracePoint.new(:rescue) {} && true rescue false # From Ruby 3.3.
    # The right side of these only runs sometimes, and Ruby does not count it.
    SIDED = { AND: "&&", OR: "||", OP_ASGN_AND: "&&=", OP_ASGN_OR: "||=" }.freeze

    def initialize
      @lines, @known, @reached, @own, @blocks, @clauses, @sided, @lost = {}, [], {}, {}, {}, {}, {}, []
      watch
      Coverage.result(stop: false, clear: true) # Loading the application is not a row.
    end

    # Each line is a batch of rows. The last line says what the rows reached together.
    def explore(source, sink, reply)
      source.each_line do |line|
        rows = yield line
        found = look(rows, reply)
        files = Coverage.peek_result.keys.select { |file| Kept.own?(file) }.map { |file| File.realpath(file) } - @known
        @known += files
        named = left.reject { |_, _, _, said| said.empty? }.map { |_, file, line| [File.realpath(file), line] }.uniq
        sink.write(JSON.generate({ new: found, left: named, files: files }), "\n")
        sink.flush
      end
      sink.write(JSON.generate({ entered: scopes.map { |scope| label(scope) }, unreached: left, untold: untold, limits: LIMITS }), "\n")
      sink.flush
    end

    private

    # Reading every counter costs more than most rows. So read them after the batch, and look for the row that raised a
    # counter for the first time only if there is one.
    def look(rows, reply)
      rows.each { |row| reply.call(row) }
      watch
      fresh = counts.reject { |key, count| count.zero? || @reached.key?(key) }.keys
      fresh.each { |key| @reached[key] = true }
      fresh.empty? ? [] : find(rows, [*rows.each_index], fresh, reply)
    end

    def find(rows, places, wanted, reply)
      return places if places.size < 2

      half, rest = places.each_slice((places.size + 1) / 2).to_a
      before = counts
      half.each { |at| reply.call(rows[at]) }
      after = counts
      here, there = wanted.partition { |key| after[key] > before.fetch(key, 0) }
      [*(find(rows, half, here, reply) unless here.empty?), *(find(rows, rest, there, reply) unless there.empty?)]
    end

    # Ruby counts no blocks and no `rescue`. So count these here, in every method and in every block that is kept outside one.
    def watch
      found = Coverage.peek_result.select { |file,| Kept.own?(file) }
      return if found.keys == @own.keys

      starts = (found.keys - @own.keys).flat_map do |file|
        found[file][:methods].keys.filter_map do |kind, name, *place|
          code(kind, name, file, place) or (@lost << [:scope, file, place, name]; nil)
        end
      end
      blocks = ObjectSpace.each_object(Proc).filter_map { |one| RubyVM::InstructionSequence.of(one) }
      found.each_key { |file| @own[file] = true }
      starts.each { |code| code.each_child { |child| follow(child) } }
      blocks.each { |code| follow(code) if @own[code.path] }
    end

    # The code of the method in this place. Another one can have its name by now.
    def code(kind, name, file, place)
      found = Kept.ask(Module, :instance_method, kind, name)
      while found
        code = RubyVM::InstructionSequence.of(found)
        return code if code && code.path == file && code.first_lineno == place[0]

        found = found.super_method
      end
    rescue NameError
      nil
    end

    def follow(code)
      place = [code.path, code.to_a[4][:code_location]]
      return if @blocks.key?(place) || @clauses.key?(place)

      if code.label.start_with?("block ")
        @blocks[place] = 0
        TracePoint.new(:b_call) { @blocks[place] += 1 }.enable(target: code)
      elsif code.label.start_with?("rescue ")
        @clauses[place] = code.trace_points.filter_map { |line, event| line if event == :rescue }.tally.transform_values { |many| [0, many] }
        TracePoint.new(:rescue) { |at| @clauses[place][at.lineno][0] += 1 }.enable(target: code) unless @clauses[place].empty?
      end
      code.each_child { |child| follow(child) }
    end

    def counts
      all = {}
      Coverage.peek_result.each do |file, found|
        next unless Kept.own?(file)

        found[:methods].each { |(_, name, *place), count| all[[:scope, file, place, name]] = count }
        found[:branches].each { |(kind, _, *place), ways| ways.each { |(way, _, *at), count| all[[:branch, file, at, place, kind, way]] = count } }
        found[:lines].each_with_index { |count, at| all[[:line, file, at + 1]] = count if count }
      end
      @blocks.each { |(file, place), count| all[[:scope, file, place, nil]] ||= count }
      @clauses.each { |(file, place), clauses| clauses.each { |line, (count, _)| all[[:rescue, file, place, line]] = count } }
      all
    end

    # A method, or a block. Only one that ran can have code that the inputs missed.
    def scopes = counts.select { |(kind, _), count| kind == :scope && count.positive? }.keys

    def label((_, file, (line, _), name)) = "#{file}:#{line}:#{name}"

    # The smallest method or block around a place, but not the block itself.
    def around(all, place) = all.select { |_, _, at| at != place && inside?(place, at) }.max_by { |_, _, at| at.first(2) }

    def inside?((line, start, last, finish), (from, first, to, final))
      ([line, start] <=> [from, first]) >= 0 && ([last, finish] <=> [to, final]) <= 0
    end

    # What no row reached: the function, the file, the line, what to say of it, and what it is. Code behind something that
    # is already named has nothing to say, but another flow may reach the one and not the other.
    def left
      all = counts
      every = all.keys.select { |kind,| kind == :scope }.group_by { |_, file| file }
      never = all.select { |_, count| count.zero? }.keys
      named = Hash.new { |known, file| known[file] = [] }
      found = never.filter_map do |kind, file, place, *rest|
        next if kind == :line || kind == :scope && rest[0]

        scope = around(every[file], place)
        # Say of every flow that ran the method what it did not reach in its blocks.
        ran = scope
        ran = around(every[file], ran[2]) while ran && all[ran].zero?
        next unless ran

        case kind
        when :branch
          whole, _, way = rest
          # A branch without code of its own has the place of the whole statement.
          said = place == whole ? "never took its `#{way}`" : "never ran"
          named[file] << place unless place == whole
          said = "`#{text(file, place)}` #{said}"
        when :rescue
          line, = rest
          one = place[0] == place[2]
          to = @clauses[[file, place]].keys.select { |other| other > line }.min
          clause = one ? place : [line, 0, to ? to - 1 : place[2], to ? 1 << 30 : place[3]]
          named[file] << clause
          said = "`#{text(file, clause)}` never ran"
          said = "the `rescue` in #{said}" unless !one || said.start_with?("`rescue")
        when :scope
          named[file] << place
          said = "`#{text(file, place)}` never ran"
        end
        [label(ran), file, line || place[0], ran == scope ? said : "", [kind, place, *rest].inspect]
      end
      last = nil
      never.each do |kind, file, line|
        next unless kind == :line && !(code = source(file)[line - 1]).match?(BARE)

        start = code[/\A\s*/].bytesize
        scope = around(every[file], [line, start, line, start])
        next unless scope && all[scope].positive? && scope[2].first(2) != [line, start] # A definition ran before the rows.

        behind = last == [file, line - 1] || named[file].any? { |from, _, to| line.between?(from, to) }
        last = [file, line]
        found << [label(scope), file, line, behind ? "" : "`#{text(file, [line, start, line, code.chomp.bytesize])}` never ran", line.to_s]
      end
      found
    end

    # The places in code that ran where Ruby does not say what ran.
    def untold
      never = left.map { |_, file, line| [file, line] }
      ran = scopes.group_by { |_, file| file }
      found = ran.flat_map do |file, inside|
        sided(file).filter_map { |sign, place| [file, place, "Ruby does not tell whether `#{sign}` ran its right side"] if around(inside, place) }
      end
      @clauses.each do |(file, place), clauses|
        next unless around(ran.fetch(file, []), place)

        # Clauses on one line count together.
        unsure = RESCUES ? clauses.any? { |_, (count, many)| many > 1 && count.positive? } : true
        found << [file, place, RESCUES ? "Ruby does not tell which `rescue` on this line ran" : "Ruby #{RUBY_VERSION} does not tell whether `rescue` ran"] if unsure
      end
      found += (@lost & scopes).map { |_, file, place, name| [file, place, "Ruby does not tell which blocks and `rescue` ran in `#{name}`, which was defined again"] }
      found.filter_map { |file, (line, _), said| [file, line, said] unless never.include?([file, line]) }.uniq
    end

    def sided(file)
      @sided[file] ||= [].tap do |found|
        waiting = [RubyVM::AbstractSyntaxTree.parse_file(file)]
        until waiting.empty?
          next unless (node = waiting.shift).is_a?(RubyVM::AbstractSyntaxTree::Node)

          sign = SIDED[node.type] || %i[|| &&].find { |one| node.children.include?(one) }&.then { |one| "#{one}=" }
          found << [sign, [node.first_lineno, node.first_column, node.last_lineno, node.last_column]] if sign
          waiting.concat(node.children)
        end
      end
    end

    def source(file) = @lines[file] ||= File.binread(file).lines

    def text(file, (first, start, last, finish))
      lines = source(file)[first - 1..last - 1].map(&:dup)
      lines[-1] = lines[-1].byteslice(0, finish)
      lines[0] = lines[0].byteslice(start..)
      shown = lines.join.force_encoding("UTF-8").scrub("?").split.join(" ")
      shown.size > LONGEST ? "#{shown[0, LONGEST]}…" : shown
    end
  end
end
