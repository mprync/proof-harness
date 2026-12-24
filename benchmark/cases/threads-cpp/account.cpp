#include <atomic>
#include <memory>
#include <mutex>

struct ShortError {};

struct Totals {
    int balance, saved;
};

class Account {
public:
    explicit Account(int opening) : balance(opening) {
        if (counter) *counter = 0;
    }

    int deposit() {
        std::unique_lock hold(lock);
        int next = balance + 1;
        balance = next;
        return next;
    }

    int withdraw(int amount) {
        std::unique_lock hold(lock);
        if (amount > balance) throw ShortError();
        balance -= amount;
        return balance;
    }

    int save() {
        std::unique_lock hold(lock);  // Always before the other lock.
        if (balance == 0) throw ShortError();
        balance--;
        std::unique_lock also(other);
        return ++saved;
    }

    int ticket() {
        {
            std::unique_lock also(other);  // Only one counter.
            if (!counter) counter = std::make_unique<std::atomic<int>>(0);
        }
        return ++*counter;
    }

    Totals totals() {
        std::unique_lock hold(lock);
        Totals now{balance, 0};
        now.saved = saved;
        return now;
    }

private:
    std::mutex lock;
    int balance, saved = 0;
    static inline std::mutex other;
    static inline std::unique_ptr<std::atomic<int>> counter;  // For every account, made with the first ticket.
};
