def target(x, mode):
    shifted = x * 2 + 1
    if shifted >= 5:
        result = shifted
    else:
        result = -shifted
    if mode:
        return result
    return 0
