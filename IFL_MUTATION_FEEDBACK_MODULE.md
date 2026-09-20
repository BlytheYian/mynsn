# IFL Mutation Feedback Module

MyNSN can use the existing asynchronous IFL API and enable Loop B v3 with a
single request setting:

```json
{
  "source_code": "def classify(x):\n    return 'low' if x < 10 else 'high'\n",
  "func_name": "classify",
  "func_signature": "classify(x)",
  "domain_types": {"x": "int"},
  "domain_bounds": {"x": [0, 20]},
  "loop_b_enabled": true,
  "loop_b_strategy": "mutation_feedback_llm",
  "loop_b_guidance_mutants": 2,
  "loop_b_heldout_mutants": 1,
  "loop_b_candidate_budget": 8,
  "loop_b_feedback_attempt_budget": 3,
  "loop_b_feedback_mode": "execution_evidence",
  "llm": {"provider": "openai", "model": "gpt-4.1-mini", "temperature": 0.0}
}
```

Submit it to `POST /v1/jobs` with `X-LLM-Api-Key`. The usual job status and
result endpoints remain unchanged. The result contains `test_suite`,
`enhanced_oracle_suite`, `loop_b_evidence`, and `oracle_assertions`.

`loop_b_strategy: "boundary"` remains the default and keeps the existing Loop
B v2 path. `mutation_feedback_llm` is for deterministic Python functions with
an explicit input contract. Held-out mutants and historical buggy results are
not included in prompt generation.

For an in-process MyNSN integration:

```python
from ifl_mcdc import MutationFeedbackIFLModule

result = MutationFeedbackIFLModule(config).run("target.py")
enhanced_suite = result.enhanced_suite
evidence = result.loop_b_evidence
```
