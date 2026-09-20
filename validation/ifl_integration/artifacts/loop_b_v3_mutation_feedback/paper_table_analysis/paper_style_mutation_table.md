# Paper-style Mutation Score Table

Scores are three-seed means of `killed_mutants / all_generated_mutants`. The Markdown view renders ratios as percentages; the CSV stores ratios in `[0, 1]`.

| Method | vaccine_eligibility | loan_approval | surgery_risk | icu_admission | gpca_alarm | tcas_sir | Arithmetic mean |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Loop A Baseline | 11.11% | 0.00% | 0.00% | 0.00% | 55.56% | 22.22% | 14.81% |
| Random | 11.11% | 0.00% | 33.33% | 0.00% | 55.56% | 22.22% | 20.37% |
| Boundary | 22.22% | 11.11% | 33.33% | 100.00% | 66.67% | 22.22% | 42.59% |
| LLM one-shot | 66.67% | 55.56% | 100.00% | 100.00% | 77.78% | 22.22% | 70.37% |
| Mutation Feedback-only | 66.67% | 55.56% | 100.00% | 100.00% | 100.00% | 22.22% | 74.07% |
| Feedback + Execution Evidence | 66.67% | 44.44% | 100.00% | 100.00% | 100.00% | 22.22% | 72.22% |

## Provenance

- Source bundle hash: `03743ebda13734e4115a8c21211b1e6b2f3c2e60e51d6f4ce7fc5ad364f522cf`
- Manifest hash: `b1e17b2a2f14f591825d64a7d60052d02c7daeb5d82baecd40a85e0e067a5698`
- Tool commit: `cfae7edcf13339f0f033da23844695cd475f8057`

Method configuration hashes:

- `Loop A Baseline`: `57cf6c9870fc35de7d99981364e52aff4f3e4925e5ce853615daf75dce8c840c`
- `Random`: `11046486477ecd817555b707f1da2324bf08ca40a4bb5aeab8c2702392b5aceb`
- `Boundary`: `d0c57100772bb658595e9d4fc0104e09b1f280e95a44467e862211efd26d8c76`
- `LLM one-shot`: `05a92451f2042b44426df51bd22c650092005ea7d5cd15a5f584d00b7df7df25`
- `Mutation Feedback-only`: `3959de6cc4867086ae42f73043210ac266c286a0639294e783615cd82b169adc`
- `Feedback + Execution Evidence`: `b4404aa5f475f46c03a106b0b6bae878c2b13a9359fce4c85444ba8eda5b20d2`
