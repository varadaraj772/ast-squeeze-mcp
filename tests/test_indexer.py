from __future__ import annotations

import hashlib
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


def test_symbol_context_indexes_body_identifiers_and_comments(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "feature.py").write_text(
        '''def handle_request(value):
    """Handle a request."""
    # RETRY_TOKEN policy marker
    quota_policy = "billing_quota"
    retry_token = normalize_retry_token(value)
    return quota_policy, retry_token
''',
        encoding="utf-8",
    )
    (repo / "web.ts").write_text(
        """// FEATURE_FLAG rollout marker
export function renderBanner(value: number): string {
  // LEGACY_BANNER fallback
  const retryBudget = value + 1;
  return `banner ${retryBudget}`;
}
""",
        encoding="utf-8",
    )
    db = Database(tmp_path / "index.db")
    Indexer(db, ResourceLimits()).index_repo(repo)
    for query in ("RETRY_TOKEN", "billing_quota", "policy"):
        assert "handle_request" in _symbol_names(db, query)
    for query in ("FEATURE_FLAG", "LEGACY_BANNER", "banner"):
        assert "renderBanner" in _symbol_names(db, query)
    with db.connect() as conn:
        row = conn.execute(
            "SELECT search_text FROM symbols WHERE name = ?", ("handle_request",)
        ).fetchone()
    assert row is not None
    assert len(row[0]) <= 8_000
    assert "retry" in row[0].lower()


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
    assert first.reused is False

    second = indexer.index_repo(repo)
    assert second.reused is True
    assert second.files_indexed == 0
    assert second.files_unchanged >= 4
    assert second.files_deleted == 0

    core = repo / "pkg" / "core.py"
    with core.open("a", encoding="utf-8") as handle:
        handle.write("\n\ndef brand_new_symbol():\n    return load_file('x')\n")

    third = indexer.index_repo(repo)
    assert third.reused is False
    assert third.files_indexed == 1
    assert "brand_new_symbol" in _symbol_names(db, "brand_new_symbol")

    fourth = indexer.index_repo(repo, force=True)
    assert fourth.reused is False
    assert fourth.files_indexed == fourth.files_scanned - fourth.files_skipped_binary


def test_valid_index_reuse_avoids_hash_and_link_work(
    monkeypatch, indexer: Indexer, repo: Path
):
    import ast_squeeze_mcp.indexer as indexer_module

    indexer.index_repo(repo)

    def fail_hash(*args, **kwargs):
        raise AssertionError("up-to-date index must not re-hash files")

    def fail_link(*args, **kwargs):
        raise AssertionError("up-to-date index must not rerun the linker")

    monkeypatch.setattr(indexer_module, "_hash_file", fail_hash)
    monkeypatch.setattr(indexer_module, "link_edges", fail_link)
    reused = indexer.index_repo(repo)
    assert reused.reused is True
    assert reused.files_indexed == 0
    assert reused.aborted is False


def test_skipped_file_change_invalidates_reuse(indexer: Indexer, repo: Path):
    indexer.index_repo(repo)
    assert indexer.index_repo(repo).reused is True

    binary = repo / "binary.py"
    binary.write_text("def now_textual_symbol():\n    return 1\n", encoding="utf-8")
    changed = indexer.index_repo(repo)
    assert changed.reused is False
    assert changed.files_indexed == 1
    assert "now_textual_symbol" in _symbol_names(indexer.db, "now_textual_symbol")
    assert indexer.index_repo(repo).reused is True


def test_incomplete_index_is_not_reused(
    monkeypatch, indexer: Indexer, repo: Path, db: Database
):
    import ast_squeeze_mcp.indexer as indexer_module

    real_check = indexer_module.check_available_ram
    calls = 0

    def fail_mid_run(min_free_mb=512):
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_check(min_free_mb)
        raise MemoryGuardError("Insufficient free RAM to run safely: 10 MiB available")

    monkeypatch.setattr(indexer_module, "check_available_ram", fail_mid_run)
    failed = indexer.index_repo(repo)
    assert failed.aborted is True
    assert failed.reused is False
    assert db.get_metadata(f"index_status:{repo.resolve()}") == "incomplete"

    monkeypatch.setattr(indexer_module, "check_available_ram", real_check)
    rebuilt = indexer.index_repo(repo)
    assert rebuilt.aborted is False
    assert rebuilt.reused is False
    assert rebuilt.files_indexed >= 1
    assert db.stats()["files"] >= 5
    assert db.get_metadata(f"index_status:{repo.resolve()}") == "complete"

    reused = indexer.index_repo(repo)
    assert reused.reused is True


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
        row = conn.execute(
            "SELECT size_bytes FROM files WHERE path = ?", (str(core.resolve()),)
        ).fetchone()
    assert row is not None
    assert row["size_bytes"] == 0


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


def test_import_aliases_resolve_to_exact_modules(indexer: Indexer, link_repo: Path, db: Database):
    result = indexer.index_repo(link_repo)
    assert result.resolution_counts["EXACT_IMPORT"] >= 6
    assert result.resolution_counts["SAME_CLASS_OR_FILE"] >= 2
    assert result.resolution_counts["NAME_FALLBACK"] >= 1
    assert result.resolution_counts["UNRESOLVED"] >= 1

    use_auth = db.symbol_index_for_name("use_auth")[0]
    rows = db.callee_rows_by_caller_ids([int(use_auth["id"])], limit=20)
    assert rows
    assert all(row["resolution_tier"] == "EXACT_IMPORT" for row in rows)
    assert all(str(row["resolved_file_path"]).endswith("pkg/auth.py") for row in rows)

    use_billing = db.symbol_index_for_name("use_billing")[0]
    rows = db.callee_rows_by_caller_ids([int(use_billing["id"])], limit=20)
    assert rows and all(str(row["resolved_file_path"]).endswith("pkg/billing.py") for row in rows)

    for caller_name in ("use_math", "use_namespace"):
        caller = db.symbol_index_for_name(caller_name)[0]
        rows = db.callee_rows_by_caller_ids([int(caller["id"])], limit=20)
        assert rows
        assert all(row["resolution_tier"] == "EXACT_IMPORT" for row in rows)
        assert all(str(row["resolved_file_path"]).endswith("web/math.ts") for row in rows)

    with db.connect() as conn:
        imports = conn.execute(
            "SELECT alias, target_path FROM imports WHERE alias = 'v'"
        ).fetchall()
    assert imports and str(imports[0]["target_path"]).endswith("pkg/auth.py")


def test_resolution_tier_precedence_and_false_positive_filter(
    indexer: Indexer, link_repo: Path, db: Database
):
    indexer.index_repo(link_repo)

    check = db.symbol_index_for_name("AuthService.check")[0]
    rows = db.callee_rows_by_caller_ids([int(check["id"])], limit=10)
    assert rows[0]["resolution_tier"] == "SAME_CLASS_OR_FILE"
    assert rows[0]["resolved_qualified_name"] == "AuthService.validate"

    local = db.symbol_index_for_name("call_local")[0]
    rows = db.callee_rows_by_caller_ids([int(local["id"])], limit=10)
    assert rows[0]["resolution_tier"] == "SAME_CLASS_OR_FILE"
    assert str(rows[0]["resolved_file_path"]).endswith("pkg/precedence.py")

    loose = db.symbol_index_for_name("loose")[0]
    rows = db.callee_rows_by_caller_ids([int(loose["id"])], limit=10)
    assert rows[0]["resolution_tier"] == "NAME_FALLBACK"
    assert str(rows[0]["resolved_file_path"]).endswith("pkg/orphan.py")

    missing = db.symbol_index_for_name("call_missing")[0]
    rows = db.callee_rows_by_caller_ids([int(missing["id"])], limit=10)
    assert len(rows) == 1
    assert rows[0]["resolution_tier"] == "UNRESOLVED"
    assert rows[0]["callee_symbol_id"] is None

    ghost = db.symbol_index_for_name("ghost")[0]
    assert db.caller_rows_by_callee_ids([int(ghost["id"])]) == []

    with db.connect() as conn:
        unresolved = conn.execute(
            "SELECT COUNT(*) FROM edges WHERE resolution_tier = 'UNRESOLVED'"
        ).fetchone()[0]
    assert unresolved >= 1


def test_v1_schema_migrates_and_forces_reindex(tmp_path: Path):
    path = tmp_path / "v1.db"
    conn = __import__("sqlite3").connect(path)
    conn.executescript(
        """
        CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, mtime REAL NOT NULL,
            size_bytes INTEGER NOT NULL, language TEXT NOT NULL, indexed_at TEXT NOT NULL);
        CREATE TABLE symbols(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            qualified_name TEXT NOT NULL, kind TEXT NOT NULL,
            file_path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
            start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
            start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL,
            signature TEXT NOT NULL DEFAULT '', docstring TEXT NOT NULL DEFAULT '',
            search_text TEXT NOT NULL DEFAULT '');
        CREATE TABLE edges(id INTEGER PRIMARY KEY AUTOINCREMENT,
            caller_id INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
            callee_name TEXT NOT NULL, edge_type TEXT NOT NULL DEFAULT 'call',
            line_number INTEGER NOT NULL DEFAULT 0);
        CREATE VIRTUAL TABLE symbols_fts USING fts5(
            name, qualified_name, signature, docstring, search_text,
            content='symbols', content_rowid='id');
        CREATE TABLE compressions(id INTEGER PRIMARY KEY AUTOINCREMENT, tool_name TEXT NOT NULL,
            raw_tokens INTEGER NOT NULL, compressed_tokens INTEGER NOT NULL,
            saved_tokens INTEGER NOT NULL, timestamp TEXT NOT NULL);
        INSERT INTO files VALUES('/tmp/a.py', 'abc', 1.0, 10, 'python', 'now');
        INSERT INTO symbols(name, qualified_name, kind, file_path, start_line, end_line,
            start_byte, end_byte) VALUES('f', 'f', 'function', '/tmp/a.py', 1, 2, 0, 4);
        INSERT INTO edges(caller_id, callee_name) VALUES(1, 'g');
        PRAGMA user_version = 1;
        """
    )
    conn.commit()
    conn.close()

    db = Database(path)
    with db.connect() as migrated:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == 5
        columns = [row[1] for row in migrated.execute("PRAGMA table_info(edges)")]
        assert "callee_symbol_id" in columns
        assert "resolution_tier" in columns
        assert migrated.execute("SELECT COUNT(*) FROM imports").fetchone()[0] == 0
        assert migrated.execute("SELECT COUNT(*) FROM local_bindings").fetchone()[0] == 0
        import_columns = [row[1] for row in migrated.execute("PRAGMA table_info(imports)")]
        assert "missing_internal" in import_columns
        assert migrated.execute("SELECT sha256 FROM files").fetchone()[0] == ""
        assert migrated.execute("SELECT COUNT(*) FROM file_search").fetchone()[0] == 0
        tables = {
            row[0]
            for row in migrated.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"file_search", "file_search_fts"} <= tables


def test_v4_schema_migrates_file_search_and_clears_complete_status(tmp_path: Path):
    import sqlite3

    path = tmp_path / "v4.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE files(path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, mtime REAL NOT NULL,
            size_bytes INTEGER NOT NULL, language TEXT NOT NULL, indexed_at TEXT NOT NULL);
        CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO files VALUES('/tmp/a.py', 'abc', 1.0, 10, 'python', 'now');
        INSERT INTO metadata VALUES('index_status:/tmp/repo', 'complete');
        PRAGMA user_version = 4;
        """
    )
    conn.commit()
    conn.close()

    db = Database(path)
    with db.connect() as migrated:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == 5
        assert migrated.execute("SELECT sha256 FROM files").fetchone()[0] == ""
        assert migrated.execute("SELECT COUNT(*) FROM metadata").fetchone()[0] == 0
        tables = {
            row[0]
            for row in migrated.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"file_search", "file_search_fts"} <= tables


def test_external_builtin_calls_and_barrel_reexports(
    indexer: Indexer, link_repo: Path, db: Database
):
    result = indexer.index_repo(link_repo)
    assert result.resolution_counts["EXTERNAL_OR_BUILTIN"] >= 6
    assert result.resolution_counts["EXACT_IMPORT"] >= 6
    assert result.resolution_counts["UNRESOLVED"] >= 1

    external = db.symbol_index_for_name("use_external")[0]
    rows = db.callee_rows_by_caller_ids([int(external["id"])], limit=30)
    assert rows
    assert all(row["resolution_tier"] == "EXTERNAL_OR_BUILTIN" for row in rows)
    assert all(row["callee_symbol_id"] is None for row in rows)

    barrel = db.symbol_index_for_name("use_barrel")[0]
    rows = db.callee_rows_by_caller_ids([int(barrel["id"])], limit=10)
    assert len(rows) == 1
    assert rows[0]["resolution_tier"] == "EXACT_IMPORT"
    assert str(rows[0]["resolved_file_path"]).endswith("pkg/barrel/impl.py")
    assert rows[0]["resolved_qualified_name"] == "reexported"

    ts_barrel = db.symbol_index_for_name("use_ts_barrel")[0]
    rows = db.callee_rows_by_caller_ids([int(ts_barrel["id"])], limit=10)
    assert len(rows) == 1
    assert rows[0]["resolution_tier"] == "EXACT_IMPORT"
    assert str(rows[0]["resolved_file_path"]).endswith("web/math.ts")
    assert rows[0]["resolved_qualified_name"] == "multiply"

    with db.connect() as conn:
        exports = conn.execute(
            "SELECT COUNT(*) FROM imports WHERE import_type IN ('ts_export', 'ts_export_star')"
        ).fetchone()[0]
    assert exports == 1


def test_local_alias_bindings_resolve_exact_import(indexer: Indexer, link_repo: Path, db: Database):
    indexer.index_repo(link_repo)

    with db.connect() as conn:
        rows = conn.execute(
            "SELECT alias, expression, scope FROM local_bindings ORDER BY alias"
        ).fetchall()
    aliases = {str(row["alias"]) for row in rows}
    assert {"module_alias", "symbol_alias", "local_check"} <= aliases

    for caller_name in ("call_module_alias", "call_symbol_alias"):
        caller = db.symbol_index_for_name(caller_name)[0]
        edges = db.callee_rows_by_caller_ids([int(caller["id"])], limit=10)
        assert len(edges) == 1
        assert edges[0]["resolution_tier"] == "EXACT_IMPORT"
        assert str(edges[0]["resolved_file_path"]).endswith("pkg/auth.py")
        assert edges[0]["resolved_qualified_name"] == "validate"

    nested = db.symbol_index_for_name("outer_alias.inner")[0]
    edges = db.callee_rows_by_caller_ids([int(nested["id"])], limit=10)
    assert len(edges) == 1
    assert edges[0]["resolution_tier"] == "EXACT_IMPORT"
    assert str(edges[0]["resolved_file_path"]).endswith("pkg/auth.py")


def test_pytest_fixture_calls_are_external(indexer: Indexer, link_repo: Path, db: Database):
    indexer.index_repo(link_repo)
    caller = db.symbol_index_for_name("use_fixtures")[0]
    edges = db.callee_rows_by_caller_ids([int(caller["id"])], limit=30)
    assert len(edges) >= 7
    assert all(edge["resolution_tier"] == "EXTERNAL_OR_BUILTIN" for edge in edges)
    assert all(edge["callee_symbol_id"] is None for edge in edges)


def test_dynamic_callback_and_attribute_tiers(tmp_path: Path):
    repo = tmp_path / "dynamic"
    repo.mkdir()
    (repo / "dynamic.py").write_text(
        """def callback_param(cb):
    return cb()


def dispatch(args):
    return args.handler()


def dynamic_alias(obj):
    recorder = getattr(obj, "record", None)
    return recorder()
""",
        encoding="utf-8",
    )
    db = Database(tmp_path / "dynamic.db")
    Indexer(db).index_repo(repo)

    for caller_name, callee_name, expected in (
        ("callback_param", "cb", "DYNAMIC_CALLBACK"),
        ("dispatch", "args.handler", "DYNAMIC_ATTRIBUTE"),
        ("dynamic_alias", "recorder", "DYNAMIC_ATTRIBUTE"),
    ):
        caller = db.symbol_index_for_name(caller_name)[0]
        rows = db.callee_rows_by_caller_ids([int(caller["id"])], limit=10)
        row = next(item for item in rows if item["callee_name"] == callee_name)
        assert row["resolution_tier"] == expected
        assert row["callee_symbol_id"] is None


def test_deleted_local_module_stays_internal_unresolved(tmp_path: Path):
    repo = tmp_path / "deleted_module"
    repo.mkdir()
    (repo / "database.py").write_text("def fetch_value(x):\n    return x + 1\n", encoding="utf-8")
    (repo / "repository.py").write_text(
        "from database import fetch_value as fv\n\ndef load_record(x):\n    return fv(x)\n",
        encoding="utf-8",
    )
    (repo / "thirdparty.py").write_text(
        "import external_pkg\n\ndef external_call():\n    return external_pkg.func()\n",
        encoding="utf-8",
    )
    db = Database(tmp_path / "deleted.db")
    indexer = Indexer(db)
    indexer.index_repo(repo)

    with db.connect() as conn:
        edge = conn.execute(
            "SELECT e.resolution_tier, e.callee_symbol_id FROM edges e "
            "JOIN symbols c ON c.id = e.caller_id "
            "WHERE c.name = 'load_record' AND e.callee_name = 'fv'"
        ).fetchone()
    assert edge["resolution_tier"] == "EXACT_IMPORT"
    assert edge["callee_symbol_id"] is not None

    (repo / "database.py").unlink()
    scan = indexer.fast_changes(repo)
    result = indexer.index_paths(repo, scan.changed, scan.deleted)
    assert result.files_deleted == 1

    with db.connect() as conn:
        edge = conn.execute(
            "SELECT e.resolution_tier, e.callee_symbol_id FROM edges e "
            "JOIN symbols c ON c.id = e.caller_id "
            "WHERE c.name = 'load_record' AND e.callee_name = 'fv'"
        ).fetchone()
        deleted_symbols = conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE file_path LIKE ?",
            (str((repo / "database.py").resolve()),),
        ).fetchone()[0]
        external = conn.execute(
            "SELECT e.resolution_tier FROM edges e JOIN symbols c ON c.id = e.caller_id "
            "WHERE c.name = 'external_call' AND e.callee_name = 'external_pkg.func'"
        ).fetchone()[0]
        flag = conn.execute(
            "SELECT missing_internal FROM imports WHERE file_path = ? AND alias = 'fv'",
            (str((repo / "repository.py").resolve()),),
        ).fetchone()[0]
    assert edge["resolution_tier"] == "UNRESOLVED"
    assert edge["callee_symbol_id"] is None
    assert deleted_symbols == 0
    assert external == "EXTERNAL_OR_BUILTIN"
    assert flag == 1

    # A later full link pass must not lose the missing-internal distinction.
    indexer.index_repo(repo)
    with db.connect() as conn:
        edge = conn.execute(
            "SELECT e.resolution_tier, e.callee_symbol_id FROM edges e "
            "JOIN symbols c ON c.id = e.caller_id "
            "WHERE c.name = 'load_record' AND e.callee_name = 'fv'"
        ).fetchone()
    assert edge["resolution_tier"] == "UNRESOLVED"
    assert edge["callee_symbol_id"] is None


def test_empty_file_manifest_and_fast_changes(indexer: Indexer, repo: Path, db: Database):
    (repo / "binary.py").unlink()
    empty = repo / "pkg" / "__init__.py"
    result = indexer.index_repo(repo)
    assert result.files_skipped_empty == 1

    with db.connect() as conn:
        row = conn.execute(
            "SELECT sha256, size_bytes FROM files WHERE path = ?",
            (str(empty.resolve()),),
        ).fetchone()
    assert row is not None
    assert row["size_bytes"] == 0
    assert row["sha256"] == hashlib.sha256(b"").hexdigest()

    scan = indexer.fast_changes(repo)
    assert scan.is_dirty is False
    assert str(empty.resolve()) not in scan.new

    second = indexer.index_repo(repo)
    assert second.files_indexed == 0
    assert second.files_unchanged >= 4

    empty.write_text("def initialized():\n    return 1\n", encoding="utf-8")
    changed = indexer.index_repo(repo)
    assert changed.files_indexed == 1
    assert "initialized" in _symbol_names(db, "initialized")

    empty.unlink()
    deleted = indexer.index_repo(repo)
    assert deleted.files_deleted == 1
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM files WHERE path = ?",
                (str(empty.resolve()),),
            ).fetchone()[0]
            == 0
        )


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
