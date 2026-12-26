"""MCP v2 (``MCPServer``) stdio server exposing the indexer and compressor."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, PrivateAttr, model_serializer

from . import __version__
from .compressor import compress_terminal_output_result, count_tokens, strip_ansi
from .db import Database, db_path_from_env
from .indexer import Indexer
from .memory import MemoryGuardError, ResourceLimits, check_available_ram
from .search import hybrid_search

MAX_COMMAND_BYTES = 4 * 1024 * 1024
MAX_BODY_LINES = 800
DEFAULT_BODY_LINES = 160
DEFAULT_FILE_SLICE_LINES = 120
MAX_FILE_SLICE_LINES = 400
DEFAULT_FILE_SLICE_TOKENS = 1200
MAX_FILE_SLICE_TOKENS = 4000
CONCISE_TEXT_CHARS = 160
CONCISE_FILE_SNIPPET_CHARS = 180
DETAILED_FILE_SNIPPET_CHARS = 400
SHORT_OUTPUT_CHARS = 512
SHORT_OUTPUT_TOKENS = 128
FILE_TERM_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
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
    reused: bool = False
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


class FileHit(BaseModel):
    file_path: str
    language: str
    matched_in: list[str]
    match_line: int = 1
    snippet: str
    score: float = 0.0
    content_chars: int = 0
    content_truncated: bool = False
    _detailed: bool = PrivateAttr(default=False)

    @model_serializer(mode="wrap")
    def _serialize(self, handler: Any, info: Any) -> Any:
        data = handler(self)
        if self._detailed:
            return data
        keys = ("file_path", "language", "matched_in", "match_line", "snippet")
        return {key: data[key] for key in keys if key in data}


class SearchFilesResult(BaseModel):
    query: str
    count: int
    results: list[FileHit]
    stale: bool = False
    auto_synced: bool = False
    sync_ms: float = 0.0
    session_hint: str = ""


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
    session_hint: str = ""


class FileSliceResult(BaseModel):
    file_path: str
    start_line: int
    end_line: int
    total_lines: int
    code: str
    truncated: bool = False
    truncated_reason: str | None = None
    session_hint: str = ""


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


class RunCompactCmdResult(BaseModel):
    exit_code: int
    timed_out: bool
    truncated: bool
    text: str


class TokenSavingsResult(BaseModel):
    runs: int
    raw_tokens: int
    compressed_tokens: int
    saved_tokens: int
    saved_pct: float
    by_tool: list[dict[str, Any]]
    recent: list[dict[str, Any]]


class CandidateAuditResult(BaseModel):
    repo_root: str
    surfaced: list[str]
    inspected: list[str]
    uninspected: list[str]
    top_uninspected: list[str] = Field(default_factory=list)
    selected: list[str] | None = None
    omitted_inspected: list[str] = Field(default_factory=list)
    review_omitted: list[str] = Field(default_factory=list)
    unsupported_selected: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    clean: bool = True
    strict_failed: bool = False
    next_step: str = ""
    final_files: list[str] = Field(default_factory=list)


class InvestigateCandidate(BaseModel):
    file_path: str
    score: float
    reasons: list[str]
    match_line: int = 1
    matched_symbols: list[SymbolHit] = Field(default_factory=list)
    related_files: list[str] = Field(default_factory=list)
    excerpt_start_line: int | None = None
    excerpt_end_line: int | None = None
    excerpt: str = ""


class InvestigatePointer(BaseModel):
    file_path: str
    reasons: list[str]
    match_line: int = 1


class InvestigateIssueResult(BaseModel):
    query: str
    candidates: list[InvestigateCandidate]
    other_candidates: list[InvestigatePointer] = Field(default_factory=list)
    related_files: list[str]
    warnings: list[str] = Field(default_factory=list)
    next_step: str = ""
    stale: bool = False
    auto_synced: bool = False
    sync_ms: float = 0.0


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


def _file_terms(query: str) -> list[str]:
    seen: set[str] = set()
    terms: list[str] = []
    for token in FILE_TERM_RE.findall(query):
        lowered = token.lower()
        if lowered not in seen:
            seen.add(lowered)
            terms.append(lowered)
        if len(terms) >= 16:
            break
    return terms


def _snippet_around_match(text: str, terms: list[str], max_chars: int) -> str:
    if not text:
        return ""
    lowered = text.lower()
    positions = [lowered.find(term) for term in terms if term and lowered.find(term) >= 0]
    if not positions:
        return re.sub(r"\s+", " ", text[:max_chars]).strip()
    pos = min(positions)
    start = max(0, pos - max(0, max_chars // 3))
    end = min(len(text), start + max_chars)
    if end - start < max_chars:
        start = max(0, end - max_chars)
    segment = re.sub(r"\s+", " ", text[start:end]).strip()
    prefix = "... " if start > 0 else ""
    suffix = " ..." if end < len(text) else ""
    budget = max(0, max_chars - len(prefix) - len(suffix))
    return f"{prefix}{segment[:budget].rstrip()}{suffix}"


_ISSUE_URL_RE = re.compile(r"https?://\S+|www\.\S+")
_ISSUE_DOMAIN_RE = re.compile(
    r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\."
    r"(?:com|org|net|io|dev|ai|gov|edu)(?:/\S*)?\b",
    re.IGNORECASE,
)
_ISSUE_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{2,63}")
_ISSUE_STOPWORDS = frozenset(
    {
        "the",
        "a",
        "an",
        "and",
        "or",
        "of",
        "to",
        "in",
        "on",
        "for",
        "with",
        "from",
        "by",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "as",
        "at",
        "if",
        "then",
        "than",
        "so",
        "such",
        "can",
        "could",
        "would",
        "should",
        "will",
        "not",
        "no",
        "yes",
        "do",
        "does",
        "did",
        "have",
        "has",
        "had",
        "but",
        "also",
        "more",
        "most",
        "some",
        "any",
        "all",
        "each",
        "other",
        "into",
        "over",
        "under",
        "after",
        "before",
        "between",
        "about",
        "via",
        "per",
        "code",
        "file",
        "files",
        "issue",
        "bug",
        "fix",
        "update",
        "set",
        "required",
        "new",
        "old",
        "use",
        "using",
        "used",
        "user",
        "users",
        "found",
        "inside",
        "said",
        "check",
        "test",
        "like",
        "just",
        "make",
        "makes",
    }
)


def _issue_queries(query: str) -> list[str]:
    """Derive bounded high-signal search queries from an issue description.

    A full issue includes prose, stack traces, URLs, and code snippets. Searching it
    as one giant query can bury the exact symbol/file terms. Prioritize explicit
    backtick/quoted identifiers and code-like tokens, then add useful prose tokens.
    """
    cleaned = _ISSUE_URL_RE.sub(" ", query or "")
    cleaned = _ISSUE_DOMAIN_RE.sub(" ", cleaned)
    explicit: list[str] = []
    for span in re.findall(r"`([^`\n]{1,96})`", cleaned):
        for token in _ISSUE_TOKEN_RE.findall(span):
            if token.lower() not in _ISSUE_STOPWORDS:
                explicit.append(token)

    seen: set[str] = set()
    tokens: list[tuple[float, int, str]] = []

    def consider(token: str, order: int, boost: float = 0.0) -> None:
        token = token.strip(".")
        if len(token) < 3 or token.lower() in _ISSUE_STOPWORDS:
            return
        if re.fullmatch(r"[0-9a-fA-F]{7,}", token):
            return
        if token in seen:
            return
        seen.add(token)
        parts = token.replace(".", "_").split("_")
        camel = any(part and part[0].isupper() and any(c.islower() for c in part) for part in parts)
        score = boost
        score += 40.0 if "_" in token or "." in token else 0.0
        score += 30.0 if camel else 0.0
        score += 10.0 if token[0].isalpha() and token[0].isupper() else 0.0
        score += min(len(token), 24) / 4.0
        tokens.append((score, order, token))

    order = 0
    for token in explicit:
        consider(token, order, boost=100.0)
        order += 1
    for token in _ISSUE_TOKEN_RE.findall(cleaned):
        consider(token, order)
        order += 1
    ranked = [
        token for _score, _order, token in sorted(tokens, key=lambda item: (-item[0], item[1]))
    ]
    return ranked[:16]


def _issue_search_queries(query: str) -> list[tuple[str, float]]:
    """Return bounded (query, weight) pairs from issue prose and key tokens."""
    queries: list[tuple[str, float]] = []
    seen: set[str] = set()

    def add(text: str, weight: float) -> None:
        collapsed = " ".join((text or "").split()).strip()
        if len(collapsed) < 3 or len(collapsed) > 260:
            return
        key = collapsed.lower()
        if key in seen:
            return
        seen.add(key)
        queries.append((collapsed, weight))

    explicit_tokens = {
        token
        for span in re.findall(r"`([^`\n]{1,96})`", query or "")
        for token in _ISSUE_TOKEN_RE.findall(span)
    }

    def code_like(token: str) -> bool:
        if token in explicit_tokens or "_" in token or "." in token:
            return True
        return any(c.isupper() for c in token[1:]) and any(c.islower() for c in token)

    tokens = _issue_queries(query)
    signal_tokens = [token for token in tokens if code_like(token)][:12]
    signal_lower = [token.lower() for token in signal_tokens]

    natural_lines = 0
    for raw_line in (query or "").splitlines():
        line = raw_line.strip()
        if not line or len(line) < 15 or len(line) > 240:
            continue
        if line.startswith(
            (
                "```",
                "http",
                "@",
                "def ",
                "class ",
                "import ",
                "from ",
                "return ",
                "if ",
                "else:",
                "try:",
                "except ",
                "E ",
                "item =",
                "args =",
                "File \"",
                "/path/",
                ">",
            )
        ):
            continue
        line = _ISSUE_URL_RE.sub(" ", line)
        line = _ISSUE_DOMAIN_RE.sub(" ", line)
        line = line.replace("`", " ")
        if len(line.split()) < 2:
            continue
        is_title = natural_lines == 0
        if not is_title and not any(term in line.lower() for term in signal_lower):
            continue
        add(line, 1.2 if is_title else 0.7)
        natural_lines += 1
        if natural_lines >= 3:
            break

    if len(tokens) >= 4:
        add(" ".join(tokens[:4]), 1.3)
    if len(tokens) >= 2:
        add(" ".join(tokens[:2]), 1.2)
    pair_tokens = signal_tokens[:6]
    for left in range(len(pair_tokens)):
        for right in range(left + 1, len(pair_tokens)):
            add(f"{pair_tokens[left]} {pair_tokens[right]}", 1.15)
    for token in signal_tokens:
        add(token, 1.0)
    return queries[:48]


def _match_line(text: str, terms: list[str], query_lower: str) -> int:
    if not text:
        return 1
    lines = text.splitlines()
    best_line = 1
    best_score = 0
    for number, line in enumerate(lines, start=1):
        lowered = line.lower()
        score = sum(1 for term in terms if term and term in lowered)
        if query_lower and query_lower in lowered:
            score += 100
        if score > best_score:
            best_score = score
            best_line = number
    return best_line


def _file_hit(
    row: dict[str, Any],
    query: str,
    *,
    detailed: bool = False,
    repo_root: str | None = None,
) -> FileHit:
    terms = _file_terms(query)
    query_lower = query.strip().lower()
    fields = {
        "path": str(row.get("file_name") or ""),
        "imports": str(row.get("imports") or ""),
        "content": str(row.get("content") or ""),
    }
    lowered = {name: value.lower() for name, value in fields.items()}
    matched: list[str] = []
    for name in ("path", "imports", "content"):
        haystack = lowered[name]
        if any(term in haystack for term in terms) or (
            query_lower and query_lower in haystack
        ):
            matched.append(name)
    if not matched:
        matched = ["content"] if fields["content"] else ["path"]
    snippet_source = fields.get(matched[0], "") or fields.get("content", "")
    if "content" in matched and fields["content"]:
        snippet_source = fields["content"]
    elif "imports" in matched and fields["imports"]:
        snippet_source = "\n".join(
            line
            for line in fields["imports"].splitlines()
            if any(term in line.lower() for term in terms) or query_lower in line.lower()
        ) or fields["imports"]
    max_chars = (
        DETAILED_FILE_SNIPPET_CHARS if detailed else CONCISE_FILE_SNIPPET_CHARS
    )
    line_source = fields["content"] or snippet_source
    hit = FileHit(
        file_path=_display_path(str(row["file_path"]), repo_root),
        language=str(row.get("language") or ""),
        matched_in=matched,
        match_line=_match_line(line_source, terms, query_lower),
        snippet=_snippet_around_match(snippet_source, terms, max_chars),
        score=round(float(row.get("score") or 0.0), 4),
        content_chars=int(row.get("content_chars") or 0),
        content_truncated=bool(row.get("content_truncated")),
    )
    hit._detailed = detailed
    return hit


def _display_path(file_path: str, repo_root: str | None) -> str:
    """Return a repo-relative POSIX path when the file is under ``repo_root``."""
    if not repo_root:
        return file_path
    try:
        return Path(file_path).resolve().relative_to(Path(repo_root).resolve()).as_posix()
    except (OSError, ValueError):
        return file_path


def _symbol_hit(
    row: dict[str, Any],
    *,
    concise: bool = False,
    repo_root: str | None = None,
) -> SymbolHit:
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
        file_path=_display_path(str(row["file_path"]), repo_root),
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


def _workspace_root(database: Database) -> Path:
    active = database.active_root()
    if not active:
        raise ToolError(
            "Workspace is not indexed; run index_repo or perform an auto-indexing query first"
        )
    root = Path(active).resolve()
    if not root.is_dir():
        raise ToolError(f"Workspace root no longer exists: {root}")
    return root


def _resolve_workspace_file(database: Database, file_path: str) -> tuple[Path, str]:
    raw = (file_path or "").strip()
    if not raw:
        raise ToolError("file_path must not be empty")
    if "\x00" in raw:
        raise ToolError("file_path contains a NUL byte")
    root = _workspace_root(database)
    requested = Path(raw).expanduser()
    candidate = requested.resolve() if requested.is_absolute() else (root / requested).resolve()
    try:
        relative = candidate.relative_to(root).as_posix()
    except ValueError as exc:
        raise ToolError(
            f"file_path escapes the active workspace root: {file_path!r}"
        ) from exc
    if not candidate.exists():
        raise ToolError(f"File does not exist in workspace: {relative}")
    if not candidate.is_file():
        raise ToolError(f"Path is not a regular file: {relative}")
    return candidate, relative


def _longest_prefix_within_tokens(text: str, budget: int) -> str:
    if budget <= 0 or not text:
        return ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if count_tokens(text[:middle]) <= budget:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _truncate_text_to_token_budget(text: str, max_tokens: int) -> str:
    if max_tokens <= 0:
        return ""
    if count_tokens(text) <= max_tokens:
        return text
    marker = "\n... [truncated]"
    if count_tokens(marker) >= max_tokens:
        return _longest_prefix_within_tokens(text, max_tokens).rstrip()
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        candidate = f"{text[:middle].rstrip()}{marker}"
        if count_tokens(candidate) <= max_tokens:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        return _longest_prefix_within_tokens(text, max_tokens).rstrip()
    return f"{text[:low].rstrip()}{marker}"


async def _read_limited(
    stream: asyncio.StreamReader | None,
    cap: int,
    *,
    on_cap: Any | None = None,
) -> tuple[bytes, bool]:
    """Read up to ``cap`` bytes; ``on_cap`` fires once when the cap is hit."""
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
            if on_cap is not None:
                on_cap()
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


def _combined_stream_text(stdout_text: str, stderr_text: str) -> str:
    if not stderr_text:
        return stdout_text
    if not stdout_text:
        return f"[stderr]\n{stderr_text}"
    separator = "" if stdout_text.endswith("\n") else "\n"
    return f"{stdout_text}{separator}[stderr]\n{stderr_text}"


def _path_matches_hint(file_path: str, hint: str) -> bool:
    hint = hint.strip().replace("\\", "/").removeprefix("./")
    if not hint:
        return False
    candidate = Path(file_path)
    if "/" not in hint:
        return candidate.name == hint
    normalized = candidate.as_posix()
    return normalized == hint or normalized.endswith("/" + hint)


def _qualified_name_matches(symbol: dict[str, Any], requested: str) -> bool:
    requested = requested.strip()
    if not requested:
        return False
    qname = str(symbol["qualified_name"])
    name = str(symbol["name"])
    if requested in {qname, name}:
        return True
    if "::" in requested:
        file_hint, _, symbol_part = requested.rpartition("::")
        return (
            bool(file_hint.strip())
            and symbol_part.strip() in {qname, name}
            and _path_matches_hint(str(symbol["file_path"]), file_hint)
        )
    return False


def _format_symbol_candidate(
    symbol: dict[str, Any], repo_root: str | None
) -> str:
    path = _display_path(str(symbol["file_path"]), repo_root)
    return (
        f"id={int(symbol['id'])} {symbol['qualified_name']} "
        f"({path}:{int(symbol['start_line'])})"
    )


def _ambiguous_body_error(
    db: Database, requested: str, matches: list[dict[str, Any]]
) -> ToolError:
    root = db.active_root()
    labels = [_format_symbol_candidate(row, root) for row in matches[:5]]
    suffix = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
    return ToolError(
        f"Ambiguous qualified_name={requested!r} matched {len(matches)} symbols: "
        f"{', '.join(labels)}{suffix}. Pass one of these symbol_ids or a unique qualified_name."
    )


def _no_body_symbol_error(
    db: Database, requested: str, *, file_hint: str | None = None
) -> ToolError:
    search_term = requested.rsplit("::", 1)[-1].rsplit(".", 1)[-1] or requested
    suggestions: list[dict[str, Any]] = []
    if search_term:
        try:
            suggestions = db.search_symbols(search_term, limit=3)
        except Exception:  # noqa: BLE001 - suggestions are best-effort only
            suggestions = []
    root = db.active_root()
    hints = ""
    if suggestions:
        hints = " Closest indexed symbols: " + ", ".join(
            _format_symbol_candidate(row, root) for row in suggestions
        ) + "."
    if file_hint:
        return ToolError(
            f"No symbol matching qualified_name={requested!r} in file {file_hint!r}."
            f"{hints} Use search_symbols(query={search_term!r}) to discover the exact name, "
            "or pass symbol_id."
        )
    return ToolError(
        f"No symbol matching qualified_name={requested!r}.{hints} "
        f"Use search_symbols(query={search_term!r}) to discover the exact name, or pass symbol_id."
    )


def _resolve_body_symbol(
    db: Database,
    *,
    symbol_id: int | None,
    qualified_name: str | None,
) -> dict[str, Any]:
    requested_name = qualified_name.strip() if isinstance(qualified_name, str) else ""
    if symbol_id is None and not requested_name:
        if qualified_name is not None and not requested_name:
            raise ToolError(
                "qualified_name must not be empty; provide symbol_id or qualified_name."
            )
        raise ToolError(
            "Provide symbol_id or qualified_name (received neither). symbol_id is "
            "preferred when a search result already includes one."
        )
    if symbol_id is not None:
        if int(symbol_id) <= 0:
            extra = (
                f" qualified_name={requested_name!r} was also provided."
                if requested_name
                else ""
            )
            raise ToolError(
                f"No symbol with id={symbol_id}.{extra} symbol_id must be a positive id "
                "returned by search_symbols/find_callers; alternatively provide qualified_name."
            )
        symbol = db.symbol_by_id(int(symbol_id))
        if symbol is None:
            extra = (
                f" qualified_name={requested_name!r} was also provided."
                if requested_name
                else ""
            )
            raise ToolError(
                f"No symbol with id={symbol_id}.{extra} Use search_symbols or find_callers "
                "to get a valid symbol_id, or pass qualified_name."
            )
        if requested_name and not _qualified_name_matches(symbol, requested_name):
            raise ToolError(
                f"symbol_id={symbol_id} resolves to {symbol['qualified_name']!r} in "
                f"{_display_path(str(symbol['file_path']), db.active_root())}:"
                f"{int(symbol['start_line'])}, which does not match "
                f"qualified_name={requested_name!r}. Omit one argument or make them "
                "refer to the same symbol."
            )
        return symbol

    # qualified_name-only resolution (exact first, then safe path/name fallbacks).
    matches = db.symbols_by_qualified_name(requested_name)
    if len(matches) > 1:
        raise _ambiguous_body_error(db, requested_name, matches)
    if len(matches) == 1:
        return matches[0]
    if "::" in requested_name:
        file_hint, _, symbol_part = requested_name.rpartition("::")
        symbol_part = symbol_part.strip()
        if file_hint.strip() and symbol_part:
            candidates = [
                row
                for row in db.symbol_index_for_name(symbol_part, limit=50)
                if _qualified_name_matches(row, symbol_part)
                and _path_matches_hint(str(row["file_path"]), file_hint)
            ]
            if len(candidates) > 1:
                raise _ambiguous_body_error(db, requested_name, candidates)
            if len(candidates) == 1:
                return candidates[0]
            raise _no_body_symbol_error(
                db, requested_name, file_hint=file_hint.strip()
            )
    matches = db.symbol_index_for_name(requested_name, limit=50)
    if len(matches) > 1:
        raise _ambiguous_body_error(db, requested_name, matches)
    if len(matches) == 1:
        return matches[0]
    raise _no_body_symbol_error(db, requested_name)


# --------------------------------------------------------------------------- server
def create_server(
    *,
    database: Database | None = None,
    db_path: str | Path | None = None,
    limits: ResourceLimits | None = None,
) -> MCPServer:
    db = database or Database(db_path or db_path_from_env())
    resource_limits = limits or ResourceLimits()

    tracker_lock = threading.Lock()
    tracker: dict[str, Any] = {
        "root": None,
        "surfaced": set(),
        "inspected": set(),
        "surface_counts": {},
        "priority": set(),
        "related": set(),
        "candidates": set(),
        "primary": set(),
        "explicit_inspected": set(),
    }

    def _candidate_root() -> str:
        active = db.active_root()
        root = Path(active).resolve() if active else Path.cwd().resolve()
        return str(root)

    def _normalize_candidate_path(file_path: str, root: str) -> str:
        raw = str(file_path or "").strip()
        if not raw:
            return ""
        path = Path(raw)
        if path.is_absolute():
            return _display_path(str(path), root)
        return path.as_posix()

    def _clear_tracker_locked() -> None:
        tracker["surfaced"] = set()
        tracker["inspected"] = set()
        tracker["surface_counts"] = {}
        tracker["priority"] = set()
        tracker["related"] = set()
        tracker["candidates"] = set()
        tracker["primary"] = set()
        tracker["explicit_inspected"] = set()

    def _ensure_tracker_locked() -> str:
        root = _candidate_root()
        if tracker["root"] != root:
            tracker["root"] = root
            _clear_tracker_locked()
        return root

    def _reset_candidates(root: str | None = None) -> None:
        with tracker_lock:
            resolved = (
                str(Path(root).resolve()) if root else _candidate_root()
            )
            tracker["root"] = resolved
            _clear_tracker_locked()

    def _record_surfaced(
        paths: Any,
        *,
        priority: bool = False,
        related: bool = False,
        candidate: bool = False,
        primary: bool = False,
    ) -> None:
        with tracker_lock:
            root = _ensure_tracker_locked()
            for path in paths:
                normalized = _normalize_candidate_path(str(path), root)
                if not normalized:
                    continue
                tracker["surfaced"].add(normalized)
                counts = tracker["surface_counts"]
                counts[normalized] = int(counts.get(normalized, 0)) + 1
                if priority:
                    tracker["priority"].add(normalized)
                if related:
                    tracker["related"].add(normalized)
                if candidate:
                    tracker["candidates"].add(normalized)
                if primary:
                    tracker["primary"].add(normalized)

    def _record_inspected(file_path: str, *, explicit: bool = False) -> None:
        with tracker_lock:
            root = _ensure_tracker_locked()
            normalized = _normalize_candidate_path(file_path, root)
            if normalized:
                tracker["inspected"].add(normalized)
                if explicit:
                    tracker["explicit_inspected"].add(normalized)

    def _session_hint() -> str:
        with tracker_lock:
            _ensure_tracker_locked()
            explicit_count = len(tracker["explicit_inspected"])
            inspected_count = len(tracker["inspected"])
        if explicit_count >= 10 or inspected_count >= 15:
            return (
                "Exploration budget reached (10+ distinct files inspected). Stop exploring; "
                "call audit_candidates(selected_files=[...]) and finalize with final_files. "
                "Do not inspect more files unless a direct blocker remains."
            )
        return ""

    server = MCPServer(
        name="ast-squeeze-mcp",
        title="AST Squeeze",
        version=__version__,
        instructions=(
            "Incremental AST call-graph indexer and deterministic context compressor. "
            "Query tools auto-index the active workspace on first use; call index_repo only "
            "when explicit indexing is needed (an up-to-date index is reused). Use "
            "search_symbols for indexed symbol names/signatures/docstrings, search_files "
            "for file names, imports, and bounded source text (including files with no "
            "symbols), investigate_issue for one-call ranked candidates/excerpts/related "
            "files, get_symbol_body/get_file_slice for bounded source inspection, and "
            "find_callers/find_callees/analyze_blast_radius for graph relationships. "
            "Query tools default to response_format='concise'; request 'detailed' only "
            "when scores, snippets, or ranks are needed. Prefer built-in grep/glob/read "
            "for short exact literal lookups in small files; do not call search_symbols "
            "to confirm one literal hit. After search_files returns relevant snippets, "
            "inspect the strongest candidates with get_file_slice/get_symbol_body before "
            "repeating near-duplicate searches. Treat investigate_issue excerpts as already "
            "inspected: do not re-read the same files with built-in read/shell unless missing "
            "or needing another range. Review other_candidates for additional supported "
            "files, but do not exhaustively read low-signal surfaced paths: inspect the "
            "primary candidates plus at most 3 strong other_candidates or about 12 distinct "
            "files total, and do not scan files sequentially. Before "
            "finalizing multi-file work, audit every retrieved/inspected file for "
            "independent relevance, include every supported wrapper/handler on the failing "
            "path, and include all strong candidates up to five—not only the primary one. "
            "Call audit_candidates(selected_files=[...]) once near the end and resolve its "
            "warnings, especially selected-but-uninspected and prioritized uninspected "
            "candidates; use strict=true only for an exhaustive omit/uninspected check. "
            "Use the audit's final_files as your final JSON files list (plus any supported "
            "review_omitted files); do not silently drop audited selections. After "
            "audit_candidates returns final_files, finalize immediately without more tools; "
            "if any tool response includes a session_hint reporting exploration budget "
            "reached, obey it and finalize. "
            "run_compact_cmd runs shell commands in the given cwd and returns "
            "compact combined stdout/stderr; reserve it for executable commands, tests, "
            "builds, and logs, not file listing or source reads. Treat it as a local tool "
            "with the same trust level as a terminal."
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
        _reset_candidates()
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
        root = db.active_root()
        hits = [
            _symbol_hit(row, concise=response_format == "concise", repo_root=root)
            for row in rows
        ]
        _record_surfaced(hit.file_path for hit in hits)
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

    @server.tool(annotations=_INDEX_WRITE)
    def search_files(
        query: str,
        limit: int = 10,
        auto_sync: bool = True,
        response_format: ResponseFormat = "concise",
    ) -> SearchFilesResult:
        """Search indexed file names, imports, and bounded source text. Use this
        when symbol search is unproductive or for files with no symbols (import-only
        files, setup/config chunks, glue code). Natural-language and literal queries
        are supported; results are repo-relative and bounded. Treat every top result
        whose snippet matches the issue as a candidate, not only rank 1: inspect
        plausible hits with get_file_slice/get_symbol_body before issuing another
        search, and do not keep issuing near-duplicate queries while a plausible hit
        is uninspected. ``search_symbols`` is unchanged and remains the symbol-ranking
        interface; use both when needed.
        """
        sync = _sync_before_query(db, resource_limits, auto_sync)
        rows = db.search_files(query, limit=limit)
        root = db.active_root()
        detailed = response_format == "detailed"
        hits = [
            _file_hit(row, query, detailed=detailed, repo_root=root) for row in rows
        ]
        _record_surfaced(hit.file_path for hit in hits)
        return SearchFilesResult(
            query=query,
            count=len(hits),
            results=hits,
            stale=sync.stale,
            auto_synced=sync.reindexed,
            sync_ms=sync.scan_ms,
            session_hint=_session_hint(),
        )

    @server.tool(annotations=_INDEX_WRITE)
    def investigate_issue(
        query: str,
        limit: int = 10,
        excerpt_lines: int = 30,
        max_tokens: int = 1200,
        auto_sync: bool = True,
    ) -> InvestigateIssueResult:
        """Run one bounded issue-to-edit investigation: decompose the issue into
        high-signal symbol/file queries, merge/rank candidates, expand caller/callee
        relationships, and return bounded source excerpts for the top candidates plus
        compact pointers for additional shortlisted candidates. Use this first for
        multi-file localization, review both candidates and other_candidates, inspect
        related/prioritized files, and call audit_candidates before finalizing.
        ``limit`` is capped at 20, ``excerpt_lines`` at 80, and ``max_tokens`` per
        excerpt at 4000."""
        query_text = (query or "").strip()
        if not query_text:
            raise ToolError("query must not be empty")
        candidate_limit = max(1, min(int(limit), 20))
        line_budget = max(5, min(int(excerpt_lines), 80))
        token_budget = max(200, min(int(max_tokens), 4000))
        sync = _sync_before_query(db, resource_limits, auto_sync)
        root = db.active_root()
        root_path = Path(root).resolve() if root else Path.cwd().resolve()
        queries = _issue_search_queries(query_text) or [(query_text, 1.0)]

        candidates: dict[str, dict[str, Any]] = {}
        shortlist: set[str] = set()

        def ensure_candidate(file_path: str, match_line: int = 1) -> dict[str, Any]:
            item = candidates.setdefault(
                file_path,
                {
                    "file_path": file_path,
                    "score": 0.0,
                    "best": 0.0,
                    "support": 0.0,
                    "related_bonus": 0.0,
                    "reasons": [],
                    "match_line": max(1, int(match_line or 1)),
                    "matched_symbols": [],
                    "related_files": set(),
                },
            )
            if match_line and (
                item["match_line"] <= 1 or int(match_line) < item["match_line"]
            ):
                item["match_line"] = max(1, int(match_line))
            return item

        seen_symbols: set[tuple[str, int]] = set()
        for derived_query, weight in queries:
            file_rows = db.search_files(derived_query, limit=8)
            symbol_rows = db.search_symbols(derived_query, limit=8)
            for rank, row in enumerate(file_rows, start=1):
                hit = _file_hit(row, derived_query, detailed=False, repo_root=root)
                if rank <= 5:
                    shortlist.add(hit.file_path)
                item = ensure_candidate(hit.file_path, hit.match_line)
                base = weight * 4.0 / (rank + 1)
                item["best"] = max(float(item["best"]), base)
                item["support"] = float(item["support"]) + base
                if "file_search" not in item["reasons"]:
                    item["reasons"].append("file_search")
                if hit.match_line and item["match_line"] <= 1:
                    item["match_line"] = hit.match_line
            for rank, row in enumerate(symbol_rows, start=1):
                hit = _symbol_hit(row, concise=True, repo_root=root)
                if rank <= 5:
                    shortlist.add(hit.file_path)
                item = ensure_candidate(hit.file_path, hit.start_line)
                base = weight * 5.0 / (rank + 1)
                item["best"] = max(float(item["best"]), base)
                item["support"] = float(item["support"]) + base
                if "symbol" not in item["reasons"]:
                    item["reasons"].append("symbol")
                symbol_key = (hit.file_path, hit.id)
                if symbol_key not in seen_symbols and len(item["matched_symbols"]) < 4:
                    seen_symbols.add(symbol_key)
                    item["matched_symbols"].append(hit)

        related_global: set[str] = set()
        top_symbol_items = sorted(
            (item for item in candidates.values() if item["matched_symbols"]),
            key=lambda item: (
                -max(float(item["best"]), float(item["support"])),
                -float(item["support"]),
                str(item["file_path"]),
            ),
        )[:5]
        related_tiers = {"SAME_CLASS_OR_FILE", "EXACT_IMPORT"}
        for item in top_symbol_items:
            if len(related_global) >= 8:
                break
            ids = [int(symbol.id) for symbol in item["matched_symbols"][:2]]
            if not ids:
                continue
            related: set[str] = set()
            for row in db.caller_rows_by_callee_ids(ids, limit=12):
                if str(row.get("resolution_tier") or "") in related_tiers:
                    related.add(_display_path(str(row["file_path"]), root))
            for row in db.callee_rows_by_caller_ids(ids, limit=12):
                if (
                    row.get("resolved_file_path")
                    and str(row.get("resolution_tier") or "") in related_tiers
                ):
                    related.add(_display_path(str(row["resolved_file_path"]), root))
            related.discard(item["file_path"])
            related -= related_global
            remaining = 8 - len(related_global)
            if remaining <= 0:
                break
            if len(related) > remaining:
                related = set(sorted(related)[:remaining])
            item["related_files"].update(related)
            related_global.update(related)
            for rel in sorted(related):
                rel_item = ensure_candidate(rel)
                rel_item["related_bonus"] = float(rel_item["related_bonus"]) + 0.25
                if "caller/callee" not in rel_item["reasons"]:
                    rel_item["reasons"].append("caller/callee")

        for item in candidates.values():
            best = float(item["best"])
            support = float(item["support"])
            item["score"] = (
                best
                + 0.35 * max(0.0, support - best)
                + min(float(item["related_bonus"]), 0.25)
            )

        ordered_all = sorted(
            candidates.values(),
            key=lambda item: (-float(item["score"]), str(item["file_path"])),
        )
        ordered = ordered_all[:candidate_limit]
        primary_paths = {str(item["file_path"]) for item in ordered}
        other: list[InvestigatePointer] = []
        remaining = [
            item for item in ordered_all if str(item["file_path"]) not in primary_paths
        ]
        remaining.sort(
            key=lambda item: (
                0 if item["file_path"] in shortlist else 1,
                -float(item["score"]),
                str(item["file_path"]),
            )
        )
        for item in remaining:
            rel = str(item["file_path"])
            other.append(
                InvestigatePointer(
                    file_path=rel,
                    reasons=list(item["reasons"]),
                    match_line=max(1, int(item["match_line"])),
                )
            )
            if len(other) >= 16:
                break
        output: list[InvestigateCandidate] = []
        for item in ordered:
            rel = str(item["file_path"])
            excerpt = ""
            excerpt_start: int | None = None
            excerpt_end: int | None = None
            path = (root_path / rel).resolve()
            if path.is_file():
                try:
                    path.relative_to(root_path)
                    lines = _read_file_lines(path, resource_limits.max_file_bytes)
                except (OSError, ValueError):
                    lines = []
                if lines:
                    anchor = max(1, min(int(item["match_line"]), len(lines)))
                    start = max(1, anchor - 4)
                    end = min(len(lines), start + line_budget - 1)
                    if end - start + 1 < line_budget:
                        start = max(1, end - line_budget + 1)
                    kept: list[str] = []
                    for line in lines[start - 1 : end]:
                        candidate_text = "\n".join([*kept, line])
                        if count_tokens(candidate_text) <= token_budget:
                            kept.append(line)
                        else:
                            if not kept:
                                kept.append(line[: token_budget * 4])
                            break
                    if kept:
                        excerpt_start = start
                        excerpt_end = start + len(kept) - 1
                        excerpt = "\n".join(kept)
                        _record_inspected(rel)
            output.append(
                InvestigateCandidate(
                    file_path=rel,
                    score=round(float(item["score"]), 4),
                    reasons=list(item["reasons"]),
                    match_line=max(1, int(item["match_line"])),
                    matched_symbols=list(item["matched_symbols"]),
                    related_files=sorted(str(path) for path in item["related_files"]),
                    excerpt_start_line=excerpt_start,
                    excerpt_end_line=excerpt_end,
                    excerpt=excerpt,
                )
            )

        _record_surfaced(
            [item.file_path for item in output],
            candidate=True,
            primary=True,
        )
        _record_surfaced(
            [item.file_path for item in other],
            candidate=True,
        )
        if related_global:
            _record_surfaced(sorted(related_global), priority=True, related=True)
        warnings: list[str] = []
        if not output:
            warnings.append(
                "No candidates found; try search_symbols/search_files with a symbol name, "
                "error string, or file-specific term."
            )
        return InvestigateIssueResult(
            query=query_text,
            candidates=output,
            other_candidates=other,
            related_files=sorted(related_global),
            warnings=warnings,
            next_step=(
                "Review candidate excerpts, inspect prioritized or related files as needed, "
                "then call audit_candidates(selected_files=[...]) before finalizing."
            ),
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
        """Return a bounded source slice for a symbol. Provide a symbol_id or a
        qualified_name. For compatibility, a matching qualified_name may accompany a
        symbol_id; conflicting pairs are rejected. ``file.py::symbol`` syntax is
        accepted when a file hint disambiguates the target. ``max_lines`` defaults
        to 160 and is capped at 800."""
        symbol = _resolve_body_symbol(
            db, symbol_id=symbol_id, qualified_name=qualified_name
        )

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
        shown_path = _display_path(str(symbol["file_path"]), db.active_root())
        _record_inspected(shown_path, explicit=True)
        return SymbolBodyResult(
            symbol_id=int(symbol["id"]),
            name=str(symbol["name"]),
            qualified_name=str(symbol["qualified_name"]),
            kind=str(symbol["kind"]),
            file_path=shown_path,
            start_line=int(symbol["start_line"]),
            end_line=int(symbol["end_line"]),
            context_start=start,
            context_end=end,
            code=code,
            truncated=truncated,
            ambiguous_matches=0,
            session_hint=_session_hint(),
        )

    @server.tool(annotations=_READ_ONLY)
    def get_file_slice(
        file_path: str,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int = DEFAULT_FILE_SLICE_LINES,
        max_tokens: int = DEFAULT_FILE_SLICE_TOKENS,
    ) -> FileSliceResult:
        """Read a bounded line slice from a text file inside the active workspace.
        Accepts workspace-relative paths (or absolute paths contained by the resolved
        workspace root), rejects path/symlink escapes, enforces max file/line/token
        limits, and reports truncation explicitly. Use for files/chunks with no
        indexed symbol or when a line range is needed instead of shell sed/cat.
        """
        if int(max_lines) < 1:
            raise ToolError("max_lines must be >= 1")
        if int(max_lines) > MAX_FILE_SLICE_LINES:
            raise ToolError(
                f"max_lines={max_lines} exceeds the maximum {MAX_FILE_SLICE_LINES}"
            )
        if int(max_tokens) < 1:
            raise ToolError("max_tokens must be >= 1")
        if int(max_tokens) > MAX_FILE_SLICE_TOKENS:
            raise ToolError(
                f"max_tokens={max_tokens} exceeds the maximum {MAX_FILE_SLICE_TOKENS}"
            )
        start = int(start_line)
        if start < 1:
            raise ToolError("start_line must be >= 1")
        if end_line is not None and int(end_line) < start:
            raise ToolError("end_line must be >= start_line")

        resolved, relative = _resolve_workspace_file(db, file_path)
        try:
            lines = _read_file_lines(resolved, resource_limits.max_file_bytes)
        except (OSError, ValueError) as exc:
            raise ToolError(f"Cannot read {relative}: {exc}") from exc
        total_lines = len(lines)
        if total_lines == 0:
            if start != 1:
                raise ToolError(
                    f"start_line={start} is beyond file length ({total_lines} lines) for {relative}"
                )
            _record_inspected(relative, explicit=True)
            return FileSliceResult(
                file_path=relative,
                start_line=1,
                end_line=0,
                total_lines=0,
                code="",
                truncated=False,
                truncated_reason=None,
                session_hint=_session_hint(),
            )
        if start > total_lines:
            raise ToolError(
                f"start_line={start} is beyond file length ({total_lines} lines) for {relative}"
            )
        requested_end = total_lines if end_line is None else min(int(end_line), total_lines)
        line_capped = False
        if requested_end - start + 1 > int(max_lines):
            requested_end = start + int(max_lines) - 1
            line_capped = True
        selected = lines[start - 1 : requested_end]
        kept: list[str] = []
        token_capped = False
        for line in selected:
            candidate = "\n".join([*kept, line])
            if count_tokens(candidate) <= int(max_tokens):
                kept.append(line)
                continue
            token_capped = True
            if not kept:
                kept.append(_truncate_text_to_token_budget(line, int(max_tokens)))
            break
        code = "\n".join(kept)
        reasons: list[str] = []
        if line_capped:
            reasons.append("line_limit")
        if token_capped:
            reasons.append("token_limit")
        actual_end = start + len(kept) - 1 if kept else start - 1
        _record_inspected(relative, explicit=True)
        return FileSliceResult(
            file_path=relative,
            start_line=start,
            end_line=actual_end,
            total_lines=total_lines,
            code=code,
            truncated=bool(reasons),
            truncated_reason="+".join(reasons) if reasons else None,
            session_hint=_session_hint(),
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
        _record_surfaced(paths, priority=True)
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
        _record_surfaced(paths, priority=True)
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
        _record_surfaced(paths, priority=True)
        return _attach_tokens_saved(db, result, paths)

    @server.tool(annotations=_SHELL)
    async def run_compact_cmd(
        command: str,
        cwd: str = ".",
        timeout_sec: int = 30,
        max_tokens: int = 1500,
    ) -> RunCompactCmdResult:
        """Run an executable shell command in cwd and return a compact transcript
        within max_tokens. Intended for tests, builds, and logs; use get_symbol_body,
        get_file_slice, search_files, or read for source inspection and file listing.
        Captures stdout and stderr separately and labels stderr with ``[stderr]`` when
        present. Short results bypass compression; long results are deterministically
        compressed. ``truncated`` is true when output was compressed, trimmed, or capped."""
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

        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=str(workdir),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert proc.stdout is not None and proc.stderr is not None
        timed_out = False

        def kill_on_cap() -> None:
            _kill_process_group(proc)

        stdout_task = asyncio.create_task(
            _read_limited(proc.stdout, MAX_COMMAND_BYTES, on_cap=kill_on_cap)
        )
        stderr_task = asyncio.create_task(
            _read_limited(proc.stderr, MAX_COMMAND_BYTES, on_cap=kill_on_cap)
        )
        try:
            _done, pending = await asyncio.wait(
                {stdout_task, stderr_task}, timeout=timeout
            )
            if pending:
                timed_out = True
                _kill_process_group(proc)
            stdout_result, stderr_result = await asyncio.gather(
                stdout_task, stderr_task, return_exceptions=True
            )
        finally:
            if timed_out:
                _kill_process_group(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except TimeoutError:  # pragma: no cover - defensive
                _kill_process_group(proc)
        stdout_bytes, stdout_capped = (
            stdout_result if isinstance(stdout_result, tuple) else (b"", True)
        )
        stderr_bytes, stderr_capped = (
            stderr_result if isinstance(stderr_result, tuple) else (b"", True)
        )
        capped = bool(stdout_capped or stderr_capped)
        if capped:
            _kill_process_group(proc)
        combined = _combined_stream_text(
            stdout_bytes.decode("utf-8", "replace"),
            stderr_bytes.decode("utf-8", "replace"),
        )
        raw_tokens = count_tokens(combined)
        if (
            not capped
            and raw_tokens <= token_budget
            and len(combined) <= SHORT_OUTPUT_CHARS
            and raw_tokens <= SHORT_OUTPUT_TOKENS
        ):
            text = strip_ansi(combined).replace("\x00", "")
            if db is not None:
                db.record_compression(
                    "run_compact_cmd", raw_tokens, count_tokens(text)
                )
            truncated = text != combined
        else:
            compression = compress_terminal_output_result(
                combined,
                token_budget,
                database=db,
                tool_name="run_compact_cmd",
            )
            text = compression.text
            truncated = compression.truncated or capped
        return RunCompactCmdResult(
            exit_code=int(proc.returncode if proc.returncode is not None else -1),
            timed_out=timed_out,
            truncated=bool(truncated),
            text=text,
        )

    @server.tool(annotations=_READ_ONLY)
    def audit_candidates(
        selected_files: list[str] | None = None,
        strict: bool = False,
    ) -> CandidateAuditResult:
        """Audit the session's retrieval funnel before finalizing an answer.
        Census files surfaced by search/files/graph tools versus files inspected with
        get_symbol_body/get_file_slice. Pass ``selected_files`` (the planned final
        answer) to flag selected-but-uninspected files and uninspected prioritized
        (call-graph/repeatedly surfaced) candidates. With ``strict=true``, also report
        every uninspected surfaced candidate and every inspected-but-omitted file;
        warnings keep ``clean=false`` and set ``strict_failed=true`` without hiding
        the actionable payload behind a tool error. ``next_step`` gives the concrete
        follow-up."""
        with tracker_lock:
            root = _ensure_tracker_locked()
            surfaced = sorted(str(path) for path in tracker["surfaced"])
            inspected = sorted(str(path) for path in tracker["inspected"])
            explicit_inspected = set(tracker["explicit_inspected"])
            related = set(tracker["related"])
            candidates = set(tracker["candidates"])
            primary = set(tracker["primary"])
            counts = dict(tracker["surface_counts"])
            priority = set(tracker["priority"])
        inspected_set = set(inspected)
        uninspected = sorted(set(surfaced) - inspected_set)
        top_uninspected = sorted(
            uninspected,
            key=lambda path: (
                0 if path in priority else 1,
                -int(counts.get(path, 0)),
                path,
            ),
        )[:8]
        warnings: list[str] = []
        priority_uninspected = [path for path in uninspected if path in priority]
        selected: list[str] | None = None
        omitted_inspected: list[str] = []
        review_omitted: list[str] = []
        final_files: list[str] = []
        unsupported_selected: list[str] = []
        if selected_files is None:
            if uninspected:
                preview = ", ".join(top_uninspected)
                warnings.append(
                    f"{len(uninspected)} surfaced candidate(s) were not inspected; "
                    f"start with: {preview}"
                )
        else:
            selected_set = {
                normalized
                for normalized in (
                    _normalize_candidate_path(item, root) for item in selected_files
                )
                if normalized
            }
            selected = sorted(selected_set)
            unsupported_selected = sorted(selected_set - inspected_set)
            omitted_inspected = sorted(inspected_set - selected_set)
            review_candidates = [
                path
                for path in explicit_inspected
                if path not in selected_set
                and path not in related
                and int(counts.get(path, 0)) >= 2
            ]
            review_omitted = sorted(
                review_candidates,
                key=lambda path: (
                    0 if path in primary else 1,
                    0 if path in candidates else 1,
                    -int(counts.get(path, 0)),
                    path,
                ),
            )[:5]
            final_files = list(selected)
            for path in review_omitted:
                if len(final_files) >= 5:
                    break
                if path in candidates and path not in final_files:
                    final_files.append(path)
            if strict and uninspected:
                preview = ", ".join(top_uninspected)
                warnings.append(
                    f"{len(uninspected)} surfaced candidate(s) were not inspected; "
                    f"start with: {preview}"
                )
            elif priority_uninspected:
                preview = ", ".join(priority_uninspected[:8])
                warnings.append(
                    f"{len(priority_uninspected)} prioritized candidate(s) were "
                    f"not inspected; start with: {preview}"
                )
            if unsupported_selected:
                warnings.append(
                    "selected file(s) were not inspected via ast-squeeze: "
                    + ", ".join(unsupported_selected)
                )
            if strict and omitted_inspected:
                warnings.append(
                    "inspected file(s) were omitted from selection: "
                    + ", ".join(omitted_inspected)
                )
            if review_omitted:
                warnings.append(
                    "explicitly inspected high-signal file(s) were omitted from "
                    "selection: "
                    + ", ".join(review_omitted)
                    + "; include any that independently support the issue."
                )
        return CandidateAuditResult(
            repo_root=root,
            surfaced=surfaced,
            inspected=inspected,
            uninspected=uninspected,
            top_uninspected=top_uninspected,
            selected=selected,
            omitted_inspected=omitted_inspected,
            review_omitted=review_omitted,
            unsupported_selected=unsupported_selected,
            warnings=warnings,
            clean=not warnings,
            strict_failed=bool(strict and warnings),
            next_step=(
                (
                    (
                        "Resolve warnings before finalizing: inspect selected-but-uninspected "
                        "or prioritized candidates with get_file_slice/get_symbol_body, then "
                        "rerun audit_candidates(selected_files=[...]); drop selections without "
                        "evidence."
                    )
                    if selected_files is not None
                    else (
                        "Resolve warnings before finalizing: inspect candidates, then "
                        "rerun audit_candidates(selected_files=[...])."
                    )
                )
                + (
                    " Use final_files as your final JSON files list: "
                    + ", ".join(final_files)
                    + "; never drop files from final_files unless clearly unrelated."
                    if final_files
                    else ""
                )
                + (
                    " Review omitted inspected candidates ("
                    + ", ".join(review_omitted)
                    + ") and include any that independently support the issue."
                    if review_omitted
                    else ""
                )
                + " Use strict=true for an exhaustive omit/uninspected check."
                if warnings
                else (
                    "Selection is clean; finalize using final_files as your final JSON "
                    "files list: "
                    + ", ".join(final_files)
                    + "."
                    if final_files
                    else "Selection is clean; finalize your answer."
                )
            ),
            final_files=final_files,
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
