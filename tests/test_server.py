from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import call_tool, call_tool_error

from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.search import rrf_fuse
from ast_squeeze_mcp.server import blast_verdict, create_server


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
    annotations = {tool.name: tool.annotations for tool in tools}
    expected_read_only = {
        "get_symbol_body": True,
        "get_token_savings": True,
    }
    for name in (
        "index_repo",
        "search_symbols",
        "get_symbol_body",
        "find_callers",
        "find_callees",
        "analyze_blast_radius",
        "run_compact_cmd",
        "get_token_savings",
    ):
        annotation = annotations[name]
        assert annotation is not None
        if name == "run_compact_cmd":
            assert annotation.read_only_hint is False
            assert annotation.destructive_hint is True
            assert annotation.idempotent_hint is False
            assert annotation.open_world_hint is True
        else:
            assert annotation.read_only_hint is expected_read_only.get(name, False)
            assert annotation.destructive_hint is False
            assert annotation.idempotent_hint is True
            assert annotation.open_world_hint is False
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


def test_concise_search_default_and_body_line_limit(server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    concise = call_tool(
        server,
        "search_symbols",
        {"query": "parse config", "limit": 5},
    )
    detailed = call_tool(
        server,
        "search_symbols",
        {
            "query": "parse config",
            "limit": 5,
            "response_format": "detailed",
        },
    )
    concise_hit = next(item for item in concise["results"] if item["name"] == "parse_config")
    detailed_hit = next(item for item in detailed["results"] if item["name"] == "parse_config")
    assert concise["count"] == detailed["count"]
    assert concise_hit["docstring"] == "Parse a config file."
    assert "score" not in concise_hit
    assert "doc_snippet" not in concise_hit
    assert "dense_rank" not in concise_hit
    assert "score" in detailed_hit
    assert "doc_snippet" in detailed_hit
    assert len(json.dumps(concise)) < len(json.dumps(detailed))

    body = call_tool(
        server,
        "get_symbol_body",
        {"qualified_name": "parse_config", "context_lines": 0, "max_lines": 1},
    )
    assert body["truncated"] is True
    assert body["context_end"] - body["context_start"] + 1 == 1


def test_first_query_auto_indexes_workspace(server, repo: Path, monkeypatch):
    monkeypatch.chdir(repo)
    first = call_tool(
        server,
        "search_symbols",
        {"query": "parse config", "limit": 5},
    )
    assert first["count"] >= 1
    assert first["stale"] is False
    assert first["auto_synced"] is True
    second = call_tool(
        server,
        "search_symbols",
        {"query": "parse config", "limit": 5},
    )
    assert second["count"] >= 1
    assert second["stale"] is False
    assert second["auto_synced"] is False


def test_first_query_without_auto_sync_stays_unindexed(server, repo: Path, monkeypatch):
    monkeypatch.chdir(repo)
    result = call_tool(
        server,
        "search_symbols",
        {"query": "parse config", "auto_sync": False},
    )
    assert result["stale"] is True
    assert result["auto_synced"] is False
    assert result["count"] == 0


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


def test_run_compact_cmd_can_be_disabled(monkeypatch, server, repo: Path):
    monkeypatch.setenv("AST_SQUEEZE_DISABLE_SHELL", "1")
    message = call_tool_error(
        server,
        "run_compact_cmd",
        {"command": "echo should-not-run", "cwd": str(repo)},
    )
    assert "AST_SQUEEZE_DISABLE_SHELL" in message
    assert "disabled" in message.lower()


def test_index_repo_enforces_ram_floor(server, repo: Path):
    message = call_tool_error(
        server,
        "index_repo",
        {"repo_path": str(repo), "min_free_ram_mb": 10_000_000},
    )
    assert "Insufficient free RAM" in message


def test_auto_sync_refreshes_dirty_files(server, repo: Path):
    first = call_tool(server, "index_repo", {"repo_path": str(repo)})
    assert first["git_head"] is None

    core = repo / "pkg" / "core.py"
    core.write_text(
        core.read_text(encoding="utf-8") + "\n\ndef auto_sync_new_symbol():\n    return 7\n",
        encoding="utf-8",
    )
    fresh = call_tool(server, "search_symbols", {"query": "auto_sync_new_symbol"})
    assert fresh["count"] == 1
    assert fresh["stale"] is False
    assert fresh["auto_synced"] is True
    assert fresh["sync_ms"] < 10.0

    old = call_tool(server, "search_symbols", {"query": "auto_sync_new_symbol"})
    assert old["count"] == 1

    core.write_text(
        core.read_text(encoding="utf-8") + "\n\ndef another_dirty_symbol():\n    return 8\n",
        encoding="utf-8",
    )
    stale = call_tool(
        server,
        "search_symbols",
        {"query": "another_dirty_symbol", "auto_sync": False},
    )
    assert stale["count"] == 0
    assert stale["stale"] is True
    assert stale["auto_synced"] is False

    refreshed = call_tool(
        server,
        "find_callers",
        {"symbol_name": "another_dirty_symbol", "auto_sync": True},
    )
    assert refreshed["verdict"] == "INFO"
    assert refreshed["stale"] is False

    (repo / "pkg" / "util.py").unlink()
    deleted = call_tool(
        server,
        "search_symbols",
        {"query": "unique_util_marker", "auto_sync": True},
    )
    assert deleted["count"] == 0
    assert deleted["auto_synced"] is True
    assert deleted["stale"] is False


def test_blast_radius_verdicts_and_resolution_tiers(server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    safe = call_tool(server, "analyze_blast_radius", {"symbol_name": "unused"})
    assert safe["verdict"] == "SAFE"
    assert safe["total_affected"] == 0

    caution = call_tool(
        server, "analyze_blast_radius", {"symbol_name": "load_file", "max_depth": 3}
    )
    assert caution["verdict"] == "CAUTION"
    assert 3 <= caution["total_affected"] <= 10
    assert all(node["resolution_tier"] for level in caution["levels"] for node in level["symbols"])

    missing = call_tool(server, "analyze_blast_radius", {"symbol_name": "never_defined_xyz"})
    assert missing["verdict"] == "NOT_FOUND"
    assert missing["found"] is False

    assert blast_verdict(True, 2, 1) == "SAFE"
    assert blast_verdict(True, 3, 1) == "CAUTION"
    assert blast_verdict(True, 11, 2) == "CAUTION"
    assert blast_verdict(True, 11, 3) == "UNSAFE"
    assert blast_verdict(False, 0, 0) == "NOT_FOUND"


def test_unsafe_blast_radius_across_three_files(tmp_path: Path):
    root = tmp_path / "graph"
    root.mkdir()
    (root / "target.py").write_text("def target(value):\n    return value\n", encoding="utf-8")
    for index in range(3):
        lines = ["from target import target", ""]
        for caller in range(4):
            lines.extend(
                [
                    f"def caller_{index}_{caller}(value):",
                    "    return target(value)",
                    "",
                ]
            )
        (root / f"callers_{index}.py").write_text("\n".join(lines), encoding="utf-8")

    db = Database(tmp_path / "graph.db")
    server = create_server(database=db)
    call_tool(server, "index_repo", {"repo_path": str(root)})
    result = call_tool(
        server,
        "analyze_blast_radius",
        {"symbol_name": "target", "max_depth": 1},
    )
    assert result["total_affected"] == 12
    assert result["files_affected"] == 3
    assert result["verdict"] == "UNSAFE"
    assert all(
        node["resolution_tier"] == "EXACT_IMPORT"
        for level in result["levels"]
        for node in level["symbols"]
    )


def test_git_head_provenance_is_recorded(monkeypatch, indexer, repo: Path, db: Database):
    fake = subprocess.CompletedProcess(
        args=["git", "rev-parse"], returncode=0, stdout="abc1234\n", stderr=""
    )
    monkeypatch.setattr("ast_squeeze_mcp.indexer.subprocess.run", lambda *a, **k: fake)
    result = indexer.index_repo(repo)
    assert result.git_head == "abc1234"
    assert db.get_metadata(f"git_head:{repo.resolve()}") == "abc1234"
    assert db.active_root() == str(repo.resolve())


def test_find_callers_filters_import_collisions(server, link_repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(link_repo)})

    orphan_callers = call_tool(server, "find_callers", {"symbol_name": "orphan_marker"})
    assert orphan_callers["count"] == 1
    assert orphan_callers["callers"][0]["resolution_tier"] == "NAME_FALLBACK"

    ghost = call_tool(server, "find_callers", {"symbol_name": "ghost"})
    assert ghost["found"] is True
    assert ghost["count"] == 0

    callees = call_tool(server, "find_callees", {"symbol_name": "use_auth"})
    assert callees["callees"]
    assert all(callee["resolution_tier"] == "EXACT_IMPORT" for callee in callees["callees"])
    assert all(
        str(callee["resolved_file_path"]).endswith("pkg/auth.py") for callee in callees["callees"]
    )


def test_hybrid_search_rrf_with_mock_vectors(monkeypatch, server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    import ast_squeeze_mcp.search as search_module

    monkeypatch.setattr(search_module, "available_ram_mb", lambda: 4_096)
    monkeypatch.setattr(
        search_module,
        "_embed_texts",
        lambda texts, embedder=None: [
            [1.0, 0.0, 0.0] if "parse" in text.lower() else [0.0, 1.0, 0.0] for text in texts
        ],
    )
    result = call_tool(
        server,
        "search_symbols",
        {
            "query": "parse config",
            "mode": "hybrid",
            "limit": 5,
            "response_format": "detailed",
        },
    )
    assert result["mode"] == "hybrid"
    assert result["count"] >= 1
    assert result["results"][0]["name"] == "parse_config"
    assert result["results"][0]["dense_rank"] is not None
    assert result["results"][0]["lexical_rank"] is not None

    monkeypatch.setattr(search_module, "available_ram_mb", lambda: 256)
    fallback = call_tool(
        server,
        "search_symbols",
        {"query": "parse config", "mode": "hybrid", "limit": 5},
    )
    assert fallback["mode"] == "lexical"
    assert "1024 MiB" in (fallback["fallback_reason"] or "")


def test_auto_sync_end_to_end_barrel_and_delete(server, link_repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(link_repo)})
    impl = link_repo / "pkg" / "barrel" / "impl.py"
    consumer = link_repo / "pkg" / "barrel_consumer.py"

    impl.write_text(
        "def reexported(value, extra=0):\n    return value + extra\n",
        encoding="utf-8",
    )
    signature = call_tool(server, "search_symbols", {"query": "reexported", "auto_sync": True})
    assert signature["count"] == 1
    assert "extra=0" in signature["results"][0]["signature"]
    assert signature["auto_synced"] is True
    assert signature["stale"] is False
    assert 0 <= signature["sync_ms"] < 10.0

    consumer.write_text(
        "from pkg.barrel import reexported as rr, reexported\n\n\n"
        "def use_barrel(value):\n"
        "    return rr(value)\n\n\n"
        "def use_barrel_again(value):\n"
        "    return reexported(value)\n",
        encoding="utf-8",
    )
    added = call_tool(
        server,
        "analyze_blast_radius",
        {"symbol_name": "reexported", "max_depth": 2, "auto_sync": True},
    )
    assert added["stale"] is False
    assert added["auto_synced"] is True
    assert added["found"] is True
    assert added["total_affected"] == 2
    callers = {node["qualified_name"] for level in added["levels"] for node in level["symbols"]}
    assert callers == {"use_barrel", "use_barrel_again"}
    assert all(
        node["resolution_tier"] == "EXACT_IMPORT"
        for level in added["levels"]
        for node in level["symbols"]
    )

    callers_result = call_tool(
        server,
        "find_callers",
        {"symbol_name": "reexported", "auto_sync": True},
    )
    assert callers_result["count"] == 2
    assert all(caller["resolution_tier"] == "EXACT_IMPORT" for caller in callers_result["callers"])

    impl.unlink()
    deleted = call_tool(server, "search_symbols", {"query": "reexported", "auto_sync": True})
    assert deleted["count"] == 0
    assert deleted["auto_synced"] is True
    assert deleted["stale"] is False
    assert 0 <= deleted["sync_ms"] < 10.0


def test_empty_file_auto_sync_consistency(server, repo: Path):
    (repo / "binary.py").unlink()
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    without_sync = call_tool(
        server,
        "search_symbols",
        {"query": "parse_config", "auto_sync": False},
    )
    assert without_sync["stale"] is False
    assert without_sync["auto_synced"] is False

    with_sync = call_tool(
        server,
        "search_symbols",
        {"query": "parse_config", "auto_sync": True},
    )
    assert with_sync["stale"] is False
    assert with_sync["auto_synced"] is False


def test_rrf_fusion_math():
    fused = rrf_fuse([1, 2, 3], [3, 1], k=60)
    scores = dict(fused)
    assert scores[1] == pytest.approx(1 / 61 + 1 / 62)
    assert scores[3] == pytest.approx(1 / 63 + 1 / 61)
    assert scores[2] == pytest.approx(1 / 62)
    assert [symbol_id for symbol_id, _score in fused] == [1, 3, 2]


def test_server_can_be_created_with_env_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "env.db"
    monkeypatch.setenv("AST_SQUEEZE_DB", str(db_path))
    server = create_server()
    call_tool(server, "get_token_savings", {})
    assert db_path.exists()
