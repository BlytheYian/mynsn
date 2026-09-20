# Loop B v3 Mutation Feedback IFL — Development Evaluation

These six benchmarks are retrospective development cases. Results are not new external validation.

Held-out IDs were selected only after all method suites were frozen and never entered prompts or stopping decisions.

| Method | Target survivors | Incremental guidance kills | Kill rate | Candidates | LLM calls | Suite increment | Held-out incremental kills |
|---|---:|---:|---:|---:|---:|---:|---:|
| random_augmentation | 36 | 1 | 0.027777777777777776 | 144 | 0 | 1 | 0 |
| boundary_typed_witness | 36 | 7 | 0.19444444444444445 | 36 | 0 | 7 | 0 |
| llm_one_shot_mutant_prompt | 36 | 17 | 0.4722222222222222 | 70 | 27 | 17 | 1 |
| mutation_feedback_only | 36 | 19 | 0.5277777777777778 | 71 | 28 | 19 | 1 |
| mutation_feedback_llm | 36 | 18 | 0.5 | 73 | 28 | 18 | 1 |

## Interpretation boundary

Guidance results measure targeted development effectiveness. Held-out results are secondary transfer measurements and were not used as feedback. Historical bug transfer was not run in this stage.
All methods share per-seed ceilings of eight candidate evaluations, three added tests, and a 45-second isolated per-execution timeout; actual candidate and LLM usage differs.
Feedback-only and feedback-plus-execution-evidence tied on guidance and held-out kills here. The added execution details have no demonstrated incremental benefit in these cases.
