def target(new_failed, can_disable, already_disabled):
    if new_failed and can_disable and not already_disabled:
        return 1
    return 0
