from __future__ import annotations

import asyncio
import shlex
import sys
from pathlib import Path

from conftest import call_tool, call_tool_error

from ast_squeeze_mcp.server import create_server


def test_lists_exact_tool_surface(server):
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == {
        "index_repo",
        "search_symbols",
        "get_symbol_body",
        "find_callers",
        "find_callees",
        "analyze_blast_radius",
        "run_compact_cmd",
        "get_token_savings",
    }
    index_tool = next(tool for tool in tools if tool.name == "index_repo")
    assert set(index_tool.input_schema["properties"]) == {
        "repo_path",
        "force",
        "min_free_ram_mb",
    }
    for tool in tools:
        assert tool.description


def test_index_search_and_body_roundtrip(server, repo: Path):
    result = call_tool(server, "index_repo", {"repo_path": str(repo)})
    assert result["files_indexed"] >= 4
    assert result["symbols_indexed"] >= 15
    assert result["aborted"] is False

    search = call_tool(server, "search_symbols", {"query": "parse config", "limit": 5})
    assert search["count"] >= 1
    hit = next(item for item in search["results"] if item["name"] == "parse_config")
    assert hit["kind"] == "function"
    assert "Parse a config file." in hit["docstring"]

    body = call_tool(server, "get_symbol_body", {"symbol_id": hit["id"], "context_lines": 1})
    assert "def parse_config(path):" in body["code"]
    assert body["context_start"] >= 1
    assert body["context_end"] >= body["end_line"]
    assert body["ambiguous_matches"] == 0

    typed = call_tool(
        server,
        "get_symbol_body",
        {"qualified_name": "Engine.run", "context_lines": 2},
    )
    assert typed["name"] == "run"
    assert typed["kind"] == "method"
    assert "def run(self):" in typed["code"]

    kind_filtered = call_tool(server, "search_symbols", {"query": "Engine", "kind": "class"})
    assert kind_filtered["results"]
    assert all(item["kind"] == "class" for item in kind_filtered["results"])


def test_body_validation_errors(server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    message = call_tool_error(server, "get_symbol_body", {})
    assert "exactly one" in message.lower()
    message = call_tool_error(server, "get_symbol_body", {"symbol_id": 1, "qualified_name": "x"})
    assert "exactly one" in message.lower()
    message = call_tool_error(server, "get_symbol_body", {"qualified_name": "does.not.exist"})
    assert "No symbol matching" in message


def test_callers_callees_and_blast_radius(server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    callers = call_tool(server, "find_callers", {"symbol_name": "load_file", "limit": 10})
    assert callers["found"] is True
    assert any(item["qualified_name"] == "parse_config" for item in callers["callers"])

    method_callers = call_tool(server, "find_callers", {"symbol_name": "run"})
    assert any(item["qualified_name"] == "Engine.helper" for item in method_callers["callers"])
    assert any(item["via_name"] == "self.run" for item in method_callers["callers"])

    ts_callers = call_tool(server, "find_callers", {"symbol_name": "multiply"})
    qnames = {item["qualified_name"] for item in ts_callers["callers"]}
    assert "Calculator.add" in qnames
    assert "double" in qnames

    callees = call_tool(server, "find_callees", {"symbol_name": "parse_config"})
    assert any(item["callee_name"] == "load_file" for item in callees["callees"])
    resolved = next(item for item in callees["callees"] if item["callee_name"] == "load_file")
    assert resolved["resolved_qualified_name"] == "load_file"

    blast = call_tool(server, "analyze_blast_radius", {"symbol_name": "load_file", "max_depth": 3})
    assert blast["found"] is True
    by_depth = {
        level["depth"]: {node["qualified_name"] for node in level["symbols"]}
        for level in blast["levels"]
    }
    assert "parse_config" in by_depth.get(1, set())
    assert "Engine.run" in by_depth.get(2, set())
    assert "Engine.helper" in by_depth.get(3, set())
    assert blast["total_affected"] >= 3
    assert blast["files_affected"] >= 1

    missing = call_tool(server, "find_callers", {"symbol_name": "nonexistent_xyz"})
    assert missing["found"] is False
    assert missing["count"] == 0


def test_run_compact_cmd_and_telemetry(server, repo: Path, tmp_path: Path):
    script = tmp_path / "emit.py"
    script.write_text(
        "\n".join(
            ["import sys"]
            + ["print('\\x1b[31mretrying\\x1b[0m connection')"] * 30
            + ["print('ERROR: final failure')", "sys.exit(3)"]
        ),
        encoding="utf-8",
    )
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
    result = call_tool(
        server,
        "run_compact_cmd",
        {"command": command, "cwd": str(repo), "timeout_sec": 10, "max_tokens": 200},
    )
    assert result["exit_code"] == 3
    assert result["timed_out"] is False
    assert "\x1b" not in result["text"]
    assert "[repeated 30x]" in result["text"]
    assert "ERROR: final failure" in result["text"]
    assert result["compression"]["saved_tokens"] > 0

    savings = call_tool(server, "get_token_savings", {})
    assert savings["runs"] >= 1
    assert savings["saved_tokens"] > 0
    assert any(row["tool_name"] == "run_compact_cmd" for row in savings["by_tool"])


def test_run_compact_cmd_timeout_and_validation(server, repo: Path, tmp_path: Path):
    script = tmp_path / "sleepy.py"
    script.write_text("import time\ntime.sleep(5)\n", encoding="utf-8")
    command = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))}"
    result = call_tool(
        server,
        "run_compact_cmd",
        {"command": command, "cwd": str(repo), "timeout_sec": 1, "max_tokens": 100},
    )
    assert result["timed_out"] is True
    assert result["duration_sec"] < 4.0

    message = call_tool_error(
        server, "run_compact_cmd", {"command": "echo hi", "cwd": str(repo / "nope")}
    )
    assert "not a directory" in message.lower()

    message = call_tool_error(server, "run_compact_cmd", {"command": "   "})
    assert "must not be empty" in message.lower()


def test_index_repo_enforces_ram_floor(server, repo: Path):
    message = call_tool_error(
        server,
        "index_repo",
        {"repo_path": str(repo), "min_free_ram_mb": 10_000_000},
    )
    assert "Insufficient free RAM" in message


def test_server_can_be_created_with_env_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "env.db"
    monkeypatch.setenv("AST_SQUEEZE_DB", str(db_path))
    server = create_server()
    call_tool(server, "get_token_savings", {})
    assert db_path.exists()
