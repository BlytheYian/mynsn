# Loop B v3 development status

The corrected six-benchmark development evaluation completed in `development_evaluation_final_retry1/`: six retrospective benchmarks × three seeds, five methods per seed, with no batch abort. These are development results, not a formal pilot or new external validation.

## Primary guidance result

The 18 benchmark/seed runs contained 36 baseline-surviving guidance-mutant opportunities:

| Method | Incremental guidance kills | Targeted kill rate | Candidate executions | LLM calls | Suite increment |
|---|---:|---:|---:|---:|---:|
| Random augmentation | 1/36 | 2.78% | 144 | 0 | 1 |
| Boundary / typed witness | 7/36 | 19.44% | 36 | 0 | 7 |
| LLM one-shot mutant prompt | 17/36 | 47.22% | 70 | 27 | 17 |
| Mutation feedback only | 19/36 | 52.78% | 71 | 28 | 19 |
| Mutation feedback + execution evidence | 18/36 | 50.00% | 73 | 28 | 18 |

Iterative feedback improved over one-shot in this run. Full execution evidence did not improve on the smaller gap-feedback prompt: it killed one fewer guidance-mutant instance. Each iterative method recorded one kill on attempt two or later, proving that the repeated feedback path operated beyond a one-shot call.

## Secondary held-out result

The held-out denominator was 21 mutant × seed instances. Baseline killed 9/21. Random and Boundary remained at 9/21. One-shot, feedback-only, and full execution-feedback each reached 10/21, for one incremental held-out kill. Held-out IDs were selected only after all method suites were frozen. No held-out, historical buggy output, or historical result appeared in any of the 83 LLM prompts.

This is weak transfer evidence from retrospective development benchmarks. It does not establish generalization. Historical real-bug transfer was not run.

## Execution integrity

- Candidate and accepted-test ceilings were eight and three per benchmark/seed/method.
- Original, mutant, replay, and scoring executions used isolated Python workers with a 45-second per-execution timeout; no timeout occurred.
- The runner recorded prompt, raw response, parsed candidates, token use, per-attempt evidence, survivor queue, stopping reasons, frozen suite hashes, Guidance outcomes, and separate Held-out outcomes.
- All ten result-file checksums verify.
- Thirteen v3 contract assertions passed, including feedback-round kill, strict Evidence Gate, held-out prompt exclusion, LLM-unavailable failure, Unicode source handling, and timeout enforcement.
- Existing v2 retrospective results and pilot-v1.3 preservation checks passed.

The earlier `development_evaluation/` directory remains unchanged as an exploratory pre-correction run. `development_evaluation_final/` is an aborted infrastructure attempt containing no completed benchmark. The authoritative corrected development result is `development_evaluation_final_retry1/`.
