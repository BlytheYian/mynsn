def target(has_disable_time, new_status):
    if has_disable_time and new_status != 2:
        return 1
    return 0
