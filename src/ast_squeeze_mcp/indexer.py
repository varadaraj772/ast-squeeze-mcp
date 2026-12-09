"""Streaming, single-file Tree-sitter extraction.

Guarantees
----------
* At most one source file (bounded by ``max_file_bytes``) and one syntax tree
  are alive at a time.
* Extracted rows are plain dataclasses; ``tree`` and ``source`` go out of scope
  before the next file is read.
* Rows are committed in batches (default 200 files) and ``gc.collect()`` runs
  after each batch.

Only Python, TypeScript/TSX and JavaScript are parsed.  Other files are skipped.
"""

from __future__ import annotations

import gc
import hashlib
import os
import re
import textwrap
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Parser, Query, QueryCursor

from .db import Database, EdgeRecord, FileIndex, SymbolRecord, build_search_text
from .memory import (
    MemoryGuardError,
    ResourceLimits,
    available_ram_mb,
    check_available_ram,
)

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".ast-squeeze",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "coverage",
        "target",
        "vendor",
    }
)

LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".pyw": "python",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}

PYTHON_QUERY = """
(function_definition name: (identifier) @def.name) @def.func
(class_definition name: (identifier) @def.name) @def.class
(call function: (identifier) @call.name) @call
(call function: (attribute attribute: (identifier) @call.attr)) @call
"""

TYPESCRIPT_QUERY = """
(function_declaration name: (identifier) @def.name) @def.func
(class_declaration name: (type_identifier) @def.name) @def.class
(method_definition name: (property_identifier) @def.name) @def.method
(interface_declaration name: (type_identifier) @def.name) @def.interface
(type_alias_declaration name: (type_identifier) @def.name) @def.type
(enum_declaration name: (identifier) @def.name) @def.enum
(variable_declarator name: (identifier) @def.name value: (arrow_function)) @def.arrow
(variable_declarator name: (identifier) @def.name value: (function_expression)) @def.func_expr
(call_expression function: (identifier) @call.name) @call
(call_expression function: (member_expression property: (property_identifier) @call.prop)) @call
(new_expression constructor: (identifier) @call.name) @call
(new_expression constructor: (member_expression property: (property_identifier) @call.prop)) @call
"""

JAVASCRIPT_QUERY = """
(function_declaration name: (identifier) @def.name) @def.func
(class_declaration name: (identifier) @def.name) @def.class
(method_definition name: (property_identifier) @def.name) @def.method
(variable_declarator name: (identifier) @def.name value: (arrow_function)) @def.arrow
(variable_declarator name: (identifier) @def.name value: (function_expression)) @def.func_expr
(call_expression function: (identifier) @call.name) @call
(call_expression function: (member_expression property: (property_identifier) @call.prop)) @call
(new_expression constructor: (identifier) @call.name) @call
(new_expression constructor: (member_expression property: (property_identifier) @call.prop)) @call
"""

_DEF_CAPTURES: dict[str, str] = {
    "def.func": "function",
    "def.class": "class",
    "def.method": "method",
    "def.interface": "interface",
    "def.type": "type",
    "def.enum": "enum",
    "def.arrow": "function",
    "def.func_expr": "function",
}

_MAX_SIGNATURE_CHARS = 500
_MAX_DOCSTRING_CHARS = 1_000
_MAX_CALLEE_CHARS = 200
_READ_CHUNK = 256 * 1024


def language_for_path(path: str | Path) -> str | None:
    return LANGUAGE_BY_SUFFIX.get(Path(path).suffix.lower())


@lru_cache(maxsize=8)
def _language(language: str) -> Language:
    if language == "python":
        return Language(tree_sitter_python.language())
    if language == "typescript":
        return Language(tree_sitter_typescript.language_typescript())
    if language == "tsx":
        return Language(tree_sitter_typescript.language_tsx())
    if language == "javascript":
        return Language(tree_sitter_javascript.language())
    raise ValueError(f"unsupported language: {language}")


@lru_cache(maxsize=8)
def _query(language: str) -> Query:
    source = {
        "python": PYTHON_QUERY,
        "typescript": TYPESCRIPT_QUERY,
        "tsx": TYPESCRIPT_QUERY,
        "javascript": JAVASCRIPT_QUERY,
    }[language]
    return Query(_language(language), source)


@lru_cache(maxsize=8)
def _parser(language: str) -> Parser:
    return Parser(_language(language))


def _text(source: bytes, node: Any) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _normalize(value: str, limit: int) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit]


def _python_docstring(node: Any, source: bytes) -> str:
    body = node.child_by_field_name("body")
    if body is None or not body.named_children:
        return ""
    stmt = body.named_children[0]
    if stmt.type != "expression_statement" or not stmt.named_children:
        return ""
    string_node = stmt.named_children[0]
    if string_node.type != "string":
        return ""
    raw = _text(source, string_node).strip()
    raw = re.sub(r"^[rRbBuUfF]{1,2}(?=['\"])", "", raw)
    for quote in ('"""', "'''", '"', "'"):
        if raw.startswith(quote) and raw.endswith(quote) and len(raw) >= 2 * len(quote):
            raw = raw[len(quote) : -len(quote)]
            break
    cleaned = textwrap.dedent(raw).strip()
    return cleaned[:_MAX_DOCSTRING_CHARS]


def _leading_jsdoc(source: bytes, start_byte: int) -> str:
    window = source[max(0, start_byte - 4_096) : start_byte].decode("utf-8", "replace")
    match = re.search(r"/\*\*(.*?)\*/\s*$", window, re.DOTALL)
    if not match:
        return ""
    lines = []
    for line in match.group(1).splitlines():
        line = re.sub(r"^\s*\*\s?", "", line).rstrip()
        if line.strip():
            lines.append(line)
    return "\n".join(lines)[:_MAX_DOCSTRING_CHARS]


def _python_signature(node: Any, source: bytes, name: str) -> str:
    if node.type == "class_definition":
        bases = node.child_by_field_name("superclasses")
        return _normalize(
            f"class {name}{_text(source, bases) if bases else ''}", _MAX_SIGNATURE_CHARS
        )
    params = node.child_by_field_name("parameters")
    returns = node.child_by_field_name("return_type")
    params_text = _text(source, params) if params else "()"
    # Preserve `async def` / `def` exactly as written, without decorators.
    prefix = source[node.start_byte : (params.start_byte if params else node.end_byte)].decode(
        "utf-8", "replace"
    )
    prefix = _normalize(prefix, _MAX_SIGNATURE_CHARS)
    sig = f"{prefix}{params_text}" if prefix else f"def {name}{params_text}"
    if returns is not None:
        sig += f" -> {_text(source, returns)}"
    return _normalize(sig, _MAX_SIGNATURE_CHARS)


def _script_signature(node: Any, source: bytes, name: str) -> str:
    if node.type == "variable_declarator":
        value = node.child_by_field_name("value")
        declaration = node.parent or node
        if value is not None:
            params = value.child_by_field_name("parameters") or value.child_by_field_name(
                "parameter"
            )
            prefix = source[declaration.start_byte : value.start_byte].decode("utf-8", "replace")
            sig = prefix + (_text(source, params) if params else "()")
            returns = value.child_by_field_name("return_type")
            if returns is not None:
                sig += f": {_text(source, returns)}"
            return _normalize(sig, _MAX_SIGNATURE_CHARS)
        return _normalize(_text(source, node), _MAX_SIGNATURE_CHARS)

    if node.type in {"interface_declaration", "type_alias_declaration", "enum_declaration"}:
        text = _text(source, node)
        head = text.split("{", 1)[0] if "{" in text else text
        return _normalize(head or f"{node.type} {name}", _MAX_SIGNATURE_CHARS)

    body = node.child_by_field_name("body")
    if body is not None and body.start_byte >= node.start_byte:
        head = source[node.start_byte : body.start_byte].decode("utf-8", "replace")
        return _normalize(head, _MAX_SIGNATURE_CHARS)
    return _normalize(_text(source, node), _MAX_SIGNATURE_CHARS)


@dataclass(slots=True)
class ExtractResult:
    symbols: list[SymbolRecord] = field(default_factory=list)
    edges: list[EdgeRecord] = field(default_factory=list)
    truncated: bool = False


def extract_symbols(
    source: bytes,
    language: str,
    *,
    max_symbols: int = 5_000,
    max_edges: int = 20_000,
) -> ExtractResult:
    """Parse ``source`` and return plain records.  The tree is discarded here."""
    result = ExtractResult()
    parser = _parser(language)
    tree = parser.parse(source)
    matches: list[Any] = []
    try:
        matches = QueryCursor(_query(language)).matches(tree.root_node)
        definitions: list[tuple[Any, Any, str]] = []
        calls: list[tuple[Any, str]] = []

        for _pattern_index, captures in matches:
            definition_node = None
            definition_kind = None
            for capture_name, kind in _DEF_CAPTURES.items():
                nodes = captures.get(capture_name)
                if nodes:
                    definition_node = nodes[0]
                    definition_kind = kind
                    break
            if definition_node is not None and definition_kind is not None:
                names = captures.get("def.name")
                if names:
                    definitions.append((definition_node, names[0], definition_kind))
                continue

            call_nodes = captures.get("call")
            if call_nodes:
                call_node = call_nodes[0]
                if call_node.type == "new_expression":
                    callee = call_node.child_by_field_name("constructor")
                    edge_type = "constructor"
                else:
                    callee = call_node.child_by_field_name("function")
                    edge_type = "call"
                if callee is not None:
                    calls.append((call_node, edge_type))

        definitions.sort(key=lambda item: (item[0].start_byte, -item[0].end_byte))
        records: list[SymbolRecord] = []
        stack: list[tuple[SymbolRecord, Any]] = []

        for node, name_node, kind in definitions:
            if len(records) >= max_symbols:
                result.truncated = True
                break
            name = _text(source, name_node)
            if not name:
                continue

            span = node
            if node.type in {"function_definition", "class_definition"}:
                parent = node.parent
                if parent is not None and parent.type == "decorated_definition":
                    span = parent
            elif language != "python":
                parent = node.parent
                if node.type == "variable_declarator" and parent is not None:
                    span = parent
                    parent = parent.parent
                if parent is not None and parent.type == "export_statement":
                    span = parent

            while stack and span.start_byte >= stack[-1][1].end_byte:
                stack.pop()
            parent_record = stack[-1][0] if stack else None
            qualified = f"{parent_record.qualified_name}.{name}" if parent_record else name
            effective_kind = kind
            if (
                kind == "function"
                and parent_record
                and parent_record.kind in {"class", "interface"}
            ):
                effective_kind = "method"

            if language == "python":
                signature = _python_signature(node, source, name)
                docstring = _python_docstring(node, source)
            else:
                signature = _script_signature(node, source, name)
                doc_start = span.start_byte
                docstring = _leading_jsdoc(source, doc_start)

            record = SymbolRecord(
                temp_id=len(records),
                name=name,
                qualified_name=qualified,
                kind=effective_kind,
                start_line=span.start_point[0] + 1,
                end_line=span.end_point[0] + 1,
                start_byte=span.start_byte,
                end_byte=span.end_byte,
                signature=signature,
                docstring=docstring,
                search_text=build_search_text(name, qualified, signature, docstring),
            )
            records.append(record)
            stack.append((record, span))

        # Attach calls to their innermost enclosing definition in one pass.
        definitions_sorted = sorted(records, key=lambda r: (r.start_byte, -r.end_byte))
        calls.sort(key=lambda item: item[0].start_byte)
        def_index = 0
        active: list[SymbolRecord] = []
        for call_node, edge_type in calls:
            if len(result.edges) >= max_edges:
                result.truncated = True
                break
            while def_index < len(definitions_sorted) and (
                definitions_sorted[def_index].start_byte <= call_node.start_byte
            ):
                candidate = definitions_sorted[def_index]
                while active and candidate.start_byte >= active[-1].end_byte:
                    active.pop()
                active.append(candidate)
                def_index += 1
            while active and call_node.start_byte >= active[-1].end_byte:
                active.pop()
            if not active:
                continue
            callee = (
                call_node.child_by_field_name("constructor")
                if edge_type == "constructor"
                else call_node.child_by_field_name("function")
            )
            if callee is None:
                continue
            callee_name = _normalize(_text(source, callee), _MAX_CALLEE_CHARS)
            if not callee_name:
                continue
            result.edges.append(
                EdgeRecord(
                    caller_temp_id=active[-1].temp_id,
                    callee_name=callee_name,
                    edge_type=edge_type,
                    line_number=call_node.start_point[0] + 1,
                )
            )

        result.symbols = records
        return result
    finally:
        # Drop tree/node references before the caller reads the next file.
        tree = None
        del matches
        gc.collect(0)


def _hash_file(path: Path, max_bytes: int) -> tuple[str | None, int, float, str | None]:
    """Stream-hash a file, detect binary data, and enforce the size cap.

    Returns ``(sha256, size, mtime, skip_reason)``.  Raw bytes are not retained.
    """
    try:
        stat = path.stat()
    except OSError as exc:
        return None, 0, 0.0, f"stat error: {exc}"
    if stat.st_size > max_bytes:
        return None, stat.st_size, stat.st_mtime, "too_large"
    if stat.st_size == 0:
        return None, 0, stat.st_mtime, "empty"

    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(_READ_CHUNK)
                if not chunk:
                    break
                if b"\x00" in chunk:
                    return None, stat.st_size, stat.st_mtime, "binary"
                digest.update(chunk)
    except OSError as exc:
        return None, stat.st_size, stat.st_mtime, f"read error: {exc}"
    return digest.hexdigest(), stat.st_size, stat.st_mtime, None


def iter_source_files(repo_root: Path) -> Iterator[Path]:
    """Deterministically walk a repository, pruning ignored directories."""
    for dirpath, dirnames, filenames in os.walk(repo_root, topdown=True, followlinks=False):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in IGNORED_DIRS and not name.startswith(".ast-squeeze")
        )
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            path = Path(dirpath) / filename
            if language_for_path(path) is None:
                continue
            yield path


@dataclass(slots=True)
class IndexResult:
    repo_root: str
    files_scanned: int = 0
    files_indexed: int = 0
    files_unchanged: int = 0
    files_deleted: int = 0
    files_skipped_large: int = 0
    files_skipped_binary: int = 0
    files_skipped_empty: int = 0
    files_failed: int = 0
    symbols_indexed: int = 0
    edges_indexed: int = 0
    batches_committed: int = 0
    elapsed_sec: float = 0.0
    available_ram_mb: int = 0
    aborted: bool = False
    abort_reason: str | None = None
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        data = {
            "repo_root": self.repo_root,
            "files_scanned": self.files_scanned,
            "files_indexed": self.files_indexed,
            "files_unchanged": self.files_unchanged,
            "files_deleted": self.files_deleted,
            "files_skipped_large": self.files_skipped_large,
            "files_skipped_binary": self.files_skipped_binary,
            "files_skipped_empty": self.files_skipped_empty,
            "files_failed": self.files_failed,
            "symbols_indexed": self.symbols_indexed,
            "edges_indexed": self.edges_indexed,
            "batches_committed": self.batches_committed,
            "elapsed_sec": round(self.elapsed_sec, 3),
            "available_ram_mb": self.available_ram_mb,
            "aborted": self.aborted,
            "abort_reason": self.abort_reason,
            "errors": self.errors[:20],
        }
        return data


class Indexer:
    """Incremental indexer.  One instance may be reused; state lives in SQLite."""

    def __init__(
        self,
        database: Database | None = None,
        limits: ResourceLimits | None = None,
    ) -> None:
        self.db = database or Database()
        self.limits = limits or ResourceLimits()

    def index_repo(self, repo_path: str | Path = ".", *, force: bool = False) -> IndexResult:
        root = Path(repo_path).expanduser().resolve()
        if not root.is_dir():
            raise NotADirectoryError(f"Not a directory: {root}")

        # Pre-flight; raises MemoryGuardError if the machine is already under floor.
        check_available_ram(self.limits.min_free_ram_mb)

        result = IndexResult(repo_root=str(root), available_ram_mb=available_ram_mb())
        started = time.monotonic()
        batch: list[FileIndex] = []
        pending_symbols = 0
        pending_edges = 0
        walk_completed = False

        with self.db.connect(write=True) as conn:
            self.db.create_seen_table(conn)
            try:
                for path in iter_source_files(root):
                    result.files_scanned += 1
                    key = str(path.resolve())

                    if result.files_scanned % 64 == 0:
                        try:
                            check_available_ram(self.limits.min_free_ram_mb)
                        except MemoryGuardError as exc:
                            self._flush(conn, batch, result)
                            result.aborted = True
                            result.abort_reason = str(exc)
                            break

                    language = language_for_path(path)
                    if language is None:
                        continue

                    sha, size, mtime, skip_reason = _hash_file(path, self.limits.max_file_bytes)
                    if skip_reason == "too_large":
                        result.files_skipped_large += 1
                        continue
                    if skip_reason == "binary":
                        result.files_skipped_binary += 1
                        continue
                    if skip_reason == "empty":
                        result.files_skipped_empty += 1
                        self.db.forget_file(conn, key)
                        self.db.mark_seen(conn, key)
                        continue
                    if skip_reason is not None or sha is None:
                        result.files_failed += 1
                        self._add_error(result, f"{path}: {skip_reason}")
                        continue

                    previous = self.db.file_meta(conn, key)
                    if (
                        not force
                        and previous is not None
                        and previous[0] == sha
                        and previous[2] == size
                    ):
                        result.files_unchanged += 1
                        self.db.mark_seen(conn, key)
                        if abs(previous[1] - mtime) > 1e-6:
                            self.db.touch_file(conn, key, mtime)
                        continue

                    source = b""
                    extracted = None
                    try:
                        with open(path, "rb") as handle:
                            source = handle.read(self.limits.max_file_bytes + 1)
                        if len(source) > self.limits.max_file_bytes:
                            result.files_skipped_large += 1
                            continue
                        # Guard against a file being replaced between hash and read.
                        if len(source) != size:
                            result.files_failed += 1
                            self._add_error(result, f"{path}: changed while reading")
                            continue
                        if hashlib.sha256(source).hexdigest() != sha:
                            result.files_failed += 1
                            self._add_error(result, f"{path}: content changed after hashing")
                            continue
                        extracted = extract_symbols(
                            source,
                            language,
                            max_symbols=self.limits.max_symbols_per_file,
                            max_edges=self.limits.max_edges_per_file,
                        )
                    except MemoryError:
                        self._flush(conn, batch, result)
                        result.aborted = True
                        result.abort_reason = f"Python MemoryError while reading {path}"
                        break
                    except Exception as exc:  # noqa: BLE001 - isolate per-file parser failures
                        result.files_failed += 1
                        self._add_error(result, f"{path}: {type(exc).__name__}: {exc}")
                        self.db.mark_seen(conn, key)
                        continue

                    item = FileIndex(
                        path=key,
                        sha256=sha,
                        mtime=mtime,
                        size_bytes=size,
                        language=language,
                        symbols=extracted.symbols,
                        edges=extracted.edges,
                    )
                    del source, extracted
                    batch.append(item)
                    pending_symbols += len(item.symbols)
                    pending_edges += len(item.edges)
                    self.db.mark_seen(conn, key)

                    if (
                        len(batch) >= self.limits.batch_size
                        or pending_symbols >= self.limits.max_batch_symbols
                        or pending_edges >= self.limits.max_batch_edges
                    ):
                        self._flush(conn, batch, result)
                        pending_symbols = 0
                        pending_edges = 0
                        try:
                            check_available_ram(self.limits.min_free_ram_mb)
                        except MemoryGuardError as exc:
                            result.aborted = True
                            result.abort_reason = str(exc)
                            break
                else:
                    walk_completed = True

                if batch:
                    self._flush(conn, batch, result)

                if walk_completed:
                    result.files_deleted = self.db.sync_deletions(conn, root=str(root))
            finally:
                batch.clear()
                del batch
                gc.collect()

        result.elapsed_sec = time.monotonic() - started
        result.available_ram_mb = available_ram_mb()
        return result

    def _flush(self, conn: Any, batch: list[FileIndex], result: IndexResult) -> None:
        if not batch:
            return
        files, symbols, edges = self.db.apply_batch(conn, batch)
        result.files_indexed += files
        result.symbols_indexed += symbols
        result.edges_indexed += edges
        result.batches_committed += 1
        batch.clear()
        gc.collect()

    @staticmethod
    def _add_error(result: IndexResult, message: str) -> None:
        if len(result.errors) < 20:
            result.errors.append(message)


def index_repository(
    repo_path: str | Path = ".",
    *,
    db_path: str | Path | None = None,
    force: bool = False,
    limits: ResourceLimits | None = None,
) -> IndexResult:
    """Convenience wrapper that owns its Database for one run."""
    database = Database(db_path) if db_path is not None else Database()
    return Indexer(database, limits).index_repo(repo_path, force=force)


def format_index_result(result: IndexResult) -> str:
    status = "ABORTED" if result.aborted else "OK"
    lines = [
        f"Index {status}: {result.repo_root}",
        (
            f"  scanned={result.files_scanned} indexed={result.files_indexed} "
            f"unchanged={result.files_unchanged} deleted={result.files_deleted}"
        ),
        (
            f"  symbols={result.symbols_indexed} edges={result.edges_indexed} "
            f"batches={result.batches_committed}"
        ),
        (
            f"  skipped: large={result.files_skipped_large} binary={result.files_skipped_binary} "
            f"empty={result.files_skipped_empty} failed={result.files_failed}"
        ),
        f"  elapsed={result.elapsed_sec:.2f}s available_ram={result.available_ram_mb} MiB",
    ]
    if result.abort_reason:
        lines.append(f"  reason: {result.abort_reason}")
    for error in result.errors:
        lines.append(f"  error: {error}")
    return "\n".join(lines)
