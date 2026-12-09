"""MCP v2 (``MCPServer``) stdio server exposing the indexer and compressor."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from . import __version__
from .compressor import compress_terminal_output_result
from .db import Database, db_path_from_env
from .indexer import Indexer
from .memory import MemoryGuardError, ResourceLimits, check_available_ram

MAX_COMMAND_BYTES = 4 * 1024 * 1024
MAX_BODY_LINES = 800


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


class SearchSymbolsResult(BaseModel):
    query: str
    kind: str | None
    count: int
    results: list[SymbolHit]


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


class FindCallersResult(BaseModel):
    symbol_name: str
    found: bool
    matched_symbols: list[SymbolHit]
    count: int
    callers: list[CallerHit]


class CalleeHit(BaseModel):
    callee_name: str
    edge_type: str
    line_number: int
    resolved_symbol_id: int | None = None
    resolved_qualified_name: str | None = None
    resolved_file_path: str | None = None


class FindCalleesResult(BaseModel):
    symbol_name: str
    found: bool
    matched_symbols: list[SymbolHit]
    count: int
    callees: list[CalleeHit]


class BlastRadiusNode(BaseModel):
    symbol_id: int
    name: str
    qualified_name: str
    kind: str
    file_path: str
    via_name: str | None = None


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
def _symbol_hit(row: dict[str, Any]) -> SymbolHit:
    docstring = str(row.get("docstring") or "")
    if len(docstring) > 500:
        docstring = docstring[:500] + "... [truncated]"
    return SymbolHit(
        id=int(row["id"]),
        name=str(row["name"]),
        qualified_name=str(row["qualified_name"]),
        kind=str(row["kind"]),
        file_path=str(row["file_path"]),
        start_line=int(row["start_line"]),
        end_line=int(row["end_line"]),
        signature=str(row.get("signature") or ""),
        docstring=docstring,
        score=float(row.get("score") or 0.0),
        doc_snippet=str(row.get("doc_snippet") or ""),
    )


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
            "token-efficient code retrieval. run_compact_cmd executes shell commands "
            "in the given cwd and returns compressed output; treat it as a local tool "
            "with the same trust level as a terminal."
        ),
    )

    @server.tool()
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

    @server.tool()
    def search_symbols(
        query: str,
        kind: str | None = None,
        limit: int = 15,
    ) -> SearchSymbolsResult:
        """Search indexed symbols through SQLite FTS5 (name, qualified name, signature,
        docstring). Falls back to LIKE for punctuation-heavy queries."""
        rows = db.search_symbols(query, kind=kind, limit=limit)
        hits = [_symbol_hit(row) for row in rows]
        return SearchSymbolsResult(query=query, kind=kind, count=len(hits), results=hits)

    @server.tool()
    def get_symbol_body(
        symbol_id: int | None = None,
        qualified_name: str | None = None,
        context_lines: int = 2,
    ) -> SymbolBodyResult:
        """Return a bounded source slice for a symbol. Provide exactly one of symbol_id
        or qualified_name. Falls back to name matching when the qualified name is unique."""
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
        start = max(1, int(symbol["start_line"]) - context)
        end = min(len(lines), int(symbol["end_line"]) + context)
        truncated = False
        if end - start + 1 > MAX_BODY_LINES:
            end = start + MAX_BODY_LINES - 1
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

    @server.tool()
    def find_callers(symbol_name: str, limit: int = 25) -> FindCallersResult:
        """Find direct call sites of a symbol (exact or attribute suffix, e.g. ``self.foo``)."""
        matched = db.symbol_index_for_name(symbol_name, limit=10)
        rows = db.caller_rows([symbol_name, symbol_name.rsplit(".", 1)[-1]], limit=limit)
        seen: set[tuple[int, int, str]] = set()
        callers: list[CallerHit] = []
        for row in rows:
            key = (int(row["symbol_id"]), int(row["line_number"] or 0), str(row["via_name"]))
            if key in seen:
                continue
            seen.add(key)
            callers.append(_caller_hit(row))
        return FindCallersResult(
            symbol_name=symbol_name,
            found=bool(matched) or bool(callers),
            matched_symbols=[_symbol_hit(row) for row in matched],
            count=len(callers),
            callers=callers,
        )

    @server.tool()
    def find_callees(symbol_name: str, limit: int = 25) -> FindCalleesResult:
        """Find direct outgoing calls from a symbol and resolve callees to indexed symbols."""
        matched = db.symbol_index_for_name(symbol_name, limit=10)
        names = {symbol_name, *[str(row["name"]) for row in matched]}
        rows = db.callee_edges(sorted(names), limit=limit)
        leaves = {str(row["callee_name"]).rsplit(".", 1)[-1] for row in rows}
        resolved = db.resolve_names(sorted(leaves))
        callees: list[CalleeHit] = []
        for row in rows:
            leaf = str(row["callee_name"]).rsplit(".", 1)[-1]
            target = resolved.get(leaf)
            callees.append(
                CalleeHit(
                    callee_name=str(row["callee_name"]),
                    edge_type=str(row["edge_type"]),
                    line_number=int(row["line_number"] or 0),
                    resolved_symbol_id=int(target["id"]) if target else None,
                    resolved_qualified_name=str(target["qualified_name"]) if target else None,
                    resolved_file_path=str(target["file_path"]) if target else None,
                )
            )
        return FindCalleesResult(
            symbol_name=symbol_name,
            found=bool(matched),
            matched_symbols=[_symbol_hit(row) for row in matched],
            count=len(callees),
            callees=callees,
        )

    @server.tool()
    def analyze_blast_radius(
        symbol_name: str,
        max_depth: int = 3,
    ) -> BlastRadiusResult:
        """BFS over reverse call edges to estimate change impact up to max_depth (1-5)."""
        depth_limit = max(1, min(int(max_depth), 5))
        matched = db.symbol_index_for_name(symbol_name, limit=10)
        levels: list[BlastRadiusLevel] = []
        visited: set[int] = {int(row["id"]) for row in matched}
        files: set[str] = set()
        frontier: set[str] = {symbol_name, symbol_name.rsplit(".", 1)[-1]}
        for row in matched:
            frontier.add(str(row["name"]))
            frontier.add(str(row["qualified_name"]))

        for depth in range(1, depth_limit + 1):
            rows = db.caller_rows(sorted(frontier), limit=200)
            new_nodes: list[BlastRadiusNode] = []
            next_frontier: set[str] = set()
            for row in rows:
                sid = int(row["symbol_id"])
                if sid in visited:
                    continue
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
                    )
                )
                next_frontier.add(str(row["name"]))
                next_frontier.add(str(row["qualified_name"]))
            new_nodes.sort(key=lambda node: (node.file_path, node.qualified_name, node.symbol_id))
            levels.append(BlastRadiusLevel(depth=depth, count=len(new_nodes), symbols=new_nodes))
            if not next_frontier:
                break
            frontier = next_frontier

        return BlastRadiusResult(
            symbol_name=symbol_name,
            found=bool(matched),
            matched_symbols=[_symbol_hit(row) for row in matched],
            total_affected=sum(level.count for level in levels),
            files_affected=len(files),
            levels=levels,
        )

    @server.tool()
    async def run_compact_cmd(
        command: str,
        cwd: str = ".",
        timeout_sec: int = 30,
        max_tokens: int = 1500,
    ) -> RunCompactCmdResult:
        """Run a shell command in cwd, cap captured output at 4 MiB, and return
        deterministic compressed stdout+stderr within max_tokens. Requires local trust."""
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

    @server.tool()
    def get_token_savings() -> TokenSavingsResult:
        """Return cumulative compression telemetry from SQLite."""
        return TokenSavingsResult(**db.compression_summary())

    return server


mcp = create_server()


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
