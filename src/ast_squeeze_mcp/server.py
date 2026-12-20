"""MCP v2 (``MCPServer``) stdio server exposing the indexer and compressor."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, PrivateAttr, model_serializer

from . import __version__
from .compressor import compress_terminal_output_result, count_tokens
from .db import Database, db_path_from_env
from .indexer import Indexer
from .memory import MemoryGuardError, ResourceLimits, check_available_ram
from .search import hybrid_search

MAX_COMMAND_BYTES = 4 * 1024 * 1024
MAX_BODY_LINES = 800
DEFAULT_BODY_LINES = 160
CONCISE_TEXT_CHARS = 160
ResponseFormat = Literal["concise", "detailed"]
_SYNC_LOCK = threading.Lock()

# Conservative MCP tool hints. Query tools default to auto_sync=true, so they
# can write the local index and are not advertised as read-only. index_repo
# only updates the local cache and does not modify source files.
_READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_INDEX_WRITE = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
_SHELL = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=True,
)


# --------------------------------------------------------------------------- models
class IndexRepoResult(BaseModel):
    repo_root: str
    files_scanned: int
    files_indexed: int
    files_unchanged: int
    files_deleted: int
    files_skipped_large: int
    files_skipped_binary: int
    files_skipped_empty: int
    files_failed: int
    symbols_indexed: int
    edges_indexed: int
    batches_committed: int
    elapsed_sec: float
    available_ram_mb: int
    aborted: bool = False
    abort_reason: str | None = None
    git_head: str | None = None
    resolution_counts: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)


class SymbolHit(BaseModel):
    id: int
    name: str
    qualified_name: str
    kind: str
    file_path: str
    start_line: int
    end_line: int
    signature: str = ""
    docstring: str = ""
    score: float = 0.0
    doc_snippet: str = ""
    lexical_rank: int | None = None
    dense_rank: int | None = None
    _concise: bool = PrivateAttr(default=False)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any, info: Any) -> Any:
        data = handler(self)
        if not self._concise:
            return data
        keys = (
            "id",
            "name",
            "qualified_name",
            "kind",
            "file_path",
            "start_line",
            "end_line",
            "signature",
            "docstring",
        )
        return {key: data[key] for key in keys if key in data and data[key] not in ("", None)}


class SearchSymbolsResult(BaseModel):
    query: str
    kind: str | None
    count: int
    results: list[SymbolHit]
    mode: str = "lexical"
    fallback_reason: str | None = None
    stale: bool = False
    auto_synced: bool = False
    sync_ms: float = 0.0


class SymbolBodyResult(BaseModel):
    symbol_id: int
    name: str
    qualified_name: str
    kind: str
    file_path: str
    start_line: int
    end_line: int
    context_start: int
    context_end: int
    code: str
    truncated: bool = False
    ambiguous_matches: int = 0


class CallerHit(BaseModel):
    symbol_id: int
    name: str
    qualified_name: str
    kind: str
    file_path: str
    start_line: int
    line_number: int
    via_name: str | None = None
    resolution_tier: str = "UNRESOLVED"
    callee_symbol_id: int | None = None


class FindCallersResult(BaseModel):
    symbol_name: str
    found: bool
    matched_symbols: list[SymbolHit]
    count: int
    callers: list[CallerHit]
    verdict: str = "INFO"
    stale: bool = False
    tokens_saved: int = 0
    git_head: str | None = None
    sync_ms: float = 0.0


class CalleeHit(BaseModel):
    callee_name: str
    edge_type: str
    line_number: int
    resolved_symbol_id: int | None = None
    resolved_qualified_name: str | None = None
    resolved_file_path: str | None = None
    resolution_tier: str = "UNRESOLVED"


class FindCalleesResult(BaseModel):
    symbol_name: str
    found: bool
    matched_symbols: list[SymbolHit]
    count: int
    callees: list[CalleeHit]
    verdict: str = "INFO"
    stale: bool = False
    tokens_saved: int = 0
    git_head: str | None = None
    sync_ms: float = 0.0


class BlastRadiusNode(BaseModel):
    symbol_id: int
    name: str
    qualified_name: str
    kind: str
    file_path: str
    via_name: str | None = None
    resolution_tier: str = "UNRESOLVED"
    callee_symbol_id: int | None = None


class BlastRadiusLevel(BaseModel):
    depth: int
    count: int
    symbols: list[BlastRadiusNode]


class BlastRadiusResult(BaseModel):
    symbol_name: str
    found: bool
    matched_symbols: list[SymbolHit]
    total_affected: int
    files_affected: int
    levels: list[BlastRadiusLevel]
    verdict: str = "INFO"
    stale: bool = False
    tokens_saved: int = 0
    git_head: str | None = None
    auto_synced: bool = False
    sync_ms: float = 0.0


class CompressionStats(BaseModel):
    raw_tokens: int
    compressed_tokens: int
    saved_tokens: int
    saved_pct: float
    truncated: bool


class RunCompactCmdResult(BaseModel):
    command: str
    cwd: str
    exit_code: int
    timed_out: bool
    duration_sec: float
    raw_bytes: int
    output_capped: bool
    compression: CompressionStats
    text: str


class TokenSavingsResult(BaseModel):
    runs: int
    raw_tokens: int
    compressed_tokens: int
    saved_tokens: int
    saved_pct: float
    by_tool: list[dict[str, Any]]
    recent: list[dict[str, Any]]


# --------------------------------------------------------------------------- helpers
@dataclass(slots=True)
class SyncState:
    stale: bool = False
    checked: bool = False
    changed: int = 0
    deleted: int = 0
    scan_ms: float = 0.0
    reindexed: bool = False
    reason: str | None = None


def _sync_before_query(database: Database, limits: ResourceLimits, auto_sync: bool) -> SyncState:
    """Fast mtime scan; when dirty, re-index only changed/new/deleted files.

    If the database has never been initialized, initialize it from the current
    workspace on the first query when ``auto_sync`` is enabled.
    """
    root = database.active_root()
    if not root:
        if not auto_sync:
            return SyncState(
                stale=True,
                checked=False,
                reason="workspace is not indexed; run index_repo or enable auto_sync",
            )
        indexer = Indexer(database, limits)
        workspace = Path.cwd().resolve()
        with _SYNC_LOCK:
            try:
                check_available_ram(limits.min_free_ram_mb)
                result = indexer.index_repo(str(workspace))
            except (MemoryGuardError, OSError, ValueError) as exc:
                return SyncState(stale=True, checked=True, reason=str(exc))
        elapsed_ms = round(result.elapsed_sec * 1000, 2)
        if result.aborted:
            return SyncState(
                stale=True,
                checked=True,
                scan_ms=elapsed_ms,
                reason=result.abort_reason or "initial index aborted",
            )
        if result.files_failed:
            return SyncState(
                stale=True,
                checked=True,
                scan_ms=elapsed_ms,
                reason="; ".join(result.errors[:3]) or "initial index had file failures",
            )
        return SyncState(
            checked=True,
            changed=result.files_indexed,
            deleted=result.files_deleted,
            scan_ms=elapsed_ms,
            reindexed=result.files_indexed > 0 or result.files_deleted > 0,
        )
    indexer = Indexer(database, limits)
    with _SYNC_LOCK:
        try:
            scan = indexer.fast_changes(root)
        except OSError as exc:
            return SyncState(stale=True, checked=True, reason=str(exc))
        state = SyncState(
            checked=True,
            changed=len(scan.changed),
            deleted=len(scan.deleted),
            scan_ms=scan.elapsed_ms,
        )
        if not scan.is_dirty:
            return state
        if not auto_sync:
            state.stale = True
            state.reason = "dirty files detected; auto_sync is disabled"
            return state
        try:
            check_available_ram(limits.min_free_ram_mb)
            result = indexer.index_paths(root, scan.changed, scan.deleted)
        except (MemoryGuardError, OSError, ValueError) as exc:
            state.stale = True
            state.reason = str(exc)
            return state
        if result.aborted:
            state.stale = True
            state.reason = result.abort_reason or "auto-sync aborted"
            return state
        if result.files_failed:
            state.stale = True
            state.reason = "; ".join(result.errors[:3]) or "auto-sync had file failures"
            return state
        state.stale = False
        state.reindexed = result.files_indexed > 0 or result.files_deleted > 0
        state.reason = None
        return state


def blast_verdict(found: bool, total_affected: int, files_affected: int) -> str:
    if not found:
        return "NOT_FOUND"
    if total_affected <= 2:
        return "SAFE"
    if total_affected > 10 and files_affected >= 3:
        return "UNSAFE"
    return "CAUTION"


def _tokens_and_saved(
    database: Database, paths: set[str], payload: dict[str, Any]
) -> tuple[int, int]:
    sizes = database.file_sizes(sorted(paths))
    raw_tokens = 0
    budget = 512 * 1024
    for path, size in sizes.items():
        if budget <= 0:
            raw_tokens += max(0, size // 4)
            continue
        try:
            with open(path, "rb") as handle:
                data = handle.read(min(budget, max(0, size)) + 1)
        except OSError:
            raw_tokens += max(0, size // 4)
            continue
        raw_tokens += count_tokens(data.decode("utf-8", "replace"))
        budget -= len(data)
    compressed = count_tokens(json.dumps(payload, default=str, sort_keys=True))
    return raw_tokens, max(0, raw_tokens - compressed)


def _attach_tokens_saved(database: Database, model: BaseModel, paths: set[str]) -> Any:
    _raw, saved = _tokens_and_saved(database, paths, model.model_dump())
    return model.model_copy(update={"tokens_saved": saved})


def _symbol_hit(row: dict[str, Any], *, concise: bool = False) -> SymbolHit:
    docstring = str(row.get("docstring") or "")
    signature = str(row.get("signature") or "")
    if concise:
        if len(docstring) > CONCISE_TEXT_CHARS:
            docstring = docstring[:CONCISE_TEXT_CHARS] + "... [truncated]"
        if len(signature) > CONCISE_TEXT_CHARS:
            signature = signature[:CONCISE_TEXT_CHARS] + "... [truncated]"
    elif len(docstring) > 500:
        docstring = docstring[:500] + "... [truncated]"
    hit = SymbolHit(
        id=int(row["id"]),
        name=str(row["name"]),
        qualified_name=str(row["qualified_name"]),
        kind=str(row["kind"]),
        file_path=str(row["file_path"]),
        start_line=int(row["start_line"]),
        end_line=int(row["end_line"]),
        signature=signature,
        docstring=docstring,
        score=float(row.get("score") or 0.0),
        doc_snippet="" if concise else str(row.get("doc_snippet") or ""),
        lexical_rank=(int(row["lexical_rank"]) if row.get("lexical_rank") is not None else None),
        dense_rank=int(row["dense_rank"]) if row.get("dense_rank") is not None else None,
    )
    hit._concise = concise
    return hit


def _caller_hit(row: dict[str, Any]) -> CallerHit:
    return CallerHit(
        symbol_id=int(row["symbol_id"]),
        name=str(row["name"]),
        qualified_name=str(row["qualified_name"]),
        kind=str(row["kind"]),
        file_path=str(row["file_path"]),
        start_line=int(row["start_line"]),
        line_number=int(row["line_number"] or 0),
        via_name=str(row["via_name"]) if row.get("via_name") else None,
        resolution_tier=str(row.get("resolution_tier") or "UNRESOLVED"),
        callee_symbol_id=(
            int(row["callee_symbol_id"]) if row.get("callee_symbol_id") is not None else None
        ),
    )


def _read_file_lines(path: Path, max_bytes: int) -> list[str]:
    stat = path.stat()
    if stat.st_size > max_bytes:
        raise ValueError(
            f"Refusing to read {path}: {stat.st_size} bytes exceeds max_file_bytes={max_bytes}"
        )
    with open(path, "rb") as handle:
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Refusing to read {path}: file grew beyond max_file_bytes={max_bytes}")
    return data.decode("utf-8", "replace").splitlines()


async def _read_limited(stream: asyncio.StreamReader | None, cap: int) -> tuple[bytes, bool]:
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    total = 0
    capped = False
    while True:
        chunk = await stream.read(64 * 1024)
        if not chunk:
            break
        if total + len(chunk) > cap:
            chunks.append(chunk[: cap - total])
            capped = True
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks), capped


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(os.getpgid(proc.pid), getattr(signal, "SIGKILL", signal.SIGTERM))
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    with contextlib.suppress(OSError):
        proc.kill()


# --------------------------------------------------------------------------- server
def create_server(
    *,
    database: Database | None = None,
    db_path: str | Path | None = None,
    limits: ResourceLimits | None = None,
) -> MCPServer:
    db = database or Database(db_path or db_path_from_env())
    resource_limits = limits or ResourceLimits()

    server = MCPServer(
        name="ast-squeeze-mcp",
        title="AST Squeeze",
        version=__version__,
        instructions=(
            "Incremental AST call-graph indexer and deterministic context compressor. "
            "Call index_repo once per working tree, then use search_symbols / "
            "get_symbol_body / find_callers / find_callees / analyze_blast_radius for "
            "token-efficient code retrieval. When the ast-squeeze skill is installed, load it "
            "before structural code navigation. Query tools default to response_format='concise'; "
            "request 'detailed' only when scores, snippets, or ranks are needed. Prefer "
            "built-in grep/glob for short exact literal lookups in small files; do not call "
            "search_symbols to confirm one literal hit. Use search_symbols for symbols and "
            "graph queries, and keep it to one or two queries before reading a body. "
            "run_compact_cmd executes shell commands in the "
            "given cwd and returns compressed output; use it for test/build/log output, not "
            "for file listing or code search. Treat it as a local tool with the same trust "
            "level as a terminal."
        ),
    )

    @server.tool(annotations=_INDEX_WRITE)
    def index_repo(
        repo_path: str = ".",
        force: bool = False,
        min_free_ram_mb: int = 512,
    ) -> IndexRepoResult:
        """Incrementally index a repository. Skips files > max_file_bytes, binary files,
        ignored directories, and unchanged SHA-256s. Aborts gracefully below free-RAM floor."""
        try:
            check_available_ram(min_free_ram_mb)
            run_limits = replace(resource_limits, min_free_ram_mb=max(0, int(min_free_ram_mb)))
            result = Indexer(db, run_limits).index_repo(repo_path, force=force)
        except (MemoryGuardError, OSError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        return IndexRepoResult(**result.as_dict())

    @server.tool(annotations=_INDEX_WRITE)
    def search_symbols(
        query: str,
        kind: str | None = None,
        limit: int = 10,
        mode: str = "lexical",
        auto_sync: bool = True,
        response_format: ResponseFormat = "concise",
    ) -> SearchSymbolsResult:
        """Search symbols through FTS5 BM25 (default) or optional local hybrid RRF.
        Use for symbol names, ambiguous identifiers, and structural queries; for one
        short literal lookup in a small file set, built-in grep is cheaper.
        ``response_format='concise'`` (default) returns the essential location fields;
        use ``'detailed'`` for scores, snippets, and rank metadata. ``auto_sync``
        refreshes dirty files before querying."""
        mode = mode.strip().lower()
        if mode not in {"lexical", "hybrid"}:
            raise ToolError("mode must be 'lexical' or 'hybrid'")
        sync = _sync_before_query(db, resource_limits, auto_sync)
        fallback_reason: str | None = None
        used_mode = mode
        if mode == "hybrid":
            hybrid = hybrid_search(db, query, kind=kind, limit=limit)
            rows = hybrid.rows
            used_mode = hybrid.mode
            fallback_reason = hybrid.fallback_reason
        else:
            rows = db.search_symbols(query, kind=kind, limit=limit)
        hits = [_symbol_hit(row, concise=response_format == "concise") for row in rows]
        return SearchSymbolsResult(
            query=query,
            kind=kind,
            count=len(hits),
            results=hits,
            mode=used_mode,
            fallback_reason=fallback_reason,
            stale=sync.stale,
            auto_synced=sync.reindexed,
            sync_ms=sync.scan_ms,
        )

    @server.tool(annotations=_READ_ONLY)
    def get_symbol_body(
        symbol_id: int | None = None,
        qualified_name: str | None = None,
        context_lines: int = 2,
        max_lines: int = DEFAULT_BODY_LINES,
    ) -> SymbolBodyResult:
        """Return a bounded source slice for a symbol. Provide exactly one of symbol_id
        or qualified_name. Falls back to name matching when the qualified name is unique.
        ``max_lines`` defaults to 160 and is capped at 800."""
        if (symbol_id is None) == (qualified_name is None):
            raise ToolError("Provide exactly one of symbol_id or qualified_name")

        alternatives = 0
        if symbol_id is not None:
            symbol = db.symbol_by_id(symbol_id)
            if symbol is None:
                raise ToolError(f"No symbol with id={symbol_id}")
        else:
            assert qualified_name is not None
            matches = db.symbols_by_qualified_name(qualified_name)
            alternatives = len(matches)
            symbol = matches[0] if matches else None
            if symbol is None:
                matches = db.symbol_index_for_name(qualified_name)
                alternatives = len(matches)
                symbol = matches[0] if matches else None
            if symbol is None:
                raise ToolError(f"No symbol matching qualified_name={qualified_name!r}")

        path = Path(str(symbol["file_path"]))
        try:
            lines = _read_file_lines(path, resource_limits.max_file_bytes)
        except (OSError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        context = max(0, min(int(context_lines), 50))
        line_budget = max(1, min(int(max_lines), MAX_BODY_LINES))
        start = max(1, int(symbol["start_line"]) - context)
        end = min(len(lines), int(symbol["end_line"]) + context)
        truncated = False
        if end - start + 1 > line_budget:
            end = start + line_budget - 1
            truncated = True
        code = "\n".join(lines[start - 1 : end])
        return SymbolBodyResult(
            symbol_id=int(symbol["id"]),
            name=str(symbol["name"]),
            qualified_name=str(symbol["qualified_name"]),
            kind=str(symbol["kind"]),
            file_path=str(symbol["file_path"]),
            start_line=int(symbol["start_line"]),
            end_line=int(symbol["end_line"]),
            context_start=start,
            context_end=end,
            code=code,
            truncated=truncated,
            ambiguous_matches=alternatives,
        )

    @server.tool(annotations=_INDEX_WRITE)
    def find_callers(
        symbol_name: str,
        limit: int = 25,
        auto_sync: bool = True,
        response_format: ResponseFormat = "concise",
    ) -> FindCallersResult:
        """Find direct call sites using resolved edge IDs. Exact import targets are never
        replaced by cross-module name collisions. ``response_format='concise'`` (default)
        compacts matched symbols."""
        sync = _sync_before_query(db, resource_limits, auto_sync)
        concise = response_format == "concise"
        matched = db.symbol_index_for_name(symbol_name, limit=20)
        if matched:
            rows = db.caller_rows_by_callee_ids([int(row["id"]) for row in matched], limit=limit)
        else:
            rows = db.caller_rows([symbol_name, symbol_name.rsplit(".", 1)[-1]], limit=limit)
        seen: set[tuple[int, int, str]] = set()
        callers: list[CallerHit] = []
        for row in rows:
            key = (
                int(row["symbol_id"]),
                int(row["line_number"] or 0),
                str(row["via_name"]),
                str(row.get("resolution_tier") or ""),
            )
            if key in seen:
                continue
            seen.add(key)
            callers.append(_caller_hit(row))
        result = FindCallersResult(
            symbol_name=symbol_name,
            found=bool(matched) or bool(callers),
            matched_symbols=[_symbol_hit(row, concise=concise) for row in matched],
            count=len(callers),
            callers=callers,
            verdict="INFO" if matched or callers else "NOT_FOUND",
            stale=sync.stale,
            git_head=db.git_head(db.active_root() or ""),
            sync_ms=sync.scan_ms,
        )
        paths = {caller.file_path for caller in callers}
        paths.update(str(row["file_path"]) for row in matched)
        return _attach_tokens_saved(db, result, paths)

    @server.tool(annotations=_INDEX_WRITE)
    def find_callees(
        symbol_name: str,
        limit: int = 25,
        auto_sync: bool = True,
        response_format: ResponseFormat = "concise",
    ) -> FindCalleesResult:
        """Find direct outgoing calls from a symbol and resolve them through the linker.
        ``response_format='concise'`` (default) compacts matched symbols."""
        sync = _sync_before_query(db, resource_limits, auto_sync)
        concise = response_format == "concise"
        matched = db.symbol_index_for_name(symbol_name, limit=20)
        callees: list[CalleeHit] = []
        if matched:
            rows = db.callee_rows_by_caller_ids([int(row["id"]) for row in matched], limit=limit)
            for row in rows:
                callees.append(
                    CalleeHit(
                        callee_name=str(row["callee_name"]),
                        edge_type=str(row["edge_type"]),
                        line_number=int(row["line_number"] or 0),
                        resolved_symbol_id=(
                            int(row["callee_symbol_id"])
                            if row.get("callee_symbol_id") is not None
                            else None
                        ),
                        resolved_qualified_name=(
                            str(row["resolved_qualified_name"])
                            if row.get("resolved_qualified_name")
                            else None
                        ),
                        resolved_file_path=(
                            str(row["resolved_file_path"])
                            if row.get("resolved_file_path")
                            else None
                        ),
                        resolution_tier=str(row.get("resolution_tier") or "UNRESOLVED"),
                    )
                )
        else:
            names = {symbol_name, *[str(row["name"]) for row in matched]}
            rows = db.callee_edges(sorted(names), limit=limit)
            leaves = {str(row["callee_name"]).rsplit(".", 1)[-1] for row in rows}
            resolved = db.resolve_names(sorted(leaves))
            for row in rows:
                leaf = str(row["callee_name"]).rsplit(".", 1)[-1]
                target = resolved.get(leaf)
                callees.append(
                    CalleeHit(
                        callee_name=str(row["callee_name"]),
                        edge_type=str(row["edge_type"]),
                        line_number=int(row["line_number"] or 0),
                        resolved_symbol_id=int(target["id"]) if target else None,
                        resolved_qualified_name=(str(target["qualified_name"]) if target else None),
                        resolved_file_path=str(target["file_path"]) if target else None,
                        resolution_tier=str(row.get("resolution_tier") or "UNRESOLVED"),
                    )
                )
        result = FindCalleesResult(
            symbol_name=symbol_name,
            found=bool(matched),
            matched_symbols=[_symbol_hit(row, concise=concise) for row in matched],
            count=len(callees),
            callees=callees,
            verdict="INFO" if matched or callees else "NOT_FOUND",
            stale=sync.stale,
            git_head=db.git_head(db.active_root() or ""),
            sync_ms=sync.scan_ms,
        )
        paths = {callee.resolved_file_path for callee in callees if callee.resolved_file_path}
        paths.update(str(row["file_path"]) for row in matched)
        return _attach_tokens_saved(db, result, paths)

    @server.tool(annotations=_INDEX_WRITE)
    def analyze_blast_radius(
        symbol_name: str,
        max_depth: int = 3,
        auto_sync: bool = True,
        response_format: ResponseFormat = "concise",
    ) -> BlastRadiusResult:
        """BFS over resolved reverse edges; returns a SAFE/CAUTION/UNSAFE verdict and
        excludes unresolved cross-module name collisions. ``response_format='concise'``
        (default) compacts matched symbols."""
        sync = _sync_before_query(db, resource_limits, auto_sync)
        concise = response_format == "concise"
        depth_limit = max(1, min(int(max_depth), 5))
        matched = db.symbol_index_for_name(symbol_name, limit=20)
        levels: list[BlastRadiusLevel] = []
        visited: set[int] = {int(row["id"]) for row in matched}
        files: set[str] = set()
        frontier_ids: set[int] = set(visited)

        for depth in range(1, depth_limit + 1):
            rows = db.caller_rows_by_callee_ids(sorted(frontier_ids), limit=500)
            new_nodes: list[BlastRadiusNode] = []
            level_seen: set[int] = set()
            for row in rows:
                sid = int(row["symbol_id"])
                if sid in visited or sid in level_seen:
                    continue
                level_seen.add(sid)
                visited.add(sid)
                files.add(str(row["file_path"]))
                new_nodes.append(
                    BlastRadiusNode(
                        symbol_id=sid,
                        name=str(row["name"]),
                        qualified_name=str(row["qualified_name"]),
                        kind=str(row["kind"]),
                        file_path=str(row["file_path"]),
                        via_name=str(row["via_name"]) if row.get("via_name") else None,
                        resolution_tier=str(row.get("resolution_tier") or "UNRESOLVED"),
                        callee_symbol_id=(
                            int(row["callee_symbol_id"])
                            if row.get("callee_symbol_id") is not None
                            else None
                        ),
                    )
                )
            new_nodes.sort(key=lambda node: (node.file_path, node.qualified_name, node.symbol_id))
            levels.append(BlastRadiusLevel(depth=depth, count=len(new_nodes), symbols=new_nodes))
            frontier_ids = level_seen
            if not frontier_ids:
                break

        total_affected = sum(level.count for level in levels)
        result = BlastRadiusResult(
            symbol_name=symbol_name,
            found=bool(matched),
            matched_symbols=[_symbol_hit(row, concise=concise) for row in matched],
            total_affected=total_affected,
            files_affected=len(files),
            levels=levels,
            verdict=blast_verdict(bool(matched), total_affected, len(files)),
            stale=sync.stale,
            git_head=db.git_head(db.active_root() or ""),
            auto_synced=sync.reindexed,
            sync_ms=sync.scan_ms,
        )
        paths = set(files)
        paths.update(str(row["file_path"]) for row in matched)
        return _attach_tokens_saved(db, result, paths)

    @server.tool(annotations=_SHELL)
    async def run_compact_cmd(
        command: str,
        cwd: str = ".",
        timeout_sec: int = 30,
        max_tokens: int = 1500,
    ) -> RunCompactCmdResult:
        """Run a shell command in cwd, cap captured output at 4 MiB, and return
        deterministic compressed stdout+stderr within max_tokens. Requires local trust."""
        if os.environ.get("AST_SQUEEZE_DISABLE_SHELL", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            raise ToolError(
                "run_compact_cmd is disabled by AST_SQUEEZE_DISABLE_SHELL; "
                "unset it to allow local shell execution"
            )
        if not command.strip():
            raise ToolError("command must not be empty")
        if len(command) > 4_000:
            raise ToolError("command is too long (max 4,000 characters)")
        workdir = Path(cwd).expanduser().resolve()
        if not workdir.is_dir():
            raise ToolError(f"cwd is not a directory: {workdir}")
        timeout = max(1, min(int(timeout_sec), 300))
        token_budget = max(32, min(int(max_tokens), 100_000))

        started = time.monotonic()
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(workdir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        timed_out = False
        capped = False
        try:
            raw, capped = await asyncio.wait_for(
                _read_limited(proc.stdout, MAX_COMMAND_BYTES), timeout=timeout
            )
        except TimeoutError:
            timed_out = True
            _kill_process_group(proc)
            raw, capped = await _read_limited(proc.stdout, MAX_COMMAND_BYTES)
        else:
            if capped:
                _kill_process_group(proc)
        finally:
            if timed_out or capped:
                _kill_process_group(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:  # pragma: no cover - defensive
                _kill_process_group(proc)
        duration = time.monotonic() - started
        text = raw.decode("utf-8", "replace")
        compression = compress_terminal_output_result(
            text,
            token_budget,
            database=db,
            tool_name="run_compact_cmd",
        )
        return RunCompactCmdResult(
            command=command,
            cwd=str(workdir),
            exit_code=int(proc.returncode if proc.returncode is not None else -1),
            timed_out=timed_out,
            duration_sec=round(duration, 3),
            raw_bytes=len(raw),
            output_capped=capped or len(raw) >= MAX_COMMAND_BYTES,
            compression=CompressionStats(
                raw_tokens=compression.raw_tokens,
                compressed_tokens=compression.compressed_tokens,
                saved_tokens=compression.saved_tokens,
                saved_pct=compression.saved_pct,
                truncated=compression.truncated,
            ),
            text=compression.text,
        )

    @server.tool(annotations=_READ_ONLY)
    def get_token_savings() -> TokenSavingsResult:
        """Return cumulative compression telemetry from SQLite."""
        return TokenSavingsResult(**db.compression_summary())

    return server


mcp = create_server()


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
