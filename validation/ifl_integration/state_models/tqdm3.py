"""State contract for Tqdm-3's boolean-conversion regression."""


def target(is_generator, has_total):
    if is_generator and not has_total:
        return False
    return True
