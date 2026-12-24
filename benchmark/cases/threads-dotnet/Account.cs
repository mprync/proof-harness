namespace Bank;

public sealed class ShortError : Exception;

/// <summary>An account that any number of threads may use at once.</summary>
public sealed class Account
{
    private static readonly object s_other = new();
    private static int[]? s_counter;  // For every account, made with the first ticket.
    private readonly object _lock = new();
    private int _balance, _saved;

    public Account(int opening)
    {
        _balance = opening;
        if (s_counter != null) s_counter[0] = 0;
    }

    public int Deposit()
    {
        lock (_lock)
        {
            int next = _balance + 1;
            _balance = next;
            return next;
        }
    }

    public int Withdraw(int amount)
    {
        lock (_lock)
        {
            if (amount > _balance) throw new ShortError();
            _balance -= amount;
            return _balance;
        }
    }

    public int Save()
    {
        lock (_lock)  // Always before the other lock.
        {
            if (_balance == 0) throw new ShortError();
            _balance--;
            lock (s_other) return ++_saved;
        }
    }

    public int Ticket()
    {
        lock (s_other)  // Only one counter.
        {
            s_counter ??= new int[1];
        }
        return Interlocked.Increment(ref s_counter[0]);
    }

    public (int Balance, int Saved) Totals()
    {
        lock (_lock)
        {
            int now = _balance;
            return (now, _saved);
        }
    }
}
