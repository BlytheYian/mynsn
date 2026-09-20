def target(code):
    if code.startswith("'"):
        return "single"
    if code.startswith('"'):
        return "double"
    return "other"
