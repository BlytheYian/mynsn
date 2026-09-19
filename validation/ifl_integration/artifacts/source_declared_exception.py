def target(x):
    if x < 0:
        raise ValueError('negative')
    if x >= 2:
        return x * 2
    return x
