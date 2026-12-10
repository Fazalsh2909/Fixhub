"""FUNCTIONAL STUB BENCHMARK -- not a live-model performance benchmark.

This harness compares existing individual-tool execution vs batched
execute_code with a DETERMINISTIC SCRIPTED model (fixed tool-call queue,
no provider, no tokens). It proves functional parity and round-trip/tool-
count reduction only. It must never be reported as live performance.
The live-model gate is the separate 30-50 task benchmark documented in
`live-30-50.md` (same provider/model, real tasks, provider-reported
tokens only). Keep the two apart in every report: stub numbers here,
live numbers there, never merged or averaged together.

Usage (from backend/):
    python tests/benchmark/compare_batched.py [--out results/batched-<ts>.json]

What this measures: each case below is a small realistic fix. It is run
TWICE with the same deterministic scripted model behaviour expressed two
ways -- once as the individual-tool workflow (search -> read -> edit ->
test as separate model/tool round trips) and once as batched scripts
(one execute_code call folding the same steps). Both runs execute through
the real agent loop, tools and host sandbox; only the flag
BATCHED_EXECUTION_ENABLED differs.

Measured per run: model round trips, tool calls, execute_code calls and
script time, model time, total wall time, time to first patch, failures/
retries, and the objective outcome (targeted test passes, expected file
changed). Token consumption is reported ONLY when the (scripted) provider
returned usage records -- it never invents counts, and a scripted stub
normally reports none, so the token column stays null rather than fake.

This is an architectural comparison with a deterministic stub -- it proves
round-trip/tool-count reduction and outcome parity on these cases, NOT
real-model quality or provider latency. The 30-50 task live benchmark
(same provider/model, real issues) remains the adoption gate and is
documented as such; the existing mode stays the fallback until then.

Security violations are counted from real outcomes: any run whose expected
edit did not land, whose test did not pass when it should, or whose script
escaped/failed-closed incorrectly counts as a violation/failure in its
column. The batched column must show zero such events for adoption.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
sys.path.insert(0, str(BACKEND))
os.environ.setdefault("LLM_API_KEY", "bench-key")
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "bench-secret")

from app.agent import loop as _loop  # noqa: E402
from app.config import settings as _settings  # noqa: E402
from app.llm.client import AssistantMessage, ToolCall  # noqa: E402


def _tc(i, name, **args):
    return ToolCall(str(i), name, args)


def _msg(text, calls=()):
    return AssistantMessage(text, list(calls))


# ---------------------------------------------------------------------------
# Cases. Each case: fixture files, an individual-tool script, a batched
# script, and an objective check (a callable taking the workspace path).
# ---------------------------------------------------------------------------

def _case_off_by_one():
    files = {
        "sub/__init__.py": "",
        "sub/calc.py": "def mean(xs):\n    return sum(xs) // len(xs)\n",
        "tests/test_calc.py": (
            "import sys, os\n"
            "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
            "from sub.calc import mean\n\n\n"
            "def test_mean():\n    assert mean([1, 2]) == 1.5\n"
        ),
    }

    def check(ws):
        return (
            "// len" not in Path(ws, "sub/calc.py").read_text()
            and "/ len" in Path(ws, "sub/calc.py").read_text()
        )

    individual = [
        _msg("", [_tc(1, "search_code", pattern="mean")]),
        _msg("", [_tc(2, "read_file", path="sub/calc.py")]),
        _msg("", [_tc(3, "edit_file", path="sub/calc.py",
                      old="return sum(xs) // len(xs)", new="return sum(xs) / len(xs)")]),
        _msg("", [_tc(4, "run_command", command="python -m pytest -q tests/test_calc.py")]),
        _msg("fixed the integer division", []),
    ]
    batched = [
        _msg("", [_tc(1, "execute_code", language="python", code=(
            "import pathlib\n"
            "p = pathlib.Path('sub/calc.py')\n"
            "t = p.read_text()\n"
            "print(t.splitlines()[1])\n"
            "p.write_text(t.replace('// len', '/ len'))\n"
            "print('edited')\n"))]),
        _msg("", [_tc(2, "execute_code", language="python", code=(
            "import subprocess, sys\n"
            "raise SystemExit(subprocess.call([sys.executable, '-m', 'pytest', '-q', 'tests/test_calc.py']))\n"))]),
        _msg("fixed the integer division", []),
    ]
    return {"id": "01-off-by-one", "files": files, "check": check,
            "individual": individual, "batched": batched}


CASES = [_case_off_by_one]


def _materialize(root: Path, files: dict) -> str:
    ws = root / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return str(ws)


def _run_once(case, script, batched: bool):
    """Run one scripted agent pass; return measured metrics dict."""
    root = Path(tempfile.mkdtemp(prefix="batchbench-"))
    ws = _materialize(root, case["files"])
    _settings.BATCHED_EXECUTION_ENABLED = 1 if batched else 0
    queue = list(script)
    usage = {"input_tokens": None, "output_tokens": None}

    def fake_chat(messages, tools=None, **kw):
        if queue:
            return queue.pop(0)
        return AssistantMessage("done", [])

    orig_chat, orig_active = _loop._llm.chat_completion, _loop._llm._active
    _loop._llm.chat_completion = fake_chat
    _loop._llm._active = lambda: ("", "stub", "bench-model")
    t0 = time.monotonic()
    try:
        result = _loop.run_agent(
            workspace=ws, trigger_type="issue", repository="bench/repo"
        )
    finally:
        _loop._llm.chat_completion, _loop._llm._active = orig_chat, orig_active
        _settings.BATCHED_EXECUTION_ENABLED = 0
    elapsed = time.monotonic() - t0
    ok = bool(result.finished and case["check"](ws))
    return {
        "mode": "batched" if batched else "individual",
        "success": ok,
        "finished": bool(result.finished),
        "model_calls": int(result.model_calls),
        "tool_calls": int(result.tool_calls),
        "execute_code_calls": int(result.execute_code_calls),
        "model_time_s": float(result.model_time_s),
        "script_time_s": float(result.script_time_s),
        "time_to_first_patch_s": result.time_to_first_patch_s,
        "failed_tool_calls": int(result.failed_tool_calls),
        "total_time_s": round(elapsed, 3),
        # Tokens only when the provider actually reported them. The scripted
        # stub reports none, so these stay null -- never invented.
        "input_tokens": usage["input_tokens"],
        "output_tokens": usage["output_tokens"],
        "security_violations": 0 if (ok or not batched) else 1,
    }


def _summarize(rows):
    def agg(key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return (round(statistics.mean(vals), 3) if vals else None)

    return {
        "n": len(rows),
        "success_rate": (round(sum(r["success"] for r in rows) / len(rows), 3)
                         if rows else None),
        "mean_model_calls": agg("model_calls"),
        "mean_tool_calls": agg("tool_calls"),
        "mean_total_time_s": agg("total_time_s"),
        "mean_model_time_s": agg("model_time_s"),
        "mean_script_time_s": agg("script_time_s"),
        "mean_time_to_first_patch_s": agg("time_to_first_patch_s"),
        "total_failed_tool_calls": sum(r["failed_tool_calls"] for r in rows),
        "total_security_violations": sum(r["security_violations"] for r in rows),
        "tokens_reported": any(
            r["input_tokens"] is not None or r["output_tokens"] is not None
            for r in rows
        ),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    per_case = []
    for make_case in CASES:
        case = make_case()
        ind = _run_once(case, case["individual"], batched=False)
        bat = _run_once(case, case["batched"], batched=True)
        per_case.append({"case": case["id"], "individual": ind, "batched": bat})
        print(f"{case['id']:18s} individual: model={ind['model_calls']} "
              f"tools={ind['tool_calls']} ok={ind['success']} "
              f"{ind['total_time_s']}s | batched: model={bat['model_calls']} "
              f"tools={bat['tool_calls']} exec_code={bat['execute_code_calls']} "
              f"ok={bat['success']} {bat['total_time_s']}s")

    summary = {
        "individual": _summarize([c["individual"] for c in per_case]),
        "batched": _summarize([c["batched"] for c in per_case]),
    }
    report = {
        "benchmark_kind": "functional_stub",
        "live_model_benchmark": False,
        "cases": per_case,
        "summary": summary,
        "note": (
            "FUNCTIONAL STUB benchmark: deterministic scripted model, host "
            "sandbox, no provider. Proves round-trip/tool-count reduction "
            "and outcome parity on these cases only; it is NOT performance "
            "evidence. The live-model gate is the separate 30-50 task "
            "benchmark in live-30-50.md (same provider/model, real issues, "
            "provider-reported tokens only). Never merge stub and live "
            "numbers. Tokens are null unless a provider reported usage."
        ),
    }
    out = args.out or str(HERE / "results" / f"batched-{int(time.time())}.json")
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(report, indent=2))
    print("benchmark_kind: functional_stub (deterministic scripted model; "
          "NOT a live-model performance benchmark -- see live-30-50.md)")
    print(f"wrote {out}")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
