def target(x, enabled, override):
    if (x > 2 and enabled) or override:
        return 1
    return 0
