import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.locks.ReentrantLock;

public final class Account {
    static final class ShortError extends Exception { }

    private final ReentrantLock lock = new ReentrantLock();
    private int balance, saved;
    private static final Object OTHER = new Object();
    private static AtomicInteger counter;  // For every account, made with the first ticket.

    Account(int opening) {
        balance = opening;
        if (counter != null) counter.set(0);
    }

    int deposit() {
        lock.lock();
        try {
            int next = balance + 1;
            balance = next;
            return next;
        } finally {
            lock.unlock();
        }
    }

    int withdraw(int amount) throws ShortError {
        lock.lock();
        try {
            if (amount > balance) throw new ShortError();
            balance -= amount;
            return balance;
        } finally {
            lock.unlock();
        }
    }

    int save() throws ShortError {
        lock.lock();  // Always before the other lock.
        try {
            if (balance == 0) throw new ShortError();
            balance -= 1;
            synchronized (OTHER) {
                return ++saved;
            }
        } finally {
            lock.unlock();
        }
    }

    int ticket() {
        synchronized (OTHER) {  // Only one counter.
            if (counter == null) counter = new AtomicInteger();
        }
        return counter.incrementAndGet();
    }

    int[] totals() {
        lock.lock();
        try {
            int now = balance;
            return new int[] {now, saved};
        } finally {
            lock.unlock();
        }
    }
}
