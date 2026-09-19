# Registered state-contract evaluation

Suites are generated on each fixed commit and replayed unchanged on its buggy commit.

## Guidance Mutation Results

Guidance mutation evidence is stored per run and is not aggregated with the 30-seed real-bug counts.

## Held-out Mutation Results

Held-out mutation results are exposed separately by the IFL API under `heldout_mutation_evaluation`.

## Historical Real Bug-Fix Replay Results

| Pair | Loop A | Differential V1 | Regression V1 | Specification V1 | Loop A rate | Regression rate |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| tqdm-3 | 30/30 | 30/30 | 30/30 | NOT_EVALUATED | 1.0000 | 1.0000 |
| tqdm-6 | 30/30 | 30/30 | 30/30 | NOT_EVALUATED | 1.0000 | 1.0000 |
| tqdm-9 | 26/30 | 28/30 | 28/30 | NOT_EVALUATED | 0.8667 | 0.9333 |

### Method and budget comparison

| Pair | Method | Detected runs | Total runs | Mean suite size | Mean candidates |
| --- | --- | --- | --- | --- | --- |
| tqdm-3 | ifl_regression_oracle | 30 | 30 | 3.00 | 4.93 |
| tqdm-3 | ifl_differential | 30 | 30 | 3.00 | 4.93 |
| tqdm-3 | ifl_loop_a | 30 | 30 | 3.00 | 4.93 |
| tqdm-3 | random | 20 | 30 | 2.80 | 4.93 |
| tqdm-3 | boundary | 0 | 30 | 2.00 | 4.93 |
| tqdm-6 | ifl_regression_oracle | 30 | 30 | 3.00 | 4.93 |
| tqdm-6 | ifl_differential | 30 | 30 | 3.00 | 4.93 |
| tqdm-6 | ifl_loop_a | 30 | 30 | 3.00 | 4.93 |
| tqdm-6 | random | 20 | 30 | 2.80 | 4.93 |
| tqdm-6 | boundary | 0 | 30 | 2.00 | 4.93 |
| tqdm-9 | ifl_regression_oracle | 28 | 30 | 2.03 | 4.77 |
| tqdm-9 | ifl_differential | 28 | 30 | 2.03 | 4.77 |
| tqdm-9 | ifl_loop_a | 26 | 30 | 1.87 | 4.33 |
| tqdm-9 | random | 22 | 30 | 1.90 | 4.77 |
| tqdm-9 | boundary | 28 | 30 | 2.03 | 4.77 |

## Loop B paired incremental effect

Each row compares `ifl_regression_oracle` with `ifl_loop_a` at the same seed.

| Pair | Additional detections | Regressions | Added tests | Mean added tests |
| --- | --- | --- | --- | --- |
| tqdm-3 | 0 | 0 | 0 | 0.00 |
| tqdm-6 | 0 | 0 | 0 | 0.00 |
| tqdm-9 | 2 | 0 | 5 | 0.17 |

## Paired seed analysis

| Pair | Both success | Rescued | Regressed | Both failed | Exact McNemar p |
| --- | ---: | ---: | ---: | ---: | ---: |
| tqdm-3 | 30 | 0 | 0 | 0 | 1.0000 |
| tqdm-6 | 30 | 0 | 0 | 0 | 1.0000 |
| tqdm-9 | 26 | 2 | 0 | 2 | 0.5000 |

## Evidence semantics

- These totals count successful seed runs against one historical fixed/buggy pair; they are not counts of Guidance or Held-out Mutants.
- `ifl_differential` contains stable tests that distinguish fixed and buggy behavior.
- `ifl_regression_oracle` contains tests with a generated regression assertion that passes on the fixed version and fails on the historical buggy version during replay.
- A regression assertion preserves the fixed program's behavior; it is not evidence that the behavior is correct according to an external specification.
- Equal differential and regression-oracle counts mean every observed difference in this run was converted into a stable replayable assertion; the evidence categories remain distinct.
- Specification-oracle detection is `NOT_EVALUATED`, rather than zero, because this run has no sufficient independent property Oracle.

## Interpretation

Tqdm-3 and Tqdm-6 are saturated by Loop A, so they test preservation rather than incremental Loop B effectiveness. On Tqdm-9, Loop B increases regression-oracle detections from 26/30 to 28/30 with no regressions. Boundary also reaches 28/30 under the matched budget, so this experiment demonstrates a working compensation path but does not establish superiority over Boundary. The paired exact McNemar p-value is 0.5, so this single-pair result is not statistically significant.

Registered retrospective historical bugs; deterministic MockLLM backend.
