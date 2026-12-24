# What account.rb does not have: data that a class starts once, an order that a sleep gives and code made from text.
class Desk
  STARTING = Mutex.new

  def self.register
    STARTING.synchronize do # Only one register for the whole application.
      @register ||= ObjectSpace::WeakMap.new
    end
  end

  def initialize
    @lock = Mutex.new
    @counts = @opened = @version = 0
  end

  def number
    numbers = self.class.register
    @lock.synchronize { numbers[self] = (numbers[self] || 0) + 1 }
  end

  def open
    seen = nil
    @lock.synchronize do
      @opened = 1
      seen = @version # Before anyone sees that it is open.
    end
    seen
  end

  def upgrade
    @lock.synchronize do
      if @opened.zero?
        @version = 1
        return 0
      end
    end
    sleep 0.001
    @version = 1
  end

  def latest = @version

  class_eval <<~TEXT
    def count
      @lock.synchronize do # Also in code made from text.
        @counts += 1
      end
    end
  TEXT
end
