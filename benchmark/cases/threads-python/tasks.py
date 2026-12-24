import asyncio


class ShortError(Exception):
    pass


class Account:
    def __init__(self, opening):
        self.balance, self.saved, self.counter = opening, 0, None
        self.lock, self.other = asyncio.Lock(), asyncio.Lock()

    async def look(self, name):
        await asyncio.sleep(0.001)
        return getattr(self, name)

    async def deposit(self):
        async with self.lock:  # One deposit at a time.
            balance = await self.look("balance")
            await asyncio.sleep(0)
            self.balance = balance + 1
            return balance + 1

    async def withdraw(self, amount):
        async with self.lock:  # The balance must not change after the check.
            if amount > await self.look("balance"):
                raise ShortError("short")
            await asyncio.sleep(0)
            self.balance -= amount
            return self.balance

    async def save(self):
        async with self.lock, self.other:  # Always in this order.
            if not await self.look("balance"):
                raise ShortError("short")
            self.balance -= 1
            await asyncio.sleep(0)
            self.saved += 1
            return self.saved

    async def ticket(self):
        async with self.lock:  # Only one counter.
            if self.counter is None:
                await asyncio.sleep(0)
                async with self.other:
                    self.counter = [0]
            self.counter[0] += 1
            return self.counter[0]

    async def totals(self):
        async with self.lock:  # Both values from one moment.
            balance = await self.look("balance")
            return balance, await self.look("saved")
