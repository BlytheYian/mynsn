# IFL full validation summary

## Completed runs

- Production synthetic integration: 33 runs, 3 unsupported, and 457 replay cases.
- Loop B mechanism control: baseline 6 to enhanced 10; held-out mutants 1/1.
- BugsInPy control-logic slices: 21 runs and 82 replay cases, all passed.
- Existing full-project fixed/buggy replay: 4/4 cases discriminate.
- Added Tqdm-4 historical full-project replay: discriminates.

## BugsInPy slice results

| Method | Baseline to enhanced runs | Unique defects | Candidate attempts | Added tests |
| --- | --- | --- | --- | --- |
| random | 11 to 16 / 21 | 5 to 6 / 7 | 26 | 7 |
| boundary | 11 to 15 / 21 | 5 to 6 / 7 | 31 | 6 |
| targeted | 11 to 16 / 21 | 5 to 6 / 7 | 26 | 7 |

## Fixed-first full-project comparison

| Method | Detected runs | Total runs |
| --- | --- | --- |
| ifl | 6 | 6 |
| random | 6 | 6 |
| boundary | 6 | 6 |

## Interpretation

The system executes end to end, preserves replay evidence, and reveals selected historical defects. The present corpus does not establish that IFL outperforms random or boundary baselines.

The 1/1 Loop B result is a controlled mechanism check. The Tqdm-4 replay confirms that a real historical defect is observable on untouched project commits, but it was constructed from a known patch. Neither result is evidence of comparative superiority.

## Limits

- The output-boundary Loop B has one controlled held-out-mutant result, not a cross-project effectiveness corpus.
- BugsInPy slices and the Tqdm-4 replay are retrospective because their inputs were designed after patches were known.
- The fixed-first full-project pairs are simple: IFL, random, and boundary detect all six seeded runs.
