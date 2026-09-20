"""One real IFL run per process, using the existing offline MockLLMBackend."""
import contextlib
import dataclasses
import io
import json
import random
import sys
import traceback
from pathlib import Path

from adapter import ExperimentalIFL
from engine import input_domain
from ifl_mcdc.config import IFLConfig
from ifl_mcdc.layer3.llm_sampler import MockLLMBackend, OpenAIBackend


def main(request_path, output_path):
    request = json.loads(Path(request_path).read_text(encoding="utf-8"))
    subject, seed = request["subject"], request["seed"]
    random.seed(seed)
    candidates = input_domain(subject)
    random.Random(seed).shuffle(candidates)
    if request.get("backend") == "openai":
        import os
        backend = OpenAIBackend(request["model"], os.environ.get("OPENAI_API_KEY", ""), 0.0)
        backend_label = f"OpenAIBackend:{request['model']}"
    else:
        # Mock payloads come only from the domain, never mutant or coverage answers.
        backend = MockLLMBackend([json.dumps(candidates[i % len(candidates)]) for i in range(1000)])
        backend_label = "MockLLMBackend (not a real LLM)"
    config = IFLConfig(_env_file=None, func_name="target", func_signature=request["signature"],
                       domain_context="Offline IFL integration fixture", scenarios=[], fixture_name="",
                       domain_types=request["domain_types"], domain_bounds=request["domain_bounds"],
                       max_iterations=request.get("max_iterations", 12), min_initial_random=6, preceding_direction="none",
                       llm_retry_delay=0, smt_timeout_ms=1000, llm_api_key="", llm_provider="openai")
    runner = ExperimentalIFL(config, backend, subject)
    # Count calls without changing solver results or candidate logic.
    smt_calls = []
    original_synthesize = runner.smt.synthesize
    def counted_synthesize(*args, **kwargs):
        call = dict(decision=args[0].node_id, condition=args[1].condition_id)
        smt_calls.append(call)
        try:
            result = original_synthesize(*args, **kwargs)
            call["satisfiable"] = result.satisfiable
            return result
        except Exception as exc:
            call["error"] = f"{type(exc).__name__}: {exc}"
            raise
    runner.smt.synthesize = counted_synthesize
    output, log = {}, io.StringIO()
    try:
        with contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            result = runner.run(request["source_path"])
        output.update(status="completed", result=dataclasses.asdict(result))
    except Exception as exc:
        output.update(status="error", error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
    output.update(subject=subject["name"], seed=seed, backend=backend_label,
                  mock_calls=getattr(backend, "_index", None), smt_calls=smt_calls, executions=runner.executions,
                  sampler_log=runner.sampler.token_log, log=log.getvalue())
    Path(output_path).write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main(*sys.argv[1:])
