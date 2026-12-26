from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import call_tool, call_tool_error

import ast_squeeze_mcp.server as server_module
from ast_squeeze_mcp.compressor import count_tokens
from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.memory import ResourceLimits
from ast_squeeze_mcp.search import rrf_fuse
from ast_squeeze_mcp.server import blast_verdict, create_server


def test_lists_exact_tool_surface(server):
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert names == {
        "index_repo",
        "search_symbols",
        "search_files",
        "investigate_issue",
        "get_symbol_body",
        "get_file_slice",
        "find_callers",
        "find_callees",
        "analyze_blast_radius",
        "run_compact_cmd",
        "audit_candidates",
        "get_token_savings",
    }
    index_tool = next(tool for tool in tools if tool.name == "index_repo")
    assert set(index_tool.input_schema["properties"]) == {
        "repo_path",
        "force",
        "min_free_ram_mb",
    }
    search_files_tool = next(tool for tool in tools if tool.name == "search_files")
    assert set(search_files_tool.input_schema["properties"]) == {
        "query",
        "limit",
        "auto_sync",
        "response_format",
    }
    slice_tool = next(tool for tool in tools if tool.name == "get_file_slice")
    assert set(slice_tool.input_schema["properties"]) == {
        "file_path",
        "start_line",
        "end_line",
        "max_lines",
        "max_tokens",
    }
    annotations = {tool.name: tool.annotations for tool in tools}
    expected_read_only = {
        "get_symbol_body": True,
        "get_file_slice": True,
        "audit_candidates": True,
        "get_token_savings": True,
    }
    for name in (
        "index_repo",
        "search_symbols",
        "search_files",
        "investigate_issue",
        "get_symbol_body",
        "get_file_slice",
        "find_callers",
        "find_callees",
        "analyze_blast_radius",
        "run_compact_cmd",
        "audit_candidates",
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
    search_files_description = " ".join(search_files_tool.description.split())
    assert "inspect plausible hits" in search_files_description
    assert "near-duplicate queries" in search_files_description


def test_index_search_and_body_roundtrip(server, repo: Path):
    result = call_tool(server, "index_repo", {"repo_path": str(repo)})
    assert result["files_indexed"] >= 4
    assert result["symbols_indexed"] >= 15
    assert result["aborted"] is False

    search = call_tool(server, "search_symbols", {"query": "parse config", "limit": 5})
    assert search["count"] >= 1
    hit = next(item for item in search["results"] if item["name"] == "parse_config")
    assert hit["kind"] == "function"
    assert hit["file_path"] == "pkg/core.py"
    assert "Parse a config file." in hit["docstring"]

    body = call_tool(server, "get_symbol_body", {"symbol_id": hit["id"], "context_lines": 1})
    assert "def parse_config(path):" in body["code"]
    assert body["context_start"] >= 1
    assert body["context_end"] >= body["end_line"]
    assert body["ambiguous_matches"] == 0
    assert body["file_path"] == "pkg/core.py"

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
    assert concise_hit["file_path"] == "pkg/core.py"
    assert detailed_hit["file_path"] == "pkg/core.py"
    assert str(repo) not in json.dumps(concise)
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


def test_search_files_finds_symbol_less_imports_and_content(
    server, repo: Path
):
    (repo / "imports_only.py").write_text(
        "import asyncio\n"
        "import contextlib\n"
        "import contextvars\n"
        "import threading\n",
        encoding="utf-8",
    )
    (repo / "setup_like.py").write_text(
        "from setuptools import setup\n\n"
        "setup(\n"
        "    name='demo',\n"
        "    version='0.1',\n"
        "    install_requires=['scrapy>=2.4'],\n"
        ")\n",
        encoding="utf-8",
    )
    (repo / "glue.py").write_text(
        "def dict_hash(obj):\n"
        "    \"\"\"Hash a mapping deterministically.\"\"\"\n"
        "    return hashlib.sha1(to_bytes(repr(obj))).hexdigest()\n",
        encoding="utf-8",
    )
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    imports = call_tool(
        server,
        "search_files",
        {"query": "contextlib contextvars threading"},
    )
    assert imports["count"] >= 1
    import_hit = next(
        hit for hit in imports["results"] if hit["file_path"] == "imports_only.py"
    )
    assert import_hit["language"] == "python"
    assert "imports" in import_hit["matched_in"]
    assert "contextlib" in import_hit["snippet"]
    assert import_hit["match_line"] == 2
    assert "score" not in import_hit
    assert "content_chars" not in import_hit
    assert str(repo) not in json.dumps(imports)

    setup_hit = next(
        hit
        for hit in call_tool(
            server,
            "search_files",
            {"query": "install_requires scrapy setup"},
        )["results"]
        if hit["file_path"] == "setup_like.py"
    )
    assert "content" in setup_hit["matched_in"]
    assert "install_requires" in setup_hit["snippet"]
    assert setup_hit["match_line"] == 6
    assert len(setup_hit["snippet"]) <= 200

    assert_content = call_tool(
        server,
        "search_files",
        {"query": "contextlib unknown_term_xyz"},
    )
    assert any(
        hit["file_path"] == "imports_only.py"
        for hit in assert_content["results"]
    )

    content = call_tool(
        server,
        "search_files",
        {"query": "dict_hash hashlib to_bytes", "response_format": "detailed"},
    )
    content_hit = next(
        hit for hit in content["results"] if hit["file_path"] == "glue.py"
    )
    assert "content" in content_hit["matched_in"]
    assert "score" in content_hit
    assert "content_chars" in content_hit
    assert content_hit["content_truncated"] is False

    by_name = call_tool(
        server, "search_files", {"query": "imports_only.py", "limit": 5}
    )
    assert by_name["results"][0]["file_path"] == "imports_only.py"
    assert "path" in by_name["results"][0]["matched_in"]
    assert call_tool(server, "search_files", {"query": "   "})["count"] == 0

    # Existing symbol retrieval and ranking behavior remain available.
    symbols = call_tool(
        server, "search_symbols", {"query": "parse config", "limit": 5}
    )
    symbol_hit = next(
        item for item in symbols["results"] if item["name"] == "parse_config"
    )
    assert symbol_hit["qualified_name"] == "parse_config"
    assert symbol_hit["file_path"] == "pkg/core.py"


def test_search_files_autosync_updates_and_deletes_content(server, repo: Path):
    imports_path = repo / "late_imports.py"
    imports_path.write_text("import contextlib\n", encoding="utf-8")
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    assert call_tool(server, "search_files", {"query": "contextlib"})["count"] == 1

    imports_path.write_text(
        "import contextlib\nimport sqlite3\nimport threading\n", encoding="utf-8"
    )
    refreshed = call_tool(server, "search_files", {"query": "sqlite3"})
    assert refreshed["count"] == 1
    assert refreshed["results"][0]["file_path"] == "late_imports.py"
    assert refreshed["auto_synced"] is True
    assert refreshed["stale"] is False

    imports_path.write_text("import contextlib\n", encoding="utf-8")
    removed = call_tool(server, "search_files", {"query": "sqlite3"})
    assert removed["count"] == 0
    assert removed["stale"] is False

    imports_path.unlink()
    assert call_tool(server, "search_files", {"query": "contextlib"})["count"] == 0


def test_search_files_bounds_content_and_reports_truncated_index(
    server, repo: Path
):
    head = "FILE_SEARCH_HEAD_MARKER " + "a" * 20_000
    tail = "\nFILE_SEARCH_TAIL_MARKER = 1\n"
    (repo / "long_glue.py").write_text(head + tail, encoding="utf-8")
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    hit = call_tool(
        server,
        "search_files",
        {"query": "FILE_SEARCH_HEAD_MARKER", "response_format": "detailed"},
    )["results"][0]
    assert hit["file_path"] == "long_glue.py"
    assert hit["content_truncated"] is True
    assert hit["content_chars"] == len(head + tail)
    assert len(hit["snippet"]) <= 410

    # Content beyond the indexed 16k excerpt is not silently claimed as indexed.
    tail_result = call_tool(
        server, "search_files", {"query": "FILE_SEARCH_TAIL_MARKER"}
    )
    assert tail_result["count"] == 0


def test_get_file_slice_bounds_ranges_and_tokens(server, repo: Path):
    target = repo / "pkg" / "lines.py"
    target.write_text(
        "line1\nline2\nline3\nline4\nline5\n",
        encoding="utf-8",
    )
    empty = repo / "empty_lines.py"
    empty.write_text("", encoding="utf-8")
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    exact = call_tool(
        server,
        "get_file_slice",
        {"file_path": "pkg/lines.py", "start_line": 2, "end_line": 4},
    )
    assert exact == {
        "file_path": "pkg/lines.py",
        "start_line": 2,
        "end_line": 4,
        "total_lines": 5,
        "code": "line2\nline3\nline4",
        "truncated": False,
        "truncated_reason": None,
        "session_hint": "",
    }
    assert str(repo) not in json.dumps(exact)

    absolute = call_tool(
        server,
        "get_file_slice",
        {"file_path": str(target), "start_line": 1, "end_line": 1},
    )
    assert absolute["file_path"] == "pkg/lines.py"
    assert absolute["code"] == "line1"

    line_limited = call_tool(
        server,
        "get_file_slice",
        {
            "file_path": "pkg/lines.py",
            "start_line": 1,
            "end_line": 5,
            "max_lines": 2,
            "max_tokens": 100,
        },
    )
    assert line_limited["code"] == "line1\nline2"
    assert line_limited["end_line"] == 2
    assert line_limited["truncated"] is True
    assert line_limited["truncated_reason"] == "line_limit"

    token_limited = call_tool(
        server,
        "get_file_slice",
        {
            "file_path": "pkg/lines.py",
            "start_line": 1,
            "end_line": 5,
            "max_lines": 5,
            "max_tokens": 10,
        },
    )
    assert token_limited["truncated"] is True
    assert token_limited["truncated_reason"] == "token_limit"
    assert count_tokens(token_limited["code"]) <= 10
    assert token_limited["end_line"] < 5

    zero = call_tool(
        server, "get_file_slice", {"file_path": "empty_lines.py"}
    )
    assert zero["total_lines"] == 0
    assert zero["code"] == ""
    assert zero["truncated"] is False


def test_get_file_slice_validation_and_workspace_containment(
    server, repo: Path, tmp_path: Path
):
    target = repo / "pkg" / "lines.py"
    target.write_text("a\nb\nc\n", encoding="utf-8")
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    def error(arguments: dict) -> str:
        return call_tool_error(server, "get_file_slice", arguments).lower()

    assert "must not be empty" in error({"file_path": " "})
    assert "does not exist" in error({"file_path": "pkg/missing.py"})
    assert "not a regular file" in error({"file_path": "pkg"})
    assert "start_line must be" in error(
        {"file_path": "pkg/lines.py", "start_line": 0}
    )
    assert "end_line must be" in error(
        {"file_path": "pkg/lines.py", "start_line": 3, "end_line": 2}
    )
    assert "beyond file length" in error(
        {"file_path": "pkg/lines.py", "start_line": 10}
    )
    assert "max_lines must be" in error(
        {"file_path": "pkg/lines.py", "max_lines": 0}
    )
    assert "max_lines=401" in error(
        {"file_path": "pkg/lines.py", "max_lines": 401}
    )
    assert "max_tokens must be" in error(
        {"file_path": "pkg/lines.py", "max_tokens": 0}
    )
    assert "max_tokens=4001" in error(
        {"file_path": "pkg/lines.py", "max_tokens": 4001}
    )

    outside = tmp_path / "secret.py"
    outside.write_text("SECRET\n", encoding="utf-8")
    assert "escapes" in error({"file_path": "../secret.py"})
    assert "escapes" in error({"file_path": str(outside)})
    link = repo / "pkg" / "escape.py"
    link.symlink_to(outside)
    assert "escapes" in error({"file_path": "pkg/escape.py"})

    (repo / "pkg" / "big.py").write_text("x = '" + "a" * 100 + "'\n", encoding="utf-8")
    small_limit_server = create_server(
        database=Database(tmp_path / "slice.db"),
        limits=ResourceLimits(max_file_bytes=8),
    )
    call_tool(small_limit_server, "index_repo", {"repo_path": str(repo)})
    message = call_tool_error(
        small_limit_server,
        "get_file_slice",
        {"file_path": "pkg/big.py"},
    )
    assert "exceeds max_file_bytes" in message


def test_get_file_slice_requires_indexed_workspace(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = create_server(database=Database(tmp_path / "uninitialized.db"))
    message = call_tool_error(
        server, "get_file_slice", {"file_path": "some.py"}
    )
    assert "not indexed" in message.lower()


def test_investigate_issue_returns_ranked_excerpts_and_tracks_inspection(
    server, repo: Path
):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    result = call_tool(
        server,
        "investigate_issue",
        {"query": "parse_config incomplete config", "limit": 5, "excerpt_lines": 12},
    )
    assert result["candidates"]
    top = next(
        item for item in result["candidates"] if item["file_path"] == "pkg/core.py"
    )
    assert "symbol" in top["reasons"]
    assert any(
        symbol["name"] == "parse_config" for symbol in top["matched_symbols"]
    )
    assert "def parse_config" in top["excerpt"]
    assert top["excerpt_start_line"] >= 1
    assert result["next_step"]
    audit = call_tool(server, "audit_candidates", {})
    assert "pkg/core.py" in audit["inspected"]

    empty = call_tool_error(server, "investigate_issue", {"query": "   "})
    assert "query must not be empty" in empty


def test_investigate_issue_caps_output_and_compacts_pointers(
    tmp_path: Path, monkeypatch
):
    repo = tmp_path / "many"
    repo.mkdir()
    for index in range(30):
        (repo / f"doc_{index:04d}.py").write_text(
            f"def alpha_token_{index}():\n    return 'beta marker {index}'\n",
            encoding="utf-8",
        )
    monkeypatch.chdir(tmp_path)
    server = create_server(database=Database(tmp_path / "many.db"))
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    result = call_tool(server, "investigate_issue", {"query": "alpha beta marker"})
    assert len(result["candidates"]) == 10
    assert result["other_candidates"]
    assert len(result["other_candidates"]) <= 24
    for pointer in result["other_candidates"]:
        assert set(pointer) == {"file_path", "reasons", "match_line"}


def test_audit_candidates_prioritizes_and_supports_strict_mode(server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    call_tool(server, "search_files", {"query": "unique_util_marker", "limit": 5})
    call_tool(server, "find_callers", {"symbol_name": "parse_config"})
    audit = call_tool(server, "audit_candidates", {})
    assert audit["top_uninspected"]
    assert "pkg/core.py" in audit["top_uninspected"]  # graph-priority candidate ranks first
    strict_result = call_tool(server, "audit_candidates", {"strict": True})
    assert strict_result["strict_failed"] is True
    assert strict_result["clean"] is False
    assert "surfaced candidate" in strict_result["warnings"][0]
    assert "Resolve warnings" in strict_result["next_step"]


def test_audit_candidates_tracks_funnel_and_selection(server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    search_symbols = call_tool(
        server, "search_symbols", {"query": "parse_config", "limit": 10}
    )
    assert any(hit["file_path"] == "pkg/core.py" for hit in search_symbols["results"])
    call_tool(server, "search_files", {"query": "unique_util_marker", "limit": 5})

    initial = call_tool(server, "audit_candidates", {})
    assert initial["inspected"] == []
    assert {"pkg/core.py", "pkg/util.py"}.issubset(set(initial["uninspected"]))
    assert initial["clean"] is False
    assert initial["warnings"]

    call_tool(server, "get_file_slice", {"file_path": "pkg/util.py"})
    checked = call_tool(
        server,
        "audit_candidates",
        {"selected_files": ["pkg/util.py", "pkg/missing.py"]},
    )
    assert checked["inspected"] == ["pkg/util.py"]
    assert checked["omitted_inspected"] == []
    assert checked["unsupported_selected"] == ["pkg/missing.py"]
    assert checked["clean"] is False
    assert any("not inspected via ast-squeeze" in item for item in checked["warnings"])

    # Normal audits with a selection ignore low-signal unread files and inspected
    # omissions; strict turns those into exhaustive advisories.
    call_tool(server, "get_file_slice", {"file_path": "pkg/core.py"})
    normal = call_tool(
        server,
        "audit_candidates",
        {"selected_files": ["pkg/util.py"]},
    )
    assert normal["omitted_inspected"] == ["pkg/core.py"]
    assert normal["clean"] is True
    assert normal["warnings"] == []
    exhaustive = call_tool(
        server,
        "audit_candidates",
        {"selected_files": ["pkg/util.py"], "strict": True},
    )
    assert exhaustive["clean"] is False
    assert exhaustive["strict_failed"] is True
    assert any("omitted from selection" in item for item in exhaustive["warnings"])

    # Explicit re-index resets the session's candidate audit.
    call_tool(server, "index_repo", {"repo_path": str(repo), "force": True})
    call_tool(server, "search_files", {"query": "unique_util_marker", "limit": 5})
    call_tool(server, "get_file_slice", {"file_path": "pkg/util.py"})
    clean = call_tool(
        server, "audit_candidates", {"selected_files": ["pkg/util.py"]}
    )
    assert clean["surfaced"] == ["pkg/util.py"]
    assert clean["inspected"] == ["pkg/util.py"]
    assert clean["uninspected"] == []
    assert clean["selected"] == ["pkg/util.py"]
    assert clean["omitted_inspected"] == []
    assert clean["unsupported_selected"] == []
    assert clean["warnings"] == []
    assert clean["clean"] is True
    assert clean["strict_failed"] is False
    assert clean["next_step"] == (
        "Selection is clean; finalize using final_files as your final JSON files list: "
        "pkg/util.py."
    )
    assert clean["final_files"] == ["pkg/util.py"]


def test_audit_candidates_reviews_explicit_omissions_without_blocking(
    server, repo: Path
):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    call_tool(server, "search_files", {"query": "unique_util_marker", "limit": 5})
    call_tool(server, "search_files", {"query": "unique_util_marker", "limit": 5})
    call_tool(server, "get_file_slice", {"file_path": "pkg/util.py"})
    call_tool(server, "get_file_slice", {"file_path": "pkg/core.py"})
    audit = call_tool(
        server,
        "audit_candidates",
        {"selected_files": ["pkg/core.py"]},
    )
    assert audit["clean"] is False
    assert audit["strict_failed"] is False
    assert audit["review_omitted"] == ["pkg/util.py"]
    assert any("pkg/util.py" in item for item in audit["warnings"])
    assert "pkg/util.py" in audit["next_step"]


def test_audit_candidates_selection_flags_uninspected_priority_candidate(
    server, repo: Path
):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    call_tool(server, "search_files", {"query": "unique_util_marker", "limit": 5})
    call_tool(server, "get_file_slice", {"file_path": "pkg/util.py"})
    call_tool(server, "find_callers", {"symbol_name": "parse_config"})
    audit = call_tool(
        server,
        "audit_candidates",
        {"selected_files": ["pkg/util.py"]},
    )
    assert audit["clean"] is False
    assert any("prioritized candidate" in item for item in audit["warnings"])


def test_body_validation_errors_and_compatible_argument_forms(server, repo: Path):
    call_tool(server, "index_repo", {"repo_path": str(repo)})
    hit = next(
        item
        for item in call_tool(server, "search_symbols", {"query": "parse_config"})["results"]
        if item["qualified_name"] == "parse_config"
    )

    message = call_tool_error(server, "get_symbol_body", {})
    assert "provide symbol_id or qualified_name" in message.lower()
    message = call_tool_error(server, "get_symbol_body", {"qualified_name": "   "})
    assert "must not be empty" in message.lower()

    matching_pair = call_tool(
        server,
        "get_symbol_body",
        {"symbol_id": hit["id"], "qualified_name": "parse_config"},
    )
    assert matching_pair["qualified_name"] == "parse_config"
    assert matching_pair["ambiguous_matches"] == 0

    mismatch = call_tool_error(
        server,
        "get_symbol_body",
        {"symbol_id": hit["id"], "qualified_name": "Engine.run"},
    )
    assert "does not match" in mismatch
    assert "Omit one argument" in mismatch

    message = call_tool_error(server, "get_symbol_body", {"qualified_name": "does.not.exist"})
    assert "No symbol matching" in message
    assert "search_symbols" in message

    message = call_tool_error(server, "get_symbol_body", {"symbol_id": 0})
    assert "No symbol with id=0" in message
    assert "positive id" in message

    path_hinted = call_tool(
        server,
        "get_symbol_body",
        {"qualified_name": "pkg/core.py::Engine.run", "context_lines": 0},
    )
    assert path_hinted["qualified_name"] == "Engine.run"
    wrong_path = call_tool_error(
        server,
        "get_symbol_body",
        {"qualified_name": "web/app.ts::Engine.run"},
    )
    assert "No symbol matching" in wrong_path
    assert "file 'web/app.ts'" in wrong_path

    wrong_long_path = call_tool_error(
        server,
        "get_symbol_body",
        {"qualified_name": "other/core.py::Engine.run"},
    )
    assert "other/core.py" in wrong_long_path


def test_get_symbol_body_rejects_ambiguous_and_offers_actionable_error(
    tmp_path: Path, server
):
    repo = tmp_path / "ambiguous"
    repo.mkdir()
    (repo / "a.py").write_text("def duplicate():\n    return 1\n", encoding="utf-8")
    (repo / "b.py").write_text("def duplicate():\n    return 2\n", encoding="utf-8")
    call_tool(server, "index_repo", {"repo_path": str(repo)})

    message = call_tool_error(
        server, "get_symbol_body", {"qualified_name": "duplicate"}
    )
    assert "Ambiguous qualified_name='duplicate'" in message
    assert "a.py" in message and "b.py" in message
    assert "symbol_ids" in message

    hinted = call_tool(
        server, "get_symbol_body", {"qualified_name": "b.py::duplicate"}
    )
    assert "return 2" in hinted["code"]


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
    assert result["truncated"] is True
    assert set(result) == {"exit_code", "timed_out", "truncated", "text"}
    assert "\x1b" not in result["text"]
    assert "[repeated 30x]" in result["text"]
    assert "ERROR: final failure" in result["text"]

    savings = call_tool(server, "get_token_savings", {})
    assert savings["runs"] >= 1
    assert savings["saved_tokens"] > 0
    assert any(row["tool_name"] == "run_compact_cmd" for row in savings["by_tool"])


def test_run_compact_cmd_short_output_skips_compressor(
    monkeypatch, server, repo: Path
):
    def fail_compress(*args, **kwargs):
        raise AssertionError("short output should not invoke compression")

    monkeypatch.setattr(server_module, "compress_terminal_output_result", fail_compress)
    result = call_tool(
        server,
        "run_compact_cmd",
        {"command": "printf 'short output\\n'", "cwd": str(repo)},
    )
    assert set(result) == {"exit_code", "timed_out", "truncated", "text"}
    assert result == {
        "exit_code": 0,
        "timed_out": False,
        "truncated": False,
        "text": "short output\n",
    }

    empty = call_tool(
        server,
        "run_compact_cmd",
        {"command": "true", "cwd": str(repo)},
    )
    assert empty["exit_code"] == 0
    assert empty["timed_out"] is False
    assert empty["truncated"] is False
    assert empty["text"] == ""


def test_run_compact_cmd_preserves_stdout_stderr_and_exit_status(server, repo: Path):
    script = (
        "import sys; print('stdout-line'); print('stderr-line', file=sys.stderr); "
        "sys.exit(7)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    result = call_tool(
        server,
        "run_compact_cmd",
        {"command": command, "cwd": str(repo), "timeout_sec": 10},
    )
    assert result["exit_code"] == 7
    assert result["timed_out"] is False
    assert result["truncated"] is False
    assert result["text"] == "stdout-line\n[stderr]\nstderr-line\n"


def test_run_compact_cmd_output_cap_is_reported(monkeypatch, server, repo: Path):
    monkeypatch.setattr(server_module, "MAX_COMMAND_BYTES", 128)
    script = "import sys; sys.stdout.write('A' * 5000)"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    result = call_tool(
        server,
        "run_compact_cmd",
        {"command": command, "cwd": str(repo), "max_tokens": 100},
    )
    assert result["truncated"] is True
    assert result["exit_code"] != 0
    assert count_tokens(result["text"]) <= 140


def test_run_compact_cmd_long_output_is_bounded(server, repo: Path):
    script = (
        "import sys\n"
        "for _ in range(200): print('INFO repeated log line ' + 'x' * 40)\n"
        "print('ERROR final failure')\n"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"
    result = call_tool(
        server,
        "run_compact_cmd",
        {"command": command, "cwd": str(repo), "max_tokens": 120},
    )
    assert result["exit_code"] == 0
    assert result["truncated"] is True
    assert "[repeated 200x]" in result["text"]
    assert "ERROR final failure" in result["text"]
    assert count_tokens(result["text"]) <= 140

    tiny_budget = call_tool(
        server,
        "run_compact_cmd",
        {"command": "printf '%s' '" + ("word " * 200) + "'", "cwd": str(repo), "max_tokens": 32},
    )
    assert tiny_budget["truncated"] is True
    assert count_tokens(tiny_budget["text"]) <= 50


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
    assert result["exit_code"] == -9

    message = call_tool_error(
        server, "run_compact_cmd", {"command": "echo hi", "cwd": str(repo / "nope")}
    )
    assert "not a directory" in message.lower()

    file_path = repo / "not-a-dir.txt"
    file_path.write_text("x", encoding="utf-8")
    message = call_tool_error(
        server, "run_compact_cmd", {"command": "echo hi", "cwd": str(file_path)}
    )
    assert "not a directory" in message.lower()

    message = call_tool_error(server, "run_compact_cmd", {"command": "   "})
    assert "must not be empty" in message.lower()

    message = call_tool_error(
        server, "run_compact_cmd", {"command": "x" * 4_001, "cwd": str(repo)}
    )
    assert "too long" in message.lower()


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


def test_index_repo_reuses_up_to_date_index(server, repo: Path):
    first = call_tool(server, "index_repo", {"repo_path": str(repo)})
    assert first["reused"] is False
    second = call_tool(server, "index_repo", {"repo_path": str(repo)})
    assert second["reused"] is True
    assert second["files_indexed"] == 0
    assert second["files_unchanged"] >= 4
    assert second["aborted"] is False

    core = repo / "pkg" / "core.py"
    core.write_text(
        core.read_text(encoding="utf-8") + "\n\ndef fresh_reuse_marker():\n    return 1\n",
        encoding="utf-8",
    )
    changed = call_tool(server, "index_repo", {"repo_path": str(repo)})
    assert changed["reused"] is False
    assert changed["files_indexed"] == 1
    hit = call_tool(server, "search_symbols", {"query": "fresh_reuse_marker"})
    assert hit["count"] == 1

    forced = call_tool(server, "index_repo", {"repo_path": str(repo), "force": True})
    assert forced["reused"] is False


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
