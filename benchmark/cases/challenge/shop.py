def fee(amount, member):
    if member and amount >= 3:
        return 0
    return amount + 1
