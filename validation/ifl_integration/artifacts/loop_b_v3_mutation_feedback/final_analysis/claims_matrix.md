# Evidence claims matrix

Mutant-seed rows are repeated generation runs, not independent real bugs.

| Level | Claim | Evidence | Boundary |
|---|---|---|---|
| SUPPORTED | Mutation feedback killed some Baseline-surviving Guidance mutants. | Feedback-only 19/36; full execution-feedback 18/36. | Retrospective development benchmarks. |
| SUPPORTED | Observed feedback results exceed Random, Boundary, and one-shot. | Best feedback 19/36; Random 1/36; Boundary 7/36; one-shot 17/36. | Observed values, not universal ranking. |
| SUPPORTED | At least one case required a later feedback round. | 2 uniquely traced later-attempt successes; see `iterative_success_cases.md`. | Does not prove all improvement came from feedback. |
| SUPPORTED | Prompts excluded Held-out and historical Buggy feedback. | Frozen prompt audit: 0/83 contained those data; suite freeze preceded Held-out ID selection. | Code/data audit for this run. |
| LIMITED | Stability of one-shot 17/36 to feedback-only 19/36 improvement. | Paired exact McNemar p=0.625; cluster bootstrap CI=[0.0, 0.18181818181818182]. | Six benchmarks; repeated seeds; descriptive cluster inference. |
| LIMITED | Held-out transfer from 9/21 to 10/21. | +1 mutant×seed instance for all LLM methods. | Weak secondary result; no Held-out feedback. |
| NOT ESTABLISHED | Generalization to unknown mutants. | No independent broad mutant corpus. | Requires new frozen evaluation data. |
| NOT ESTABLISHED | Improved revelation of real bugs. | Historical real-bug transfer was not executed. | Requires a separate protocol; no Pilot created here. |
| NOT ESTABLISHED | Generalization across projects or languages. | Six retrospective Python benchmarks only. | No cross-project/language sample. |
