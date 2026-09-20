def target(n, cap):
    i = 0
    total = 0
    while i < n:
        if i >= cap:
            return total
        total += i
        i += 1
    return total
