"""shop.py with tasks. One lock belongs to the whole application, as in a server that has one event loop."""
import asyncio

made, line, LOCK = 0, "open", asyncio.Lock()


def ring():
    return 1


bell = ring


class Shop:
    def __init__(self):
        global made, line, bell
        made, bell = (made + 1) % 3, ring
        if not made:
            line = None  # Every third shop finds the line closed.
        self.counts, self.started, self.opened = 0, 0, asyncio.Event()

    async def more(self):
        counts = self.counts
        await asyncio.sleep(0.001)
        self.counts = counts + 1
        return self.counts

    async def count(self):
        try:
            await asyncio.wait_for(self.opened.wait(), 0.05)  # Nobody opens it.
        except TimeoutError:
            pass
        async with LOCK:  # Both may give up at the same time.
            return await self.more()

    async def quick(self):
        try:
            await asyncio.wait_for(LOCK.acquire(), 0.05)
        except TimeoutError:
            await LOCK.acquire()  # The other caller is only slow.
        try:
            return await self.more()
        finally:
            LOCK.release()

    async def connect(self):
        global line
        async with LOCK:  # Only one line, whoever finds it closed.
            if line is None:
                self.started += 1
                await asyncio.sleep(0)
                line = "open"
        return int(self.started < 2)

    async def call(self):
        rings = bell  # Somebody may take it away after the check.
        await asyncio.sleep(0)
        return rings() if rings else 1

    async def mute(self):
        globals()["bell"] = None
        return 1

    async def total(self):
        return self.counts
