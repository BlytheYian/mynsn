"""Run six disclosed development seeds with append-only Loop B telemetry."""
from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from .real_bug_pilot import write_reports
from .real_bug_pilot_runner import RealBugPilotRunner


def select_seeds(report_path: Path) -> dict[str, list[int]]:
    rows = json.loads(report_path.read_text(encoding="utf-8"))[
        "historical_real_bug_fix_replay_results"
    ]
    selected: dict[str, list[int]] = {}
    for pair_id in ("black-17", "youtube-dl-7", "httpie-3"):
        pair_rows = [row for row in rows if row["pair_id"] == pair_id]
        success = [int(row["seed"]) for row in pair_rows
                   if row["paired_outcome"] == "BOTH_SUCCESS"]
        failure = [int(row["seed"]) for row in pair_rows
                   if row["paired_outcome"] in {"BOTH_FAIL", "NOT_EXECUTED"}]
        selected[pair_id] = ([success[0], failure[0]] if success else failure[:2])
    return selected


def build_funnel(events_path: Path, selected: dict[str, list[int]]) -> dict[str, object]:
    events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    result: dict[str, object] = {"selected_seeds": selected, "pairs": {}}
    for pair_id in selected:
        pair_events = [row for row in events if row["pair_id"] == pair_id]
        latest: dict[tuple[int, str], dict[str, object]] = {}
        for row in pair_events:
            if row.get("candidate_id") is not None:
                latest[(int(row["seed"]), str(row["candidate_id"]))] = row
        candidates = list(latest.values())
        skipped = [row for row in pair_events if row["event"] == "target_skipped"]
        counts = {
            "generated": len(candidates),
            "domain_valid": sum(row["domain_verdict"] == "VALID" for row in candidates),
            "fixed_valid": sum(row["fixed_execution_status"] == "return" for row in candidates),
            "nonduplicate_evidence": sum(row["duplicate_test_oracle"] is False for row in candidates),
            "reached": sum(row["reached"] is True for row in candidates),
            "infected": sum(row["infected"] is True for row in candidates),
            "output_different": sum(row["output_different"] is True for row in candidates),
            "assertion_created": sum(row["assertion_created"] is True for row in candidates),
            "original_pass_mutant_fail": sum(
                row["original_oracle_verdict"] == "PASS"
                and row["mutant_oracle_verdict"] == "FAIL" for row in candidates
            ),
            "gate_accepted": sum(row["accepted_to_suite"] is True for row in candidates),
            "suite_changed": sum(int(row["suite_delta"]) > 0 for row in candidates),
        }
        order = list(counts)
        first_blocker = "NONE"
        previous = None
        for stage in order:
            value = counts[stage]
            if stage == "generated" and value == 0:
                first_blocker = (
                    "NO_SURVIVING_GUIDANCE_MUTANT"
                    if skipped else "NO_LOOP_B_CANDIDATE"
                )
                break
            if previous is not None and value < previous:
                first_blocker = stage.upper()
                break
            previous = value
        result["pairs"][pair_id] = {
            "counts": counts,
            "first_major_blocker": first_blocker,
            "target_skips": dict(Counter(row["rejection_reason"] for row in skipped)),
            "rejections": dict(Counter(
                str(row["rejection_reason"]) for row in candidates
                if not row["accepted_to_suite"] and row["rejection_reason"] != "PENDING"
            )),
        }
    return result


def write_funnel(funnel: dict[str, object], output: Path) -> None:
    payload = json.dumps(funnel, ensure_ascii=False, indent=2) + "\n"
    (output / "candidate_funnel.json").write_text(payload, encoding="utf-8")
    (output / "candidate_funnel_before.json").write_text(payload, encoding="utf-8")
    lines = ["# Loop B v2 Candidate Funnel", "",
             "| Pair | Generated | Domain valid | Fixed valid | Nonduplicate | Reached | Infected | Output different | Assertion | Oracle kill | Gate accepted | Suite changed | First blocker |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |"]
    for pair_id, row in funnel["pairs"].items():
        c = row["counts"]
        lines.append(
            f"| {pair_id} | {c['generated']} | {c['domain_valid']} | {c['fixed_valid']} | "
            f"{c['nonduplicate_evidence']} | {c['reached']} | {c['infected']} | "
            f"{c['output_different']} | {c['assertion_created']} | "
            f"{c['original_pass_mutant_fail']} | {c['gate_accepted']} | "
            f"{c['suite_changed']} | {row['first_major_blocker']} |"
        )
    (output / "candidate_funnel.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    blockers = {pair: row["first_major_blocker"] for pair, row in funnel["pairs"].items()}
    (output / "root_cause.md").write_text(
        "# Loop B v2 Development Root Cause\n\n"
        "This is development diagnosis, not external-validity evidence.\n\n"
        + "\n".join(f"- `{pair}`: `{blocker}`" for pair, blocker in blockers.items()) + "\n",
        encoding="utf-8",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--pilot-report", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise SystemExit("DEVELOPMENT_OUTPUT_ALREADY_EXISTS")
    args.output.mkdir(parents=True)
    events = args.output / "candidate_events.jsonl"
    selected = select_seeds(args.pilot_report)
    runner = RealBugPilotRunner(args.manifest)
    runner.configure_development_telemetry(events)
    rows = []
    for pair_id, seeds in selected.items():
        for seed in seeds:
            rows.append(runner.run_pair(pair_id, seed))
    write_reports(rows, args.output)
    funnel = build_funnel(events, selected)
    write_funnel(funnel, args.output)
    (args.output / "selected_seeds.json").write_text(
        json.dumps(selected, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": "COMPLETED", "runs": len(rows),
                      "selected_seeds": selected}, indent=2))


if __name__ == "__main__":
    main()
