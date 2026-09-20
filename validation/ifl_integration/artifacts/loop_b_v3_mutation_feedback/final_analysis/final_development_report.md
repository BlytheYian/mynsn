# Loop B v3 final development report

## Outcome

- Statistical support: **partial**. One-shot exceeds Boundary in the paired observations (exact McNemar p=0.01294), but feedback-only versus one-shot is not significant (p=0.625). Cluster inference remains descriptive.
- Descriptive support: **yes**. Feedback-only killed 19/36 Guidance survivors versus 17/36 one-shot, 7/36 Boundary, and 1/36 Random. Full execution-feedback killed 18/36.
- Cost advantage: **per-kill efficiency only**. Feedback-only used slightly more total LLM calls and tokens than one-shot, but fewer candidates, calls, tokens, and seconds per incremental kill. Full execution-feedback did not beat gap-feedback in kills.
- Method freeze conditions: **met at content/hash level; commit-level release freeze remains conditional**. Manifest/tool/source hashes, prompt templates, model/config, budgets, isolated timeout, Evidence Gate, split and result checksums are recorded, but the repository worktree is dirty and the saved HEAD alone does not contain every v3 file. The method remains development-only.

## Statistical interpretation

The paired unit is benchmark × seed × Guidance mutant after filtering to Baseline survivors. Seeds repeat the same mutant, so they cannot be counted as independent bugs. Exact McNemar tests use discordant paired outcomes. Confidence intervals include an observation bootstrap and a benchmark/mutant cluster bootstrap; with only six benchmarks, cluster results are descriptive.

## Cost interpretation

Feedback-only added two Guidance kills over one-shot with one additional LLM call. See `cost_analysis.json` for prompt/completion tokens and per-kill costs. Execution-feedback used more candidates/tokens/runtime than feedback-only and killed one fewer instance, so the richer feedback has no cost or effectiveness advantage in this run.

## Freeze boundary

This freeze records the current method and evidence. It does not authorize a Historical Bug Pilot, algorithm change, prompt change, operator expansion, acceptance change, or result regeneration. Any later method change requires a new version and new evaluation outputs.
