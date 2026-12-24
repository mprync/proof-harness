# Stop a caller between two steps of the application, where Proof Harness says. agent/inside.py is the other side of this.
module ProofHarnessStops
  LOADED, ALONE, TURN, STOP, MADE, PROCESS, THREAD, STEPS = 8.times.map { |word| word * 8 }
  OFTEN = 100 # A step in a loop is not a place to stop after so many times, or a loop would take many times as long.

  # Nothing is watched before the application serves, because its start may run for seconds.
  module Serves
    %i[accept accept_nonblock sysaccept].each do |name|
      define_method(name) do |*args, **options|
        ProofHarnessStops.watch
        super(*args, **options)
      end
    end
  end

  class << self
    def start(folder)
      warns, Warning[:experimental] = Warning[:experimental], false
      File.open("#{folder}/page", "r+b") { |file| @page = IO::Buffer.map(file) }
      Warning[:experimental] = warns
      @held, *@gates = %w[held 0 1].map { |name| File.open("#{folder}/#{name}", "r+b").tap { |pipe| pipe.sync = true } }
      RubyVM::InstructionSequence.compile_option = { specialized_instruction: false } # So `+` is a step as well.
      @files, @names, @times, @turn = {}, {}, Hash.new(0), nil
      @trace = TracePoint.new(:line, :call, :c_call, :b_call) do |event|
        alone = get(ALONE)
        step(event, alone - 1) unless alone.zero?
      end
      [TCPServer, UNIXServer, Socket].each { |server| server.prepend(Serves) }
      put(LOADED, 1)
    end

    def watch = @trace.enabled? || @trace.enable

    private

    def get(word) = @page.get_value(:s64, word)
    def put(word, value) = @page.set_value(:s64, word, value)

    # Whether this is a file of the application, not of an installed gem or of Ruby.
    def inside?(file)
      @files.fetch(file) do
        real = File.realpath(file) rescue file
        @files[file] = !file.start_with?("<internal:") &&
                       [__dir__, RbConfig::CONFIG["rubylibprefix"], *Gem.path].none? do |dir|
                         real.start_with?("#{File.realpath(dir) rescue dir}/")
                       end
      end
    end

    # The turn of this caller may end at any moment, so who it is was read once.
    def step(event, caller)
      file = event.path
      return unless file && inside?(file)

      @times, @turn = Hash.new(0), get(TURN) if @turn != get(TURN)
      key = [file, event.lineno, event.event, event.method_id]
      name, place = @names[key] ||= [Zlib.crc32(key.inspect), "#{File.basename(file)}:#{event.lineno}"]
      return if (@times[name] += 1) > OFTEN

      put(PROCESS, Process.pid)
      put(THREAD, Thread.current.native_thread_id)
      made = get(MADE)
      put(STEPS + made * 8, name) if STEPS + made * 8 < @page.size
      put(MADE, made + 1)
      return if made + 1 != get(STOP)

      @held.write("#{caller} #{@turn} #{place}\n")
      @gates[caller].sysread(1)
    end
  end
end

require "socket"
require "zlib"
ProofHarnessStops.start(ENV["PROOF_HARNESS_STOPS"]) if ENV["PROOF_HARNESS_STOPS"] && RUBY_ENGINE == "ruby" && RUBY_VERSION >= "3.1"
