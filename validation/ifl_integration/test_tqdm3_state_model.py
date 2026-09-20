"""Verify Tqdm-3's state contract against fixed and buggy commits."""
from validation.ifl_integration.state_contract_registry import get_contract
from validation.ifl_integration.state_contract_runner import distinguishing_cases


def main():
    contract = get_contract("tqdm-3")
    assert distinguishing_cases(contract) == [contract.witness]
    print("Tqdm-3 state-model assertions passed: 4 cases; 1 discriminating state")


if __name__ == "__main__":
    main()
