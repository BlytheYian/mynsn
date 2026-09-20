# Tqdm-6 stateful fixed-first comparison

Each suite is generated on the fixed commit and then run unchanged on the buggy commit.

| Method | Detected runs | Total runs | Mean suite size |
| --- | --- | --- | --- |
| ifl | 29 | 30 | 3.67 |
| random | 18 | 30 | 3.67 |
| boundary | 0 | 30 | 3.67 |

The IFL backend is deterministic MockLLM; this validates state-model plumbing, not real-LLM quality.
