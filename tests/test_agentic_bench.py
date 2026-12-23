from __future__ import annotations

import contextlib
import gzip
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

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
    repeat: int = 0,
    status: str = "completed",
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
        "error": None if status == "completed" else "synthetic error",
        "status": status,
        "repeat": repeat,
        "task_completed": status == "completed",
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


def test_workspace_treatment_exposes_direct_tools_and_blocks_skill_reload(
    tmp_path: Path, monkeypatch
):
    captured: list[Any] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        captured.append(cmd)
        return bench.subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(bench.subprocess, "run", fake_run)
    task = _task()
    task.corpus_docs = {"doc_0001.py": "def sample():\n    return 1\n"}
    root = tmp_path / "treatment"
    repo, _db, setup = bench._write_workspace(
        root,
        task,
        "ast_squeeze_organic",
        run_label="r0",
        model="fake/free-model",
        mcp_bin=Path("/fake/ast-squeeze-mcp"),
        skill_text="<skill>",
    )
    config = json.loads((repo / "opencode.json").read_text(encoding="utf-8"))
    server = config["mcp"]["servers"]["ast-squeeze"]
    assert server["codemode"] is False
    assert {"action": "skill", "resource": "ast-squeeze", "effect": "deny"} in config[
        "permissions"
    ]
    assert config["instructions"] == [".opencode/ast-squeeze.md"]
    instructions = (repo / ".opencode" / "ast-squeeze.md").read_text(encoding="utf-8")
    assert "Do not call the skill tool" in instructions
    assert "Do not call `search()`" in instructions
    assert "concise response format" in instructions
    assert (repo / ".opencode/skills/ast-squeeze/SKILL.md").read_text(
        encoding="utf-8"
    ) == "<skill>"
    assert captured and str(root) in str(captured[-1])

    baseline_repo, _, _ = bench._write_workspace(
        tmp_path / "baseline",
        task,
        "baseline",
        run_label="r0",
        model="fake/free-model",
        mcp_bin=Path("/fake/ast-squeeze-mcp"),
        skill_text="<skill>",
    )
    baseline_config = json.loads(
        (baseline_repo / "opencode.json").read_text(encoding="utf-8")
    )
    assert "ast-squeeze" not in baseline_config["mcp"]["servers"]
    assert all(
        not (rule.get("action") == "skill" and rule.get("resource") == "ast-squeeze")
        for rule in baseline_config["permissions"]
    )
    assert "instructions" not in baseline_config


def test_parse_run_output_tracks_status_native_tools_durations_and_detailed_usage():
    events = [
        {
            "sessionID": "ses_native",
            "type": "step_finish",
            "part": {
                "tokens": {
                    "input": 10,
                    "output": 2,
                    "reasoning": 1,
                    "cache": {"read": 5, "write": 0},
                },
                "cost": 0.0,
            },
        },
        {
            "sessionID": "ses_native",
            "type": "tool_use",
            "part": {
                "tool": "ast-squeeze_search_symbols",
                "state": {
                    "status": "completed",
                    "input": {
                        "query": "parse",
                        "response_format": "detailed",
                    },
                    "output": "x" * 50,
                    "time": {"start": 1000, "end": 1125},
                },
            },
        },
        {
            "sessionID": "ses_native",
            "type": "text",
            "part": {"messageID": "m1", "text": '{"files": ["doc_0002.py"]}'},
        },
    ]
    result = parse_run_output(
        "\n".join(json.dumps(event) for event in events),
        "",
        returncode=0,
        timed_out=False,
        elapsed_sec=1.0,
        gold_files=frozenset({"doc_0002.py"}),
    )
    assert result["status"] == "completed"
    assert result["error_type"] is None
    assert result["answer_parse_mode"] == "json"
    assert result["answer_parsed"] is True
    assert result["task_completed"] is True
    assert result["ast_squeeze_calls"] == 1
    assert result["ast_squeeze_tools"] == {"search_symbols": 1}
    assert result["detailed_response_calls"] == 1
    assert result["tool_output_chars"] == 50
    assert result["tool_duration_ms_total"] == 125.0
    assert result["tool_events"][0]["duration_ms"] == 125.0
    assert result["tool_events"][0]["output_chars"] == 50

    timeout = parse_run_output(
        "",
        "killed",
        returncode=-9,
        timed_out=True,
        elapsed_sec=2.0,
        gold_files=frozenset({"doc_0002.py"}),
    )
    assert timeout["status"] == "timeout"
    assert timeout["error_type"] == "timeout"
    assert timeout["task_completed"] is False


def test_parse_run_output_captures_available_identifiers_and_timestamps():
    events = [
        {
            "type": "step_start",
            "timestamp": 1000,
            "sessionID": "ses_ids",
            "part": {
                "id": "prt_start",
                "messageID": "msg_1",
                "sessionID": "ses_ids",
            },
        },
        {
            "type": "tool_use",
            "timestamp": 1100,
            "sessionID": "ses_ids",
            "part": {
                "id": "call_1",
                "partID": "prt_tool",
                "messageID": "msg_1",
                "tool": "ast-squeeze_search_symbols",
                "state": {
                    "status": "completed",
                    "input": {"query": "parse"},
                    "output": "ok",
                },
            },
        },
        {
            "type": "step_finish",
            "timestamp": 1250,
            "sessionID": "ses_ids",
            "providerID": "provider-alias",
            "modelID": "model-alias",
            "variant": "high",
            "requestID": "req_123",
            "part": {
                "id": "prt_finish",
                "messageID": "msg_1",
                "reason": "tool-calls",
                "tokens": {"input": 1, "output": 1, "reasoning": 0},
                "cost": 0.0,
            },
        },
        {
            "type": "text",
            "timestamp": 2000,
            "sessionID": "ses_ids",
            "part": {
                "id": "prt_text",
                "messageID": "msg_2",
                "text": '{"files": ["doc_0002.py"]}',
            },
        },
    ]
    result = parse_run_output(
        "\n".join(json.dumps(event) for event in events),
        "",
        returncode=0,
        timed_out=False,
        elapsed_sec=1.0,
        gold_files=frozenset({"doc_0002.py"}),
    )
    assert result["session_id"] == "ses_ids"
    assert result["session_ids"] == ["ses_ids"]
    assert result["message_ids"] == ["msg_1", "msg_2"]
    assert result["part_ids"] == [
        "prt_start",
        "call_1",
        "prt_tool",
        "prt_finish",
        "prt_text",
    ]
    assert result["tool_call_ids"] == ["call_1"]
    assert result["first_event_timestamp_ms"] == 1000.0
    assert result["last_event_timestamp_ms"] == 2000.0
    assert result["event_count"] == 4
    assert result["provider_ids"] == ["provider-alias"]
    assert result["model_ids"] == ["model-alias"]
    assert result["model_variants"] == ["high"]
    assert result["provider_request_ids"] == ["req_123"]
    timings = {entry["message_id"]: entry for entry in result["message_timings"]}
    assert timings["msg_1"]["step_start_timestamp_ms"] == 1000.0
    assert timings["msg_1"]["step_finish_timestamp_ms"] == 1250.0
    assert timings["msg_1"]["finish_reason"] == "tool-calls"
    assert timings["msg_2"]["first_timestamp_ms"] == 2000.0

    absent = parse_run_output(
        json.dumps({"sessionID": "ses_x", "type": "text", "text": "none"}),
        "",
        returncode=0,
        timed_out=False,
        elapsed_sec=1.0,
        gold_files=frozenset(),
    )
    assert absent["provider_ids"] == []
    assert absent["provider_request_ids"] == []
    assert absent["model_ids"] == []


def test_manifest_workspace_and_trace_archive_hashes(tmp_path: Path):
    workspace = tmp_path / "repo"
    workspace.mkdir()
    (workspace / "a.py").write_text("def a():\n    return 1\n", encoding="utf-8")
    first = bench._workspace_manifest(workspace)
    (workspace / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    second = bench._workspace_manifest(workspace)
    assert first["file_count"] == 1
    assert second["file_count"] == 2
    assert first["sha256"] != second["sha256"]

    base = tmp_path / "traces" / "task__baseline_r0"
    info = bench._write_trace_archive("event-one\n", "stderr-line\n", base)
    archive = Path(info["trace_path"])
    assert archive.is_file()
    raw = archive.read_bytes()
    assert gzip.decompress(raw) == b"event-one\n"
    assert info["trace_sha256"] == hashlib.sha256(b"event-one\n").hexdigest()
    assert info["trace_archive_sha256"] == hashlib.sha256(raw).hexdigest()
    stderr_archive = Path(info["stderr_path"])
    assert gzip.decompress(stderr_archive.read_bytes()) == b"stderr-line\n"

    task = _task()
    task.corpus_docs = {"doc_0001.py": "def a():\n    return 1\n"}
    task.source_provenance = {
        "corpus.jsonl": {"sha256": "abc", "snapshot_revision": "rev"}
    }
    entry = bench._task_manifest_entry(task, ["baseline", "ast_squeeze_organic"])
    assert entry["query_sha256"] == hashlib.sha256(b"find it").hexdigest()
    assert len(entry["corpus_sha256"]) == 64
    assert entry["prompt_hashes"]["baseline"]["sha256"]
    assert entry["source_provenance"]["corpus.jsonl"]["snapshot_revision"] == "rev"
    assert entry == bench._task_manifest_entry(task, ["baseline", "ast_squeeze_organic"])


def test_hierarchical_repeated_bootstrap_and_repeat_variance():
    rows = []
    specs = [
        ("repo/a", "t1", [1.0, 1.0, 1.0], [1.0, 1.0, 0.0], [100, 110, 120], [90, 100, 110]),
        ("repo/a", "t2", [0.0, 1.0, 0.0], [1.0, 1.0, 1.0], [200, 210, 220], [150, 160, 170]),
        ("repo/b", "t3", [1.0, 1.0, 0.0], [1.0, 0.0, 0.0], [300, 310, 320], [260, 270, 280]),
    ]
    for source, task_id, base_hits, arm_hits, base_tokens, arm_tokens in specs:
        baseline_runs = [
            _run(
                hit5=float(base_hits[i]),
                tokens=base_tokens[i],
                tools=4 + i,
                repeat=i,
            )
            for i in range(3)
        ]
        arm_runs = [
            _run(
                hit5=float(arm_hits[i]),
                tokens=arm_tokens[i],
                tools=2 + i,
                ast_calls=2,
                skill=True,
                repeat=i,
            )
            for i in range(3)
        ]
        rows.append(
            {
                "task_id": task_id,
                "dataset": "core_bench_l2",
                "source": source,
                "arms": {
                    "baseline": aggregate_runs(baseline_runs),
                    "ast_squeeze_organic": aggregate_runs(arm_runs),
                },
            }
        )
    summary = summarize_tasks(
        rows,
        ["baseline", "ast_squeeze_organic"],
        repeats=3,
        seed=7,
        draws=300,
    )
    repeated = summary["repeated_measures"]
    assert repeated["n_tasks"] == 3
    assert repeated["repeats_per_task_arm"] == 3
    assert repeated["tasks"][1]["arms"]["baseline"]["metrics"]["hit_at_5"]["sd"] > 0
    assert repeated["within_task_sd_mean"]["ast_squeeze_organic"]["hit_at_5"] > 0
    comp = summary["comparisons"]["ast_squeeze_organic"]["overall"]
    assert comp["metrics"]["hit_at_5"]["ci95_hierarchical"] is not None
    assert "mcnemar_exact_p" not in comp["metrics"]["hit_at_5"]
    assert comp["tokens"]["geomean_ratio_hierarchical_ci95"] is not None
    assert comp["tool_calls"]["ci95_hierarchical"] is not None
    assert comp["elapsed"]["ci95_hierarchical"] is not None
    assert repeated["paired_tasks"] == 3


def test_incomplete_task_pairs_are_excluded_from_paired_statistics():
    rows = []
    for task_id, base_hit, arm_hit, base_tokens, arm_tokens in (
        ("t1", 1.0, 1.0, 100, 100),
        ("t2", 0.0, 1.0, 200, 100),
    ):
        baseline_runs = [
            _run(
                hit5=base_hit,
                tokens=base_tokens,
                tools=4,
                repeat=repeat,
            )
            for repeat in range(2)
        ]
        arm_runs = [
            _run(
                hit5=arm_hit,
                tokens=arm_tokens,
                tools=2,
                ast_calls=1,
                repeat=repeat,
            )
            for repeat in range(2)
        ]
        rows.append(
            {
                "task_id": task_id,
                "dataset": "core_bench_l2",
                "source": "repo/a",
                "arms": {
                    "baseline": aggregate_runs(baseline_runs),
                    "ast_squeeze_organic": aggregate_runs(arm_runs),
                },
            }
        )
    baseline_only_runs = [
        _run(hit5=0.0, tokens=1000, tools=50, repeat=repeat) for repeat in range(2)
    ]
    rows.append(
        {
            "task_id": "t3_baseline_only",
            "dataset": "core_bench_l2",
            "source": "repo/b",
            "arms": {
                "baseline": aggregate_runs(baseline_only_runs),
                "ast_squeeze_organic": aggregate_runs([]),
            },
        }
    )
    summary = summarize_tasks(
        rows,
        ["baseline", "ast_squeeze_organic"],
        repeats=2,
        seed=7,
        draws=200,
    )
    comp = summary["comparisons"]["ast_squeeze_organic"]["overall"]
    pairing = comp["pairing"]
    assert pairing["expected_tasks"] == 3
    assert pairing["paired_tasks"] == 2
    assert pairing["unpaired_task_ids"] == ["t3_baseline_only"]
    assert pairing["matched_repeat_pairs"] == 4
    assert pairing["expected_repeat_pairs"] == 6
    assert pairing["complete"] is False
    assert comp["metrics"]["hit_at_5"]["delta"] == 0.5
    assert comp["tokens"]["baseline_total"] == 600
    assert comp["tokens"]["arm_total"] == 400
    assert comp["tokens"]["token_reduction_pct"] == 33.33
    assert comp["tool_output_tokens"]["baseline_total"] == 200
    assert comp["tool_output_tokens"]["arm_total"] == 200
    assert summary["repeated_measures"]["paired_tasks"] == 2
    assert summary["repeated_measures"]["n_tasks"] == 3


def test_manifest_records_model_identity_without_backend_revision():
    identity = bench._model_identity("opencode-go/iceman-contributor-free")
    assert identity["provider_alias"] == "opencode-go"
    assert identity["model_alias"] == "iceman-contributor-free"
    assert identity["variant"] is None
    assert identity["thinking_settings"] is None
    assert identity["upstream_model_id"] is None
    assert identity["revision"] is None
    assert identity["snapshot"] is None
    assert "not backend-model-revision-pinned" in identity["limitations"]


def test_checkpoint_resume_skips_completed_runs_without_duplication(
    tmp_path: Path, monkeypatch
):
    fake_script = tmp_path / "fake_opencode.py"
    fake_script.write_text(
        """import json
import os
import sys
if "--version" in sys.argv:
    print("opencode v2.5.1")
    raise SystemExit(0)
log = os.environ.get("FAKE_OPENCODE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write("run\\n")
print(json.dumps({
    "sessionID": "ses_fake",
    "type": "step_start",
    "timestamp": 1000,
    "part": {"id": "prt_start", "messageID": "m1", "sessionID": "ses_fake"},
}))
print(json.dumps({
    "sessionID": "ses_fake",
    "type": "step_finish",
    "timestamp": 1010,
    "part": {"id": "prt_finish", "messageID": "m1", "reason": "stop",
             "tokens": {"input": 10, "output": 1, "reasoning": 0,
                        "cache": {"read": 0, "write": 0}}, "cost": 0.0},
}))
print(json.dumps({
    "sessionID": "ses_fake",
    "type": "text",
    "timestamp": 1020,
    "part": {"id": "prt_text", "messageID": "m2", "text": '{"files": ["doc_0001.py"]}'},
}))
""",
        encoding="utf-8",
    )
    wrapper = tmp_path / "fake-opencode"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{fake_script}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    log_path = tmp_path / "calls.log"
    monkeypatch.setenv("FAKE_OPENCODE_LOG", str(log_path))
    task = AgentTask(
        task_id="fake_task",
        dataset="core_bench_l2",
        source="repo/fake",
        query_id="q1",
        query="find it",
        corpus_docs={"doc_0001.py": "def fake():\n    return 1\n"},
        gold_files=frozenset({"doc_0001.py"}),
        detail="",
    )
    monkeypatch.setattr(bench, "load_core_tasks", lambda limit: [task])
    monkeypatch.setattr(bench, "load_coir_tasks", lambda *a, **k: [])
    monkeypatch.setattr(
        bench, "_resolve_mcp_bin", lambda: Path(sys.executable).parent / "ast-squeeze-mcp"
    )
    output = tmp_path / "results.json"
    checkpoint = tmp_path / "results.checkpoint.json"
    traces = tmp_path / "traces"
    args = bench.build_parser().parse_args(
        [
            "--core-limit",
            "1",
            "--coir-limit",
            "0",
            "--arms",
            "baseline,ast_squeeze_organic",
            "--repeats",
            "2",
            "--model",
            "fake/free-model",
            "--opencode-bin",
            str(wrapper),
            "--timeout-sec",
            "10",
            "--max-total-tokens",
            "1000000",
            "--max-cost-usd",
            "0.01",
            "--trace-dir",
            str(traces),
            "--checkpoint",
            str(checkpoint),
            "--output",
            str(output),
            "--continue-on-errors",
        ]
    )
    original_once = bench.run_agent_once
    calls = {"count": 0}

    def interrupt_once(**kwargs: Any) -> dict[str, Any]:
        calls["count"] += 1
        if calls["count"] == 2:
            raise KeyboardInterrupt
        return original_once(**kwargs)

    monkeypatch.setattr(bench, "run_agent_once", interrupt_once)
    with contextlib.suppress(KeyboardInterrupt):
        bench.run_benchmark(args)
    assert checkpoint.is_file()
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 1
    monkeypatch.setattr(bench, "run_agent_once", original_once)
    result = bench.run_benchmark(args)
    assert result["complete"] is True
    assert result["checkpoint"]["resumed_runs"] == 1
    assert result["checkpoint"]["new_runs"] == 3
    assert result["checkpoint"]["completed_runs"] == 4
    assert len(log_path.read_text(encoding="utf-8").splitlines()) == 4
    assert len(result["tasks"]) == 1
    assert result["tasks"][0]["arms"]["baseline"]["runs_count"] == 2
    assert result["tasks"][0]["arms"]["ast_squeeze_organic"]["runs_count"] == 2
    assert result["suite_sha256"] == result["manifest"]["suite_sha256"]
    assert result["model_identity"]["revision"] is None
    assert result["harness"]["baseline_config_sha256"] == result["manifest"][
        "baseline_config_sha256"
    ]
    assert result["harness"]["treatment_config_sha256"] == result["manifest"][
        "treatment_config_sha256"
    ]
    assert result["schedule"][0]["job_key"].endswith("|baseline|r0")
    assert len(list(traces.glob("*.jsonl.gz"))) == 4
    assert output.is_file()
    assert "repeated_measures" in result["summary"]
    task_runs = result["tasks"][0]["arms"]
    baseline_run = task_runs["baseline"]["runs"][0]
    treated_run = task_runs["ast_squeeze_organic"]["runs"][0]
    assert baseline_run["first_event_timestamp_ms"] == 1000.0
    assert baseline_run["last_event_timestamp_ms"] == 1020.0
    assert baseline_run["message_ids"] == ["m1", "m2"]
    assert baseline_run["task_state_before_sha256"] == treated_run[
        "task_state_before_sha256"
    ]
    assert baseline_run["task_state_unchanged"] is True
    assert treated_run["task_state_unchanged"] is True
    assert baseline_run["arm_config_sha256"] == result["manifest"][
        "baseline_config_sha256"
    ]
    assert treated_run["arm_config_sha256"] == result["manifest"][
        "treatment_config_sha256"
    ]


def test_refuses_to_overwrite_existing_output_without_matching_checkpoint(
    tmp_path: Path, monkeypatch
):
    opencode_bin = tmp_path / "fake-opencode"
    opencode_bin.write_text("#!/bin/sh\necho opencode v2.5.1\n", encoding="utf-8")
    opencode_bin.chmod(0o755)
    mcp_bin = tmp_path / "ast-squeeze-mcp"
    mcp_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    task = AgentTask(
        task_id="fake_task",
        dataset="core_bench_l2",
        source="repo/fake",
        query_id="q1",
        query="find it",
        corpus_docs={},
        gold_files=frozenset({"doc_0001.py"}),
        detail="",
    )
    monkeypatch.setattr(bench, "load_core_tasks", lambda limit: [task])
    monkeypatch.setattr(bench, "load_coir_tasks", lambda *a, **k: [])
    output = tmp_path / "historical_results.json"
    output.write_text('{"historical": true}\n', encoding="utf-8")
    traces = tmp_path / "historical_traces"
    traces.mkdir()
    (traces / "old.jsonl.gz").write_bytes(b"old")
    args = bench.build_parser().parse_args(
        [
            "--core-limit",
            "1",
            "--coir-limit",
            "0",
            "--arms",
            "baseline,ast_squeeze_organic",
            "--repeats",
            "1",
            "--model",
            "fake/free-model",
            "--opencode-bin",
            str(opencode_bin),
            "--mcp-bin",
            str(mcp_bin),
            "--trace-dir",
            str(traces),
            "--checkpoint",
            str(tmp_path / "new.checkpoint.json"),
            "--output",
            str(output),
        ]
    )
    with pytest.raises(RuntimeError, match="Refusing to overwrite existing output"):
        bench.run_benchmark(args)
    assert output.read_text(encoding="utf-8") == '{"historical": true}\n'
    assert (traces / "old.jsonl.gz").read_bytes() == b"old"

    fresh_output = tmp_path / "new_results.json"
    args.output = str(fresh_output)
    args.checkpoint = str(tmp_path / "new2.checkpoint.json")
    args.trace_dir = str(traces)
    args.repeats = 1
    with pytest.raises(
        RuntimeError, match="Refusing to overwrite existing trace directory"
    ):
        bench.run_benchmark(args)
    assert not fresh_output.exists()
    assert (traces / "old.jsonl.gz").read_bytes() == b"old"
