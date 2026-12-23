"""SQLite/FTS5 persistence with explicit, bounded transactions.

Design notes
------------
* One connection is opened per operation (or per indexing run); connections are
  never shared across threads and never cached.
* Page cache is capped at 16 MiB (``cache_size = -16000``) and temp tables live
  in memory only for the duration of a connection.
* Symbol text is an ``INSERT`` payload; parsed trees and source bytes are never
  stored here.  FTS5 is kept in sync through triggers on ``symbols``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_DB_PATH = Path(".ast-squeeze") / "index.db"
SCHEMA_VERSION = 5

SAME_CLASS_OR_FILE = "SAME_CLASS_OR_FILE"
EXACT_IMPORT = "EXACT_IMPORT"
NAME_FALLBACK = "NAME_FALLBACK"
DYNAMIC_CALLBACK = "DYNAMIC_CALLBACK"
DYNAMIC_ATTRIBUTE = "DYNAMIC_ATTRIBUTE"
EXTERNAL_OR_BUILTIN = "EXTERNAL_OR_BUILTIN"
UNRESOLVED = "UNRESOLVED"
RESOLUTION_TIERS = (
    SAME_CLASS_OR_FILE,
    EXACT_IMPORT,
    NAME_FALLBACK,
    DYNAMIC_CALLBACK,
    DYNAMIC_ATTRIBUTE,
    EXTERNAL_OR_BUILTIN,
    UNRESOLVED,
)

_SAFE_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_CAMEL_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SPLIT_RE = re.compile(r"[^A-Za-z0-9]+")


@dataclass(slots=True)
class SymbolRecord:
    """Plain extracted symbol data.  No AST nodes are retained."""

    temp_id: int
    name: str
    qualified_name: str
    kind: str
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    signature: str = ""
    docstring: str = ""
    search_text: str = ""
    enclosing_class: str = ""


@dataclass(slots=True)
class EdgeRecord:
    caller_temp_id: int
    callee_name: str
    edge_type: str = "call"
    line_number: int = 0
    receiver_chain: str = ""
    enclosing_class: str = ""


@dataclass(slots=True)
class ImportRecord:
    module: str
    imported_name: str
    alias: str
    import_type: str
    line_number: int = 0


@dataclass(slots=True)
class LocalBindingRecord:
    alias: str
    expression: str
    scope: str
    line_number: int = 0


@dataclass(slots=True)
class FileIndex:
    """Everything extracted from exactly one source file."""

    path: str
    sha256: str
    mtime: float
    size_bytes: int
    language: str
    symbols: list[SymbolRecord] = field(default_factory=list)
    edges: list[EdgeRecord] = field(default_factory=list)
    imports: list[ImportRecord] = field(default_factory=list)
    bindings: list[LocalBindingRecord] = field(default_factory=list)
    search_content: str = ""
    content_chars: int = 0
    content_truncated: bool = False


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def build_search_text(
    name: str,
    qualified_name: str,
    signature: str = "",
    docstring: str = "",
    context: str = "",
) -> str:
    """Expand identifiers so FTS can match snake_case and camelCase parts.

    Example: ``parseHTTPResponse`` -> ``parseHTTPResponse parse HTTP Response``.
    ``context`` is bounded body/comment text for issue-to-edit matching.
    Output is deterministic and capped to keep row sizes bounded.
    """
    raw = f"{name} {qualified_name} {signature} {docstring} {context}"
    parts: list[str] = []
    seen: set[str] = set()
    for token in _SPLIT_RE.split(raw):
        if not token or token in seen:
            continue
        seen.add(token)
        parts.append(token)
        for piece in _CAMEL_RE.split(token):
            if piece and piece not in seen:
                seen.add(piece)
                parts.append(piece)
        if len(" ".join(parts)) > 4_000:
            break
    return " ".join(parts)[:8_000]


def _row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _format_import_for_search(record: ImportRecord) -> str:
    """Build a readable, token-friendly import line for file-level FTS."""
    module = record.module
    imported = record.imported_name
    alias = record.alias
    if record.import_type == "python_import":
        line = f"import {module}"
        if alias and alias != module.split(".", 1)[0]:
            line += f" as {alias}"
        return line
    if record.import_type == "python_from":
        line = f"from {module} import {imported}"
        if alias and alias != imported:
            line += f" as {alias}"
        return line
    if record.import_type in {"ts_default", "ts_named"}:
        line = f"import {imported} from {module}"
        if alias and alias != imported:
            line += f" as {alias}"
        return line
    return " ".join(
        part for part in (record.import_type, module, imported, alias) if part
    )


FILE_SEARCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS file_search (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    file_path        TEXT NOT NULL UNIQUE REFERENCES files(path) ON DELETE CASCADE,
    file_name        TEXT NOT NULL DEFAULT '',
    language         TEXT NOT NULL DEFAULT '',
    imports          TEXT NOT NULL DEFAULT '',
    content          TEXT NOT NULL DEFAULT '',
    content_chars    INTEGER NOT NULL DEFAULT 0,
    content_truncated INTEGER NOT NULL DEFAULT 0
);

CREATE VIRTUAL TABLE IF NOT EXISTS file_search_fts USING fts5(
    file_name,
    imports,
    content,
    content='file_search',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS file_search_ai AFTER INSERT ON file_search BEGIN
    INSERT INTO file_search_fts(rowid, file_name, imports, content)
    VALUES (new.id, new.file_name, new.imports, new.content);
END;

CREATE TRIGGER IF NOT EXISTS file_search_ad AFTER DELETE ON file_search BEGIN
    INSERT INTO file_search_fts(
        file_search_fts, rowid, file_name, imports, content
    ) VALUES ('delete', old.id, old.file_name, old.imports, old.content);
END;

CREATE TRIGGER IF NOT EXISTS file_search_au AFTER UPDATE ON file_search BEGIN
    INSERT INTO file_search_fts(
        file_search_fts, rowid, file_name, imports, content
    ) VALUES ('delete', old.id, old.file_name, old.imports, old.content);
    INSERT INTO file_search_fts(rowid, file_name, imports, content)
    VALUES (new.id, new.file_name, new.imports, new.content);
END;
"""


class Database:
    """Thin, stateless SQLite facade."""

    def __init__(self, path: str | Path = DEFAULT_DB_PATH, *, cache_kib: int = 16_000) -> None:
        self.path = Path(path).expanduser().resolve()
        self.cache_kib = max(1_000, int(cache_kib))

    # ---------------------------------------------------------------- connect
    @contextlib.contextmanager
    def connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.path, timeout=30.0)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute(f"PRAGMA cache_size = -{self.cache_kib}")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA mmap_size = 0")
            if write:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            self._ensure_schema(conn)
            try:
                yield conn
            finally:
                conn.close()

    def _ensure_schema(self, conn: sqlite3.Connection) -> None:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version == SCHEMA_VERSION:
            return
        if version == 1:
            self._migrate_v1_to_v2(conn)
            self._migrate_v2_to_v3(conn)
            self._migrate_v3_to_v4(conn)
            self._migrate_v4_to_v5(conn)
            return
        if version == 2:
            self._migrate_v2_to_v3(conn)
            self._migrate_v3_to_v4(conn)
            self._migrate_v4_to_v5(conn)
            return
        if version == 3:
            self._migrate_v3_to_v4(conn)
            self._migrate_v4_to_v5(conn)
            return
        if version == 4:
            self._migrate_v4_to_v5(conn)
            return
        if version != 0:
            raise RuntimeError(
                f"Unsupported database schema version {version} at {self.path}; "
                f"expected {SCHEMA_VERSION}. Delete the index and re-run `index`."
            )
        with conn:
            try:
                conn.executescript(
                    """
                CREATE TABLE IF NOT EXISTS files (
                    path        TEXT PRIMARY KEY,
                    sha256      TEXT NOT NULL,
                    mtime       REAL NOT NULL,
                    size_bytes  INTEGER NOT NULL,
                    language    TEXT NOT NULL,
                    indexed_at  TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS symbols (
                    id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    name           TEXT NOT NULL,
                    qualified_name TEXT NOT NULL,
                    kind           TEXT NOT NULL,
                    file_path      TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    start_line     INTEGER NOT NULL,
                    end_line       INTEGER NOT NULL,
                    start_byte     INTEGER NOT NULL,
                    end_byte       INTEGER NOT NULL,
                    signature      TEXT NOT NULL DEFAULT '',
                    docstring      TEXT NOT NULL DEFAULT '',
                    search_text    TEXT NOT NULL DEFAULT '',
                    enclosing_class TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
                CREATE INDEX IF NOT EXISTS idx_symbols_qualified ON symbols(qualified_name);
                CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_path);
                CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind);

                CREATE TABLE IF NOT EXISTS edges (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    caller_id        INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
                    callee_name      TEXT NOT NULL,
                    receiver_chain   TEXT NOT NULL DEFAULT '',
                    enclosing_class  TEXT NOT NULL DEFAULT '',
                    edge_type        TEXT NOT NULL DEFAULT 'call',
                    line_number      INTEGER NOT NULL DEFAULT 0,
                    callee_symbol_id INTEGER REFERENCES symbols(id) ON DELETE SET NULL,
                    resolution_tier  TEXT NOT NULL DEFAULT 'UNRESOLVED'
                );

                CREATE INDEX IF NOT EXISTS idx_edges_callee ON edges(callee_name);
                CREATE INDEX IF NOT EXISTS idx_edges_caller ON edges(caller_id);
                CREATE INDEX IF NOT EXISTS idx_edges_callee_id ON edges(callee_symbol_id);
                CREATE INDEX IF NOT EXISTS idx_edges_tier ON edges(resolution_tier);

                CREATE TABLE IF NOT EXISTS imports (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path     TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    module        TEXT NOT NULL,
                    imported_name TEXT NOT NULL DEFAULT '',
                    alias         TEXT NOT NULL,
                    import_type   TEXT NOT NULL,
                    line_number   INTEGER NOT NULL DEFAULT 0,
                    target_path   TEXT,
                    missing_internal INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_imports_file ON imports(file_path);
                CREATE INDEX IF NOT EXISTS idx_imports_alias ON imports(alias);

                CREATE TABLE IF NOT EXISTS metadata (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS symbol_embeddings (
                    symbol_id INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
                    model     TEXT NOT NULL,
                    dim       INTEGER NOT NULL,
                    vector    BLOB NOT NULL,
                    PRIMARY KEY (symbol_id, model)
                );

                CREATE TABLE IF NOT EXISTS local_bindings (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path   TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    alias       TEXT NOT NULL,
                    expression  TEXT NOT NULL,
                    scope       TEXT NOT NULL DEFAULT '',
                    line_number INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_bindings_file_scope
                    ON local_bindings(file_path, scope);

                CREATE TABLE IF NOT EXISTS compressions (
                    id                INTEGER PRIMARY KEY AUTOINCREMENT,
                    tool_name         TEXT NOT NULL,
                    raw_tokens        INTEGER NOT NULL,
                    compressed_tokens INTEGER NOT NULL,
                    saved_tokens      INTEGER NOT NULL,
                    timestamp         TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_compressions_ts ON compressions(timestamp);

                CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
                    name,
                    qualified_name,
                    signature,
                    docstring,
                    search_text,
                    content='symbols',
                    content_rowid='id',
                    tokenize='unicode61 remove_diacritics 2'
                );

                CREATE TRIGGER IF NOT EXISTS symbols_ai AFTER INSERT ON symbols BEGIN
                    INSERT INTO symbols_fts(
                        rowid, name, qualified_name, signature, docstring, search_text
                    ) VALUES (
                        new.id, new.name, new.qualified_name,
                        new.signature, new.docstring, new.search_text
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS symbols_ad AFTER DELETE ON symbols BEGIN
                    INSERT INTO symbols_fts(
                        symbols_fts, rowid, name, qualified_name,
                        signature, docstring, search_text
                    ) VALUES (
                        'delete', old.id, old.name, old.qualified_name,
                        old.signature, old.docstring, old.search_text
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS symbols_au AFTER UPDATE ON symbols BEGIN
                    INSERT INTO symbols_fts(
                        symbols_fts, rowid, name, qualified_name,
                        signature, docstring, search_text
                    ) VALUES (
                        'delete', old.id, old.name, old.qualified_name,
                        old.signature, old.docstring, old.search_text
                    );
                    INSERT INTO symbols_fts(
                        rowid, name, qualified_name, signature, docstring, search_text
                    ) VALUES (
                        new.id, new.name, new.qualified_name,
                        new.signature, new.docstring, new.search_text
                    );
                END;

                PRAGMA user_version = 4;
                """
                )
                conn.executescript(FILE_SEARCH_SCHEMA_SQL)
                conn.execute("PRAGMA user_version = 5")
            except sqlite3.OperationalError as exc:
                if "fts5" in str(exc).lower():
                    raise RuntimeError(
                        "SQLite was built without FTS5; ast-squeeze-mcp requires "
                        "an FTS5-enabled sqlite3 module."
                    ) from exc
                raise

    def _migrate_v1_to_v2(self, conn: sqlite3.Connection) -> None:
        """Add v2 tables/columns and force a re-index so imports/link tiers exist."""
        with conn:
            conn.execute("ALTER TABLE symbols ADD COLUMN enclosing_class TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE edges ADD COLUMN receiver_chain TEXT NOT NULL DEFAULT ''")
            conn.execute("ALTER TABLE edges ADD COLUMN enclosing_class TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "ALTER TABLE edges ADD COLUMN callee_symbol_id INTEGER "
                "REFERENCES symbols(id) ON DELETE SET NULL"
            )
            conn.execute(
                "ALTER TABLE edges ADD COLUMN resolution_tier TEXT NOT NULL DEFAULT 'UNRESOLVED'"
            )
            conn.executescript(
                """
                CREATE INDEX IF NOT EXISTS idx_edges_callee_id ON edges(callee_symbol_id);
                CREATE INDEX IF NOT EXISTS idx_edges_tier ON edges(resolution_tier);

                CREATE TABLE IF NOT EXISTS imports (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path     TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    module        TEXT NOT NULL,
                    imported_name TEXT NOT NULL DEFAULT '',
                    alias         TEXT NOT NULL,
                    import_type   TEXT NOT NULL,
                    line_number   INTEGER NOT NULL DEFAULT 0,
                    target_path   TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_imports_file ON imports(file_path);
                CREATE INDEX IF NOT EXISTS idx_imports_alias ON imports(alias);

                CREATE TABLE IF NOT EXISTS metadata (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS symbol_embeddings (
                    symbol_id INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
                    model     TEXT NOT NULL,
                    dim       INTEGER NOT NULL,
                    vector    BLOB NOT NULL,
                    PRIMARY KEY (symbol_id, model)
                );

                CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
                CREATE INDEX IF NOT EXISTS idx_symbols_qualified ON symbols(qualified_name);
                CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_path);
                CREATE INDEX IF NOT EXISTS idx_symbols_kind ON symbols(kind);
                CREATE INDEX IF NOT EXISTS idx_edges_callee ON edges(callee_name);
                CREATE INDEX IF NOT EXISTS idx_edges_caller ON edges(caller_id);
                CREATE INDEX IF NOT EXISTS idx_compressions_ts ON compressions(timestamp);

                CREATE TRIGGER IF NOT EXISTS symbols_ai AFTER INSERT ON symbols BEGIN
                    INSERT INTO symbols_fts(
                        rowid, name, qualified_name, signature, docstring, search_text
                    ) VALUES (
                        new.id, new.name, new.qualified_name,
                        new.signature, new.docstring, new.search_text
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS symbols_ad AFTER DELETE ON symbols BEGIN
                    INSERT INTO symbols_fts(
                        symbols_fts, rowid, name, qualified_name,
                        signature, docstring, search_text
                    ) VALUES (
                        'delete', old.id, old.name, old.qualified_name,
                        old.signature, old.docstring, old.search_text
                    );
                END;

                CREATE TRIGGER IF NOT EXISTS symbols_au AFTER UPDATE ON symbols BEGIN
                    INSERT INTO symbols_fts(
                        symbols_fts, rowid, name, qualified_name,
                        signature, docstring, search_text
                    ) VALUES (
                        'delete', old.id, old.name, old.qualified_name,
                        old.signature, old.docstring, old.search_text
                    );
                    INSERT INTO symbols_fts(
                        rowid, name, qualified_name, signature, docstring, search_text
                    ) VALUES (
                        new.id, new.name, new.qualified_name,
                        new.signature, new.docstring, new.search_text
                    );
                END;

                PRAGMA user_version = 2;
                """
            )
            # Old rows have no import table or link tiers; make the next index
            # pass reparse every file instead of skipping it as unchanged.
            conn.execute("UPDATE files SET sha256 = ''")

    def _migrate_v2_to_v3(self, conn: sqlite3.Connection) -> None:
        """Add local alias bindings and force a re-index to populate them."""
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS local_bindings (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_path   TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
                    alias       TEXT NOT NULL,
                    expression  TEXT NOT NULL,
                    scope       TEXT NOT NULL DEFAULT '',
                    line_number INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_bindings_file_scope
                    ON local_bindings(file_path, scope);
                PRAGMA user_version = 3;
                """
            )
            conn.execute("UPDATE files SET sha256 = ''")

    def _migrate_v3_to_v4(self, conn: sqlite3.Connection) -> None:
        """Add the missing-internal import flag and force a re-index."""
        with conn:
            conn.execute(
                "ALTER TABLE imports ADD COLUMN missing_internal INTEGER NOT NULL DEFAULT 0"
            )
            conn.execute("PRAGMA user_version = 4")
            conn.execute("UPDATE files SET sha256 = ''")

    def _migrate_v4_to_v5(self, conn: sqlite3.Connection) -> None:
        """Add file/import search tables and force a re-index to populate them."""
        with conn:
            conn.executescript(FILE_SEARCH_SCHEMA_SQL)
            conn.execute("PRAGMA user_version = 5")
            conn.execute("UPDATE files SET sha256 = ''")
            # Complete-index reuse must not skip populating the new tables.
            conn.execute("DELETE FROM metadata WHERE key LIKE 'index_status:%'")

    # ------------------------------------------------------------- indexing
    def apply_batch(
        self,
        conn: sqlite3.Connection,
        files: Sequence[FileIndex],
        deleted_paths: Sequence[str] = (),
    ) -> tuple[int, int, int]:
        """Apply one bounded batch in a single transaction.

        A file row is deleted before re-insert so stale symbols and edges are
        removed through ``ON DELETE CASCADE``.  Returns
        ``(files_written, symbols_written, edges_written)``.
        """
        symbols_written = 0
        edges_written = 0
        with conn:
            for path in deleted_paths:
                conn.execute("DELETE FROM files WHERE path = ?", (path,))

            for item in files:
                conn.execute("DELETE FROM files WHERE path = ?", (item.path,))
                conn.execute(
                    "INSERT INTO files(path, sha256, mtime, size_bytes, language, indexed_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        item.path,
                        item.sha256,
                        item.mtime,
                        item.size_bytes,
                        item.language,
                        utc_now(),
                    ),
                )
                conn.execute(
                    "INSERT INTO file_search("
                    "file_path, file_name, language, imports, content, "
                    "content_chars, content_truncated"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        item.path,
                        Path(item.path).name,
                        item.language,
                        "\n".join(
                            _format_import_for_search(imp) for imp in item.imports
                        ),
                        item.search_content,
                        int(item.content_chars or len(item.search_content)),
                        1 if item.content_truncated else 0,
                    ),
                )

                id_map: dict[int, int] = {}
                for sym in item.symbols:
                    cur = conn.execute(
                        "INSERT INTO symbols("
                        "name, qualified_name, kind, file_path, start_line, end_line, "
                        "start_byte, end_byte, signature, docstring, search_text, enclosing_class"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            sym.name,
                            sym.qualified_name,
                            sym.kind,
                            item.path,
                            sym.start_line,
                            sym.end_line,
                            sym.start_byte,
                            sym.end_byte,
                            sym.signature,
                            sym.docstring,
                            sym.search_text,
                            sym.enclosing_class,
                        ),
                    )
                    id_map[sym.temp_id] = int(cur.lastrowid)
                    symbols_written += 1

                if item.edges:
                    rows = [
                        (
                            id_map[edge.caller_temp_id],
                            edge.callee_name,
                            edge.receiver_chain or edge.callee_name,
                            edge.enclosing_class,
                            edge.edge_type,
                            edge.line_number,
                        )
                        for edge in item.edges
                        if edge.caller_temp_id in id_map
                    ]
                    conn.executemany(
                        "INSERT INTO edges("
                        "caller_id, callee_name, receiver_chain, enclosing_class, "
                        "edge_type, line_number, resolution_tier"
                        ") VALUES (?, ?, ?, ?, ?, ?, 'UNRESOLVED')",
                        rows,
                    )
                    edges_written += len(rows)

                if item.imports:
                    conn.executemany(
                        "INSERT INTO imports("
                        "file_path, module, imported_name, alias, import_type, line_number"
                        ") VALUES (?, ?, ?, ?, ?, ?)",
                        [
                            (
                                item.path,
                                imp.module,
                                imp.imported_name,
                                imp.alias,
                                imp.import_type,
                                imp.line_number,
                            )
                            for imp in item.imports
                        ],
                    )

                if item.bindings:
                    conn.executemany(
                        "INSERT INTO local_bindings("
                        "file_path, alias, expression, scope, line_number"
                        ") VALUES (?, ?, ?, ?, ?)",
                        [
                            (
                                item.path,
                                binding.alias,
                                binding.expression,
                                binding.scope,
                                binding.line_number,
                            )
                            for binding in item.bindings
                        ],
                    )

        return len(files), symbols_written, edges_written

    def sync_deletions(
        self,
        conn: sqlite3.Connection,
        seen_table: str = "seen_files",
        *,
        root: str | None = None,
    ) -> int:
        """Delete file rows in this run's scope that were not seen.

        ``root`` prevents a re-index of repository A from purging files that
        belong to repository B in the same database.
        """
        if seen_table != "seen_files" and not re.fullmatch(r"\w+", seen_table):
            raise ValueError("invalid seen table name")
        before = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        with conn:
            if root is None:
                conn.execute(f"DELETE FROM files WHERE path NOT IN (SELECT path FROM {seen_table})")
            else:
                escaped = _escape_like(str(Path(root).resolve()))
                prefix = escaped + os.sep
                conn.execute(
                    f"DELETE FROM files WHERE path NOT IN (SELECT path FROM {seen_table}) "
                    "AND (path = ? OR path LIKE ? ESCAPE '\\')",
                    (str(Path(root).resolve()), prefix + "%"),
                )
        after = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        return max(0, before - after)

    def create_seen_table(self, conn: sqlite3.Connection, name: str = "seen_files") -> None:
        if not re.fullmatch(r"\w+", name):
            raise ValueError("invalid seen table name")
        conn.execute(f"CREATE TEMP TABLE IF NOT EXISTS {name}(path TEXT PRIMARY KEY)")
        conn.execute(f"DELETE FROM {name}")

    def mark_seen(self, conn: sqlite3.Connection, path: str, name: str = "seen_files") -> None:
        if not re.fullmatch(r"\w+", name):
            raise ValueError("invalid seen table name")
        conn.execute(f"INSERT OR IGNORE INTO {name}(path) VALUES (?)", (path,))

    def forget_file(self, conn: sqlite3.Connection, path: str) -> None:
        """Remove a file and its symbols/edges (used when a file becomes empty)."""
        with conn:
            conn.execute("DELETE FROM files WHERE path = ?", (path,))

    def delete_files(self, conn: sqlite3.Connection, paths: Sequence[str]) -> int:
        deleted = 0
        with conn:
            for path in dict.fromkeys(paths):
                cursor = conn.execute("DELETE FROM files WHERE path = ?", (path,))
                deleted += max(0, cursor.rowcount)
        return deleted

    def file_meta(self, conn: sqlite3.Connection, path: str) -> tuple[str, float, int] | None:
        row = conn.execute(
            "SELECT sha256, mtime, size_bytes FROM files WHERE path = ?", (path,)
        ).fetchone()
        if row is None:
            return None
        return str(row["sha256"]), float(row["mtime"]), int(row["size_bytes"])

    def touch_file(self, conn: sqlite3.Connection, path: str, mtime: float) -> None:
        with conn:
            conn.execute("UPDATE files SET mtime = ? WHERE path = ?", (mtime, path))

    # -------------------------------------------------------------- metadata
    def set_metadata(self, key: str, value: str) -> None:
        with self.connect(write=True) as conn, conn:
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def set_metadata_many(self, values: dict[str, str]) -> None:
        if not values:
            return
        with self.connect(write=True) as conn, conn:
            conn.executemany(
                "INSERT INTO metadata(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                list(values.items()),
            )

    def get_metadata(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row is not None else default

    def register_root(self, root: str, *, git_head: str | None, indexed_at: str) -> None:
        roots = self.get_metadata("roots")
        try:
            root_list = json.loads(roots) if roots else []
        except json.JSONDecodeError:
            root_list = []
        if root not in root_list:
            root_list.append(root)
        self.set_metadata_many(
            {
                "active_root": root,
                "roots": json.dumps(root_list, separators=(",", ":")),
                "git_head": git_head or "",
                f"git_head:{root}": git_head or "",
                "indexed_at": indexed_at,
                f"indexed_at:{root}": indexed_at,
            }
        )

    def git_head(self, root: str) -> str | None:
        value = self.get_metadata(f"git_head:{root}", "")
        return value or None

    def active_root(self) -> str | None:
        return self.get_metadata("active_root")

    # ------------------------------------------------------------- manifests
    def file_manifest(self, root: str) -> dict[str, tuple[float, int]]:
        resolved = str(Path(root).resolve())
        prefix = _escape_like(resolved) + os.sep
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT path, mtime, size_bytes FROM files "
                "WHERE path = ? OR path LIKE ? ESCAPE '\\'",
                (resolved, prefix + "%"),
            ).fetchall()
        return {str(r["path"]): (float(r["mtime"]), int(r["size_bytes"])) for r in rows}

    def file_sizes(self, paths: Sequence[str]) -> dict[str, int]:
        cleaned = sorted(set(paths))
        if not cleaned:
            return {}
        placeholders = ",".join("?" for _ in cleaned)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT path, size_bytes FROM files WHERE path IN ({placeholders})",
                cleaned,
            ).fetchall()
        return {str(r["path"]): int(r["size_bytes"]) for r in rows}

    # --------------------------------------------------------------- linker
    def files_for_root(self, root: str) -> list[dict[str, Any]]:
        resolved = str(Path(root).resolve())
        prefix = _escape_like(resolved) + os.sep
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT path, language FROM files "
                "WHERE path = ? OR path LIKE ? ESCAPE '\\' ORDER BY path",
                (resolved, prefix + "%"),
            ).fetchall()
        return [dict(r) for r in rows]

    def symbols_for_root(self, root: str) -> list[dict[str, Any]]:
        resolved = str(Path(root).resolve())
        prefix = _escape_like(resolved) + os.sep
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, name, qualified_name, kind, file_path, enclosing_class, signature "
                "FROM symbols WHERE file_path = ? OR file_path LIKE ? ESCAPE '\\' "
                "ORDER BY file_path, start_byte, id",
                (resolved, prefix + "%"),
            ).fetchall()
        return [dict(r) for r in rows]

    def imports_for_root(self, root: str) -> list[dict[str, Any]]:
        resolved = str(Path(root).resolve())
        prefix = _escape_like(resolved) + os.sep
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, file_path, module, imported_name, alias, import_type, "
                "line_number, target_path, missing_internal "
                "FROM imports WHERE file_path = ? OR file_path LIKE ? ESCAPE '\\' "
                "ORDER BY file_path, line_number, id",
                (resolved, prefix + "%"),
            ).fetchall()
        return [dict(r) for r in rows]

    def bindings_for_root(self, root: str) -> list[dict[str, Any]]:
        resolved = str(Path(root).resolve())
        prefix = _escape_like(resolved) + os.sep
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, file_path, alias, expression, scope, line_number "
                "FROM local_bindings WHERE file_path = ? OR file_path LIKE ? ESCAPE '\\' "
                "ORDER BY file_path, line_number, id",
                (resolved, prefix + "%"),
            ).fetchall()
        return [dict(r) for r in rows]

    def importer_files(self, target_paths: Sequence[str]) -> list[str]:
        cleaned = sorted({str(path) for path in target_paths if path})
        if not cleaned:
            return []
        placeholders = ",".join("?" for _ in cleaned)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT DISTINCT file_path FROM imports WHERE target_path IN ({placeholders})",
                cleaned,
            ).fetchall()
        return [str(row["file_path"]) for row in rows]

    def edges_for_file(self, file_path: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT e.id, e.caller_id, e.callee_name, e.receiver_chain, e.edge_type, "
                "e.line_number FROM edges e JOIN symbols s ON s.id = e.caller_id "
                "WHERE s.file_path = ? ORDER BY e.id",
                (file_path,),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_link_results(self, rows: Sequence[tuple[int, int | None, str]]) -> None:
        if not rows:
            return
        with self.connect(write=True) as conn, conn:
            conn.executemany(
                "UPDATE edges SET callee_symbol_id = ?, resolution_tier = ? WHERE id = ?",
                [(callee_id, tier, edge_id) for edge_id, callee_id, tier in rows],
            )

    def update_import_targets(self, rows: Sequence[tuple[str | None, int, int]]) -> None:
        if not rows:
            return
        with self.connect(write=True) as conn, conn:
            conn.executemany(
                "UPDATE imports SET target_path = ?, missing_internal = ? WHERE id = ?",
                [(target, missing, import_id) for target, missing, import_id in rows],
            )

    def resolution_counts(self, root: str) -> dict[str, int]:
        resolved = str(Path(root).resolve())
        prefix = _escape_like(resolved) + os.sep
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT e.resolution_tier AS tier, COUNT(*) AS count "
                "FROM edges e JOIN symbols s ON s.id = e.caller_id "
                "WHERE s.file_path = ? OR s.file_path LIKE ? ESCAPE '\\' "
                "GROUP BY e.resolution_tier ORDER BY e.resolution_tier",
                (resolved, prefix + "%"),
            ).fetchall()
        return {str(r["tier"]): int(r["count"]) for r in rows}

    # --------------------------------------------------------------- lookup
    def search_symbols(
        self,
        query: str,
        kind: str | None = None,
        limit: int = 15,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1_000))
        query = (query or "").strip()
        if not query:
            return []
        terms = [t for t in _SAFE_TOKEN_RE.findall(query) if t][:12]
        sql_kind = " AND s.kind = ?" if kind else ""
        params: list[Any] = []
        rows: list[sqlite3.Row] = []

        if terms:
            # First require all terms (precise), then fall back to any-term OR
            # ranking for natural-language queries.
            for operator in (" AND ", " OR "):
                match_expr = operator.join(f'"{term}"*' for term in terms)
                params = [match_expr]
                if kind:
                    params.append(kind)
                params.append(limit)
                try:
                    with self.connect() as conn:
                        rows = conn.execute(
                            "SELECT s.id, s.name, s.qualified_name, s.kind, s.file_path, "
                            "s.start_line, s.end_line, s.signature, s.docstring, "
                            "snippet(symbols_fts, 3, '', '', '…', 24) AS doc_snippet, "
                            "bm25(symbols_fts, 8.0, 3.0, 1.0, 1.0, 2.0) AS score "
                            "FROM symbols_fts JOIN symbols s ON s.id = symbols_fts.rowid "
                            f"WHERE symbols_fts MATCH ?{sql_kind} "
                            "ORDER BY score ASC, s.qualified_name ASC, s.id ASC LIMIT ?",
                            params,
                        ).fetchall()
                except sqlite3.OperationalError:
                    rows = []
                if rows:
                    break

        if not rows:
            like = f"%{query.strip()}%"
            prefix = f"{query.strip()}%"
            sql = (
                "SELECT s.id, s.name, s.qualified_name, s.kind, s.file_path, "
                "s.start_line, s.end_line, s.signature, s.docstring, '' AS doc_snippet, "
                "0.0 AS score FROM symbols s WHERE ("
                "s.name LIKE ? OR s.qualified_name LIKE ? OR s.signature LIKE ? "
                "OR s.docstring LIKE ?)"
            )
            params = [like, like, like, like]
            if kind:
                sql += " AND s.kind = ?"
                params.append(kind)
            sql += (
                " ORDER BY CASE WHEN s.name = ? THEN 0 WHEN s.name LIKE ? THEN 1 "
                "WHEN s.qualified_name LIKE ? THEN 2 ELSE 3 END, "
                "length(s.name), s.qualified_name, s.id LIMIT ?"
            )
            params.extend([query.strip(), prefix, prefix, limit])
            with self.connect() as conn:
                rows = conn.execute(sql, params).fetchall()

        return [dict(row) for row in rows]

    def search_files(
        self,
        query: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search indexed file names, import lines, and bounded file content.

        This complements ``search_symbols``: files with zero symbols (imports,
        setup calls, configuration/glue chunks) remain searchable here. The
        symbol FTS table and its ranking are untouched.
        """
        limit = max(1, min(int(limit), 200))
        query = (query or "").strip()
        if not query:
            return []
        terms = [term for term in _SAFE_TOKEN_RE.findall(query) if term][:16]
        selected: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        with self.connect() as conn:
            if terms:
                select_sql = (
                    "SELECT fs.id, fs.file_path, fs.file_name, fs.language, "
                    "fs.imports, fs.content, fs.content_chars, fs.content_truncated, "
                    "bm25(file_search_fts, 8.0, 4.0, 1.0) AS score "
                    "FROM file_search_fts "
                    "JOIN file_search fs ON fs.id = file_search_fts.rowid "
                    "WHERE file_search_fts MATCH ? "
                    "ORDER BY score ASC, fs.file_path ASC LIMIT ?"
                )
                for operator in (" AND ", " OR "):
                    if operator == " OR " and len(selected) >= limit:
                        break
                    match_expr = operator.join(f'"{term}"*' for term in terms)
                    try:
                        rows = conn.execute(
                            select_sql, (match_expr, limit + len(selected))
                        ).fetchall()
                    except sqlite3.OperationalError:
                        rows = []
                    for row in rows:
                        key = int(row["id"])
                        if key in seen_ids:
                            continue
                        seen_ids.add(key)
                        selected.append(dict(row))
                        if len(selected) >= limit:
                            break
            if not selected and len(query) >= 2:
                like = f"%{_escape_like(query)}%"
                rows = conn.execute(
                    "SELECT fs.id, fs.file_path, fs.file_name, fs.language, fs.imports, "
                    "fs.content, fs.content_chars, fs.content_truncated, 0.0 AS score "
                    "FROM file_search fs "
                    "WHERE fs.file_name LIKE ? ESCAPE '\\' OR fs.imports LIKE ? ESCAPE '\\' "
                    "OR fs.content LIKE ? ESCAPE '\\' "
                    "ORDER BY CASE WHEN fs.file_name LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END, "
                    "fs.file_path ASC LIMIT ?",
                    (like, like, like, like, limit),
                ).fetchall()
                selected = [dict(row) for row in rows]
        return selected

    def symbol_by_id(self, symbol_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            return _row_to_dict(
                conn.execute("SELECT * FROM symbols WHERE id = ?", (int(symbol_id),)).fetchone()
            )

    def symbols_by_qualified_name(
        self, qualified_name: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM symbols WHERE qualified_name = ? "
                "ORDER BY file_path, start_line, id LIMIT ?",
                (qualified_name, max(1, int(limit))),
            ).fetchall()
            return [dict(row) for row in rows]

    def symbols_by_name(self, name: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM symbols WHERE name = ? OR qualified_name = ? "
                "ORDER BY file_path, start_line, id LIMIT ?",
                (name, name, max(1, int(limit))),
            ).fetchall()
            return [dict(row) for row in rows]

    def caller_rows(self, names: Sequence[str], limit: int = 200) -> list[dict[str, Any]]:
        """Reverse edges for ``names`` (exact or attribute suffix match)."""
        cleaned = [n for n in dict.fromkeys(names) if n]
        if not cleaned:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        for name in cleaned:
            clauses.append("(e.callee_name = ? OR e.callee_name LIKE ? ESCAPE '\\')")
            params.extend([name, f"%.{_escape_like(name)}"])
        params.append(max(1, min(int(limit), 1_000)))
        sql = (
            "SELECT s.id AS symbol_id, s.name, s.qualified_name, s.kind, s.file_path, "
            "s.start_line, s.end_line, e.callee_name AS via_name, e.line_number, "
            "e.resolution_tier, e.callee_symbol_id, e.receiver_chain "
            "FROM edges e JOIN symbols s ON s.id = e.caller_id "
            f"WHERE {' OR '.join(clauses)} "
            "ORDER BY e.line_number, s.qualified_name, s.id LIMIT ?"
        )
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def callee_edges(self, names: Sequence[str], limit: int = 200) -> list[dict[str, Any]]:
        """Outgoing edges for symbols whose name/qualified name matches ``names``."""
        cleaned = [n for n in dict.fromkeys(names) if n]
        if not cleaned:
            return []
        placeholders = ",".join("?" for _ in cleaned)
        params: list[Any] = [*cleaned, *cleaned, max(1, min(int(limit), 1_000))]
        sql = (
            "SELECT e.id AS edge_id, e.callee_name, e.edge_type, e.line_number, "
            "e.resolution_tier, e.callee_symbol_id, "
            "caller.id AS caller_id, caller.name AS caller_name, "
            "caller.qualified_name AS caller_qualified_name "
            "FROM edges e JOIN symbols caller ON caller.id = e.caller_id "
            f"WHERE caller.name IN ({placeholders}) "
            f"OR caller.qualified_name IN ({placeholders}) "
            "ORDER BY caller.qualified_name, e.line_number, e.id LIMIT ?"
        )
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def caller_rows_by_callee_ids(
        self, callee_ids: Sequence[int], limit: int = 500
    ) -> list[dict[str, Any]]:
        cleaned = sorted({int(cid) for cid in callee_ids})[:1_000]
        if not cleaned:
            return []
        placeholders = ",".join("?" for _ in cleaned)
        params: list[Any] = [*cleaned, max(1, min(int(limit), 2_000))]
        sql = (
            "SELECT s.id AS symbol_id, s.name, s.qualified_name, s.kind, s.file_path, "
            "s.start_line, s.end_line, e.callee_name AS via_name, e.line_number, "
            "e.resolution_tier, e.callee_symbol_id, e.receiver_chain "
            "FROM edges e JOIN symbols s ON s.id = e.caller_id "
            f"WHERE e.callee_symbol_id IN ({placeholders}) "
            "ORDER BY e.line_number, s.qualified_name, s.id LIMIT ?"
        )
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def callee_rows_by_caller_ids(
        self, caller_ids: Sequence[int], limit: int = 500
    ) -> list[dict[str, Any]]:
        cleaned = sorted({int(cid) for cid in caller_ids})[:1_000]
        if not cleaned:
            return []
        placeholders = ",".join("?" for _ in cleaned)
        params: list[Any] = [*cleaned, max(1, min(int(limit), 2_000))]
        sql = (
            "SELECT e.id AS edge_id, e.callee_name, e.receiver_chain, e.edge_type, "
            "e.line_number, e.resolution_tier, e.callee_symbol_id, "
            "target.qualified_name AS resolved_qualified_name, "
            "target.file_path AS resolved_file_path, "
            "caller.id AS caller_id, caller.name AS caller_name, "
            "caller.qualified_name AS caller_qualified_name "
            "FROM edges e JOIN symbols caller ON caller.id = e.caller_id "
            "LEFT JOIN symbols target ON target.id = e.callee_symbol_id "
            f"WHERE e.caller_id IN ({placeholders}) "
            "ORDER BY caller.qualified_name, e.line_number, e.id LIMIT ?"
        )
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def symbol_index_for_name(self, name: str, limit: int = 50) -> list[dict[str, Any]]:
        """Resolve a possibly-qualified name to canonical symbols, shallowest first."""
        leaf = name.rsplit(".", 1)[-1]
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM symbols WHERE name = ? OR qualified_name = ? "
                "OR qualified_name LIKE ? ESCAPE '\\' "
                "ORDER BY CASE WHEN qualified_name = ? THEN 0 WHEN name = ? THEN 1 ELSE 2 END, "
                "length(qualified_name), qualified_name, id LIMIT ?",
                (leaf, name, f"%.{_escape_like(name)}", name, leaf, max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

    def resolve_names(self, names: Sequence[str]) -> dict[str, dict[str, Any]]:
        """Resolve leaf callee names to one canonical symbol each."""
        cleaned = sorted({name for name in names if name})[:500]
        if not cleaned:
            return {}
        placeholders = ",".join("?" for _ in cleaned)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM symbols WHERE name IN (" + placeholders + ") "
                "ORDER BY length(qualified_name), qualified_name, id",
                cleaned,
            ).fetchall()
        resolved: dict[str, dict[str, Any]] = {}
        for row in rows:
            resolved.setdefault(str(row["name"]), dict(row))
        return resolved

    def symbols_by_ids(self, symbol_ids: Sequence[int]) -> list[dict[str, Any]]:
        cleaned = [int(sid) for sid in dict.fromkeys(symbol_ids)][:2_000]
        if not cleaned:
            return []
        placeholders = ",".join("?" for _ in cleaned)
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM symbols WHERE id IN ({placeholders})",
                cleaned,
            ).fetchall()
        by_id = {int(row["id"]): dict(row) for row in rows}
        return [by_id[sid] for sid in cleaned if sid in by_id]

    # ------------------------------------------------------------ embeddings
    def embedding_documents(
        self, kind: str | None = None, limit: int = 20_000
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, name, qualified_name, kind, file_path, start_line, end_line, "
            "signature, docstring FROM symbols"
        )
        params: list[Any] = []
        if kind:
            sql += " WHERE kind = ?"
            params.append(kind)
        sql += " ORDER BY id LIMIT ?"
        params.append(max(1, min(int(limit), 50_000)))
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def stored_embeddings(
        self, model: str, symbol_ids: Sequence[int] | None = None
    ) -> dict[int, tuple[int, bytes]]:
        with self.connect() as conn:
            if symbol_ids is None:
                rows = conn.execute(
                    "SELECT symbol_id, dim, vector FROM symbol_embeddings WHERE model = ?",
                    (model,),
                ).fetchall()
            else:
                cleaned = [int(sid) for sid in dict.fromkeys(symbol_ids)][:50_000]
                if not cleaned:
                    return {}
                placeholders = ",".join("?" for _ in cleaned)
                rows = conn.execute(
                    "SELECT symbol_id, dim, vector FROM symbol_embeddings "
                    f"WHERE model = ? AND symbol_id IN ({placeholders})",
                    [model, *cleaned],
                ).fetchall()
        return {int(r["symbol_id"]): (int(r["dim"]), bytes(r["vector"])) for r in rows}

    def store_embeddings(self, model: str, rows: Sequence[tuple[int, int, bytes]]) -> None:
        if not rows:
            return
        with self.connect(write=True) as conn, conn:
            conn.executemany(
                "INSERT INTO symbol_embeddings(symbol_id, model, dim, vector) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(symbol_id, model) DO UPDATE SET "
                "dim = excluded.dim, vector = excluded.vector",
                [(sid, model, dim, blob) for sid, dim, blob in rows],
            )

    # ---------------------------------------------------------- compression
    def record_compression(
        self,
        tool_name: str,
        raw_tokens: int,
        compressed_tokens: int,
        *,
        timestamp: str | None = None,
    ) -> None:
        raw_tokens = max(0, int(raw_tokens))
        compressed_tokens = max(0, min(int(compressed_tokens), raw_tokens))
        with self.connect(write=True) as conn, conn:
            conn.execute(
                "INSERT INTO compressions("
                "tool_name, raw_tokens, compressed_tokens, saved_tokens, timestamp"
                ") VALUES (?, ?, ?, ?, ?)",
                (
                    tool_name,
                    raw_tokens,
                    compressed_tokens,
                    raw_tokens - compressed_tokens,
                    timestamp or utc_now(),
                ),
            )

    def compression_summary(self, recent: int = 10) -> dict[str, Any]:
        with self.connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS runs, COALESCE(SUM(raw_tokens), 0) AS raw_tokens, "
                "COALESCE(SUM(compressed_tokens), 0) AS compressed_tokens, "
                "COALESCE(SUM(saved_tokens), 0) AS saved_tokens FROM compressions"
            ).fetchone()
            by_tool = conn.execute(
                "SELECT tool_name, COUNT(*) AS runs, COALESCE(SUM(raw_tokens), 0) AS raw_tokens, "
                "COALESCE(SUM(compressed_tokens), 0) AS compressed_tokens, "
                "COALESCE(SUM(saved_tokens), 0) AS saved_tokens "
                "FROM compressions GROUP BY tool_name ORDER BY saved_tokens DESC"
            ).fetchall()
            recent_rows = conn.execute(
                "SELECT tool_name, raw_tokens, compressed_tokens, saved_tokens, timestamp "
                "FROM compressions ORDER BY id DESC LIMIT ?",
                (max(0, int(recent)),),
            ).fetchall()

        raw = int(total["raw_tokens"])
        compressed = int(total["compressed_tokens"])
        saved = int(total["saved_tokens"])
        return {
            "runs": int(total["runs"]),
            "raw_tokens": raw,
            "compressed_tokens": compressed,
            "saved_tokens": saved,
            "saved_pct": round(100.0 * saved / raw, 2) if raw else 0.0,
            "by_tool": [dict(r) for r in by_tool],
            "recent": [dict(r) for r in recent_rows],
        }

    # ----------------------------------------------------------------- stats
    def stats(self) -> dict[str, Any]:
        with self.connect() as conn:
            files = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            symbols = int(conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0])
            edges = int(conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
            by_kind = [
                dict(r)
                for r in conn.execute(
                    "SELECT kind, COUNT(*) AS count FROM symbols "
                    "GROUP BY kind ORDER BY count DESC, kind"
                ).fetchall()
            ]
            by_lang = [
                dict(r)
                for r in conn.execute(
                    "SELECT language, COUNT(*) AS files, COALESCE(SUM(size_bytes), 0) AS bytes "
                    "FROM files GROUP BY language ORDER BY files DESC, language"
                ).fetchall()
            ]
            fts_rows = int(conn.execute("SELECT COUNT(*) FROM symbols_fts").fetchone()[0])
            file_search_rows = int(
                conn.execute("SELECT COUNT(*) FROM file_search").fetchone()[0]
            )
            import_rows = int(conn.execute("SELECT COUNT(*) FROM imports").fetchone()[0])
            tiers = [
                dict(r)
                for r in conn.execute(
                    "SELECT resolution_tier, COUNT(*) AS count FROM edges "
                    "GROUP BY resolution_tier ORDER BY count DESC, resolution_tier"
                ).fetchall()
            ]
        size = self.path.stat().st_size if self.path.exists() else 0
        wal = self.path.with_name(self.path.name + "-wal")
        if wal.exists():
            size += wal.stat().st_size
        return {
            "db_path": str(self.path),
            "db_size_bytes": size,
            "files": files,
            "symbols": symbols,
            "edges": edges,
            "fts_rows": fts_rows,
            "file_search_rows": file_search_rows,
            "imports": import_rows,
            "resolution_tiers": tiers,
            "symbols_by_kind": by_kind,
            "languages": by_lang,
            "compression": self.compression_summary(),
        }

    def export_json(self) -> str:
        return json.dumps(self.stats(), indent=2, sort_keys=True)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def db_path_from_env(default: str | Path = DEFAULT_DB_PATH) -> Path:
    import os

    raw = os.environ.get("AST_SQUEEZE_DB")
    return Path(raw).expanduser().resolve() if raw else Path(default).expanduser().resolve()
