from uuid import uuid4


class Account:
    def __init__(self, opening):
        self.balance = opening
        self.receipt = None
        self.entries = []

    def deposit(self, amount):
        self.balance += amount
        self.entries.append(f"+{amount}")
        self.receipt = uuid4().hex[:8]

    def withdraw(self, amount):
        if amount > self.balance:
            raise ValueError("not enough money")
        self.balance -= amount
        self.entries.append(f"-{amount}")

    def history(self):
        return " ".join(self.entries)
