"""The stock rule as pytest cases: one test for each of its 31,209 inputs, with the same twelve observations."""
from itertools import product

import pytest

from examples.stock.service import Inventory


@pytest.mark.parametrize(("opening", "units", "action"), list(product(range(101), range(-1, 102), range(3))))
def test_stock(opening, units, action):
    item = Inventory(opening)
    held = units if 0 < units <= opening else 0
    assert (item.reserve("A", units), item.available) == (held, opening - held)
    assert (item.reserve("A", units), item.available) == (held, opening - held)
    assert (item.reserve("A", 102), item.available) == (0, opening - held)
    handle = (lambda order: 0, item.cancel, item.ship)[action]
    assert handle("A") == (held if action else 0)
    assert handle("A") == 0
    assert item.shipped == (held if action == 2 else 0)
    assert sum(item.holds.values()) == (0 if action else held)
    assert item.available == (opening if action == 1 else opening - held)
    assert item.revision == (0 if not held else 2 if action else 1)
