package shop

import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

class ShortError : Exception()

data class Totals(val balance: Int, val saved: Int)

private val other = Any()
private var counter: AtomicInteger? = null  // For every account, made with the first ticket.

class Account(private var balance: Int) {
    private val lock = ReentrantLock()
    private var saved = 0

    init { counter?.set(0) }

    fun deposit(): Int = lock.withLock {
        val next = balance + 1
        balance = next
        next
    }

    fun withdraw(amount: Int): Int = lock.withLock {
        if (amount > balance) throw ShortError()
        balance -= amount
        balance
    }

    fun save(): Int = lock.withLock {  // Always before the other lock.
        if (balance == 0) throw ShortError()
        balance -= 1
        synchronized(other) { ++saved }
    }

    fun ticket(): Int {
        val own = synchronized(other) {  // Only one counter.
            counter ?: AtomicInteger().also { counter = it }
        }
        return own.incrementAndGet()
    }

    fun totals(): Totals = lock.withLock { Totals(balance, saved) }
}
