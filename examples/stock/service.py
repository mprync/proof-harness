"""A single-product stockroom. Commands return the quantity they handled."""


class Inventory:
    def __init__(self, opening: int):
        self.available = opening
        self.holds: dict[str, int] = {}
        self.shipped = 0
        self.revision = 0
        self._receipts: dict[str, int] = {}

    def reserve(self, order: str, units: int) -> int:
        # A receipt survives depletion, cancellation and dispatch.
        if order in self._receipts:
            original = self._receipts[order]
            return original if units == original else 0
        if units <= 0 or units > self.available:
            return 0

        self.available -= units
        self.holds[order] = units
        self._receipts[order] = units
        self.revision += 1
        return units

    def cancel(self, order: str) -> int:
        units = self.holds.pop(order, 0)
        if units:
            self.available += units
            self.revision += 1
        return units

    def ship(self, order: str) -> int:
        units = self.holds.pop(order, 0)
        if units:
            self.shipped += units
            self.revision += 1
        return units
