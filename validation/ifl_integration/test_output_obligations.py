"""Output predicates form a separate frontier and do not alter MC/DC nodes."""
from ifl_mcdc.layer1.ast_parser import ASTParser


def main():
    source = """def target(x, y, z):
    flag = x > 3
    if x > 0:
        return y < 0
    return 1 if z > 0 else 0
"""
    parser = ASTParser()
    decisions = parser.parse_source(source)
    rows = [item.to_dict() for item in parser.output_obligations]
    assert len(decisions) == 2, decisions
    assert [(row["expression"], row["location"]) for row in rows] == [
        ("x > 3", "assign"), ("y < 0", "return"), ("z > 0", "return"),
    ], rows
    assert rows[1]["path_case"] == {"x": 1}, rows
    assert rows[2]["path_case"] == {"x": 0}, rows


if __name__ == "__main__":
    main()
    print("Output-obligation assertions passed: 4")
