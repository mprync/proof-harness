import Foundation

enum AccountError: Error { case ShortError }

private let other = NSLock()
nonisolated(unsafe) private var counter: Counter?  // For every account, made with the first ticket.

private final class Counter: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0

    func next() -> Int { lock.withLock { count += 1; return count } }
    func clear() { lock.withLock { count = 0 } }
}

final class Account {
    private let lock = NSLock()
    private var balance: Int, saved = 0

    init(opening: Int) {
        balance = opening
        counter?.clear()
    }

    func deposit() -> Int {
        lock.lock()
        defer { lock.unlock() }
        let next = balance + 1
        balance = next
        return next
    }

    func withdraw(amount: Int) throws -> Int {
        lock.lock()
        defer { lock.unlock() }
        if amount > balance { throw AccountError.ShortError }
        balance -= amount
        return balance
    }

    func save() throws -> Int {
        lock.lock()  // Always before the other lock.
        defer { lock.unlock() }
        if balance == 0 { throw AccountError.ShortError }
        balance -= 1
        other.lock()
        defer { other.unlock() }
        saved += 1
        return saved
    }

    func ticket() -> Int {
        other.lock()  // Only one counter.
        if counter == nil { counter = Counter() }
        other.unlock()
        return counter!.next()
    }

    func totals() -> (balance: Int, saved: Int) {
        lock.lock()
        defer { lock.unlock() }
        let now = balance
        return (now, saved)
    }
}
