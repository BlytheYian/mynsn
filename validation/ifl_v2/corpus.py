"""Fixed synthetic corpus. Domains are specifications, not generated answers.

All subjects use the same engine; there are no per-name generation adapters.
Finite float domains are literal lists, not claims about all IEEE floats.
"""

INTS = list(range(-3, 8))
BOOLS = [False, True]

SUBJECTS = [
    dict(name="threshold", domains={"x": INTS}, source="""
def target(x):
    if x > 2:
        return 10
    return 0
"""),
    dict(name="masked_value", domains={"x": INTS, "expose": BOOLS}, source="""
def target(x, expose):
    if x > 2:
        value = 10
    else:
        value = 5
    if expose:
        return value
    return 0
"""),
    dict(name="nested_return", domains={"x": INTS, "y": list(range(-2, 5))}, source="""
def target(x, y):
    if x < 0:
        return -1
    if x > 2:
        if y >= 1:
            return x + y
        return 20
    return y
"""),
    dict(name="and_or", domains={"x": INTS, "enabled": BOOLS, "override": BOOLS}, source="""
def target(x, enabled, override):
    if (x > 2 and enabled) or override:
        return 1
    return 0
"""),
    dict(name="local_arithmetic", domains={"x": INTS, "mode": BOOLS}, source="""
def target(x, mode):
    shifted = x * 2 + 1
    if shifted >= 5:
        result = shifted
    else:
        result = -shifted
    if mode:
        return result
    return 0
"""),
    dict(name="bounded_loop", domains={"n": list(range(0, 7)), "cap": list(range(0, 5))}, source="""
def target(n, cap):
    i = 0
    total = 0
    while i < n:
        if i >= cap:
            return total
        total += i
        i += 1
    return total
"""),
    dict(name="guarded_division", domains={"x": INTS}, source="""
def target(x):
    if x != 0 and 10 / x > 2:
        return 1
    return 0
"""),
    dict(name="string_rules", domains={"text": ["", "a", "ab", "abc", "quit", "abcd"], "enabled": BOOLS}, source="""
def target(text, enabled):
    if text == 'quit':
        return -1
    if len(text) > 2 and enabled:
        return len(text)
    return 0
"""),
    dict(name="finite_float", domains={"x": [-1.0, 0.0, 0.25, 0.5, 0.75, 1.0, 2.0], "enabled": BOOLS}, source="""
def target(x, enabled):
    if x >= 0.5:
        value = 2
    else:
        value = 1
    if enabled:
        return value
    return 0
"""),
    dict(name="list_rules", domains={"items": [[], [0], [1], [1, 2], [-1, 2], [1, 2, 3]], "enabled": BOOLS}, source="""
def target(items, enabled):
    if len(items) > 1:
        if enabled:
            return sum(items)
        return len(items)
    return 0
"""),
    dict(name="helper_call", domains={"x": INTS, "enabled": BOOLS}, source="""
def helper(x):
    if x > 2:
        return 10
    return 5

def target(x, enabled):
    value = helper(x)
    if enabled:
        return value
    return 0
"""),
    dict(name="declared_exception", domains={"x": INTS}, exceptions=["ValueError"], source="""
def target(x):
    if x < 0:
        raise ValueError('negative')
    if x >= 2:
        return x * 2
    return x
"""),
]

for subject in SUBJECTS:
    subject["source"] = subject["source"].lstrip()
    subject.setdefault("exceptions", [])
