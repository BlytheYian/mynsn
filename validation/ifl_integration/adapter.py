"""Experimental hooks for the real IFL orchestrator; production stays untouched.

The orchestrator, SMT, prompts, sampler and acceptance gate are imported as-is.
Only execution and event pairing are replaced with conservative lab hooks.
"""
import copy
import itertools
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE.parent / "ifl_v2"))

from engine import execute, valid_observation
from ifl_mcdc.layer1.coverage_engine import MCDCCoverageEngine
from ifl_mcdc.layer3.acceptance_gate import AcceptanceGate
from ifl_mcdc.models.probe_record import ProbeLog, ProbeRecord
from ifl_mcdc.orchestrator import IFLOrchestrator


class EventCoverage(MCDCCoverageEngine):
    """Complete unique-cause vectors, grouped by invocation, never last-write wins."""
    def _check_pair(self, matrix, recs_a, recs_b):
        ids = [c.cond_id for c in matrix.condition_set.conditions]
        def groups(records):
            result = {}
            for record in records:
                if record.cond_id in ids:
                    result.setdefault(getattr(record, "invocation", 0), {})[record.cond_id] = record
            return [g for g in result.values() if all(cid in g for cid in ids)]
        for a, b in itertools.product(groups(recs_a), groups(recs_b)):
            if a[ids[0]].test_id == b[ids[0]].test_id:
                continue
            if a[ids[0]].decision == b[ids[0]].decision:
                continue
            changed = [cid for cid in ids if a[cid].value != b[cid].value]
            if len(changed) == 1:
                for direction in ("F2T", "T2F"):
                    matrix.mark_covered(changed[0], direction)


class ExperimentalIFL(IFLOrchestrator):
    def __init__(self, config, backend, subject):
        super().__init__(config, backend)
        self.engine = EventCoverage()
        self.gate = AcceptanceGate(self.engine)
        self.subject = subject
        self.executions = []

    def _prepare(self, source_path):
        self.decisions = self.parser.parse_file(source_path)
        return self.decisions, Path(source_path).read_text(encoding="utf-8"), ProbeLog()

    def _run_test(self, source, test_case, log):
        test_id = f"T{len(self.executions)+1}"
        domains = self.subject["domains"]
        # Unknown parameters are rejected, not silently assigned into module state.
        valid = set(test_case) == set(domains) and all(
            any(type(test_case[k]) is type(v) and test_case[k] == v for v in values)
            for k, values in domains.items())
        entry = dict(test_id=test_id, inputs=copy.deepcopy(test_case), input_valid=valid)
        self.executions.append(entry)
        if not valid:
            entry["status"] = "invalid-input"
            return test_id
        result = execute(source, test_case, self.decisions)
        entry.update(result)
        entry["status"] = result["observation"]["status"]
        if not valid_observation(result["observation"], self.subject["exceptions"]):
            return test_id
        for event in result["events"]:
            if event["result"] is None:
                continue
            for index, value in enumerate(event["vector"], 1):
                if value is not None:
                    record = ProbeRecord(test_id, f"{event['decision']}.c{index}", value, event["result"])
                    record.invocation = event["invocation"]
                    log.append(record)
        return test_id

    def _precompute_structural_infeasible(self, decision_nodes, matrices):
        # ponytail: no whole-program symbolic model here; keep unproved gaps open.
        # Real SMT still generates candidates inside the inherited run() loop.
        return None
