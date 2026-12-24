namespace Bank;

/// <summary>The same account with async methods, which go on wherever a thread is free.</summary>
public sealed class Ledger(int opening) : IDisposable
{
    private readonly SemaphoreSlim _turn = new(1);
    private int _balance = opening, _saved, _tickets;

    public Task<int> Deposit() => Alone(async () => { await Task.Yield(); return ++_balance; });

    public Task<int> Withdraw(int amount) => Alone(async () =>
    {
        if (amount > _balance) throw new ShortError();
        await Task.Yield();
        return _balance -= amount;
    });

    public Task<int> Save() => Alone(async () =>
    {
        if (_balance == 0) throw new ShortError();
        _balance--;
        await Task.Yield();
        return ++_saved;
    });

    public Task<int> Ticket() => Task.FromResult(Interlocked.Increment(ref _tickets));

    public Task<int[]> Totals() => Alone(() => Task.FromResult(new[] { _balance, _saved }));

    private async Task<T> Alone<T>(Func<Task<T>> work)
    {
        await _turn.WaitAsync();
        try { return await work(); }
        finally { _turn.Release(); }
    }

    public void Dispose() => _turn.Dispose();
}
