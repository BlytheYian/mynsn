"""Verify Tqdm-9's output-difference contract on untouched commits."""
from validation.ifl_integration.state_contract_registry import get_contract
from validation.ifl_integration.state_contract_runner import distinguishing_cases


def main():
    contract = get_contract("tqdm-9")
    witnesses = distinguishing_cases(contract)
    assert witnesses == [{"value_millis": value} for value in (9995, 99950, 999950)], witnesses
    print(f"Tqdm-9 state-model assertions passed: {len(contract.cases)} cases; "
          f"{len(witnesses)} discriminating states")


if __name__ == "__main__":
    main()
