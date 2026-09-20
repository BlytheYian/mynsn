"""Verify the Tqdm-6 state contract against untouched fixed/buggy commits."""
from validation.ifl_integration.state_contract_registry import get_contract
from validation.ifl_integration.state_contract_runner import distinguishing_cases, execute


def main():
    contract = get_contract("tqdm-6")
    assert distinguishing_cases(contract) == [contract.witness]
    assert all(execute(contract, "fixed", case)["status"] == "return" for case in contract.cases)
    print("Tqdm-6 state-model assertions passed: 4 cases; 1 discriminating state")


if __name__ == "__main__":
    main()
