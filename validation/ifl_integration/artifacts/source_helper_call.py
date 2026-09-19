def helper(x):
    if x > 2:
        return 10
    return 5

def target(x, enabled):
    value = helper(x)
    if enabled:
        return value
    return 0
