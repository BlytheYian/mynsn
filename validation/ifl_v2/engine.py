"""Independent finite-domain lab, not a replacement for production IFL.

Uses the repository AST parser read-only. Runtime tracing observes snapshots;
pure logical projection happens after execution and is explicitly derived.
Only trusted local fixtures may be executed: this is not a security sandbox.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import itertools
import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from ifl_mcdc.layer1.ast_parser import ASTParser


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def span(node):
    return [node.lineno, node.col_offset, node.end_lineno, node.end_col_offset]


SAFE_NODES = (ast.Expression, ast.Compare, ast.BoolOp, ast.UnaryOp, ast.BinOp,
              ast.Name, ast.Load, ast.Constant, ast.And, ast.Or, ast.Not,
              ast.USub, ast.UAdd, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod,
              ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq, ast.Call)


def pure_eval(expression, values):
    tree = ast.parse(expression, mode="eval")
    for node in ast.walk(tree):
        if not isinstance(node, SAFE_NODES):
            raise ValueError("unsupported logical projection")
        if isinstance(node, ast.Call):
            if not (isinstance(node.func, ast.Name) and node.func.id in ("len", "abs")
                    and len(node.args) == 1 and not node.keywords):
                raise ValueError("unsupported call")
    return eval(compile(tree, "<projection>", "eval"),
                {"__builtins__": {}, "len": len, "abs": abs}, values)


def plain(value):
    if value is None or type(value) in (bool, int, float, str):
        return True
    return type(value) in (list, tuple) and all(plain(v) for v in value)


class StepLimit(Exception):
    pass


def analyze(source):
    return ASTParser().parse_source(source)


def execute(source, inputs, decisions=(), entry="target", step_limit=2000):
    """Fresh globals per input; trace guard bounds trusted Python loops."""
    filename = "<ifl-v2-subject>"
    by_line = {}
    for decision in decisions:
        by_line.setdefault(decision.line_no, []).append(decision)
    snapshots, steps = [], 0

    def trace(frame, event, arg):
        nonlocal steps
        if frame.f_code.co_filename != filename:
            return None
        if event == "line":
            steps += 1
            if steps > step_limit:
                raise StepLimit()
            choices = by_line.get(frame.f_lineno, [])
            # Ambiguous same-line decisions need expression-level instrumentation.
            if len(choices) == 1:
                values = {k: copy.deepcopy(v) for k, v in frame.f_locals.items() if plain(v)}
                snapshots.append((choices[0], values))
        return trace

    namespace = {}
    previous_trace = sys.gettrace()
    try:
        sys.settrace(trace)
        exec(compile(source, filename, "exec"), namespace)
        value = namespace[entry](**copy.deepcopy(inputs))
        observation = dict(status="return", type=type(value).__name__, value=value)
    except StepLimit:
        observation = dict(status="step-limit")
    except Exception as exc:
        observation = dict(status="exception", type=type(exc).__name__, message=str(exc))
    finally:
        sys.settrace(previous_trace)

    events, counts = [], {}
    for decision, values in snapshots:
        counts[decision.node_id] = counts.get(decision.node_id, 0) + 1
        vector = []
        for condition in decision.condition_set.conditions:
            try:
                vector.append(bool(pure_eval(condition.expression, values)))
            except Exception:
                vector.append(None)
        try:
            result = bool(pure_eval(decision.expression_str, values))
        except Exception:
            result = None
        events.append(dict(decision=decision.node_id, invocation=counts[decision.node_id],
                           vector=vector, result=result, values=values, origin="derived"))
    # Round-trip gives frozen JSON observations; fixture outputs must be JSON values.
    return json.loads(json.dumps(dict(observation=observation, events=events, steps=steps)))


def valid_observation(observation, allowed_exceptions):
    return (observation["status"] == "return" or
            (observation["status"] == "exception" and observation["type"] in allowed_exceptions))


def killed(original, mutant, allowed_exceptions):
    a, b = original["observation"], mutant["observation"]
    return (valid_observation(a, allowed_exceptions) and
            valid_observation(b, allowed_exceptions) and a != b)


def domain_verdict(originals, results, allowed_exceptions):
    if not originals or len(originals) != len(results):
        return "unresolved"
    if any(killed(a, b, allowed_exceptions) for a, b in zip(originals, results)):
        return "non-equivalent"
    if any(not valid_observation(row["observation"], allowed_exceptions) for row in originals + results):
        return "unresolved"
    return "equivalent-in-domain"


def strict_pair(a, b, index):
    if a["decision"] != b["decision"] or a["result"] is None or b["result"] is None:
        return False
    va, vb = a["vector"], b["vector"]
    if len(va) != len(vb) or not 0 <= index < len(va) or None in va or None in vb:
        return False
    return (a["result"] != b["result"] and va[index] != vb[index] and
            all(x == y for j, (x, y) in enumerate(zip(va, vb)) if j != index))


def structural_suite(rows, decisions, seed):
    order = list(range(len(rows)))
    random.Random(seed).shuffle(order)
    suite, pairs, uncovered = set(), [], []
    for decision in decisions:
        events = [(i, j, event) for i in order for j, event in enumerate(rows[i]["events"])
                  if event["decision"] == decision.node_id]
        for ci, condition in enumerate(decision.condition_set.conditions):
            found = None
            for a, b in itertools.combinations(events, 2):
                if a[0] != b[0] and strict_pair(a[2], b[2], ci):
                    found = dict(condition=condition.cond_id, index=ci,
                                 a=[a[0], a[1]], b=[b[0], b[1]])
                    break
            if found:
                pairs.append(found)
                suite.update([found["a"][0], found["b"][0]])
            else:
                uncovered.append(condition.cond_id)
    return sorted(suite), pairs, uncovered


COMPARE_REPLACEMENTS = {
    ast.Gt: (ast.GtE, ast.LtE), ast.GtE: (ast.Gt, ast.Lt),
    ast.Lt: (ast.LtE, ast.GtE), ast.LtE: (ast.Lt, ast.Gt),
    ast.Eq: (ast.NotEq,), ast.NotEq: (ast.Eq,),
}


def mutants(source, decisions):
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    name_atoms = {tuple(span(c.ast_node)) for d in decisions for c in d.condition_set.conditions
                  if isinstance(c.ast_node, ast.Name)}
    sites = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in COMPARE_REPLACEMENTS:
            replacements = COMPARE_REPLACEMENTS[type(node.ops[0])]
        elif isinstance(node, ast.BoolOp):
            replacements = (ast.Or,) if isinstance(node.op, ast.And) else (ast.And,)
        elif isinstance(node, ast.Name) and tuple(span(node)) in name_atoms:
            replacements = (ast.Not,)
        else:
            continue
        parent = node
        owner = None
        while parent in parents:
            parent = parents[parent]
            if isinstance(parent, (ast.If, ast.While, ast.Assert, ast.IfExp)):
                if any(child is node for child in ast.walk(parent.test)):
                    owner = next((d.node_id for d in decisions
                                  if d.line_no == parent.lineno and d.expression_str == ast.unparse(parent.test)), None)
                break
        if owner:
            sites.append((node, replacements, owner))
    # Split groups before execution; same-site siblings remain together.
    keys = sorted({tuple(span(node)) for node, _, _ in sites}, key=lambda p: digest(list(p)))
    heldout = set(keys[::3]) if len(keys) > 1 else set()
    output = []
    for node, replacements, owner in sites:
        for replacement in replacements:
            mutant_tree = copy.deepcopy(tree)
            changed = next(n for n in ast.walk(mutant_tree)
                           if type(n) is type(node) and span(n) == span(node))
            if isinstance(changed, ast.Compare):
                changed.ops = [replacement()]
            elif isinstance(changed, ast.BoolOp):
                changed.op = replacement()
            else:
                wrapped = ast.copy_location(ast.UnaryOp(op=ast.Not(), operand=copy.deepcopy(changed)), changed)
                class ReplaceName(ast.NodeTransformer):
                    def visit_Name(self, item):
                        return wrapped if span(item) == span(changed) else item
                mutant_tree = ReplaceName().visit(mutant_tree)
                changed = wrapped
            altered = ast.unparse(changed)
            text = ast.unparse(ast.fix_missing_locations(mutant_tree))
            output.append(dict(id=f"M{len(output)+1}", site=span(node), decision=owner,
                               before=ast.unparse(node), after=altered,
                               operator=replacement.__name__, source=text,
                               source_hash=digest(text),
                               split="heldout" if tuple(span(node)) in heldout else "guidance"))
    return output


def input_domain(subject):
    keys = list(subject["domains"])
    return [dict(zip(keys, values)) for values in itertools.product(*(subject["domains"][k] for k in keys))]


def constants(source):
    return [n.value for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Constant) and type(n.value) in (int, float, str)]


def distance(value, literal):
    if type(value) in (int, float) and type(literal) in (int, float):
        return abs(value - literal)
    if type(value) is str and type(literal) is str:
        return 0 if value == literal else 1
    if isinstance(value, (str, list)) and type(literal) in (int, float):
        return abs(len(value) - literal)
    return float("inf")


def priority(inputs, literals, names=None):
    return min((distance(value, literal) for key, value in inputs.items()
                if names is None or key in names for literal in literals), default=float("inf"))


def augment(subject, domain, originals, baseline, guidance, method, seed, budget=8, additions=3):
    """No access to held-out outcomes or exhaustive answers. Cached on demand."""
    if any(m["split"] != "guidance" for m in guidance):
        raise ValueError("held-out must not enter generation")
    allowed = subject["exceptions"]
    cache, queries, accepted, suite = {}, [], [], list(baseline)

    def evaluate(mid, index):
        key = (mid, index)
        if key not in cache:
            cache[key] = execute(guidance[mid]["source"], domain[index])
        return killed(originals[index], cache[key], allowed)

    survivors = {mid for mid in range(len(guidance))
                 if not any(evaluate(mid, index) for index in baseline)}
    baseline_survivors = len(survivors)
    remaining = [i for i in range(len(domain)) if i not in suite]
    random.Random(seed).shuffle(remaining)
    literals = constants(subject["source"])
    while survivors and remaining and len(queries) < budget and len(accepted) < additions:
        if method == "boundary":
            index = min(remaining, key=lambda i: priority(domain[i], literals))
        elif method == "targeted":
            targets = [guidance[mid] for mid in sorted(survivors)]
            def score(i):
                return min(priority(domain[i], constants(target["before"]),
                                    {n.id for n in ast.walk(ast.parse(target["before"])) if isinstance(n, ast.Name)})
                           for target in targets)
            index = min(remaining, key=score)
        else:
            index = remaining[0]
        remaining.remove(index)
        found = [mid for mid in sorted(survivors) if evaluate(mid, index)]
        queries.append(dict(input_index=index, killed=[guidance[mid]["id"] for mid in found]))
        if found:
            suite.append(index)
            accepted.append(index)
            survivors.difference_update(found)
    if not survivors:
        stop = "guidance-complete"
    elif len(accepted) >= additions:
        stop = "suite-budget-exhausted"
    elif len(queries) >= budget:
        stop = "candidate-budget-exhausted"
    else:
        stop = "candidate-domain-exhausted"
    return dict(method=method, seed=seed, suite=suite, accepted=accepted, queries=queries,
                baseline_survivors=baseline_survivors, guidance_survivors=len(survivors),
                mutation_evaluations=len(cache), stop=stop, frozen_hash=digest(suite))


def diagnose(subject, mutant, inputs, original):
    """Partial RIPR. No fabricated infection when local evidence is unavailable.

    For a root decision mutation only, its evaluated Boolean result is a
    sound infection observation in these pure fixtures. Nested sites remain
    Unknown; line reach is deliberately not treated as subexpression reach.
    """
    mutant_run = execute(mutant["source"], inputs)
    related = [e for e in original["events"] if e["decision"] == mutant["decision"]]
    definition = next(d for d in analyze(subject["source"]) if d.node_id == mutant["decision"])
    reached = bool(related) if definition.expression_str == mutant["before"] else None
    infected = None
    if reached:
        results = []
        for event in related:
            try:
                results.append(bool(pure_eval(mutant["before"], event["values"])) !=
                               bool(pure_eval(mutant["after"], event["values"])))
            except Exception:
                pass
        if len(results) == len(related):
            infected = any(results)
    return dict(reach=reached, infect=infected,
                output_different=original["observation"] != mutant_run["observation"],
                assertion_killed=killed(original, mutant_run, subject["exceptions"]))
