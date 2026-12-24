# Compare the application's own global data before its first call and after its last one, as kept.py does for Python.
# Nothing here calls a method that the application wrote.
class ProofHarness::Kept
  LIMIT = 100_000 # Objects. A walk over more would cost more than most proofs.
  MOST = 1_000_000 # Values in them.
  EARLY = 3 # Rows. A value that goes back and forth is away after an odd number.
  SHOWN = 20 # Names in one answer.
  LIBRARY = RbConfig::CONFIG.values_at("rubylibprefix", "rubylibdir", "rubyarchdir").uniq.map { |dir| "#{File.realpath(dir) rescue dir}/" }.freeze
  GEM = %r{.*/gems/([^/]+)/} # The last one, because Ruby's own folder of gems has this name as well.
  SITE = %r{/(?:site|vendor)_ruby/(?:\d[\d.]*/)?(?:[^/]+-[^/]+/)?([^/.]+)} # Installed without being a gem.
  PLAIN = [NilClass, TrueClass, FalseClass, Integer, Symbol].freeze
  STREAMS = [STDIN, STDOUT, STDERR].freeze
  START = [Object.constants, global_variables, Object.private_instance_methods(false) + Object.instance_methods(false)].freeze

  Same = Struct.new(:name, :at) # An object that was met before: the name of that data, and where in it.

  class Unread < StandardError; end
  class Full < StandardError; end

  # Ask an object something that the application may have defined again.
  def self.ask(kind, name, value, *rest) = (@methods ||= {})[[kind, name]].then do |method|
    (method || @methods[[kind, name]] = kind.instance_method(name)).bind_call(value, *rest)
  end

  # The names of the data that two walks found different.
  def self.different(some, others) = (some.keys | others.keys).reject { |name| some[name].eql?(others[name]) }

  @origins, @own = {}, []

  # Gems, and files of Ruby's library, that count as the application's own.
  singleton_class.attr_accessor :own

  # The installed gem that this file is from, or "" for Ruby's library and Proof Harness, or nil for the application.
  def self.origin(file)
    @origins.fetch(file) do
      real = File.realpath(file) rescue file
      gem = real[GEM, 1] || real[SITE, 1]
      gem = "" if gem&.match?(/\A(rubygems|bundler)(-[\d.]+)?\z/) || real.start_with?("#{__dir__}/", "<internal:")
      @origins[file] = gem || ("" if real.start_with?(*LIBRARY))
    end
  end

  # Whether this file is the application's, rather than Ruby's or a gem's.
  def self.own?(file)
    return false unless file
    return true unless (gem = origin(file))

    @own.any? { |name| name == file || name == gem || (gem.start_with?("#{name}-") && gem.delete_prefix("#{name}-").match?(/\A(\d|\h+\z)/)) }
  end

  # What this application's data held at one moment.
  class Walk
    attr_reader :found, :unread

    def initialize
      @found, @unread, @seen, @modules, @data = {}, {}, {}.compare_by_identity, {}.compare_by_identity, {}
      @items, @queue, @weak = 0, [], []
      main = TOPLEVEL_BINDING.receiver
      TOPLEVEL_BINDING.local_variables.each { |name| @queue << [name.to_s, TOPLEVEL_BINDING.local_variable_get(name)] }
      variables(main).each { |name| @queue << [name.to_s, ask(Kernel, :instance_variable_get, main, name)] }
      # A name that Ruby defines cannot be a variable that only the application uses.
      globals.each { |name| @queue << [name.to_s, eval(name.to_s)] }
      constants(Object, "")
      methods(Object, "")
      thread_data.each { |(_, name), value| @queue << ["Thread.current[:#{name}]", value] }
      big = defined?(::BigDecimal)
      @queue << ["BigDecimal's settings", big ? [BigDecimal.limit, *[255, 256].map { |mode| BigDecimal.mode(mode) }] : [0, 0, 3]]
      @queue.each { |name, value| data(name, value) }
      @weak.each { |name, map| @found[name] << remembered(map) }
    rescue Full
      @unread["the data"] = "more than #{LIMIT} objects"
    ensure
      @seen = @modules = @queue = @weak = nil # Keep nothing alive that the application would let go.
    end

    private

    def ask(...) = ProofHarness::Kept.ask(...)

    # In an order that does not depend on which was set first.
    def variables(value) = ask(Kernel, :instance_variables, value).sort

    # One that holds nil is as good as none, and no other name can be taken away again.
    def globals = (global_variables - START[1]).sort.reject { |name| name.match?(/\A\$\d/) || eval(name.to_s).nil? }

    # What the application keeps under names of this thread. BigDecimal sets its own on first use.
    def thread_data
      [[:keys, :[]], [:thread_variables, :thread_variable_get]].flat_map do |list, get|
        names = Thread.current.public_send(list).reject { |name| name.start_with?("BigDecimal.") }.sort
        names.map { |name| [[get, name], Thread.current.public_send(get, name)] }
      end.to_h.compact
    end

    # The application's own constants here, and where it set them. One that is not loaded yet shows its file.
    def own_constants(owner)
      names = owner.equal?(Object) ? Object.constants - START[0] : ask(Module, :constants, owner, false)
      names.sort.filter_map do |name|
        place = ask(Module, :const_source_location, owner, name, false)
        next unless ProofHarness::Kept.own?(place&.first)

        file = ask(Module, :autoload?, owner, name, false)
        [name, [file ? :autoload : :value, file || ask(Module, :const_get, owner, name, false), place]]
      end.to_h
    end

    def constants(owner, prefix)
      own_constants(owner).each do |name, (how, value)|
        if how == :autoload then @found["#{prefix}#{name}"] = [:autoload]
        else @queue << ["#{prefix}#{name}", value]
        end
      end
    end

    # The methods that the application wrote here.
    def own_methods(owner)
      names = ask(Module, :instance_methods, owner, false) + ask(Module, :private_instance_methods, owner, false)
      names -= START[2] if owner.equal?(Object)
      names.sort.filter_map do |name|
        method = ask(Module, :instance_method, owner, name)
        [name, method] if method.owner.equal?(owner) && ProofHarness::Kept.own?(method.source_location&.first)
      end.to_h
    end

    # A method made from a block keeps the variables around it, which only the block itself can show.
    def methods(owner, prefix)
      own_methods(owner).each do |name, method|
        code = RubyVM::InstructionSequence.of(method)
        (@found["#{prefix}#{name}"] ||= []) << method.source_location
        next unless code&.label&.start_with?("block")

        outer = code.disasm.match?(/\b[gs]etlocal(?:_WC_[1-9]|(?!_WC)\S*\s.*, [1-9]\d*\b)|getblockparam|invokeblock|once/)
        @unread["#{prefix}#{name}"] = "a method made from a block" if outer
      end
    end

    # A module or class of the application shows each of its parts by name.
    def module(name, value)
      return if @modules[value]

      @modules[value] = true
      label = ask(Module, :name, value) || name
      variables(value).each { |v| @queue << ["#{label}.#{v}", ask(Kernel, :instance_variable_get, value, v)] }
      ask(Module, :class_variables, value, false).sort.each { |v| @queue << ["#{label}.#{v}", ask(Module, :class_variable_get, value, v)] }
      constants(value, "#{label}::")
      [[value, "#"], [ask(Kernel, :singleton_class, value), "."]].each do |owner, mark|
        methods(owner, label + mark)
      end
      return unless value.is_a?(Class)

      parent = ask(Class, :superclass, value)
      self.module(parent.name, parent) if parent && written?(parent)
    end

    def written?(kind)
      name = ask(Module, :name, kind)
      return true unless name

      file, = Object.const_source_location(name) rescue nil
      ProofHarness::Kept.own?(file)
    end

    def data(name, value)
      facts = @found[name] ||= []
      pending = [value]
      until pending.empty?
        value = pending.pop
        kind = ask(Kernel, :class, value)
        if PLAIN.include?(kind)
          facts << value
          next
        elsif (known = @seen[value])
          facts << known
          next
        end
        @seen[value] = Same.new(name, facts.size)
        raise Full if @seen.size > LIMIT

        begin
          fact, inside = look(name, value, kind)
          @items += inside.size
        rescue Unread, ArgumentError, TypeError, NoMethodError => e
          @unread[name] ||= e.is_a?(Unread) && e.message != e.class.name ? e.message : kind.to_s
          next
        end
        raise Full if @items > MOST

        facts << fact << inside.size
        pending.concat(inside.reverse)
      end
    end

    # A plain fact about this object, and the objects it holds.
    def look(name, value, kind)
      if ask(Kernel, :is_a?, value, Module)
        self.module(name, value) if written?(value)
        return [ask(Module, :name, value) || value.to_s, []]
      end
      self.module(kind.to_s, kind) if written?(kind)
      own = ask(Kernel, :singleton_class, value) unless ask(Kernel, :singleton_methods, value).empty?
      methods(own, "#{name}.") if own
      @weak << [name, value] if kind == ObjectSpace::WeakMap
      fact, inside = held(value, kind)
      variables = variables(value).reject { |v| v.start_with?("@proof_harness_") } # What the explorer keeps in a lock or a queue.
      [[kind, ask(Kernel, :frozen?, value), fact],
       [*inside, *variables.flat_map { |v| [v, ask(Kernel, :instance_variable_get, value, v)] }]]
    end

    def held(value, kind)
      case value
      when Float then value.nan? ? "NaN" : [value].pack("G")
      when Rational, Complex, Range, Regexp then value.inspect
      when String then [String.new(value), value.encoding]
      when Array then [nil, Array.instance_method(:to_a).bind_call(value).to_a]
      when Hash
        [ask(Hash, :compare_by_identity?, value), [*ask(Hash, :to_a, value).flatten(1), ask(Hash, :default, value), ask(Hash, :default_proc, value)]]
      when Struct then [nil, ask(Struct, :to_a, value)]
      when Proc then block(value)
      when Method, UnboundMethod
        [[value.owner.to_s, value.name, value.source_location], value.is_a?(Method) ? [value.receiver] : []]
      when Time then [value.to_r, value.utc_offset]
      when Exception then [nil, [ask(Exception, :message, value)]]
      when Mutex then value.locked?
      when IO then STREAMS.include?(value) ? value.fileno : raise(Unread, kind.to_s)
      when Thread, Fiber, Enumerator, Binding, Ractor then raise Unread, kind.to_s
      when ConditionVariable then value.instance_variable_get(:@proof_harness_waiting)&.size.to_i # Without the explorer, nobody waits.
      when Queue
        items = value.instance_variable_get(:@proof_harness_items)
        return [value.closed?, items.dup] if items
        raise Unread, kind.to_s unless value.empty?

        value.closed?
      when ObjectSpace::WeakMap then nil # See `remembered`.
      else
        return value.mon_locked? if defined?(Monitor) && kind == Monitor
        return [nil, value.to_a] if defined?(Set) && kind == Set
        return [nil, ask(Data, :to_h, value).to_a.flatten(1)] if defined?(Data) && value.is_a?(Data)

        compiled?(value, kind) ? stored(value, kind) : nil
      end
    end

    # What a weak map says about objects that are also held elsewhere. The rest is gone after a collection.
    def remembered(map)
      found = []
      map.each_pair do |*pair|
        known = pair.map { |item| PLAIN.include?(ask(Kernel, :class, item)) ? item : @seen[item] || Unread }
        found << known unless known.include?(Unread)
      end
      found
    end

    def block(value)
      place = value.source_location or return value.inspect
      scope = value.binding
      [[place, value.lambda?], [scope.receiver, *scope.local_variables.flat_map { |v| [v, scope.local_variable_get(v)] }]]
    end

    # Whether native code made this kind of object, which can then hold what Ruby does not show.
    def compiled?(value, kind)
      @data.fetch(kind) do
        require "objspace"
        @data[kind] = !ObjectSpace.dump(value).include?('"type":"OBJECT"')
      end
    end

    # What Ruby would store to make this object again. The application's own method can leave something out.
    def stored(value, kind)
      %i[marshal_dump _dump].each do |name|
        method = kind.instance_method(name) rescue next
        raise Unread, kind.to_s if ProofHarness::Kept.own?(method.source_location&.first)
      end
      Marshal.dump(value)
    end
  end

  # The data as it is now, which `restore` puts back in the same objects.
  class Snapshot < Walk
    ASK = ProofHarness::Kept.method(:ask)
    # How to read and to fill an object of a built-in type: plain facts about it, and the objects that it holds.
    CONTENT = {
      "Array" => [->(value) { [nil, ASK.(Array, :to_a, value).to_a.dup] }, ->(value, _, items) { ASK.(Array, :replace, value, items) }],
      "Hash" => [->(value) { [nil, [value.default, value.default_proc, *ASK.(Hash, :to_a, value).flatten(1)]] },
                 lambda do |value, _, (default, block, *pairs)|
                   ASK.(Hash, :clear, value)
                   pairs.each_slice(2) { |key, item| ASK.(Hash, :store, value, key, item) }
                   block ? value.default_proc = block : value.default = default
                 end],
      "Set" => [->(value) { [nil, value.to_a] }, ->(value, _, items) { value.replace(items) }],
      "Struct" => [->(value) { [nil, ASK.(Struct, :to_a, value)] },
                   ->(value, _, items) { items.each_with_index { |item, at| ASK.(Struct, :[]=, value, at, item) } }],
      "String" => [->(value) { [[String.new(value), value.encoding], []] },
                   ->(value, (text, _), _) { ASK.(String, :replace, value, text) }],
      "Proc" => [lambda do |value|
                   scope = value.binding if value.source_location
                   [nil, scope ? scope.local_variables.map { |name| scope.local_variable_get(name) } : []]
                 end,
                 lambda do |value, _, items|
                   scope = value.binding
                   scope.local_variables.zip(items) { |name, item| scope.local_variable_set(name, item) }
                 end],
      "Time" => [->(value) { [[value.to_r, value.utc_offset, value.utc?], []] },
                 ->(value, (_, offset, utc), _) { utc ? value.utc : value.localtime(offset) }],
      "Random" => [->(value) { [value.send(:marshal_dump), []] }, ->(value, state, _) { value.send(:marshal_load, state) }],
      "Thread::Queue" => [->(value) { [nil, value.instance_variable_get(:@proof_harness_items).to_a.dup] },
                          ->(value, _, items) { value.instance_variable_get(:@proof_harness_items).replace(items) }],
      "Thread::ConditionVariable" => [->(value) { [nil, value.instance_variable_get(:@proof_harness_waiting).to_a.dup] },
                                      ->(value, _, items) { value.instance_variable_get(:@proof_harness_waiting).replace(items) }],
    }.freeze
    # Built-in types whose objects never change, apart from their instance variables.
    STILL = %w[Numeric Range Regexp Method UnboundMethod Exception Thread::Mutex Monitor Data Date].freeze

    Known = Struct.new(:value, :variables, :singles, :type, :facts, :items) # An object and what it held.
    Owner = Struct.new(:value, :variables, :shared, :constants, :mixed) # A module and what it held.

    class << self
      attr_reader :value

      # Set a constant as the line at this place did.
      def place(owner, name, how, value, (file, line))
        @value = value
        held = "::ProofHarness::Kept::Snapshot.value"
        ASK.(Module, :module_eval, owner, how == :autoload ? "autoload(:#{name}, #{held})" : "#{name} = #{held}", file, line)
      ensure
        @value = nil
      end
    end

    def initialize
      @objects, @owners, @methods, @types = [], [], [], {}
      @hidden = false # Whether some of it could change without the comparison of objects seeing it.
      @files, @names = files, named
      super
      own(Object)
      know(TOPLEVEL_BINDING.receiver, Object)
    end

    # Whether every object still holds the very same objects.
    def same?
      files == @files && alike?(named, @names) &&
        @owners.all? do |owner|
          alike?(attributes(owner.value), owner.variables) && alike?(shared(owner.value), owner.shared) &&
            constants_alike?(own_constants(owner.value), owner.constants) && alike?(mixed(owner.value), owner.mixed)
        end &&
        @methods.all? { |owner, known| own_methods(owner) == known } &&
        @objects.all? { |known| still?(known) } && (!@hidden || Walk.new.found.eql?(@found))
    end

    # Put everything back. False when something cannot be.
    def restore
      begin
        (files - @files).each { |file| $LOADED_FEATURES.delete(file) }
        change(named, @names, ->((set, name)) { set.(name, nil) }, ->((set, name), item) { set.(name, item) })
        @methods.each { |owner, known| (own_methods(owner).keys - known.keys).each { |name| owner.send(:remove_method, name) } }
        @owners.each { |owner| refill(owner) }
        @objects.each { |known| fill(known) unless still?(known) }
      rescue NameError, TypeError, ArgumentError, FrozenError # The comparison says that something is different.
      end
      same?
    end

    private

    SETTERS = {
      global: ->(name, item) { eval("->(item) { #{name} = item }").call(item) },
      local: ->(name, item) { TOPLEVEL_BINDING.local_variable_set(name, item) },
      :[] => ->(name, item) { Thread.current[name] = item },
      thread_variable_get: ->(name, item) { Thread.current.thread_variable_set(name, item) },
    }.freeze

    # What global variables, top-level variables and this thread hold.
    def named
      found = thread_data.transform_keys { |get, name| [SETTERS[get], name] }
      globals.each { |name| found[[SETTERS[:global], name]] = eval(name.to_s) }
      TOPLEVEL_BINDING.local_variables.each { |name| found[[SETTERS[:local], name]] = TOPLEVEL_BINDING.local_variable_get(name) }
      found
    end

    # The application's files that have been loaded.
    def files
      return @last if @count == $LOADED_FEATURES.size

      @count = $LOADED_FEATURES.size
      @last = $LOADED_FEATURES.select { |file| ProofHarness::Kept.own?(file) }
    end

    def attributes(value) = ask(Kernel, :instance_variables, value).to_h { |v| [v, ask(Kernel, :instance_variable_get, value, v)] }
    def shared(value) = ask(Module, :class_variables, value, false).to_h { |v| [v, ask(Module, :class_variable_get, value, v)] }

    def module(name, value)
      own(value) unless @modules[value]
      super
    end

    def own(value) = @owners << Owner.new(value, attributes(value), shared(value), own_constants(value), mixed(value))

    # The modules that a module includes and extends, which cannot be taken out again.
    def mixed(value) = ask(Module, :ancestors, value) + ask(Module, :ancestors, ask(Kernel, :singleton_class, value))

    def methods(owner, *)
      @methods << [owner, own_methods(owner)]
      super
    end

    def look(name, value, kind)
      found = super
      know(value, kind) unless ask(Kernel, :is_a?, value, Module)
      found
    end

    def know(value, kind)
      type, still = @types.fetch(kind) do
        names = ask(Module, :ancestors, kind).map { |parent| ask(Module, :name, parent) }
        @types[kind] = [CONTENT.values_at(*names).compact.first, names.intersect?(STILL) || !compiled?(value, kind)]
      end
      @hidden ||= !type && !still
      return if ask(Kernel, :frozen?, value) && kind != Proc # It holds the same for ever.

      facts, items = type&.first&.call(value)
      @objects << Known.new(value, attributes(value), ask(Kernel, :singleton_methods, value), type, facts, items)
    end

    def still?(known)
      value = known.value
      facts, items = known.type&.first&.call(value)
      facts.eql?(known.facts) && alike?(items, known.items) && alike?(attributes(value), known.variables) &&
        ask(Kernel, :singleton_methods, value) == known.singles && (Proc === value || !ask(Kernel, :frozen?, value))
    end

    def fill(known)
      value = known.value
      change(attributes(value), known.variables, ->(v) { ask(Kernel, :remove_instance_variable, value, v) },
             ->(v, item) { ask(Kernel, :instance_variable_set, value, v, item) })
      (ask(Kernel, :singleton_methods, value) - known.singles).each { |name| value.singleton_class.send(:remove_method, name) }
      known.type&.last&.call(value, known.facts, known.items)
    end

    def refill(owner)
      value = owner.value
      change(attributes(value), owner.variables, ->(v) { ask(Kernel, :remove_instance_variable, value, v) },
             ->(v, item) { ask(Kernel, :instance_variable_set, value, v, item) })
      change(shared(value), owner.shared, ->(v) { ask(Module, :remove_class_variable, value, v) },
             ->(v, item) { ask(Module, :class_variable_set, value, v, item) })
      now, before = own_constants(value), owner.constants
      changed = (now.keys | before.keys).reject { |name| constant_alike?(now[name], before[name]) }
      changed.each do |name|
        value.send(:remove_const, name) if now[name]
        Snapshot.place(value, name, *before[name]) if before[name]
      end
    end

    def change(now, before, remove, set)
      (now.keys - before.keys).each(&remove)
      before.each { |name, item| set.(name, item) unless now.key?(name) && now[name].equal?(item) }
    end

    # Whether both hold the very same objects, a hash under the same names.
    def alike?(some, others)
      return some.nil? && others.nil? unless some && others
      return false unless some.size == others.size
      return some.all? { |name, item| others.key?(name) && item.equal?(others[name]) } if Hash === some

      some.each_with_index.all? { |item, at| item.equal?(others[at]) }
    end

    def constants_alike?(some, others) = some.size == others.size && some.all? { |name, held| constant_alike?(held, others[name]) }

    def constant_alike?(some, others)
      some && others && some[0] == others[0] && (some[0] == :autoload ? some[1] == others[1] : some[1].equal?(others[1]))
    end
  end

  def initialize
    @rows, @changed, @before = 0, {}, Walk.new
    @unread = @before.unread.dup
  end

  # Before each row. Compare early as well, because data can be back where it was after the last row, which is often the first.
  def row
    glance if @rows == EARLY
    @rows += 1
  end

  def glance
    before, after = @before, Walk.new
    names = before.found.keys | after.found.keys
    moved = names.reject { |name| before.found[name].eql?(after.found[name]) }.to_h { |name| [name, true] }
    # Leave out where in other changed data an object is. Those are named themselves.
    settled = ->(facts) { facts&.map { |fact| fact.is_a?(Same) && moved[fact.name] ? fact.name : fact } }
    changed = moved.keys.reject { |name| settled.(before.found[name]).eql?(settled.(after.found[name])) }
    (changed.empty? ? moved.keys : changed).each { |name| @changed[name] = true }
    @unread.merge!(after.unread)
  end

  # The last line of a worker, after its last row: the data that changed, and what could not be read.
  def close
    glance
    @unread["a thread"] = "it still runs" if Thread.list.size > 1
    %({"$kept":{"changed":[#{names(@changed.keys - @unread.keys)}],"unread":[#{names(@unread.map { |name, why| "#{name} (#{why})" })}]}}\n)
  end

  private

  def names(found)
    found = [*found.first(SHOWN), "#{found.size - SHOWN} more"] if found.size > SHOWN
    found.map { |name| %("#{name[0, 200].encode("UTF-8", invalid: :replace, undef: :replace).gsub(/["\\\p{Cntrl}]/, "?")}") }.join(",")
  end
end
