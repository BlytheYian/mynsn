# Loop B Design Audit

## Decision: NARROW_SCOPE

The unchanged Loop B passes the controlled numeric-boundary end-to-end audit. Claims must be limited to supported AST mutations with surviving guidance targets; general string/API compensation is not established.

## Actual stage contracts

| Stage | File:line / function | Input | Output |
|---|---|---|---|
| Mutant Registry | ifl_mcdc/layer2/mutation_loop.py:29 / build_mutants | source: str; limit: int | list[Mutant] |
| Registry split | ifl_mcdc/layer2/mutant_registry.py:35 / split_mutants | source: str; mutants: list[Mutant]; guidance_count, heldout_count, seed: int | tuple[list[Mutant],list[Mutant],MutantSplitManifest] |
| Baseline Challenge | ifl_mcdc/orchestrator.py:1300 / IFLOrchestrator._run_loop_b / differs / outcome | original_module, mutant_module: ModuleType; public baseline: list[dict[str,object]] | baseline_killed: bool; observation: tuple[str,str,str] |
| Survivor Profiler | ifl_mcdc/orchestrator.py:1341 / IFLOrchestrator._run_loop_b inline if not baseline_killed | Mutant; baseline_killed: bool | conditional execution of survivor branch |
| MutationTarget | ifl_mcdc/orchestrator.py:1342 / IFLOrchestrator._run_loop_b nearest decision | Mutant.line_no: int; decisions: list[DecisionNode] | target_decision: DecisionNode; mutant.boundary_case: dict|None |
| Candidate Planner | ifl_mcdc/layer2/candidate_planner.py:11 / CandidatePlanner.guidance_candidates | baseline: list[dict]; boundary: dict|None; budget: int; generate: Callable[[],dict] | list[tuple[dict,strategy str]] |
| Targeted Generator | ifl_mcdc/layer2/candidate_planner.py:32 / CandidatePlanner.mutation_targeted_cases | template: dict; boundary: dict | list[dict] |
| Fallback Generator | ifl_mcdc/orchestrator.py:1825 / IFLOrchestrator._generate_random_test / _random_value | DecisionNode; domain_types: dict; bounds/values: dict|None | dict[str,object] |
| Domain / execution | ifl_mcdc/orchestrator.py:1396 / IFLOrchestrator._run_loop_b candidate loop | candidate: dict; DomainValidator; original and mutant modules | valid: bool; original/replay: tuple[str,str,str]; mutant_result: tuple|None |
| Predicate sensitivity | ifl_mcdc/orchestrator.py:1305 / IFLOrchestrator._run_loop_b.predicate_sensitive | Mutant expressions; candidate: dict | bool |
| Evidence Gate | ifl_mcdc/layer2/evidence_gate.py:29 / EvidenceGate.evaluate_candidate | domain/stability/duplicate flags; observation tuples; optional mutant, structural and oracle flags | EvidenceVerdict(accepted:bool,evidence_type:str,reason:str) |
| Regression Assertion | ifl_mcdc/orchestrator.py:1516 / IFLOrchestrator._run_loop_b regression assertion record | stable return original != mutant; OUTPUT_DIFFERENT followed by regression verdict | dict(test_case,expected_status,expected_value_repr,expected_exception_type,mutant_id,replay verdicts) |
| Enhanced Suite | ifl_mcdc/evaluation.py:49 / OracleConfirmedSuiteMerger.merge / _merge_suite | baseline and oracle_accepted: list[dict] | list[dict] |
| Suite hash | ifl_mcdc/evaluation.py:14 / suite_hash | suite: list[dict] | SHA-256 str |

## youtube-dl-7 and httpie-3

| Pair | Guidance | Valid | Baseline killed | Survived | Mapped | Supported | Planner calls |
|---|---:|---:|---:|---:|---:|---:|---:|
| youtube-dl-7 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| httpie-3 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |

These counts follow from running the actual registry and split on the actual pilot surrogate source, not from rerunning historical buggy targets. Empty guidance makes downstream counts zero for every seed. Valid here means compile-valid; the implementation has no independent runtime-validity or supported-survivor classification. Zero supported survivors does not mean a support checker rejected any mutant.

youtube-dl7.py contains only startswith calls: registry does not mutate calls. httpie3.py contains `is None` and startswith: Is is absent from _COMPARE_SWAPS. Registry therefore builds no mutants before Planner. Black-17 prior telemetry recorded its sole guidance mutant already killed by baseline; no new execution of that pair was made.

## Mapping and generator semantics

`min(decisions, key=abs(decision.line_no-mutant.line_no))` is positional mapping only. There is no separate MutationTarget or SurvivorProfiler type, no semantic path/obligation relation or explicit supported-survivor check. Registry scans the whole supplied AST, not a guaranteed callable slice.

`predicate_xor_targeted` is a label for constant and +/-1 boundary enumeration. The generator does not solve Input Domain AND Path Constraint AND XOR. Predicate sensitivity is checked later by eval, with exceptions collapsed to False. Telemetry reached currently means mutant execution attempted, not observed mutation-location reachability.

## Controlled synthetic result

Source: `classify(x)` returns low for x<10 and high otherwise; mutant uses x<=10. Baseline x=9,11 leaves mutant alive. Existing _run_loop_b accepts x=10. The generated oracle record contains expected high; the audit renders and executes `assert classify(10) == 'high'` against fresh original and mutant namespaces: PASS / FAIL. This executable rendering is an audit replay harness, not proof the core exports arbitrary pytest assertions.

- Baseline hash: `46edb4a35c8b1f36d9d6d2b21d6b61e6414a7e09c11322912b0ab58db9e2e266`
- Enhanced hash: `4b1bc758415406b63dc31b1bcdb57f04cd90111990017d5d8b87d32aa9b47945`
- Candidate executions: 1; accepted tests: 1; suite size: 2 -> 3.
- No historical buggy output, Docker, real-pair generation or formal pilot was used.

## Preconditions
- Callable parses and loads with nonempty DecisionNodes; surrogate scope explicitly stated.
- At least one supported, loadable guidance mutant survives a fixed-return baseline challenge.
- Domain has a deterministic legal distinguishing witness; runtime can execute original/mutant consistently.
- Planner budget >0 and execution/accepted/no-progress gates permit evaluation.
- Current input-only identity permits witness (nonduplicate); original returns normally.

## Success contract
- At least one previously surviving guidance mutant has a domain-valid deterministic witness.
- Original replay equals frozen expected observation; mutant violates that assertion.
- Witness is accepted into oracle suite, not merely structural/differential view.
- Baseline remains contained; enhanced gains evidence; hash differs.
- Only original and guidance data enter generation; historical buggy version is absent.

## Failure taxonomy
- NO_SUPPORTED_MUTANTS: No AST operators supported by registry
- EMPTY_GUIDANCE: Split or configured count leaves no guidance
- NO_SURVIVORS: Baseline already differentiates all guidance
- INVALID_MUTANT_RUNTIME: Load/execution failure; no explicit invalid-mutant filter currently
- MAPPING_UNSUPPORTED: Nearest-line mapping lacks semantic support; empty decisions raises
- NO_CANDIDATES: Nonpositive planner budget; empty baseline alone falls back to random
- BUDGET_STOP: Candidate, accepted-suite or no-progress limit
- DOMAIN_INVALID: Domain gate fails
- FIXED_INVALID: Original exception/timeout
- NONDETERMINISTIC: Original replay differs
- DUPLICATE_INPUT: Input-only identity rejects
- NO_INFECTION: Predicate XOR false or evaluation failed
- NO_PROPAGATION: No observable difference
- NO_ASSERTION: Difference not replay-confirmed as oracle
- STRUCTURAL_ONLY: Accepted structural evidence does not enter oracle suite
- MERGER_NO_DELTA: Dedup prevents change
- HASH_ORACLE_BLIND: Oracle-only change excluded by current core hash

## Empty / None / silent paths

See silent_exit_paths.json for all identified paths within the scoped pipeline, including no registry targets, empty split, killed targets, planner budget zero, unavailable boundary, evaluation/gate rejection, structural-only acceptance, and merger deduplication. Unexpected parse/load exceptions raise; they must not be mislabeled silent skips.

## Limits and audit cautions

1. Baseline killed is stable-output differentiation only on the initial challenge; no independent specification oracle or full invalid/equivalent mutant handling.
2. String-only domain config defaults to medical rules and missing fields are skipped; domain validity is not a grammar proof. This is a secondary issue, not the cause of an empty registry.
3. Current core suite hash and duplicate identity exclude separate Oracle content and target evidence; synthetic passes because input x=10 is new.
4. Candidate telemetry misses output-frontier candidates and leaves pre-generated, unevaluated candidates pending; its funnel is not a complete lifecycle proof.
5. Loop B operates on surrogate modules; real target containers are used later by pilot freeze/replay. The synthetic result is not a real-project integration claim.

## Frozen baseline preservation

All pilot-v1.3 files were hashed before and after the synthetic audit and matched. No method implementation, Planner, Gate, Oracle, frozen manifest or pilot artifacts were modified.
