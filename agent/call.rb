# Invoke the selected Ruby method in a child process.
# The application may lock another version of any gem, even of JSON or Set. Load and name none before it.
module ProofHarness
  # An error the application raised. Interrupts and fatal errors still stop the worker.
  ERRORS = [StandardError, ScriptError, SystemStackError, SystemExit].freeze

  module_function

  def stop(message)
    warn message
    exit! 1
  end

  def unsupported(value, reason)
    { "$unsupported" => "#{value.class}: #{reason.to_s.gsub(/0x\h+/, "0x")[0, 200]}" }
  end

  # Write every digit a whole number holds, and never an exponent.
  def number(value)
    return unsupported(value, value) unless value.finite?
    return value.to_i if value.abs >= 2**53

    return value if value.zero? || value.abs >= 0.001

    # Move the point in the text. Rounding to so many places could change a digit of the smallest numbers.
    digits, power = value.to_s.split("e")
    digits = digits.delete(".").sub(/\d/) { "0.#{"0" * (-power.to_i - 1)}#{_1}" }.sub(/0+\z/, "") if power
    { "$decimal" => digits }
  end

  # Until something loads BigDecimal no value can be one.
  DECIMAL = ->(value) { defined?(::BigDecimal) && value.is_a?(::BigDecimal) }

  # What JSON calls for a decimal input.
  module Decimal
    def self.try_convert(text)
      load unless defined?(::BigDecimal)
      BigDecimal(text)
    end

    # JSON before 2.5 calls this instead.
    def self.new(text) = try_convert(text)

    def self.load
      require "bigdecimal"
    rescue LoadError
      # Bundler hides a gem that the application does not list. Ruby has one of its own.
      gem = Dir["#{Gem.default_dir}/specifications/bigdecimal-*.gemspec"].max or raise
      $LOAD_PATH.concat(Gem::Specification.load(gem).full_require_paths)
      require "bigdecimal"
    end
  end

  # Describe values JSON has no notation for, without rounding or guessing.
  def plain(value, depth = 0)
    raise ArgumentError, "nested too deeply or circular" if depth > 90

    case value
    when nil, true, false, Integer then value
    when String
      text = value.encode(Encoding::UTF_8)
      text.valid_encoding? ? text : unsupported(value, "not valid #{value.encoding}")
    when Symbol then value.to_s
    when Float then number(value)
    when DECIMAL then value.finite? ? { "$decimal" => value.to_s("F") } : unsupported(value, value)
    when Array, Enumerator, Set then value.map { |item| plain(item, depth + 1) }
    when Hash, Struct, Data
      pairs = value.to_h.map { |key, item| [key.to_s, plain(item, depth + 1)] }
      return unsupported(value, "two keys with one name") unless pairs.map(&:first).uniq.size == pairs.size

      # An application's object must never read as a form only a caller may write.
      key = pairs.size == 1 && value.to_h.values.first.is_a?(String) && pairs.first.first
      %w[$decimal $text $unsupported].include?(key) ? unsupported(value, "the key #{key}") : pairs.to_h
    when Exception, Module, Proc then unsupported(value, value.inspect)
    else
      return value.iso8601 if value.respond_to?(:iso8601)

      fields = readers(value)
      fields.empty? ? unsupported(value, value.inspect) : fields.to_h { |f| [f, plain(value.public_send(f), depth + 1)] }
    end
  end

  # The fields an object shows are its instance variables with a public reader.
  def readers(value)
    value.instance_variables.map { |name| name[1..] }.select do |name|
      value.class.public_method_defined?(name) && value.class.instance_method(name).arity.zero?
    end
  end

  def text(value)
    JSON.generate(plain(value))
  rescue *ERRORS => e
    JSON.generate(unsupported(value, e.message))
  end

  def raised(error)
    name = error.class.name.to_s.split("::").last || "anonymous"
    JSON.generate("$raised" => name, "message" => plain(error.message.to_s))
  end

  # Check the inputs against the signature once. Fill required keyword arguments by input name.
  def arguments(method, label, names, width)
    kinds = method.parameters
    keywords = kinds.filter_map { |kind, name| name if %i[key keyreq].include?(kind) } & names.map(&:to_sym)
    needed = kinds.filter_map { |kind, name| name if kind == :keyreq } - keywords
    keywords = [] if kinds.none? { |kind, _| kind == :keyreq } && accepts?(kinds, width)
    unless needed.empty? && accepts?(kinds, width - keywords.size)
      stop "#{label} cannot take the rule's #{width} values"
    end
    return ->(values, &call) { call.call(values, {}) } if keywords.empty?

    at = keywords.to_h { |name| [name, names.index(name.to_s)] }
    lambda do |values, &call|
      rest = values.each_with_index.reject { |_, i| at.value?(i) }.map(&:first)
      call.call(rest, at.transform_values { |i| values[i] })
    end
  end

  def accepts?(kinds, width)
    needed = kinds.count { |kind, _| kind == :req }
    width >= needed && (kinds.any? { |kind, _| kind == :rest } || width <= needed + kinds.count { |kind, _| kind == :opt })
  end

  def constant(name)
    Object.const_get(name) if name.match?(/\A[A-Z]/) && Object.const_defined?(name)
  end

  # Returns a block that gives the method to call for one row.
  def binder(name, owner)
    unless owner
      kind = constant(name)
      return -> { kind.method(:new) } if kind.is_a?(Class)

      method = Object.instance_method(name).bind(TOPLEVEL_BINDING.receiver) rescue stop("no method #{name}")
      return -> { method }
    end
    kind = constant(owner)
    stop "no class or module #{owner}" unless kind.is_a?(Module)
    return -> { kind.method(name) } if kind.respond_to?(name)
    stop "#{owner} has no public method #{name}" unless kind.is_a?(Class) && kind.public_method_defined?(name)
    -> { kind.new.method(name) }
  end

  def direct(bind, label, plan)
    convert = nil
    lambda do |row|
      row = [row] if plan["row"]
      method = bind.call
      convert ||= arguments(method, label, plan["row"] ? [] : plan["in"], row.size)
      begin
        value = convert.call(row) { |values, keywords| method.call(*values, **keywords) }
        value = value.to_a if value.is_a?(Enumerator)
      rescue *ERRORS => e
        next raised(e)
      end
      %({"$return":#{text(value)}})
    end
  end

  # Read observations by name from a hash, a record or the object under test.
  def pick(source, names)
    names.filter_map do |name|
      shown =
        begin
          if source.is_a?(Hash)
            key = [name, name.to_sym].find { |k| source.key?(k) } or next
            text(source[key])
          else
            next unless source.respond_to?(name)

            text(source.public_send(name))
          end
        rescue *ERRORS => e
          JSON.generate(unsupported(e, e.message)) # The action itself raised nothing.
        end
      "#{JSON.generate(name)}:#{shown}"
    end
  end

  def record?(value)
    case value
    when nil, true, false, Numeric, String, Symbol, Array, Enumerator, Set, Module, Proc, Exception then false
    else !value.respond_to?(:iso8601)
    end
  end

  def observed(owner, value, names)
    record = record?(value)
    if record || value.nil? || names.size > 1
      found = pick(record ? value : owner, names)
      return "{#{found.join(",")}}" unless found.empty? && (names.size == 1 || value.is_a?(Array))
    end
    %({"$return":#{text(value)}})
  end

  # Returns a block that makes one new object from the inputs before the steps.
  def maker(name, plan)
    make = binder(name, nil)
    start = nil
    lambda do |given|
      start ||= arguments(name.match?(/\A[A-Z]/) ? constant(name).instance_method(:initialize) : make.call,
                          name, plan["in"], given.size)
      start.call(given) { |values, keywords| make.call.call(*values, **keywords) }
    end
  end

  # How to give each action its inputs.
  def methods(name, plan, owner)
    plan["do"].to_h do |action, (params, _)|
      stop "#{name} has no method #{action}" unless owner.respond_to?(action)
      yield action, owner.method(action) if block_given?
      [action, arguments(owner.method(action), "#{name}##{action}", params, params.size)]
    end
  end

  # Each row makes a new object for every schedule, then two callers use it at once.
  def together(name, plan, notes, streams)
    make = maker(name, plan)
    known = nil
    clean = started = nil
    seen = {}
    invoke = lambda do |owner, action, values, me|
      fields = plan["do"][action][1]
      begin
        value = known[action].call(values) do |rest, keywords|
          SCHEDULES.call(me) { owner.public_send(action, *rest, **keywords) }
        end
      rescue *ERRORS => e
        next raised(e)
      end
      if value.nil? && fields.any? { |field| owner.respond_to?(field) }
        SCHEDULES.fault "#{name}##{action} returns nothing, and another caller may change #{fields.first} before it is " \
                        "read. Return it, or name an observation that #{name} does not have and expect null"
      end
      observed(NOTHING, value, fields)
    end
    SCHEDULES.begin = lambda do |row|
      *start, first, second = Marshal.load(Marshal.dump(row))
      owner = make.call(start)
      known ||= methods(name, plan, owner) do |action, method|
        SCHEDULES.proves("#{name}##{action}", method) unless plan["after"].include?(action)
      end
      after = -> { plan["after"].map { |action| read(owner, action, plan["do"][action][1]) } }
      [[first, second].map { |calls| calls.map { |action, *values| ->(me) { invoke.call(owner, action, values, me) } } }, after]
    end
    lambda do |row|
      kind = constant(name) unless started
      plan["do"].each_key do |action|
        next if !kind.is_a?(Class) || !kind.method_defined?(action) || plan["after"].include?(action)

        SCHEDULES.proves("#{name}##{action}", kind.instance_method(action))
      end
      clean ||= Clean.new(SCHEDULES, plan["switches"], streams) if Schedules::FORKS
      SCHEDULES.start if SCHEDULES.states.empty? && !started
      started = true
      SCHEDULES.notes["this system cannot copy a process, so what starts once was met by one schedule only"] = true unless clean
      found = SCHEDULES.explore(row, plan["switches"])
      if clean && !seen[row]
        seen[row] = true
        found = Schedules.combined(clean.explore(SCHEDULES, row), found, "after earlier calls")
      end
      SCHEDULES.compiled # The last schedule can have loaded some.
      SCHEDULES.notes.each_key(&notes)
      whole = SCHEDULES.notes.value?(true) ? '"sampled":true' : %("switches":#{plan["switches"]})
      %({"$threads":{#{whole},"schedules":[#{found.map { |outcome, about| schedule(*about, *outcome) }.join(",")}]}})
    rescue Schedules::Unsupported => e
      stop "#{name}: #{e.message}"
    end
  end

  # Tell the project what a result does not cover, each thing once.
  def noting(path)
    told = {}
    lambda do |text|
      File.write(path, "#{text}\n", mode: "a") if path && !told[text]
      told[text] = true
    end
  end

  NOTHING = Object.new.freeze # Another caller may change the object before it is read, so only a returned value counts.

  def read(owner, action, names)
    observed(owner, owner.public_send(action), names)
  rescue *ERRORS => e
    raised(e)
  end

  def schedule(name, times, deadlock, history = nil, first = nil, second = nil, after = nil)
    head = %({"order":#{JSON.generate(name)},"times":#{times},)
    return %(#{head}"deadlock":#{JSON.generate(deadlock)}}) if deadlock

    %(#{head}"history":"#{history}","replies":[[#{first.join(",")}],[#{second.join(",")}]],"after":[#{after.join(",")}]})
  end

  # Each row makes one new object, then calls the methods its last value names.
  def sequence(name, plan)
    make = maker(name, plan)
    known = nil
    lambda do |row|
      *given, calls = row
      owner = make.call(given)
      known ||= methods(name, plan, owner)
      entries = calls.map do |action, *values|
        begin
          value = known[action].call(values) { |rest, keywords| owner.public_send(action, *rest, **keywords) }
        rescue *ERRORS => e
          next raised(e)
        end
        observed(owner, value, plan["do"][action][1])
      end
      "[#{entries.join(",")}]"
    end
  end

  def run(file, name, mode, owner = nil, branches: false)
    # The child owns the protocol streams. Keep the app and its own children off them.
    source = $stdin.dup
    sink = $stdout.dup
    $stdin.reopen(File::NULL)
    $stdout.reopen($stderr)
    folder = ENV.delete("PROOF_HARNESS_INSTALLED")
    # A stored pass does not check Ruby's own library.
    File.write("#{folder}/#{Process.pid}", RbConfig::CONFIG.values_at("rubylibdir", "rubyarchdir").join("\n")) if folder
    notes = noting(ENV.delete("PROOF_HARNESS_NOTES"))
    # Load the explorer before the application, which is then compiled so that every call can be seen.
    require_relative "kept"
    require_relative "schedules" if mode.match?(/"switches":\s*\d/) # An action may have this name as well.
    require_relative "branches" if branches
    Kept.own = mode[/"after":\[[^\]]*\],"own":\[([^\]]*)\]/, 1].to_s.scan(/"([^"]+)"/).flatten
    require File.expand_path(file)
    loaded = $LOADED_FEATURES.dup
    require "json"
    SCHEDULES.compiled(except: $LOADED_FEATURES - loaded) if defined?(SCHEDULES)
    plan = JSON.parse(mode)
    reply = if plan["switches"] then together(name, plan, notes, [source, sink])
            elsif plan["do"] then sequence(name, plan)
            else direct(binder(name, owner), [owner, name].compact.join("."), plan)
            end
    parse = ->(line) { JSON.parse(line, decimal_class: Decimal, symbolize_names: true) }
    return Branches.new.explore(source, sink, reply, &parse) if branches

    kept = Kept.new
    source.each_line do |line|
      rows = parse.call(line)
      sink.write("[#{rows.map { |row| kept.row; reply.call(row) }.join(",")}]\n")
      sink.flush
    end
    sink.write(kept.close)
    sink.flush
  end
end

branches = ARGV.delete_at(0) if ARGV[0] == "--branches"
ProofHarness.run(*ARGV, branches: !branches.nil?)
