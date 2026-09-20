# IFL multi-decision architecture verification

Status: **Frozen as Architecture v1.0 / Experiment Protocol v1.0**. Formal data collection must not change the Evidence Gate, suite acceptance rules, mutant split, or fixed-first sequence.

## Implemented system path

1. `MultiDecisionObligationPlanner` creates MC/DC obligations for every parsed decision, condition, and flip direction. Output boundaries remain a separate frontier.
2. Loop A writes every generated execution to `CandidatePool`. `IndependencePairMatcher` accepts only strict unique-cause pairs whose two original executions return successfully and replay deterministically. Those participating tests form frozen Baseline Suite V0.
3. `MutantSplitManifest` stores the source SHA-256, tool version, seed, split rule, guidance IDs, and held-out IDs. Held-out mutants are not loaded during candidate generation.
4. Loop B routes surviving guidance mutants through predicate-XOR boundary/adjacent witnesses before random fallback. Partial RIP evidence records reach, predicate infection, and observable propagation without claiming a complete RIPR diagnosis. `EvidenceGate` first records `MUTANT_SENSITIVE` or `OUTPUT_DIFFERENT`; only after an output difference does assertion synthesis and replay promote it to `REGRESSION_ORACLE_KILLED`. An independent property may instead produce `SPEC_ORACLE_KILLED`.
5. `BudgetController` records candidate executions, accepted-suite increments, no-progress attempts, random seed, and stop reason.
6. `DifferentialSuiteMerger` defines Differential V1 as Baseline V0 plus stable output-different tests. `OracleConfirmedSuiteMerger` independently defines Oracle-confirmed V1 as Baseline V0 plus regression/specification-oracle kills. Structural gains remain in `Structural Evidence View` and enter neither suite. After both suites are frozen, `IndependentEvaluator` receives complete snapshots, including test cases, source/suite hashes, Oracle version, environment, and held-out manifest.
7. `EvidenceStore` records Loop A and Loop B execution traces, pair evidence, incomplete pairs, candidate decisions, Oracle outcomes, output differences, mutant kills, stop causes, unsupported cases, timeouts, and consumed budgets.

## Regression verification

- Evidence architecture: 20 assertions passed.
- Multi-decision end-to-end orchestrator: 20 assertions passed.
- Loop B: 14 assertions passed.
- Output obligations: 4 assertions passed.
- Runtime adapter: 6 assertions passed.
- Tqdm-3, Tqdm-6, and Tqdm-9 state-model checks passed.
- Python compilation and `git diff --check` passed.

## Fixed-first, candidate-budget-matched evaluation

| Pair | Method | Detected runs | Runs | Mean suite size | Mean candidates |
| --- | --- | ---: | ---: | ---: | ---: |
| tqdm-3 | IFL Full | 30 | 30 | 3.00 | 4.93 |
| tqdm-3 | Loop A | 30 | 30 | 3.00 | 4.93 |
| tqdm-3 | Random | 20 | 30 | 2.80 | 4.93 |
| tqdm-3 | Boundary | 0 | 30 | 2.00 | 4.93 |
| tqdm-6 | IFL Full | 30 | 30 | 3.00 | 4.93 |
| tqdm-6 | Loop A | 30 | 30 | 3.00 | 4.93 |
| tqdm-6 | Random | 20 | 30 | 2.80 | 4.93 |
| tqdm-6 | Boundary | 0 | 30 | 2.00 | 4.93 |
| tqdm-9 | IFL Oracle-confirmed | 28 | 30 | 2.03 | 4.77 |
| tqdm-9 | IFL Differential | 28 | 30 | 2.03 | 4.77 |
| tqdm-9 | Loop A | 26 | 30 | 1.87 | 4.33 |
| tqdm-9 | Random | 22 | 30 | 1.90 | 4.77 |
| tqdm-9 | Boundary | 28 | 30 | 2.03 | 4.77 |

Tqdm-9 Loop B raises historical-bug detection from 26/30 to 28/30 seed runs after converting stable output differences into executable regression assertions and replaying them: the fixed version passes and the buggy version fails. The denominator is 30 seeds against one Real Bug-Fix pair, not 30 Guidance or Held-out Mutants. Differential and Regression-oracle scores are both 28/30 because every accepted difference in this run was converted successfully; they remain separate evidence categories. These assertions preserve fixed-version behavior and do not prove specification correctness. Boundary also reaches 28/30, so the result demonstrates that Loop B compensation works on this case but does not establish superiority over Boundary. Specification-oracle evaluation is `NOT_EVALUATED` because no sufficient independent property Oracle is present.

## Explicit extension points

- RIP/RIPR diagnosis is not implemented.
- Real Bug-Fix large-sample evaluation is not included in this run.
- `per_test_timeout` currently records a soft timeout after return; process-level termination is not implemented.
- Unsupported short-circuit conditions without a complete strict pair are reported as `UNSUPPORTED` rather than counted as covered.
