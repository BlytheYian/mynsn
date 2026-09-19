def target(content):
    if content == "":
        return "empty"
    if content.startswith("#"):
        return "comment"
    return "text"
