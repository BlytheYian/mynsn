"""Fail-closed fixed-first Real Bug Pilot execution and reporting."""
from __future__ import annotations

import csv
import hashlib
import json
import random
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from ifl_mcdc.config import IFLConfig
from ifl_mcdc.evaluation import suite_hash
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend
from ifl_mcdc.orchestrator import IFLOrchestrator

from .real_bug_pilot_adapters import ContainerAdapter, Observation
from .real_bug_pilot_registry import PAIRS, PilotPair


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MODELS = HERE / "pilot_models"
OUT = HERE / "artifacts" / "real_bug_pilot_v1"


@dataclass(frozen=True)
class GenerationPhaseContext:
    pair: PilotPair
    fixed_adapter: ContainerAdapter
    seed: int
    budget: dict[str, int]
    telemetry_path: str = ""


@dataclass(frozen=True)
class FrozenSuite:
    tests: tuple[dict[str, object], ...]
    assertions: tuple[dict[str, object], ...]
    suite_hash: str


@dataclass(frozen=True)
class ReplayPhaseContext:
    pair: PilotPair
    fixed_adapter: ContainerAdapter
    buggy_adapter: ContainerAdapter
    suite: FrozenSuite

    def __post_init__(self) -> None:
        if not self.suite.suite_hash or not self.suite.assertions:
            raise ValueError("suite must be frozen with assertions before buggy replay")


@dataclass(frozen=True)
class IntegritySnapshot:
    tool_commit: str
    protected_source_fingerprint: str
    manifest_file_sha256: str
    manifest_checksum: str
    output_directory: Path


class MethodNoValidBaseline(RuntimeError):
    """The method produced no candidate accepted by the frozen fixed contract."""


def canonical_hash(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), default=repr)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def manifest_checksum(manifest: dict) -> str:
    unsigned = dict(manifest)
    unsigned.pop("manifest_sha256", None)
    return canonical_hash(unsigned)


def current_commit(root: Path = ROOT) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, check=True,
                          capture_output=True, text=True).stdout.strip()


def _git_paths(root: Path) -> list[Path]:
    raw = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True,
                         capture_output=True).stdout
    return [Path(value.decode("utf-8")) for value in raw.split(b"\0") if value]


def protected_source_fingerprint(root: Path = ROOT) -> str:
    digest = hashlib.sha256()
    for relative in sorted(_git_paths(root), key=lambda value: value.as_posix()):
        path = root / relative
        digest.update(relative.as_posix().encode("utf-8") + b"\0")
        if not path.is_file():
            digest.update(b"<MISSING>")
        else:
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _status_paths(root: Path) -> list[Path]:
    output = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=root, check=True, capture_output=True,
    ).stdout
    entries = output.split(b"\0")
    paths: list[Path] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        if not entry:
            break
        paths.append(Path(entry[3:].decode("utf-8")))
        if entry[:1] in (b"R", b"C") or entry[1:2] in (b"R", b"C"):
            index += 1
        index += 1
    return paths


def _is_allowed_output(path: Path, output_directory: Path, root: Path) -> bool:
    try:
        relative = (root / path).resolve().relative_to(output_directory.resolve())
    except ValueError:
        return False
    return bool(relative.parts) and relative.suffix.lower() in {".jsonl", ".csv", ".json", ".md"}


def unexpected_worktree_changes(root: Path, output_directory: Path | None = None) -> list[str]:
    return [path.as_posix() for path in _status_paths(root)
            if output_directory is None or not _is_allowed_output(path, output_directory, root)]


def validate_manifest(manifest: dict, require_frozen: bool) -> list[str]:
    errors = []
    if require_frozen and manifest.get("status") != "FROZEN":
        errors.append("MANIFEST_NOT_FROZEN")
    recorded = manifest.get("manifest_sha256")
    if require_frozen and (not recorded or recorded != manifest_checksum(manifest)):
        errors.append("MANIFEST_CHECKSUM_MISMATCH")
    if require_frozen and manifest.get("tool_commit") != current_commit():
        errors.append("TOOL_COMMIT_MISMATCH")
    registered = set(PAIRS)
    declared = {item.get("pair_id") for item in manifest.get("bug_pairs", [])}
    if declared and not declared <= registered:
        errors.append("UNREGISTERED_PAIR")
    seeds = manifest.get("seeds", {})
    budget = manifest.get("budget", {})
    if not isinstance(seeds.get("count"), int) or seeds.get("count", 0) < 1:
        errors.append("INVALID_SEEDS")
    for key in ("max_candidate_executions", "max_accepted_tests", "max_no_progress_attempts"):
        if not isinstance(budget.get(key), int) or budget.get(key, 0) < 1:
            errors.append(f"INVALID_BUDGET:{key}")
    return errors


def _domains(pair_id: str) -> tuple[dict[str, str], dict[str, list[object]], list[dict]]:
    generic = ["", "a", "'", '"', "\\", "a'b", 'a"b', "# x"]
    if pair_id == "black-17":
        cases = [{"content": value} for value in generic]
    elif pair_id == "canary-dummy":
        cases = [{"content": value} for value in ("", "x = 1\n", "# x\n", "pass\n")]
    elif pair_id == "youtube-dl-7":
        cases = [{"code": value} for value in generic]
    else:
        cases = [{"name": name, "value": value}
                 for name in ("X-Test", "Content-Type") for value in (None, "", "a")]
    fields = list(cases[0])
    values = {field: list(dict.fromkeys(case[field] for case in cases)) for field in fields}
    return {field: "str" for field in fields}, values, cases


def _model_path(pair_id: str) -> Path:
    return MODELS / {"black-17": "black17.py", "youtube-dl-7": "youtube_dl7.py",
                     "httpie-3": "httpie3.py", "canary-dummy": "canary_dummy.py"}[pair_id]


def generate(context: GenerationPhaseContext, loop_b: bool) -> tuple[list[dict], dict]:
    types, values, generic_cases = _domains(context.pair.pair_id)
    random.seed(context.seed)
    shuffled = list(generic_cases)
    random.shuffle(shuffled)
    backend = MockLLMBackend([json.dumps(case) for case in shuffled] * 16)
    config = IFLConfig(
        _env_file=None, func_name="target", domain_types=types, domain_values=values,
        min_initial_random=min(6, context.budget["max_candidate_executions"]),
        max_iterations=context.budget["max_candidate_executions"], llm_retry_delay=0,
        loop_b_enabled=loop_b, loop_b_candidate_budget=context.budget["max_candidate_executions"],
        max_candidate_executions=context.budget["max_candidate_executions"],
        max_accepted_tests=context.budget["max_accepted_tests"],
        max_no_progress_attempts=context.budget["max_no_progress_attempts"],
        random_seed=context.seed, oracle_version=context.pair.oracle_version,
        loop_b_telemetry_path=context.telemetry_path,
        loop_b_telemetry_pair_id=context.pair.pair_id,
        loop_b_telemetry_seed=context.seed,
    )
    result = IFLOrchestrator(config, backend).run(_model_path(context.pair.pair_id))
    raw = result.enhanced_oracle_suite if loop_b else result.test_suite
    if context.pair.pair_id == "canary-dummy" and not raw:
        raw = result.all_generated_cases
    tests = [{field: case[field] for field in types if field in case} for case in raw]
    tests = tests[:context.budget["max_accepted_tests"]]
    metadata = {"iterations": result.iteration_count, "coverage": result.final_coverage,
                "candidate_executions": result.budget.get("total_candidate_executions", 0),
                "stop_reason": result.loop_b_evidence.get("budget", {}).get("stop_reason", "completed"),
                "buggy_feedback_used_for_generation": False}
    if loop_b and context.telemetry_path:
        evidence = result.loop_b_evidence
        metadata["development_loop_b"] = {
            "predicate_inventory": evidence.get("predicate_inventory", []),
            "registry": evidence.get("registry", []),
            "guidance": evidence.get("guidance", []),
            "eligibility_status": evidence.get("eligibility_status"),
            "baseline_suite_hash": evidence.get("independent_evaluation", {}).get(
                "baseline_suite_hash"
            ),
            "enhanced_suite_hash": evidence.get("independent_evaluation", {}).get(
                "enhanced_suite_hash"
            ),
        }
    return tests, metadata


def freeze_suite(context: GenerationPhaseContext, tests: list[dict]) -> FrozenSuite:
    accepted, assertions = [], []
    for case in tests:
        if not context.fixed_adapter.input_valid(case):
            continue
        observation = context.fixed_adapter.execute("fixed", case)
        if observation.status == "return":
            accepted.append(case)
            assertions.append({"input": case, "expected": observation.stable_value()})
        elif observation.exception_type in context.pair.expected_exceptions:
            accepted.append(case)
            assertions.append({"input": case, "expected": observation.stable_value(),
                               "oracle_kind": "EXPECTED_EXCEPTION"})
        else:
            raise RuntimeError(
                f"CONTRACT_ERROR:UNEXPECTED_FIXED_EXCEPTION:{observation.exception_type}"
            )
    if not assertions:
        raise MethodNoValidBaseline("METHOD_NO_VALID_BASELINE")
    digest = canonical_hash({"tests": accepted, "assertions": assertions})
    return FrozenSuite(tuple(accepted), tuple(assertions), digest)


def replay(context: ReplayPhaseContext) -> dict[str, object]:
    fixed_ok, buggy_killed = True, False
    details = []
    for assertion in context.suite.assertions:
        case, expected = assertion["input"], assertion["expected"]
        fixed = context.fixed_adapter.execute("fixed", case)
        buggy = context.buggy_adapter.execute("buggy", case)
        fixed_match = fixed.stable_value() == expected
        buggy_match = buggy.stable_value() == expected
        fixed_ok &= fixed_match
        buggy_killed |= not buggy_match
        details.append({"input": case, "fixed_match": fixed_match,
                        "buggy_match": buggy_match, "fixed": fixed.stable_value(),
                        "buggy": buggy.stable_value()})
    return {"fixed_verdict": "PASS" if fixed_ok else "FAIL",
            "buggy_verdict": "FAIL" if buggy_killed else "PASS",
            "detected": fixed_ok and buggy_killed, "details": details}


class RealBugPilotRunner:
    def __init__(self, manifest_path: Path) -> None:
        self.manifest_path = manifest_path
        self.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.integrity_snapshot: IntegritySnapshot | None = None
        self.development_telemetry_path = ""

    def configure_development_telemetry(self, path: Path) -> None:
        self.development_telemetry_path = str(path.resolve())

    def validate_protocol(self, require_frozen: bool = False) -> dict:
        errors = validate_manifest(self.manifest, require_frozen)
        return {"status": "PASS" if not errors else "FAIL", "errors": errors}

    def validate_adapters(self) -> dict:
        rows = []
        for pair in PAIRS.values():
            errors = []
            for version, commit, source_hash in (
                ("fixed", pair.fixed_commit, pair.fixed_source_hash),
                ("buggy", pair.buggy_commit, pair.buggy_source_hash),
            ):
                root = pair.checkout(version)
                if not root.is_dir():
                    errors.append(f"{version}:MISSING_CHECKOUT")
                    continue
                actual_commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                                                capture_output=True, text=True).stdout.strip()
                actual_hash = hashlib.sha256((root / pair.source).read_bytes()).hexdigest()
                if actual_commit != commit:
                    errors.append(f"{version}:COMMIT_MISMATCH")
                if actual_hash != source_hash:
                    errors.append(f"{version}:SOURCE_HASH_MISMATCH")
            rows.append({"pair_id": pair.pair_id,
                         "status": "PASS" if not errors else "ADAPTER_INCOMPATIBLE",
                         "errors": errors, "network_policy": pair.network_policy,
                         "image_digest": pair.image_digest})
        return {"status": "PASS" if all(r["status"] == "PASS" for r in rows) else "FAIL",
                "pairs": rows, "loop_a_executed": False, "loop_b_executed": False}

    def preflight(self, output_directory: Path) -> IntegritySnapshot:
        errors = validate_manifest(self.manifest, True)
        if unexpected_worktree_changes(ROOT):
            errors.append("DIRTY_WORKTREE")
        if errors:
            raise RuntimeError("PROTOCOL_REJECTED:" + ",".join(dict.fromkeys(errors)))
        snapshot = IntegritySnapshot(
            tool_commit=current_commit(),
            protected_source_fingerprint=protected_source_fingerprint(),
            manifest_file_sha256=hashlib.sha256(self.manifest_path.read_bytes()).hexdigest(),
            manifest_checksum=self.manifest["manifest_sha256"],
            output_directory=output_directory.resolve(),
        )
        self.integrity_snapshot = snapshot
        return snapshot

    def verify_integrity(self) -> None:
        snapshot = self.integrity_snapshot
        if snapshot is None:
            raise RuntimeError("PROTOCOL_REJECTED:PREFLIGHT_NOT_RUN")
        errors = []
        if current_commit() != snapshot.tool_commit:
            errors.append("TOOL_COMMIT_CHANGED")
        if protected_source_fingerprint() != snapshot.protected_source_fingerprint:
            errors.append("PROTECTED_SOURCE_CHANGED")
        if hashlib.sha256(self.manifest_path.read_bytes()).hexdigest() != snapshot.manifest_file_sha256:
            errors.append("FROZEN_MANIFEST_CHANGED")
        current_manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        if (current_manifest.get("manifest_sha256") != snapshot.manifest_checksum or
                manifest_checksum(current_manifest) != snapshot.manifest_checksum):
            errors.append("FROZEN_MANIFEST_CHECKSUM_CHANGED")
        if unexpected_worktree_changes(ROOT, snapshot.output_directory):
            errors.append("UNKNOWN_WORKTREE_CHANGE")
        if errors:
            raise RuntimeError("INTEGRITY_REJECTED:" + ",".join(errors))

    def run_pair(self, pair_id: str, seed: int) -> dict:
        if self.integrity_snapshot is None and not self.development_telemetry_path:
            raise RuntimeError("PROTOCOL_REJECTED:PREFLIGHT_NOT_RUN")
        if pair_id not in PAIRS:
            raise KeyError(pair_id)
        allowed = range(self.manifest["seeds"]["start"],
                        self.manifest["seeds"]["start"] + self.manifest["seeds"]["count"])
        if seed not in allowed:
            raise ValueError("seed is outside frozen manifest")
        pair, budget = PAIRS[pair_id], self.manifest["budget"]
        generation = GenerationPhaseContext(
            pair, ContainerAdapter(pair), seed, budget, self.development_telemetry_path
        )
        started = time.perf_counter()
        baseline_tests, baseline_meta = generate(generation, False)
        enhanced_tests, enhanced_meta = generate(generation, True)
        common = {"protocol_version": self.manifest["protocol_version"], "pair_id": pair_id,
                  "seed": seed, "method": "loop_a_baseline_vs_regression_v1",
                  "fixed_source_hash": pair.fixed_source_hash, "buggy_source_hash": pair.buggy_source_hash,
                  "oracle_version": pair.oracle_version, "config_hash": canonical_hash(budget),
                  "manifest_id": self.manifest_path.name,
                  "manifest_checksum": self.manifest["manifest_sha256"],
                  "tool_commit": self.manifest["tool_commit"],
                  "candidate_budget": budget["max_candidate_executions"],
                  "accepted_test_budget": budget["max_accepted_tests"],
                  "runtime_image_digest": pair.image_digest}
        try:
            baseline = freeze_suite(generation, baseline_tests)
            enhanced = freeze_suite(generation, enhanced_tests)
        except MethodNoValidBaseline:
            return {**common, "baseline_suite_id": None, "enhanced_suite_id": None,
                    "fixed_verdict": "NOT_EXECUTED", "buggy_verdict": "NOT_EXECUTED",
                    "paired_outcome": "NOT_EXECUTED", "stop_reason": "METHOD_NO_VALID_BASELINE",
                    "elapsed_time": time.perf_counter() - started,
                    "replay_status": "METHOD_NO_VALID_BASELINE",
                    "generation": {"baseline": baseline_meta, "enhanced": enhanced_meta}}
        baseline_result = replay(ReplayPhaseContext(pair, generation.fixed_adapter,
                                                     ContainerAdapter(pair), baseline))
        enhanced_result = replay(ReplayPhaseContext(pair, generation.fixed_adapter,
                                                     ContainerAdapter(pair), enhanced))
        if baseline_result["detected"] and enhanced_result["detected"]:
            outcome = "BOTH_SUCCESS"
        elif not baseline_result["detected"] and enhanced_result["detected"]:
            outcome = "RESCUED"
        elif baseline_result["detected"] and not enhanced_result["detected"]:
            outcome = "REGRESSED"
        else:
            outcome = "BOTH_FAIL"
        return {**common,
                "baseline_suite_id": baseline.suite_hash, "enhanced_suite_id": enhanced.suite_hash,
                "fixed_verdict": enhanced_result["fixed_verdict"],
                "buggy_verdict": enhanced_result["buggy_verdict"], "paired_outcome": outcome,
                "stop_reason": enhanced_meta["stop_reason"],
                "elapsed_time": time.perf_counter() - started, "replay_status": "COMPLETED",
                "baseline": baseline_result, "enhanced": enhanced_result,
                "generation": {"baseline": baseline_meta, "enhanced": enhanced_meta}}
