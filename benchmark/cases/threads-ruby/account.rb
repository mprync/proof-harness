class ShortError < StandardError; end

class Counter
  def initialize
    @count = 0
    @lock = Mutex.new
  end

  def next = @lock.synchronize { @count += 1 }
end

class Account
  def initialize(opening)
    @balance = opening
    @saved = 0
    @lock = Monitor.new
    @other = Mutex.new
  end

  def deposit
    @lock.synchronize do # One deposit at a time.
      @balance += 1
    end
  end

  def withdraw(amount)
    @lock.synchronize do # The balance must not change after the check.
      raise ShortError, "short" if amount > @balance

      @lock.synchronize { @balance -= amount }
    end
  end

  def save
    @lock.synchronize do # Always in this order.
      @other.synchronize do # And this one second.
        raise ShortError, "short" if @balance.zero?

        @balance -= 1
        @saved += 1
      end
    end
  end

  def ticket
    counter = @lock.synchronize do # Only one counter.
      @other.synchronize { @counter ||= Counter.new }
    end
    counter.next
  end

  def totals
    @lock.synchronize do # Both values from one moment.
      balance = @balance
      [balance, @saved]
    end
  end
end
