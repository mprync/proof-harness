"""The fee rule as pytest cases: one test for each of its 1,506 orders."""
from decimal import Decimal
from itertools import product

import pytest

from examples.price.shop import fee

AMOUNTS = [Decimal(cents) / 100 for cents in range(251)]


@pytest.mark.parametrize(("tier", "amount", "gift"), list(product(("standard", "express", ""), AMOUNTS, (False, True))))
def test_fee(tier, amount, gift):
    if tier == "":
        with pytest.raises(ValueError):
            fee(tier, amount, gift)
        return
    free = tier == "standard" and amount >= 2
    shipping = Decimal(0) if free else round(amount * Decimal("0.125"), 2)
    assert fee(tier, amount, gift) == {
        "label": "Free" if free else "Paid",
        "fee": shipping + (Decimal("0.50") if gift else 0),
        "insured": tier == "express",
    }
