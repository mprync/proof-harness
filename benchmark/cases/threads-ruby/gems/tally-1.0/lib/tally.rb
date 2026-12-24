# What a gem would install: nothing here makes one count at a time.
class Tally
  attr_reader :counts

  def initialize = @counts = 0

  def count
    counts = @counts + 1
    @counts = counts
    counts
  end
end
