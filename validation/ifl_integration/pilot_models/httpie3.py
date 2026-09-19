def target(name, value):
    if value is None:
        return "unset"
    if name.lower().startswith("content-"):
        return "ignored"
    return "stored"
