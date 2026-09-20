"""One isolated source execution for the v3 development runner."""
from __future__ import annotations

import json
import io
import sys
from contextlib import redirect_stdout

from ifl_mcdc.layer2.mutation_feedback import execute_source


def main() -> None:
    request = json.load(sys.stdin)
    with redirect_stdout(io.StringIO()):
        outcome = execute_source(request["source"], request["function"], request["case"])
    json.dump(outcome, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
