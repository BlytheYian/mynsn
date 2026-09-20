# Loop B v3 frozen method specification

## Identity

- Strategy: `mutation_feedback_llm`
- Scope: development/retrospective; no formal Pilot
- Tool commit: `cfae7edcf13339f0f033da23844695cd475f8057` (working tree source hashes below are authoritative)
- Manifest checksum: `b1e17b2a2f14f591825d64a7d60052d02c7daeb5d82baecd40a85e0e067a5698`
- Parent v2 manifest: `f67ea603b8544788dacc6c7285cffee794d4fb29dc2b6b740b03e421c972cb05`
- Model: `gpt-4.1-mini`, temperature `0.0`
- Seeds: `[7, 19, 43]`
- Budgets: 8 candidate evaluations, 3 accepted tests, 45 seconds per isolated execution
- Oracle: `original-output-snapshot-v1; Original PASS / target mutant FAIL`
- Guidance split: `585aea383c77f3bc254dad8da4b172e25d74c028f66d2047baca778c15b56e9e`
- Held-out policy: `heldout IDs selected only after all method suites are frozen`

## Frozen method

Only valid, supported, mapped, non-known-equivalent Guidance mutants that survive Baseline V0 enter the queue. Each queue item stores source, mutant source/diff, operator/span, decision/condition mapping, contract, attempt evidence and stop reason. Gap evidence is explicitly `PARTIAL_RIP_EVIDENCE` and uses `NOT_REACHED`, `REACHED_NOT_INFECTED`, `INFECTED_NOT_PROPAGATED`, `OUTPUT_DIFFERENT_NO_ASSERTION`, `INVALID_INPUT`, `ORIGINAL_FAILED`, `DUPLICATE`, `MUTANT_KILLED`, or `UNKNOWN`.

The prompt includes the original and mutated source/diff, mutant identity, Input Contract, Baseline tests, previous attempted inputs, and (for the full strategy) prior execution evidence. The fixed response schema is `{"candidates": [{"input": {"<argument>": "<contract-valid value>"}}]}`. It excludes Held-out mutants and historical Buggy results. LLM failure is `LLM_UNAVAILABLE`; it never silently falls back to Boundary.

Candidates pass schema validation, Input Contract, duplicate check, isolated Original execution, isolated mutant execution, regression assertion construction/replay, and the unchanged Evidence Gate. Acceptance requires valid input, deterministic Original PASS, target mutant FAIL, replayable regression assertion, and nonduplicate evidence. `OUTPUT_DIFFERENT` alone is rejected. Stop reasons are mutant killed, per-mutant attempts exhausted, candidate budget exhausted, repeated no progress, LLM unavailable, or unsupported/unknown.

The baselines remain distinct: Random, Boundary/typed witness, one-shot mutant prompt, gap-feedback iteration, and feedback with execution evidence. Held-out IDs are selected only after every suite for the benchmark/seed is frozen.

## Frozen prompt templates

First attempt task: `Generate non-duplicate inputs that distinguish the original from this mutant.`

Later attempt task: `Generate non-duplicate inputs that make the original pass and distinguish it from this mutant. Use the evidence to correct prior attempts.`

Envelope: `Return JSON only. Do not include markdown. Do not repeat an earlier input.` followed by the canonical JSON payload and response schema.

## Source hashes

```json
{
  "ifl_mcdc/layer2/mutation_feedback.py": "5172da2d9ad3f674cdf254376764fa828a6957a0b4daa1b9b2850c5fa2afcb0e",
  "ifl_mcdc/layer2/evidence_gate.py": "c21201a06d9edba9394892538e0afb88bf51cb31528efd3a440d5754480beec0",
  "validation/ifl_integration/mutation_feedback_development.py": "40cc3e50ed960aff1a6d312389b72bf32ac9631b025e5ea45b0fae3e184d2725",
  "validation/ifl_integration/mutation_feedback_worker.py": "d059f7319f56274d5639c46dc6e0454de4f3e9dbb5dc8085a01d21adcb2e02b7",
  "frozen_manifest": "f5fb6d58ec4cb23cc5742e05436783d7728e956807c4c471137d2611c0d04315"
}
```

## Environment

```json
{
  "os": "Windows-10-10.0.26200-SP0",
  "python": "3.11.5 (tags/v3.11.5:cce6ba9, Aug 24 2023, 14:38:34) [MSC v.1936 64 bit (AMD64)]",
  "executable": "C:\\Users\\zhenn\\\u5927\u5b78\\\u8ab2\u696d\\\u7562\u696d\u5c08\u984c\\MyNSN-system\\validation\\ifl_integration\\.venv\\Scripts\\python.exe",
  "cwd": "C:\\Users\\zhenn\\\u5927\u5b78\\\u8ab2\u696d\\\u7562\u696d\u5c08\u984c\\MyNSN-system",
  "openai_package": "3.16.0",
  "z3_solver_package": "4.13.0.0",
  "git_worktree_dirty": true,
  "freeze_identity": "tool commit plus recorded source hashes; commit alone is insufficient when dirty"
}
```
