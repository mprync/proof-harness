from decimal import Decimal


def total(subtotal):
    return subtotal + 7


def fee(tier, amount, gift):
    if tier not in ("standard", "express"):
        raise ValueError("unknown tier")
    free = tier == "standard" and amount >= 2
    shipping = Decimal(0) if free else round(amount * Decimal("0.125"), 2)
    return {
        "label": "Free" if free else "Paid",
        "fee": shipping + (Decimal("0.50") if gift else 0),
        "insured": tier == "express",
    }
