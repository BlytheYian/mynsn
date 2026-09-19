"""Boundary contract for Tqdm-9's SI formatting regression."""


def target(value_millis):
    if value_millis < 999950:
        return 0
    return 1
