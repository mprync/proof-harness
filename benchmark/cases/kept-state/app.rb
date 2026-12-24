# The same as app.py.
KEEP = ENV["KEEP"]
RATES = { a: 8, b: 1 }.freeze
ROWS = [1].cycle if KEEP == "unreadable"

class Totals
  @calls = 0
  def self.count = @calls += 1
end

def square(a, b)
  $last = a if KEEP == "global"
  Totals.count if KEEP == "class"
  ROWS.next if KEEP == "unreadable"
  a * RATES[:a] + b * RATES[:b]
end
