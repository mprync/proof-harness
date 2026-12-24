# An application that leaves its counting to an installed gem.
require_relative "gems/tally-1.0/lib/tally"

class Door
  def initialize
    @tally = Tally.new
    @lock = Mutex.new
  end

  def count
    @lock.synchronize do # The gem does not do it.
      @tally.count
    end
  end

  def total = @tally.counts

  def counts = @tally.counts
end
