def target(x, y):
    if x < 0:
        return -1
    if x > 2:
        if y >= 1:
            return x + y
        return 20
    return y
