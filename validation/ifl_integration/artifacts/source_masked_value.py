def target(x, expose):
    if x > 2:
        value = 10
    else:
        value = 5
    if expose:
        return value
    return 0
