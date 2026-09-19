"""State contract for Tqdm-6's ``tqdm.__len__`` regression."""


def target(is_generator, has_total):
    """Model the two state facts relevant to the historical failure."""
    if is_generator and not has_total:
        return False
    return True
