"""Known-answer contracts plus read-only production defect reproductions."""
import copy
import unittest

from engine import (analyze, augment, diagnose, domain_verdict, execute, input_domain, killed,
                    mutants, pure_eval, strict_pair, structural_suite)


def event(vector, result):
    return dict(decision="D1", vector=vector, result=result)


class Contracts(unittest.TestCase):
    def test_known_and_pair_both_directions(self):
        a, b = event([False, True], False), event([True, True], True)
        self.assertTrue(strict_pair(a, b, 0))
        self.assertTrue(strict_pair(b, a, 0))
        self.assertFalse(strict_pair(a, b, 1))

    def test_missing_values_are_not_equal_evidence(self):
        self.assertFalse(strict_pair(event([False, None], False), event([True, None], True), 0))

    def test_two_changes_and_unchanged_decision_rejected(self):
        self.assertFalse(strict_pair(event([False, False], False), event([True, True], True), 0))
        self.assertFalse(strict_pair(event([False, True], True), event([True, True], True), 0))

    def test_pair_can_accept_two_new_inputs(self):
        source = "def target(x):\n    if x > 0:\n        return 1\n    return 0\n"
        ds = analyze(source)
        rows = [execute(source, dict(x=x), ds) for x in [-1, 1]]
        suite, pairs, gaps = structural_suite(rows, ds, 7)
        self.assertEqual(suite, [0, 1])
        self.assertEqual(len(pairs), 1)
        self.assertEqual(gaps, [])

    def test_short_circuit_side_effect_is_preserved(self):
        source = """def target(flag):
    seen = []
    def touch():
        seen.append(1)
        return True
    if flag or touch():
        return len(seen)
    return -1
"""
        result = execute(source, dict(flag=True), analyze(source))
        self.assertEqual(result["observation"]["value"], 0)
        self.assertEqual(result["events"][0]["vector"], [True, None])

    def test_guarded_division_remains_unknown(self):
        source = "def target(x):\n    if x != 0 and 10/x > 2:\n        return 1\n    return 0\n"
        result = execute(source, dict(x=0), analyze(source))
        self.assertEqual(result["observation"]["value"], 0)
        self.assertEqual(result["events"][0]["vector"], [False, None])

    def test_loop_events_not_overwritten(self):
        source = "def target(n):\n    i = 0\n    while i < n:\n        i += 1\n    return i\n"
        result = execute(source, dict(n=2), analyze(source))
        self.assertEqual([e["result"] for e in result["events"]], [True, True, False])
        self.assertEqual([e["invocation"] for e in result["events"]], [1, 2, 3])

    def test_unsupported_call_not_executed_by_projection(self):
        with self.assertRaises(ValueError):
            pure_eval("arbitrary(x)", dict(x=1))

    def test_ambiguous_same_line_is_not_claimed(self):
        source = "def target(a, b):\n    return 1 if a else 2 if b else 3\n"
        result = execute(source, dict(a=False, b=True), analyze(source))
        self.assertEqual(result["observation"]["value"], 2)
        self.assertEqual(result["events"], [])

    def test_state_reset_and_caller_input_unchanged(self):
        source = "seen = []\ndef target(items):\n    seen.append(1)\n    items.append(2)\n    return len(seen) + len(items)\n"
        inputs = dict(items=[1])
        a, b = execute(source, inputs), execute(source, inputs)
        self.assertEqual(a, b)
        self.assertEqual(inputs, dict(items=[1]))

    def test_type_only_oracle_misses_output_difference(self):
        a = execute("def target():\n    return 5\n", {})
        b = execute("def target():\n    return 10\n", {})
        self.assertTrue(killed(a, b, []))
        self.assertEqual(a["observation"]["type"], b["observation"]["type"])

    def test_runtime_errors_and_step_limits_not_kills(self):
        a = execute("def target():\n    return 5\n", {})
        b = execute("def target():\n    return 1/0\n", {})
        c = execute("def target():\n    while True:\n        pass\n", {}, step_limit=20)
        self.assertFalse(killed(a, b, []))
        self.assertFalse(killed(a, c, []))
        self.assertEqual(c["observation"]["status"], "step-limit")

    def test_zero_budget_is_not_unsat(self):
        s = dict(source="def target(x):\n    if x > 2:\n        return 1\n    return 0\n",
                 domains=dict(x=[1, 2, 3]), exceptions=[])
        ds = analyze(s["source"])
        domain = input_domain(s)
        rows = [execute(s["source"], x, ds) for x in domain]
        ms = mutants(s["source"], ds)
        result = augment(s, domain, rows, [0, 2], ms, "targeted", 7, budget=0)
        self.assertEqual(result["stop"], "candidate-budget-exhausted")
        self.assertGreater(result["guidance_survivors"], 0)
        self.assertEqual(result["accepted"], [])

    def test_masked_infection_then_propagation(self):
        s = dict(source="def target(x, expose):\n    if x > 2:\n        value = 10\n    else:\n        value = 5\n    if expose:\n        return value\n    return 0\n", exceptions=[])
        ds = analyze(s["source"])
        m = next(m for m in mutants(s["source"], ds) if m["before"] == "x > 2" and m["operator"] == "GtE")
        for expose in [False, True]:
            inputs = dict(x=2, expose=expose)
            evidence = diagnose(s, m, inputs, execute(s["source"], inputs, ds))
            self.assertTrue(evidence["reach"])
            self.assertTrue(evidence["infect"])
            self.assertEqual(evidence["output_different"], expose)
            self.assertEqual(evidence["assertion_killed"], expose)

    def test_mutation_groups_do_not_leak(self):
        source = "def target(x, y):\n    if x > 2 and y < 3:\n        return 1\n    return 0\n"
        groups = {}
        for m in mutants(source, analyze(source)):
            groups.setdefault(tuple(m["site"]), set()).add(m["split"])
        self.assertTrue(all(len(splits) == 1 for splits in groups.values()))
        self.assertEqual(set.union(*groups.values()), {"guidance", "heldout"})

    def test_heldout_rejected_at_generation_interface(self):
        source = "def target(x, y):\n    if x > 2 and y < 3:\n        return 1\n    return 0\n"
        with self.assertRaisesRegex(ValueError, "held-out"):
            augment({}, [], [], [], mutants(source, analyze(source)), "targeted", 7)

    def test_finite_domain_equivalence_needs_complete_valid_results(self):
        a = execute("def target():\n    return 1\n", {})
        b = execute("def target():\n    return 2\n", {})
        error = execute("def target():\n    return 1/0\n", {})
        self.assertEqual(domain_verdict([a], [a], []), "equivalent-in-domain")
        self.assertEqual(domain_verdict([a], [b], []), "non-equivalent")
        self.assertEqual(domain_verdict([a], [error], []), "unresolved")
        self.assertEqual(domain_verdict([a], [], []), "unresolved")
        self.assertEqual(domain_verdict([], [], []), "unresolved")


def production_reproductions():
    """Record actual failures, separately from passing lab contracts."""
    from ifl_mcdc.layer1 import probe_injector as pi
    from ifl_mcdc.layer1.coverage_engine import MCDCCoverageEngine
    from ifl_mcdc.models.probe_record import ProbeLog, ProbeRecord
    findings = []
    prefix = "from ifl_mcdc.layer1.probe_injector import _ifl_probe, _ifl_record_decision, _ifl_probe_ifexp\n"
    cases = [
        ("production_short_circuit", "def target(flag):\n    seen = []\n    def touch():\n        seen.append(1)\n        return True\n    if flag or touch():\n        return len(seen)\n    return -1\n", dict(flag=True)),
        ("production_while", "def target(n):\n    i = 0\n    while i < n:\n        i += 1\n    return i\n", dict(n=2)),
    ]
    for name, source, inputs in cases:
        original = execute(source, inputs)["observation"]
        injected = prefix + pi.ProbeInjector(analyze(source)).inject(source)
        actual = execute(injected, inputs, step_limit=100)["observation"]
        findings.append(dict(name=name, status="FAIL" if actual != original else "PASS",
                             expected=original, actual=actual))
    ds = analyze("def target(a, b):\n    if a and b:\n        return 1\n    return 0\n")
    log = ProbeLog(records=[ProbeRecord("a", "D1.c1", False, False),
                            ProbeRecord("b", "D1.c1", True, True)])
    matrix = MCDCCoverageEngine().build_matrix(ds[0].condition_set, log)
    findings.append(dict(name="production_missing_condition", expected=0.0,
                         actual=matrix.coverage_ratio,
                         status="FAIL" if matrix.coverage_ratio != 0 else "PASS"))
    previous_log = pi._GLOBAL_LOG
    previous_id = getattr(pi._CURRENT_TEST_ID, "value", None)
    try:
        pi._GLOBAL_LOG = ProbeLog()
        pi._CURRENT_TEST_ID.value = "loop"
        pi._ifl_probe("D1.c1", lambda: True)
        pi._ifl_record_decision("D1", True)
        pi._ifl_probe("D1.c1", lambda: False)
        pi._ifl_record_decision("D1", False)
        actual = [r.decision for r in pi._GLOBAL_LOG.records]
        findings.append(dict(name="production_event_overwrite", expected=[True, False], actual=actual,
                             status="FAIL" if actual != [True, False] else "PASS"))
    finally:
        pi._GLOBAL_LOG = previous_log
        if previous_id is None:
            del pi._CURRENT_TEST_ID.value
        else:
            pi._CURRENT_TEST_ID.value = previous_id
    return findings


if __name__ == "__main__":
    unittest.main()
