"""Deterministic compression for terminal logs, stack traces and JSON payloads.

All transforms are pure functions: identical input and ``max_tokens`` always
produce byte-identical output.  No sampling or model calls are involved.
Compression runs are recorded in SQLite when a :class:`~ast_squeeze_mcp.db.Database`
is supplied.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import tiktoken

ANSI_RE = re.compile(
    r"""
    \x1B
    (?:
        [@-Z\\-_]
      | \[[0-?]*[ -/]*[@-~]
      | \][^\x07]*(?:\x07|\x1b\\)
    )
    """,
    re.VERBOSE,
)
UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
TEMP_PATH_RE = re.compile(r"(?:/tmp/|/var/folders/|/private/var/)[^\s:]+")
HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
NUMBER_RE = re.compile(r"\b\d+(?:\.\d+)?(?:e[+-]?\d+)?\b")
DURATION_RE = re.compile(
    r"\b\d+(?:\.\d+)?(?:ms|us|ns|s|m|h|kb|kib|mb|mib|gb|gib|%|x)\b", re.IGNORECASE
)
PY_FRAME_RE = re.compile(r'^\s*File "(?P<path>.+?)", line (?P<line>\d+)(?:, in (?P<func>.+))?\s*$')
NODE_FRAME_RE = re.compile(r"^\s*at\s+.+?\(?.*?:\d+:\d+\)?\s*$")
ERROR_RE = re.compile(
    r"(?:^|\b)(?:traceback|error|exception|fatal|panic|assertionerror|failed|failure|"
    r"npm err!|error ts\d+|segmentation fault|core dumped|not found|permission denied|"
    r"timed out|timeout|refused|denied)(?:\b|:)",
    re.IGNORECASE,
)
PROGRESS_RE = re.compile(
    r"^\s*(?:\[[#=\-. ]{8,}\]|\d{1,3}%|[\|/\\-]\s*$|downloading|fetching|installing|"
    r"resolving|building|compiling)\b",
    re.IGNORECASE,
)

MAX_INPUT_CHARS = 8 * 1024 * 1024
JSON_MARKER_KEY = "..."


@dataclass(frozen=True, slots=True)
class CompressionResult:
    text: str
    raw_tokens: int
    compressed_tokens: int
    saved_tokens: int
    saved_pct: float
    truncated: bool

    def as_dict(self, *, include_text: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "raw_tokens": self.raw_tokens,
            "compressed_tokens": self.compressed_tokens,
            "saved_tokens": self.saved_tokens,
            "saved_pct": self.saved_pct,
            "truncated": self.truncated,
        }
        if include_text:
            payload["text"] = self.text
        return payload


@lru_cache(maxsize=4)
def _encoding(name: str = "cl100k_base") -> Any:
    return tiktoken.get_encoding(name)


def count_tokens(text: str, encoding: str = "cl100k_base") -> int:
    """Token count with a deterministic heuristic fallback if tiktoken is offline."""
    if not text:
        return 0
    try:
        return len(_encoding(encoding).encode(text, disallowed_special=()))
    except Exception:  # noqa: BLE001 - offline BPE fallback # pragma: no cover
        return max(1, (len(text) + 3) // 4)


def _result(raw: str, compressed: str, *, fallback: str | None = None) -> CompressionResult:
    raw_tokens = count_tokens(raw)
    compressed_tokens = count_tokens(compressed)
    if compressed_tokens > raw_tokens:
        # Compression must never inflate the context window.
        compressed = fallback if fallback is not None else raw
        compressed_tokens = count_tokens(compressed)
    saved = max(0, raw_tokens - compressed_tokens)
    return CompressionResult(
        text=compressed,
        raw_tokens=raw_tokens,
        compressed_tokens=compressed_tokens,
        saved_tokens=saved,
        saved_pct=round(100.0 * saved / raw_tokens, 2) if raw_tokens else 0.0,
        truncated=compressed != raw,
    )


def _record(database: Any, tool_name: str, result: CompressionResult) -> None:
    if database is None:
        return
    recorder = getattr(database, "record_compression", None)
    if recorder is None:
        return
    recorder(tool_name, result.raw_tokens, result.compressed_tokens)


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI/OSC sequences and collapse carriage-return progress lines."""
    text = ANSI_RE.sub("", text)
    text = text.replace("\x00", "")
    lines = text.replace("\r\n", "\n").split("\n")
    # A bare \r redraws the same line; keep the final visible frame only.
    cleaned = [line.split("\r")[-1] for line in lines]
    return "\n".join(cleaned)


def _normalize_for_compare(line: str) -> str:
    value = line.strip().lower()
    value = UUID_RE.sub("<uuid>", value)
    value = TEMP_PATH_RE.sub("<tmp>", value)
    value = HEX_RE.sub("<hex>", value)
    value = DURATION_RE.sub("<n>", value)
    value = NUMBER_RE.sub("<n>", value)
    value = re.sub(r"\s+", " ", value)
    return value


@dataclass(slots=True)
class _Unit:
    lines: list[str]
    key: str
    is_error: bool
    is_progress: bool


def _build_units(lines: list[str]) -> list[_Unit]:
    """Group a Python frame with its source line so recursion collapses as a unit."""
    units: list[_Unit] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        frame = PY_FRAME_RE.match(line)
        if frame:
            block = [line]
            if (
                i + 1 < len(lines)
                and lines[i + 1].startswith((" " * 4, "\t"))
                and not PY_FRAME_RE.match(lines[i + 1])
            ):
                block.append(lines[i + 1])
                i += 1
            func = (frame.group("func") or "").strip()
            path = frame.group("path")
            key = f"pyframe:{func}:{_normalize_for_compare(path)}"
            units.append(_Unit(block, key, True, False))
            i += 1
            continue

        if NODE_FRAME_RE.match(line):
            units.append(_Unit([line], f"nodeframe:{_normalize_for_compare(line)}", True, False))
            i += 1
            continue

        if not line.strip():
            units.append(_Unit([line], "<blank>", False, False))
            i += 1
            continue

        units.append(
            _Unit(
                [line],
                _normalize_for_compare(line),
                bool(ERROR_RE.search(line)),
                bool(PROGRESS_RE.match(line)),
            )
        )
        i += 1
    return units


def _collapse_units(units: list[_Unit]) -> list[str]:
    """Collapse consecutive duplicate units to first line + ``[repeated Nx]``."""
    output: list[str] = []
    index = 0
    while index < len(units):
        unit = units[index]
        end = index + 1
        # Progress bars often differ only by percentage; collapse those by prefix.
        while end < len(units) and units[end].key == unit.key:
            end += 1
        count = end - index
        if unit.key == "<blank>":
            output.append("")
        elif count == 1:
            output.extend(unit.lines)
        else:
            output.extend(unit.lines)
            output.append(f"... [repeated {count}x]")
            last = units[end - 1]
            if last.lines != unit.lines and not last.is_progress:
                output.extend(last.lines)
        index = end
    return output


def _truncate_line(line: str, limit: int = 600) -> str:
    if len(line) <= limit:
        return line
    omitted = len(line) - limit
    return f"{line[:limit]} ... [{omitted} chars omitted]"


def _budget_lines(lines: list[str], max_tokens: int) -> tuple[list[str], bool]:
    """Middle-out trimming that preserves the head, tail and error lines."""
    if count_tokens("\n".join(lines)) <= max_tokens:
        return lines, False

    strategies = [
        (30, 40, 80),
        (20, 30, 50),
        (12, 20, 30),
        (8, 12, 20),
    ]
    current = lines
    for head_n, tail_n, error_cap in strategies:
        if len(current) <= head_n + tail_n:
            break
        error_flags = [
            bool(ERROR_RE.search(line) or PY_FRAME_RE.match(line) or NODE_FRAME_RE.match(line))
            for line in current
        ]
        keep = [False] * len(current)
        for i in range(min(head_n, len(current))):
            keep[i] = True
        for i in range(max(0, len(current) - tail_n), len(current)):
            keep[i] = True
        kept_errors = 0
        for i in range(head_n, max(head_n, len(current) - tail_n)):
            if error_flags[i] and kept_errors < error_cap:
                keep[i] = True
                kept_errors += 1

        rendered: list[str] = []
        omitted = 0
        for i, line in enumerate(current):
            if keep[i]:
                if omitted:
                    rendered.append(f"... [{omitted} lines omitted]")
                    omitted = 0
                rendered.append(_truncate_line(line))
            else:
                omitted += 1
        if omitted:
            rendered.append(f"... [{omitted} lines omitted]")

        current = rendered
        if count_tokens("\n".join(current)) <= max_tokens:
            return current, True

    # Very long single lines or pathological inputs: character-level fallback.
    return _hard_truncate("\n".join(current), max_tokens)


def _hard_truncate(text: str, max_tokens: int) -> tuple[list[str], bool]:
    try:
        enc = _encoding()
        tokens = enc.encode(text, disallowed_special=())
    except Exception:  # noqa: BLE001 - offline BPE fallback # pragma: no cover
        return [text[: max_tokens * 4]], True
    marker = "\n... [truncated] ...\n"
    marker_tokens = len(enc.encode(marker))
    budget = max(8, max_tokens - marker_tokens)
    head = max(1, int(budget * 0.6))
    tail = max(1, budget - head)
    # Shrink until the decoded result (boundary merges can add tokens) fits.
    while head + tail > 2:
        candidate = enc.decode(tokens[:head]) + marker + enc.decode(tokens[-tail:])
        if count_tokens(candidate) <= max_tokens:
            return candidate.split("\n"), True
        head = max(1, int(head * 0.85))
        tail = max(1, int(tail * 0.85))
    candidate = enc.decode(tokens[: max(1, max_tokens // 2)]) + marker
    return candidate.split("\n"), True


def _compress_terminal(text: str, max_tokens: int) -> CompressionResult:
    max_tokens = max(16, int(max_tokens))
    raw = text[:MAX_INPUT_CHARS]
    sanitized = strip_ansi(raw).replace("\t", "    ")
    sanitized = re.sub(r"\n{4,}", "\n\n\n", sanitized)
    units = _build_units(sanitized.split("\n"))
    collapsed = _collapse_units(units)
    # Trim runaway single-line payloads before token accounting.
    collapsed = [_truncate_line(line, 1_200) for line in collapsed]
    budgeted, was_truncated = _budget_lines(collapsed, max_tokens)
    output = "\n".join(budgeted).strip("\n")
    if len(text) > MAX_INPUT_CHARS:
        was_truncated = True
    if was_truncated and not output:
        output = "... [empty after compression]"
    result = _result(raw, output, fallback=strip_ansi(raw))
    return result


def compress_terminal_output_result(
    text: str,
    max_tokens: int = 1500,
    *,
    database: Any | None = None,
    tool_name: str = "compress_terminal_output",
) -> CompressionResult:
    result = _compress_terminal(text, max_tokens)
    _record(database, tool_name, result)
    return result


def compress_terminal_output(
    text: str,
    max_tokens: int = 1500,
    *,
    database: Any | None = None,
    tool_name: str = "compress_terminal_output",
) -> str:
    """Compress logs/traces, strip ANSI, collapse duplicates, enforce a token budget."""
    return compress_terminal_output_result(
        text, max_tokens, database=database, tool_name=tool_name
    ).text


def _truncate_string(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    omitted = len(value) - limit
    return f"{value[:limit]} ... [{omitted} chars omitted]"


def _compact_value(
    value: Any,
    *,
    string_limit: int,
    array_head: int,
    array_tail: int,
    max_keys: int,
) -> Any:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_keys:
                result[JSON_MARKER_KEY] = f"{len(value) - max_keys} keys omitted"
                break
            result[key] = _compact_value(
                item,
                string_limit=string_limit,
                array_head=array_head,
                array_tail=array_tail,
                max_keys=max_keys,
            )
        return result
    if isinstance(value, list):
        if len(value) > array_head + array_tail:
            head = [
                _compact_value(
                    item,
                    string_limit=string_limit,
                    array_head=array_head,
                    array_tail=array_tail,
                    max_keys=max_keys,
                )
                for item in value[:array_head]
            ]
            tail = [
                _compact_value(
                    item,
                    string_limit=string_limit,
                    array_head=array_head,
                    array_tail=array_tail,
                    max_keys=max_keys,
                )
                for item in value[-array_tail:]
            ]
            return head + [f"... [{len(value) - array_head - array_tail} items omitted]"] + tail
        return [
            _compact_value(
                item,
                string_limit=string_limit,
                array_head=array_head,
                array_tail=array_tail,
                max_keys=max_keys,
            )
            for item in value
        ]
    if isinstance(value, str):
        return _truncate_string(value, string_limit)
    return value


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _shrink_structured(value: Any) -> Any:
    """Last-resort schema-preserving shrink: keep keys, replace values with markers."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                size = count_tokens(_dumps(item))
                out[key] = f"... [omitted ~{size} tokens]"
            elif isinstance(item, str):
                out[key] = _truncate_string(item, 40)
            else:
                out[key] = item
        return out
    if isinstance(value, list):
        if value:
            return [f"... [omitted {len(value)} items]"]
        return []
    return _truncate_string(str(value), 80)


def _compress_json(raw_json: str, max_tokens: int) -> CompressionResult:
    max_tokens = max(24, int(max_tokens))
    try:
        data = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc

    levels = [
        {"string_limit": 400, "array_head": 5, "array_tail": 3, "max_keys": 200},
        {"string_limit": 200, "array_head": 4, "array_tail": 2, "max_keys": 100},
        {"string_limit": 100, "array_head": 3, "array_tail": 2, "max_keys": 60},
        {"string_limit": 60, "array_head": 2, "array_tail": 1, "max_keys": 40},
    ]
    compacted: Any = data
    serialized = raw_json
    hit_budget = False
    for level in levels:
        compacted = _compact_value(data, **level)
        serialized = _dumps(compacted)
        if count_tokens(serialized) <= max_tokens:
            hit_budget = True
            break

    if not hit_budget:
        compacted = _shrink_structured(compacted)
        serialized = _dumps(compacted)

    if count_tokens(serialized) > max_tokens:
        # Preserve the top-level key set even if the result is only skeleton data.
        if isinstance(compacted, dict):
            serialized = _dumps(dict.fromkeys(compacted, "..."))
        if count_tokens(serialized) > max_tokens:
            serialized = _dumps({JSON_MARKER_KEY: "document truncated"})

    result = _result(raw_json, serialized, fallback=raw_json)
    return result


def compress_json_result(
    raw_json: str,
    max_tokens: int = 1200,
    *,
    database: Any | None = None,
    tool_name: str = "compress_json",
) -> CompressionResult:
    result = _compress_json(raw_json, max_tokens)
    _record(database, tool_name, result)
    return result


def compress_json(
    raw_json: str,
    max_tokens: int = 1200,
    *,
    database: Any | None = None,
    tool_name: str = "compress_json",
) -> str:
    """Compact arrays/strings while preserving JSON keys and validity."""
    return compress_json_result(raw_json, max_tokens, database=database, tool_name=tool_name).text


def compress_slice(
    text: str,
    start_line: int,
    end_line: int,
    max_tokens: int = 400,
    *,
    database: Any | None = None,
    tool_name: str = "compress_slice",
) -> str:
    """Extract an inclusive 1-based line slice and apply terminal compression."""
    lines = text.splitlines()
    start = max(0, int(start_line) - 1)
    end = min(len(lines), max(start, int(end_line)))
    return compress_terminal_output(
        "\n".join(lines[start:end]), max_tokens, database=database, tool_name=tool_name
    )
