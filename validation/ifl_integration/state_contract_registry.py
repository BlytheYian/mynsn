"""Declarative registry for stateful fixed/buggy evaluation pairs."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


HERE = Path(__file__).resolve().parent


@dataclass(frozen=True)
class StateContract:
    pair: str
    model: str
    scenario_builder: str
    fixed_commit: str
    buggy_commit: str
    cases: tuple[dict[str, object], ...]
    boundary_cases: tuple[dict[str, object], ...]
    witness: dict[str, object]
    oracle: str = "fixed return versus buggy exception"
    oracle_mode: str = "fixed_return_buggy_exception"

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(self.cases[0])

    @property
    def domain_types(self) -> dict[str, str]:
        type_names = {bool: "bool", int: "int", str: "str"}
        return {field: type_names[type(self.cases[0][field])] for field in self.fields}

    @property
    def domain_values(self) -> dict[str, list[object]]:
        return {field: list(dict.fromkeys(case[field] for case in self.cases))
                for field, kind in self.domain_types.items() if kind != "bool"}

    @property
    def model_path(self) -> Path:
        return HERE / "state_models" / f"{self.model}.py"


BOOLEAN_STATES = tuple(
    {"is_generator": is_generator, "has_total": has_total}
    for is_generator in (False, True) for has_total in (False, True)
)

CONTRACTS = {
    "tqdm-3": StateContract(
        pair="tqdm-3", model="tqdm3", scenario_builder="tqdm_3_state",
        buggy_commit="c2599e3cd6087429f48bae34347ec5d2473c8392",
        fixed_commit="73962a47026dd980ac0758820efc9c41cbf938e0",
        cases=BOOLEAN_STATES, boundary_cases=(BOOLEAN_STATES[0], BOOLEAN_STATES[3]),
        witness={"is_generator": True, "has_total": False},
    ),
    "tqdm-6": StateContract(
        pair="tqdm-6", model="tqdm6", scenario_builder="tqdm_6_state",
        buggy_commit="a4b9c86db548b2d0dbb5af7a6bbdc26ab47e1eec",
        fixed_commit="6dad2e89019317e875c46d5a3a82a811ad6de2f9",
        cases=BOOLEAN_STATES, boundary_cases=(BOOLEAN_STATES[0], BOOLEAN_STATES[3]),
        witness={"is_generator": True, "has_total": False},
    ),
    "tqdm-9": StateContract(
        pair="tqdm-9", model="tqdm9", scenario_builder="tqdm_9_state",
        buggy_commit="9da1d5d116aec7a23d8f6dc22d5e23ecb1c40a7c",
        fixed_commit="d877c1dfb4739852105f7b967a8fceb869ac5042",
        cases=tuple({"value_millis": value} for value in
                    (9994, 9995, 99949, 99950, 999949, 999950, 1000000)),
        boundary_cases=tuple({"value_millis": value} for value in
                             (9994, 9995, 99949, 99950, 999949, 999950)),
        witness={"value_millis": 999950},
        oracle="fixed and buggy formatted outputs differ",
        oracle_mode="observation_diff",
    ),
}


def get_contract(pair: str) -> StateContract:
    return CONTRACTS[pair]
