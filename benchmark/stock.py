"""One conventional loop over the same 31,209 scenarios and twelve observations as stock.rf."""
from hashlib import sha256
from itertools import product
import json
import struct
import unittest

from examples.stock.service import Inventory


class Stock(unittest.TestCase):
    def test_stock(self):
        inputs, outputs = sha256(), sha256()
        for i, (opening, units, action) in enumerate(product(range(101), range(-1, 102), range(3))):
            item = Inventory(opening)
            reserved = item.reserve("A", units)
            remaining = item.available
            retried = item.reserve("A", units)
            after = item.available
            conflicting = item.reserve("A", 102)
            unmoved = item.available
            handle = (None, item.cancel, item.ship)[action]
            processed = handle("A") if handle else 0
            repeated = handle("A") if handle else 0
            actual = (reserved, remaining, retried, after, conflicting, unmoved, processed, repeated, item.shipped,
                      sum(item.holds.values()), item.available, item.revision)

            q = units if 0 < units <= opening else 0
            expected = (q, opening-q, q, opening-q, 0, opening-q, q if action else 0, 0, q if action == 2 else 0,
                        0 if action else q, opening if action == 1 else opening-q,
                        0 if not q else 2 if action else 1)
            if actual != expected:
                self.fail((i, expected, actual))
            inputs.update(struct.pack("<Q3q", i, opening, units, action))
            outputs.update(struct.pack("<Q12q", i, *actual))
        print(json.dumps(dict(inputs=inputs.hexdigest(), observations=outputs.hexdigest(),
                              rows=i+1, checks=(i+1)*12)))
