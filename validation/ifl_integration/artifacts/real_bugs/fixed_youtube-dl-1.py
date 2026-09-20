def target(is_bool, value, negated, has_value):
    if negated:
        if is_bool:
            return value is False
        return not has_value
    if is_bool:
        return value is True
    return has_value
