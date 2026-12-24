import threading


class ShortError(Exception):
    pass


class Counter:
    def __init__(self):
        self.count, self.lock = 0, threading.Lock()

    def next(self):
        with self.lock:
            self.count += 1
            return self.count


class Account:
    def __init__(self, opening):
        self.balance, self.saved, self.counter = opening, 0, None
        self.lock, self.other = threading.RLock(), threading.Lock()

    def deposit(self):
        with self.lock:  # One deposit at a time.
            self.balance += 1
            return self.balance

    def withdraw(self, amount):
        with self.lock:  # The balance must not change after the check.
            if amount > self.balance:
                raise ShortError("short")
            with self.lock:
                self.balance -= amount
                return self.balance

    def save(self):
        with self.lock, self.other:  # Always in this order.
            if not self.balance:
                raise ShortError("short")
            self.balance -= 1
            self.saved += 1
            return self.saved

    def ticket(self):
        with self.lock, self.other:  # Only one counter.
            if self.counter is None:
                self.counter = Counter()
            counter = self.counter
        return counter.next()

    def totals(self):
        with self.lock:  # Both values from one moment.
            return self.balance, self.saved
