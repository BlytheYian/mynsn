def target(amount, member, region):
    if amount >= 4 and member:
        fee = 0
    else:
        fee = 8
    if region > 1:
        return fee + 3
    return fee
