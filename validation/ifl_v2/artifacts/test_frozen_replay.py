"""Generated pytest-compatible replay; also executable with Python alone."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from replay import validate

def test_frozen_observations():
    result = validate(Path(__file__).with_name("replay_request.json"))
    assert result["passed"], result["failures"]

if __name__ == "__main__":
    test_frozen_observations()
    print("Frozen replay assertions passed")
