# What desk.rb does not have: time limits, a start that only later objects need and a global that somebody replaces.
$made = 0
$line = "open"
RING = -> { 1 }

class Shop
  STARTING = Mutex.new

  def initialize
    $made = ($made + 1) % 3
    $bell = RING
    $line = nil if $made.zero? # Every third shop finds the line closed.
    @counts = @started = 0
    @lock = Mutex.new
    @opened = ConditionVariable.new
    @till = Queue.new << :till
  end

  def count
    @lock.synchronize { @opened.wait(@lock, 0.05) } # Nobody opens it.
    @lock.synchronize do # Both may give up at the same time.
      @counts += 1
    end
  end

  def quick
    till = @till.pop(timeout: 0)
    till ||= @till.pop # A caller who comes second waits after all.
    @lock.synchronize { @counts += 1 }
  ensure
    @till << till if till
  end

  def connect
    STARTING.synchronize do # Only one line, whoever finds it closed.
      if $line.nil?
        @started += 1
        $line = "open"
      end
    end
    @started < 2 ? 1 : 0
  end

  def call
    bell = $bell # Somebody may take it away after the check.
    bell ? bell.call : 1
  end

  def mute
    $bell = nil
    1
  end

  def total = @counts
end
