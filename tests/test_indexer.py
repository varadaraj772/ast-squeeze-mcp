from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ast_squeeze_mcp import memory as memory_module
from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.indexer import Indexer, iter_source_files
from ast_squeeze_mcp.memory import MemoryGuardError, ResourceLimits


def _symbol_names(db: Database, query: str) -> set[str]:
    return {row["qualified_name"] for row in db.search_symbols(query, limit=50)}


def test_indexes_python_typescript_and_javascript(indexed, db: Database, repo: Path):
    assert indexed.files_indexed >= 4
    assert indexed.symbols_indexed >= 15
    assert indexed.files_skipped_binary == 1
    assert indexed.files_skipped_empty == 1

    stats = db.stats()
    languages = {row["language"] for row in stats["languages"]}
    assert {"python", "typescript", "javascript"} <= languages

    names = _symbol_names(db, "parse_config")
    assert "parse_config" in names
    assert "Engine" in _symbol_names(db, "Engine")

    ts_rows = db.search_symbols("multiply", kind="function", limit=10)
    assert any(row["name"] == "multiply" for row in ts_rows)
    multiply = next(row for row in ts_rows if row["name"] == "multiply")
    assert "Math helpers." in multiply["docstring"]
    assert any(
        row["qualified_name"] == "Calculator.add" for row in db.search_symbols("add", limit=20)
    )
    assert any(row["qualified_name"] == "double" for row in db.search_symbols("double", limit=20))
    assert any(row["kind"] == "interface" for row in db.search_symbols("Shape", limit=10))
    assert any(row["name"] == "greet" for row in db.search_symbols("greet", limit=10))


def test_symbol_metadata_and_fts_expansion(indexed, db: Database):
    rows = db.search_symbols("config", limit=10)
    assert rows, "FTS should match config inside parse_config via expanded search text"
    row = next(row for row in rows if row["name"] == "parse_config")
    assert row["qualified_name"] == "parse_config"
    assert row["signature"].startswith("def parse_config(path)")
    assert "Parse a config file." in row["docstring"]

    run = db.search_symbols("Engine.run", limit=10)
    assert run and run[0]["qualified_name"] == "Engine.run"
    assert run[0]["signature"].startswith("def run(self)")


def test_ignored_directories_and_binaries(indexed, db: Database, repo: Path):
    assert _symbol_names(db, "should_not_exist") == set()
    assert _symbol_names(db, "git_only_symbol") == set()
    assert _symbol_names(db, "cached_only_symbol") == set()
    assert _symbol_names(db, "binary_only_symbol") == set()

    files = {row["file_path"] for row in db.search_symbols("marker", limit=10)}
    assert all("node_modules" not in path and ".git" not in path for path in files)

    walked = {path.name for path in iter_source_files(repo)}
    assert "core.py" in walked
    assert "app.ts" in walked
    assert "legacy.js" in walked
    assert "hidden.py" not in walked


def test_incremental_skip_and_update(indexer: Indexer, repo: Path, db: Database):
    first = indexer.index_repo(repo)
    assert first.files_indexed >= 4

    second = indexer.index_repo(repo)
    assert second.files_indexed == 0
    assert second.files_unchanged >= 4
    assert second.files_deleted == 0

    core = repo / "pkg" / "core.py"
    with core.open("a", encoding="utf-8") as handle:
        handle.write("\n\ndef brand_new_symbol():\n    return load_file('x')\n")

    third = indexer.index_repo(repo)
    assert third.files_indexed == 1
    assert "brand_new_symbol" in _symbol_names(db, "brand_new_symbol")

    fourth = indexer.index_repo(repo, force=True)
    assert (
        fourth.files_indexed
        == fourth.files_scanned - fourth.files_skipped_binary - fourth.files_skipped_empty
    )


def test_deleted_files_are_purged_with_symbols_and_edges(
    indexer: Indexer, repo: Path, db: Database
):
    indexer.index_repo(repo)
    util = repo / "pkg" / "util.py"
    assert "unique_util_marker" in _symbol_names(db, "unique_util_marker")
    util.unlink()

    result = indexer.index_repo(repo)
    assert result.files_deleted == 1
    assert _symbol_names(db, "unique_util_marker") == set()
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM symbols WHERE name = 'unique_util_marker'"
            ).fetchone()[0]
            == 0
        )


def test_file_truncated_to_empty_purges_stale_symbols(indexer: Indexer, repo: Path, db: Database):
    indexer.index_repo(repo)
    core = repo / "pkg" / "core.py"
    assert "parse_config" in _symbol_names(db, "parse_config")

    core.write_text("", encoding="utf-8")
    result = indexer.index_repo(repo)
    assert result.files_skipped_empty >= 2  # package __init__.py + core.py
    assert _symbol_names(db, "parse_config") == set()
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM files WHERE path = ?", (str(core.resolve()),)
            ).fetchone()[0]
            == 0
        )


def test_deletion_sync_is_scoped_to_the_indexed_root(
    indexer: Indexer, repo: Path, tmp_path: Path, db: Database
):
    other = tmp_path / "other_repo"
    other.mkdir()
    (other / "other.py").write_text("def other_repo_symbol():\n    return 1\n", encoding="utf-8")

    indexer.index_repo(repo)
    indexer.index_repo(other)
    assert "other_repo_symbol" in _symbol_names(db, "other_repo_symbol")
    assert db.stats()["files"] >= 5

    (repo / "pkg" / "util.py").unlink()
    result = indexer.index_repo(repo)
    assert result.files_deleted == 1
    assert "other_repo_symbol" in _symbol_names(db, "other_repo_symbol")
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM files WHERE path = ?",
                (str((other / "other.py").resolve()),),
            ).fetchone()[0]
            == 1
        )


def test_row_caps_force_smaller_batches(tmp_path: Path, repo: Path, db: Database):
    small_batches = Indexer(
        db,
        ResourceLimits(batch_size=200, max_batch_symbols=1, max_batch_edges=1),
    )
    result = small_batches.index_repo(repo)
    assert result.files_indexed >= 4
    assert result.batches_committed > 1
    assert db.stats()["symbols"] == result.symbols_indexed


def test_empty_search_query_returns_no_rows(indexed, db: Database):
    assert db.search_symbols("") == []
    assert db.search_symbols("   ") == []


def test_oversized_file_is_skipped(indexer: Indexer, repo: Path, db: Database):
    big = repo / "big.py"
    with big.open("w", encoding="utf-8") as handle:
        handle.write("def huge_function():\n    return 1\n")
        handle.write("#" * (2 * 1024 * 1024 + 128))
        handle.write("\n")

    result = indexer.index_repo(repo)
    assert result.files_skipped_large == 1
    assert _symbol_names(db, "huge_function") == set()


def test_configurable_file_cap(tmp_path: Path):
    repo = tmp_path / "small"
    repo.mkdir()
    (repo / "a.py").write_text("def x():\n    return 1\n" * 30, encoding="utf-8")
    db = Database(tmp_path / "cap.db")
    result = Indexer(db, ResourceLimits(max_file_bytes=32)).index_repo(repo)
    assert result.files_skipped_large == 1
    assert db.stats()["symbols"] == 0


def test_call_edges_and_qualified_names(indexed, db: Database):
    rows = db.caller_rows(["load_file"])
    assert any(row["qualified_name"] == "parse_config" for row in rows)

    rows = db.caller_rows(["multiply"])
    callers = {row["qualified_name"] for row in rows}
    assert "Calculator.add" in callers
    assert "double" in callers

    rows = db.caller_rows(["run"])
    assert any(row["qualified_name"] == "Engine.helper" for row in rows)
    assert any(row["via_name"] == "self.run" for row in rows)


def test_ram_guard_raises_with_concrete_numbers(monkeypatch):
    fake = SimpleNamespace(total=16 * 1024**3, available=128 * 1024**2, percent=99.0)
    monkeypatch.setattr(memory_module.psutil, "virtual_memory", lambda: fake)
    with pytest.raises(MemoryGuardError) as excinfo:
        memory_module.check_available_ram(512)
    message = str(excinfo.value)
    assert "128 MiB available" in message
    assert "16384 MiB" in message
    assert "floor is 512 MiB" in message


def test_indexer_preflight_respects_ram_floor(monkeypatch, indexer: Indexer, repo: Path):
    def blocked(*args, **kwargs):
        raise MemoryGuardError("Insufficient free RAM to run safely: 10 MiB available")

    monkeypatch.setattr("ast_squeeze_mcp.indexer.check_available_ram", blocked)
    with pytest.raises(MemoryGuardError):
        indexer.index_repo(repo)


def test_mid_run_ram_abort_flushes_partial_batch(
    monkeypatch, indexer: Indexer, repo: Path, db: Database
):
    import ast_squeeze_mcp.indexer as indexer_module

    real_check = indexer_module.check_available_ram
    calls = 0

    def flaky(min_free_mb=512):
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_check(min_free_mb)
        raise MemoryGuardError("Insufficient free RAM to run safely: 64 MiB available")

    monkeypatch.setattr(indexer_module, "check_available_ram", flaky)
    result = indexer.index_repo(repo)

    assert result.aborted is True
    assert "Insufficient free RAM" in (result.abort_reason or "")
    assert result.batches_committed >= 1
    assert result.files_indexed >= 2
    assert result.files_deleted == 0  # incomplete walks never purge
    assert db.stats()["files"] >= 2


def test_sqlite_pragmas_are_bounded(db: Database):
    with db.connect() as conn:
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -16000
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_mtime_only_touch_does_not_reparse(indexer: Indexer, repo: Path, db: Database):
    indexer.index_repo(repo)
    core = repo / "pkg" / "core.py"
    stat = core.stat()
    os.utime(core, (stat.st_atime + 10, stat.st_mtime + 10))

    result = indexer.index_repo(repo)
    assert result.files_indexed == 0
    assert result.files_unchanged >= 4
    with db.connect() as conn:
        row = conn.execute(
            "SELECT mtime, sha256 FROM files WHERE path = ?", (str(core.resolve()),)
        ).fetchone()
    assert row is not None
    assert row["mtime"] == pytest.approx(core.stat().st_mtime)
