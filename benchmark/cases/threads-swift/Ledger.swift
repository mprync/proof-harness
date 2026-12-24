enum LedgerError: Error { case ShortError }

/// The same account as an actor, which another caller may enter at every `await`.
actor Ledger {
    private let archive = Archive()
    private var balance: Int, tickets = 0

    init(opening: Int) { balance = opening }

    func deposit() -> Int {
        balance += 1
        return balance
    }

    func withdraw(amount: Int) throws -> Int {
        if amount > balance { throw LedgerError.ShortError }
        balance -= amount
        return balance
    }

    func save() async throws -> Int {
        if balance == 0 { throw LedgerError.ShortError }
        balance -= 1
        return archive.add()
    }

    func ticket() async -> Int {
        tickets += 1
        return tickets
    }

    func totals() -> (balance: Int, saved: Int) { (balance, archive.count) }
}

final class Archive {
    private(set) var count = 0

    func add() -> Int {
        count += 1
        return count
    }
}
