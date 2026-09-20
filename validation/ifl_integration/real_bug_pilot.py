"""CLI for protocol validation and post-freeze Real Bug Pilot execution."""
from __future__ import annotations

import argparse
import csv
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from .real_bug_pilot_registry import PAIRS
from .real_bug_pilot_runner import OUT, RealBugPilotRunner


FIELDS = [
    "protocol_version", "pair_id", "seed", "method", "baseline_suite_id",
    "enhanced_suite_id", "fixed_source_hash", "buggy_source_hash", "oracle_version",
    "config_hash", "manifest_id", "manifest_checksum", "tool_commit",
    "candidate_budget", "accepted_test_budget", "runtime_image_digest",
    "fixed_verdict", "buggy_verdict", "paired_outcome", "stop_reason",
    "elapsed_time", "replay_status",
]


def append_journal(path: Path, event: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"recorded_at": datetime.now(timezone.utc).isoformat(), **event}
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def write_reports(rows: list[dict], output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "report.json").write_text(
        json.dumps({
            "guidance_mutation_results": {"status": "SEPARATE_DOMAIN"},
            "heldout_mutation_results": {"status": "NOT_EVALUATED"},
            "historical_real_bug_fix_replay_results": rows,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (output / "per_seed.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    lines = ["# Real Bug Pilot", "", "## Guidance Mutation Results", "",
             "Reported separately; not aggregated into real-bug seed counts.", "",
             "## Held-out Mutation Results", "", "NOT_EVALUATED", "",
             "## Historical Real Bug-Fix Replay Results", "",
             "| Pair | Seed | Outcome | Fixed | Buggy | Replay |",
             "| --- | ---: | --- | --- | --- | --- |"]
    for row in rows:
        lines.append(f"| {row['pair_id']} | {row['seed']} | {row['paired_outcome']} | "
                     f"{row['fixed_verdict']} | {row['buggy_verdict']} | {row['replay_status']} |")
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_abort(output: Path, pair_id: str, seed: int, completed_runs: int,
                exc: Exception) -> None:
    output.mkdir(parents=True, exist_ok=True)
    record = {"status": "ABORTED_INFRASTRUCTURE", "pair_id": pair_id, "seed": seed,
              "completed_runs": completed_runs,
              "error_type": type(exc).__name__, "error": str(exc)}
    (output / "abort.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / "report.md").write_text(
        "# Real Bug Pilot — Aborted\n\n"
        f"- Status: `ABORTED_INFRASTRUCTURE`\n- Pair: `{pair_id}`\n- Seed: `{seed}`\n"
        f"- Completed runs: `{completed_runs}`\n- Error: `{str(exc)}`\n", encoding="utf-8")


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser()
    result.add_argument("command", choices=("validate-adapters", "validate-protocol",
                                             "run-pair", "run-pilot", "resume-report-only"))
    result.add_argument("--manifest", type=Path, required=True)
    result.add_argument("--pair", choices=tuple(PAIRS))
    result.add_argument("--seed", type=int)
    result.add_argument("--output", type=Path, default=OUT / "pilot_results")
    return result


def main() -> None:
    args = parser().parse_args()
    runner = RealBugPilotRunner(args.manifest)
    if args.command == "validate-adapters":
        result = runner.validate_adapters()
    elif args.command == "validate-protocol":
        result = runner.validate_protocol(require_frozen=False)
    elif args.command == "run-pair":
        if args.pair is None or args.seed is None:
            raise SystemExit("run-pair requires --pair and --seed")
        runner.preflight(args.output)
        runner.verify_integrity()
        result = runner.run_pair(args.pair, args.seed)
        write_reports([result], args.output)
    elif args.command == "run-pilot":
        runner.preflight(args.output)
        seeds = range(runner.manifest["seeds"]["start"],
                      runner.manifest["seeds"]["start"] + runner.manifest["seeds"]["count"])
        journal = args.output / "execution.journal.jsonl"
        rows = []
        for pair_id in PAIRS:
            runner.verify_integrity()
            for seed in seeds:
                append_journal(journal, {"event": "SEED_STARTED", "pair_id": pair_id,
                                         "seed": seed, "manifest_checksum": runner.manifest["manifest_sha256"]})
                try:
                    row = runner.run_pair(pair_id, seed)
                except Exception as exc:
                    append_journal(journal, {"event": "BATCH_ABORTED", "pair_id": pair_id,
                                             "seed": seed, "error_type": type(exc).__name__,
                                             "error": str(exc)})
                    write_abort(args.output, pair_id, seed, len(rows), exc)
                    raise
                rows.append(row)
                append_journal(journal, {"event": "SEED_FINISHED", "pair_id": pair_id,
                                         "seed": seed, "replay_status": row["replay_status"]})
        write_reports(rows, args.output)
        result = {"status": "COMPLETED", "runs": len(rows)}
    else:
        report = json.loads((args.output / "report.json").read_text(encoding="utf-8"))
        rows = report["historical_real_bug_fix_replay_results"]
        write_reports(rows, args.output)
        result = {"status": "REPORT_REBUILT", "runs": len(rows)}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
