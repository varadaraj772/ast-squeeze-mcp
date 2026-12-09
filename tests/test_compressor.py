from __future__ import annotations

import json

import pytest

from ast_squeeze_mcp.compressor import (
    compress_json,
    compress_json_result,
    compress_slice,
    compress_terminal_output,
    compress_terminal_output_result,
    count_tokens,
    strip_ansi,
)
from ast_squeeze_mcp.db import Database


def test_strip_ansi_and_carriage_returns():
    raw = "\x1b[31mERROR\x1b[0m: failed\r\nprogress 10%\rprogress 100%\x1b[K\n"
    cleaned = strip_ansi(raw)
    assert "\x1b" not in cleaned
    assert "ERROR: failed" in cleaned
    assert "progress 100%" in cleaned
    assert "progress 10%" not in cleaned


def test_collapses_repeated_log_lines_and_preserves_tail():
    lines = ["2026-01-01 INFO retrying connection to db"] * 40
    lines.append("ERROR: database is unavailable")
    raw = "\n".join(lines)
    out = compress_terminal_output(raw, max_tokens=500)
    assert "[repeated 40x]" in out
    assert out.rstrip().endswith("ERROR: database is unavailable")
    assert count_tokens(out) < count_tokens(raw)


def test_collapses_near_duplicate_lines_with_varying_numbers():
    lines = [f"INFO request_id={i} user=42 elapsed={i}ms status=200" for i in range(25)]
    out = compress_terminal_output("\n".join(lines), max_tokens=400)
    assert "[repeated 25x]" in out


def test_collapses_recursive_python_stack_frames():
    lines = ["Traceback (most recent call last):"]
    for _ in range(30):
        lines.append('  File "/tmp/recurse.py", line 10, in recurse')
        lines.append("    return recurse()")
    lines.append("RecursionError: maximum recursion depth exceeded")
    out = compress_terminal_output("\n".join(lines), max_tokens=500)
    assert "[repeated 30x]" in out
    assert "Traceback (most recent call last):" in out
    assert "RecursionError: maximum recursion depth exceeded" in out


def test_node_stack_frames_collapse_without_hiding_distinct_frames():
    frames = (
        "    at recurse (/app/lib.js:10:5)\n"
        "    at recurse (/app/lib.js:10:5)\n"
        "    at recurse (/app/lib.js:10:5)\n"
        "    at handler (/app/server.js:22:9)\n"
        "Error: socket closed"
    )
    out = compress_terminal_output(frames, max_tokens=300)
    assert "[repeated 3x]" in out
    assert "at handler (/app/server.js:22:9)" in out
    assert "Error: socket closed" in out


def test_token_budget_preserves_head_tail_and_is_bounded():
    def unique(i: int) -> str:
        out = []
        for _ in range(4):
            out.append(chr(ord("a") + i % 26))
            i //= 26
        return "".join(reversed(out))

    lines = [f"unique log line {unique(i)} " + "x" * 40 for i in range(5000)]
    lines[0] = "ERROR header: process failed"
    lines[-1] = "FATAL: tail marker"
    raw = "\n".join(lines)
    out = compress_terminal_output(raw, max_tokens=220)
    assert count_tokens(out) <= 260
    assert "ERROR header: process failed" in out
    assert "FATAL: tail marker" in out
    assert "lines omitted" in out or "truncated" in out


def test_single_huge_line_is_bounded():
    raw = "ERROR " + "a" * 200_000
    result = compress_terminal_output_result(raw, max_tokens=100)
    assert result.compressed_tokens <= 130
    assert "ERROR" in result.text


def test_compression_never_inflates_tokens():
    raw = "hello\nhello\nhello"
    result = compress_terminal_output_result(raw, max_tokens=100)
    assert result.compressed_tokens <= result.raw_tokens
    assert result.saved_tokens >= 0


def test_output_is_deterministic():
    raw = "\n".join([f"2026-01-01 INFO id={i} ok" for i in range(100)])
    first = compress_terminal_output(raw, max_tokens=120)
    second = compress_terminal_output(raw, max_tokens=120)
    assert first == second


def test_json_compaction_preserves_schema_and_validity():
    payload = {
        "schema": {"id": "integer", "tags": "array"},
        "items": [{"id": i, "text": "x" * 500} for i in range(200)],
        "meta": {"ok": True, "source": "unit-test"},
    }
    raw = json.dumps(payload, indent=2)
    out = compress_json(raw, max_tokens=400)
    parsed = json.loads(out)
    assert set(parsed) == {"schema", "items", "meta"}
    assert parsed["schema"] == payload["schema"]
    assert "items omitted" in json.dumps(parsed["items"])
    assert count_tokens(out) <= 420


def test_json_truncates_long_strings_with_marker():
    raw = json.dumps({"key": "z" * 50_000, "other": "short"})
    out = compress_json(raw, max_tokens=300)
    parsed = json.loads(out)
    assert set(parsed) == {"key", "other"}
    assert "chars omitted" in parsed["key"]
    assert count_tokens(out) <= 330


def test_json_invalid_raises_value_error():
    with pytest.raises(ValueError, match="Invalid JSON"):
        compress_json("{not json", max_tokens=100)


def test_json_result_is_deterministic_and_never_inflates():
    raw = json.dumps({"a": [1, 2, 3]})
    first = compress_json_result(raw, max_tokens=100)
    second = compress_json_result(raw, max_tokens=100)
    assert first.text == second.text
    assert first.compressed_tokens <= first.raw_tokens


def test_compression_telemetry_is_recorded(tmp_path):
    db = Database(tmp_path / "telemetry.db")
    raw = "\n".join(["ERROR same line"] * 50)
    compress_terminal_output(raw, 200, database=db)
    compress_json('{"items": [' + ",".join(["1"] * 200) + "]}", 200, database=db)

    summary = db.compression_summary()
    assert summary["runs"] == 2
    assert summary["raw_tokens"] > 0
    assert summary["saved_tokens"] > 0
    assert summary["saved_pct"] > 0
    assert {row["tool_name"] for row in summary["by_tool"]} == {
        "compress_terminal_output",
        "compress_json",
    }
    assert len(summary["recent"]) == 2


def test_compress_slice_uses_inclusive_lines():
    text = "zero\none\ntwo\nthree"
    assert compress_slice(text, 2, 3) == "one\ntwo"
