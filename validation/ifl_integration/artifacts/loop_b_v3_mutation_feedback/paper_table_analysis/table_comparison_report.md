# Loop B v3 Table V Comparison

## Scope and data integrity

This is a read-only conversion of the frozen Loop B v3 development evaluation. It did not generate tests, execute fixtures, change operators, or alter acceptance conditions. The six fixtures are retrospective/development fixtures, and each fixture score is the arithmetic mean of seeds `[7, 19, 43]`.

`paper_compatible_ms` recombines the frozen Guidance and Held-out results only for compatibility with a whole-mutant-pool paper table:

```text
killed_mutants / all_generated_mutants
```

The split remained isolated during generation. Held-out outcomes were not used to generate candidates, select strategies, or stop search.

## Paper-compatible Mutation Score

| Method | vaccine_eligibility | loan_approval | surgery_risk | icu_admission | gpca_alarm | tcas_sir | Arithmetic mean |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Loop A Baseline | 11.11% | 0.00% | 0.00% | 0.00% | 55.56% | 22.22% | 14.81% |
| Random | 11.11% | 0.00% | 33.33% | 0.00% | 55.56% | 22.22% | 20.37% |
| Boundary | 22.22% | 11.11% | 33.33% | 100.00% | 66.67% | 22.22% | 42.59% |
| LLM one-shot | 66.67% | 55.56% | 100.00% | 100.00% | 77.78% | 22.22% | 70.37% |
| Mutation Feedback-only | 66.67% | 55.56% | 100.00% | 100.00% | 100.00% | 22.22% | 74.07% |
| Feedback + Execution Evidence | 66.67% | 44.44% | 100.00% | 100.00% | 100.00% | 22.22% | 72.22% |

The arithmetic mean is the unweighted mean of the six fixture means. It is not the pooled micro-average over all mutants.

## Best method and delta from Loop A

| Fixture | Best method(s) | Score | Delta vs Loop A |
| --- | --- | ---: | ---: |
| vaccine_eligibility | LLM one-shot; Mutation Feedback-only; Feedback + Execution Evidence | 66.67% | 55.56% |
| loan_approval | LLM one-shot; Mutation Feedback-only | 55.56% | 55.56% |
| surgery_risk | LLM one-shot; Mutation Feedback-only; Feedback + Execution Evidence | 100.00% | 100.00% |
| icu_admission | Boundary; LLM one-shot; Mutation Feedback-only; Feedback + Execution Evidence | 100.00% | 100.00% |
| gpca_alarm | Mutation Feedback-only; Feedback + Execution Evidence | 100.00% | 44.44% |
| tcas_sir | Loop A Baseline; Random; Boundary; LLM one-shot; Mutation Feedback-only; Feedback + Execution Evidence | 22.22% | 0.00% |
| arithmetic_mean | Mutation Feedback-only | 74.07% | 59.26% |

## Targeted repair remains a separate metric

| Method | Guidance repair | Guidance rate | Held-out kills | Held-out rate | Incremental held-out |
| --- | ---: | ---: | ---: | ---: | ---: |
| Loop A Baseline | 0/36 | 0.00% | 9/21 | 42.86% | +0 |
| Random | 1/36 | 2.78% | 9/21 | 42.86% | +0 |
| Boundary | 7/36 | 19.44% | 9/21 | 42.86% | +0 |
| LLM one-shot | 17/36 | 47.22% | 10/21 | 47.62% | +1 |
| Mutation Feedback-only | 19/36 | 52.78% | 10/21 | 47.62% | +1 |
| Feedback + Execution Evidence | 18/36 | 50.00% | 10/21 | 47.62% | +1 |

The `19/36` result for Mutation Feedback-only is the rate at which it repaired Baseline-surviving **Guidance mutant-seed targets**. It is not a complete Mutation Score and is not a real-bug detection rate. The Table V-compatible score above instead uses every generated mutant in each fixture/seed, including the frozen Held-out partition after suite freeze.

## Valid-only score is not computable

`valid_only_ms` requires:

```text
killed / (all_generated - equivalent - unsupported)
```

The frozen generated-mutant manifest provides the complete generated denominator and all generated entries are registry-supported, but it does not record a per-mutant equivalent/non-equivalent determination. Consequently every valid-only cell is `NOT_COMPUTABLE` with reason `EQUIVALENT_STATUS_NOT_RECORDED`. Treating unknown equivalence as zero would be an unsupported estimate.

## Metric boundaries

1. Table V-compatible Mutation Score and targeted Guidance repair rate use different populations and cannot be compared as if they were the same metric.
2. `19/36` must not be described as complete Mutation Score.
3. Guidance repair rate must not be described as historical or real-bug detection rate.
4. Held-out results remain separately reported in `heldout_table.csv`; their weak transfer is secondary evidence.
5. These are development/retrospective results, not fresh external validation.

## Provenance

- Tool commit: `cfae7edcf13339f0f033da23844695cd475f8057`
- v3 manifest hash: `b1e17b2a2f14f591825d64a7d60052d02c7daeb5d82baecd40a85e0e067a5698`
- Source bundle hash: `03743ebda13734e4115a8c21211b1e6b2f3c2e60e51d6f4ce7fc5ad364f522cf`
- Model: `gpt-4.1-mini`
- Temperature: `0.0`
- Candidate budget: `8`
- Accepted-test budget: `3`
- Oracle: `original-output-snapshot-v1; Original PASS / target mutant FAIL`

Fixture source hashes:

- `vaccine_eligibility`: `1aac7b8d0e816e8de608b64917235ae06fa851adb77ac519186f7468c558614e`
- `loan_approval`: `5d0788205812918011a0e36aadb416e2b3b1e81e0826ada62ba9bcd421be78cf`
- `surgery_risk`: `6642900e518a7cc8154efa35219c8f92122f8eeba07bb38663a7fcf44f6e0f98`
- `icu_admission`: `39ba937d86789cb4f422c4b068092ada7113326fa11c078782c73131878a39b7`
- `gpca_alarm`: `fc4d0dc3d19bd94d72ebe8b9f1ad857003edfbeab292caed8110b54e7e30c460`
- `tcas_sir`: `52acde3aff46b41a867217ee0d6db05c2d014677bd676d5ccc59e30fccff33d0`

Method configuration hashes:

- `Loop A Baseline`: `57cf6c9870fc35de7d99981364e52aff4f3e4925e5ce853615daf75dce8c840c`
- `Random`: `11046486477ecd817555b707f1da2324bf08ca40a4bb5aeab8c2702392b5aceb`
- `Boundary`: `d0c57100772bb658595e9d4fc0104e09b1f280e95a44467e862211efd26d8c76`
- `LLM one-shot`: `05a92451f2042b44426df51bd22c650092005ea7d5cd15a5f584d00b7df7df25`
- `Mutation Feedback-only`: `3959de6cc4867086ae42f73043210ac266c286a0639294e783615cd82b169adc`
- `Feedback + Execution Evidence`: `b4404aa5f475f46c03a106b0b6bae878c2b13a9359fce4c85444ba8eda5b20d2`

Every CSV row includes the manifest hash, source bundle/hash map, and the corresponding method configuration hash. `result_checksums.sha256.json` records the new analysis-file hashes and the unchanged frozen-input hashes.
