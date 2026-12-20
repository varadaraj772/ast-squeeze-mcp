from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

_BENCH_PATH = Path(__file__).resolve().parents[1] / "benchmarks" / "run_agentic_bench.py"
_spec = importlib.util.spec_from_file_location("run_agentic_bench", _BENCH_PATH)
assert _spec is not None and _spec.loader is not None
bench: Any = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = bench
_spec.loader.exec_module(bench)

AgentTask = bench.AgentTask
_bootstrap_mean_ci = bench._bootstrap_mean_ci
_mcnemar_exact_p = bench._mcnemar_exact_p
_parse_arms = bench._parse_arms
aggregate_runs = bench.aggregate_runs
build_prompt = bench.build_prompt
parse_predicted_files = bench.parse_predicted_files
parse_run_output = bench.parse_run_output
score_prediction = bench.score_prediction
summarize_tasks = bench.summarize_tasks


def _task(query: str = "find it", gold: str = "doc_0002.py") -> AgentTask:
    return AgentTask(
        task_id="t1",
        dataset="core_bench_l2",
        source="repo/a",
        query_id="q1",
        query=query,
        corpus_docs={},
        gold_files=frozenset({gold}),
        detail="",
    )


def test_prompt_parity_for_organic_arm_and_guided_override():
    task = _task()
    baseline = build_prompt(task, "baseline")
    organic = build_prompt(task, "ast_squeeze_organic")
    guided = build_prompt(task, "ast_squeeze_guided")
    assert baseline == organic
    assert "ast-squeeze" not in organic.lower()
    assert "Load the ast-squeeze skill" in guided
    assert guided != organic


def test_parse_predicted_files_and_score_prediction():
    answer = 'Here you go: {"files": ["doc_0002.py", "doc_0001.py", "doc_0002.py"]}'
    assert parse_predicted_files(answer) == ["doc_0002.py", "doc_0001.py"]
    fallback = parse_predicted_files("The answer is doc_0003.py")
    assert fallback == ["doc_0003.py"]

    metrics = score_prediction(
        ["doc_0001.py", "doc_0002.py", "doc_0003.py"],
        frozenset({"doc_0001.py", "doc_0003.py"}),
    )
    assert metrics == {
        "hit_at_1": 1.0,
        "hit_at_5": 1.0,
        "recall_at_5": 1.0,
        "mrr_at_5": 1.0,
    }
    miss = score_prediction(["doc_0009.py"], frozenset({"doc_0001.py"}))
    assert miss["hit_at_1"] == 0.0
    assert miss["hit_at_5"] == 0.0


def test_parse_run_output_records_tool_output_and_errors():
    events = [
        {
            "sessionID": "ses_test",
            "type": "step_finish",
            "part": {
                "tokens": {
                    "input": 10,
                    "output": 2,
                    "reasoning": 1,
                    "cache": {"read": 100, "write": 5},
                },
                "cost": 0.0,
            },
        },
        {
            "sessionID": "ses_test",
            "type": "tool_use",
            "part": {
                "tool": "execute",
                "state": {
                    "status": "completed",
                    "input": {"code": 'return tools["ast-squeeze"].search_symbols({})'},
                    "output": "x" * 200,
                },
            },
        },
        {
            "sessionID": "ses_test",
            "type": "tool_use",
            "part": {
                "tool": "shell",
                "state": {"status": "error", "input": {"command": "bad"}, "output": "boom"},
            },
        },
        {
            "sessionID": "ses_test",
            "type": "text",
            "part": {"messageID": "m1", "text": '{"files": ["doc_0002.py"]}'},
        },
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    result = parse_run_output(
        stdout,
        "",
        returncode=0,
        timed_out=False,
        elapsed_sec=1.5,
        gold_files=frozenset({"doc_0002.py"}),
    )
    assert result["tokens"]["input"] == 10
    assert result["tokens"]["cache_read"] == 100
    assert result["tokens"]["cache_write"] == 5
    assert result["tokens"]["total"] == 118
    assert result["tool_calls"] == 2
    assert result["tool_output_tokens"] > 0
    assert result["tool_output_by_tool"]["execute"] > 0
    assert result["tool_errors"] == 1
    assert result["ast_squeeze_calls"] == 1
    assert result["ast_squeeze_tools"] == {"search_symbols": 1}
    assert result["skill_loaded"] is False
    assert result["metrics"]["hit_at_1"] == 1.0


def test_parse_run_output_detects_quota_error():
    event = {
        "sessionID": "ses_quota",
        "type": "error",
        "error": {
            "type": "provider.quota",
            "status": 429,
            "message": "OpenCode Go usage limit reached (5-hour, resets in 5m).",
        },
    }
    result = parse_run_output(
        json.dumps(event),
        "",
        returncode=1,
        timed_out=False,
        elapsed_sec=0.2,
        gold_files=frozenset({"doc_0001.py"}),
    )
    assert result["quota_error"] is True
    assert "usage limit" in (result["error"] or "")
    assert result["tokens"]["total"] == 0


def test_bootstrap_and_mcnemar_helpers():
    constant = _bootstrap_mean_ci([1.0, 1.0], seed=1, draws=200)
    assert constant == [1.0, 1.0]
    assert _bootstrap_mean_ci([], seed=1, draws=200) is None
    varied = _bootstrap_mean_ci([0.0, 1.0, 1.0, 1.0], seed=1, draws=1000)
    assert varied is not None
    assert 0.0 <= varied[0] <= varied[1] <= 1.0
    assert _mcnemar_exact_p([1.0, 1.0], [1.0, 1.0]) == 1.0
    assert _mcnemar_exact_p([0.0, 0.0], [1.0, 1.0]) == 0.5


def _run(
    *,
    hit5: float,
    tokens: int,
    tools: int,
    ast_calls: int = 0,
    output_tokens: int = 50,
    elapsed: float = 5.0,
    skill: bool = False,
) -> dict:
    return {
        "metrics": {
            "hit_at_1": hit5,
            "hit_at_5": hit5,
            "recall_at_5": hit5,
            "mrr_at_5": hit5,
        },
        "tokens": {
            "input": tokens // 2,
            "cache_read": tokens // 2,
            "cache_write": 0,
            "output": 0,
            "reasoning": 0,
            "total": tokens,
            "steps": 1,
        },
        "tool_calls": tools,
        "ast_squeeze_calls": ast_calls,
        "tool_output_tokens": output_tokens,
        "tool_output_by_tool": {"execute": output_tokens},
        "tool_errors": 0,
        "elapsed_sec": elapsed,
        "cost": 0.0,
        "skill_loaded": skill,
        "error": None,
    }


def test_summarize_tasks_tracks_deltas_ratios_and_confidence_intervals():
    rows = []
    specs = [
        ("repo/a", "core_bench_l2", "t1", 1.0, 1.0, 100, 200, 5, 3),
        ("repo/a", "core_bench_l2", "t2", 0.0, 1.0, 100, 150, 4, 2),
        ("repo/b", "core_bench_l2", "t3", 1.0, 1.0, 200, 200, 6, 4),
    ]
    for source, dataset, task_id, base_hit, ast_hit, base_tok, ast_tok, bt, at in specs:
        baseline = aggregate_runs([_run(hit5=base_hit, tokens=base_tok, tools=bt)])
        organic = aggregate_runs(
            [_run(hit5=ast_hit, tokens=ast_tok, tools=at, ast_calls=2, skill=True)]
        )
        rows.append(
            {
                "task_id": task_id,
                "dataset": dataset,
                "source": source,
                "arms": {"baseline": baseline, "ast_squeeze_organic": organic},
            }
        )

    summary = summarize_tasks(
        rows,
        ["baseline", "ast_squeeze_organic"],
        repeats=1,
        seed=7,
        draws=200,
    )
    assert summary["schema_version"] == 2
    assert summary["primary_arm"] == "ast_squeeze_organic"
    overall = summary["arms"]["ast_squeeze_organic"]["overall"]
    assert overall["tool_output_tokens_total"] == 150
    comp = summary["comparisons"]["ast_squeeze_organic"]["overall"]
    assert comp["metrics"]["hit_at_5"]["delta"] == 0.3333
    assert comp["metrics"]["hit_at_5"]["ci95"] is not None
    assert comp["metrics"]["hit_at_5"]["mcnemar_exact_p"] is not None
    assert comp["tokens"]["baseline_total"] == 400
    assert comp["tokens"]["arm_total"] == 550
    assert comp["tokens"]["token_reduction_pct"] == -37.5
    assert comp["tokens"]["geomean_ratio_ci95"] is not None


def test_parse_arms_validation():
    assert _parse_arms("baseline,ast_squeeze_organic") == [
        "baseline",
        "ast_squeeze_organic",
    ]
    try:
        _parse_arms("ast_squeeze_organic")
    except RuntimeError as exc:
        assert "baseline" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected missing baseline error")
