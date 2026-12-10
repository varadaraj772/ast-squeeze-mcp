#!/usr/bin/env python3
"""Multi-hop cross-file bug-trace benchmark: naive grep vs ast-squeeze MCP.

The generated repository repeats ``handle`` and ``validate`` names in every
trace and ships three colliding ``validate`` modules per trace.  The linker must
use imports to return only the real upstream chain.

Results are written to ``benchmarks/multihop_results.json``; nothing is uploaded.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ast_squeeze_mcp import __version__
from ast_squeeze_mcp.compressor import count_tokens
from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.indexer import Indexer
from ast_squeeze_mcp.memory import (
    ResourceLimits,
    available_ram_mb,
    check_available_ram,
    rss_mb,
)
from ast_squeeze_mcp.server import create_server

DEPTHS = (3, 3, 4, 4, 5, 5)
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "multihop_results.json"


@dataclass(slots=True)
class Trace:
    trace_id: int
    depth: int
    sink_name: str
    symptom: str
    expected: set[tuple[str, str]] = field(default_factory=set)
    expected_files: set[str] = field(default_factory=set)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _padding(tag: str) -> str:
    return (
        "\n\n"
        + "\n\n".join(
            f"def noise_{tag}_{index}(value):\n    return value + {index}" for index in range(12)
        )
        + "\n"
    )


def build_traces(root: Path) -> list[Trace]:
    traces: list[Trace] = []
    for trace_id, depth in enumerate(DEPTHS, start=1):
        trace_dir = root / f"trace_{trace_id}"
        sink_name = f"target_{trace_id}"
        symptom = f"trace {trace_id} total resets after retry"
        for variant in ("a", "b", "c"):
            _write(
                trace_dir / f"shared_{variant}.py",
                f'''"""Colliding validator module {variant}."""


class Validator:
    def validate(self, value):
        return value


def validate(value):
    return value + {ord(variant) % 7}
''',
            )
        _write(
            trace_dir / "sink.py",
            f'''from .shared_a import Validator, validate as validate_value


def {sink_name}(value):
    """Symptom: {symptom}."""
    return validate_value(value) + Validator().validate(value)
'''
            + _padding(f"sink_{trace_id}"),
        )
        expected: set[tuple[str, str]] = {(f"trace_{trace_id}/sink.py", sink_name)}
        expected_files = {f"trace_{trace_id}/sink.py"}
        previous = sink_name
        previous_module = "sink"
        for hop in range(1, depth):
            module = f"mid_{hop}"
            _write(
                trace_dir / f"{module}.py",
                f"from .{previous_module} import {previous} as next_step\n\n\n"
                "def handle(value):\n"
                "    return next_step(value)\n" + _padding(f"mid_{trace_id}_{hop}"),
            )
            expected.add((f"trace_{trace_id}/{module}.py", "handle"))
            expected_files.add(f"trace_{trace_id}/{module}.py")
            previous = "handle"
            previous_module = module
        _write(
            trace_dir / "root.py",
            f"from .{previous_module} import {previous} as next_step\n\n\n"
            "def entry(value):\n"
            "    return next_step(value)\n" + _padding(f"root_{trace_id}"),
        )
        expected.add((f"trace_{trace_id}/root.py", "entry"))
        expected_files.add(f"trace_{trace_id}/root.py")
        traces.append(
            Trace(
                trace_id=trace_id,
                depth=depth,
                sink_name=sink_name,
                symptom=symptom,
                expected=expected,
                expected_files=expected_files,
            )
        )
    return traces


def _relpath(root: Path, path: str | Path) -> str:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return Path(path).name


def _naive_trace(
    root: Path,
    traces: list[Trace],
    trace: Trace,
    file_texts: dict[str, str],
    file_tokens: dict[str, int],
) -> dict[str, Any]:
    read_files: set[str] = set()
    grep_tokens = 0
    tool_calls = 0

    def grep(term: str) -> set[str]:
        nonlocal grep_tokens, tool_calls
        tool_calls += 1
        matches: set[str] = set()
        matched_lines: list[str] = []
        for name, text in file_texts.items():
            for line in text.splitlines():
                if term in line:
                    matches.add(name)
                    matched_lines.append(line)
        grep_tokens += count_tokens("\n".join(matched_lines))
        return matches

    def read(name: str) -> None:
        nonlocal tool_calls
        if name in read_files:
            return
        tool_calls += 1
        read_files.add(name)

    # The symptom points at the sink file.
    matches = grep(trace.symptom)
    for name in matches:
        read(name)
    if not matches:
        read(f"trace_{trace.trace_id}/sink.py")

    # A naive agent follows the literal callee name at each hop.  Repeated
    # `handle` names pull in every trace.
    current = trace.sink_name
    for hop in range(trace.depth):
        matches = grep(current)
        for name in sorted(matches):
            read(name)
        current = "handle" if hop < trace.depth - 1 else "entry"

    tokens = grep_tokens + sum(file_tokens.get(name, 0) for name in read_files)
    true_positives = read_files & trace.expected_files
    return {
        "files_read": len(read_files),
        "true_positives": len(true_positives),
        "returned": len(read_files),
        "expected": len(trace.expected_files),
        "tool_calls": tool_calls,
        "tokens": tokens,
        "read_files": sorted(read_files),
    }


def _stable_payload(value: Any, root: Path) -> Any:
    if isinstance(value, dict):
        return {key: _stable_payload(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [_stable_payload(item, root) for item in value]
    if isinstance(value, str):
        return value.replace(str(root.resolve()), "<repo>")
    return value


async def _mcp_trace_async(
    server: Any,
    root: Path,
    trace: Trace,
    file_texts: dict[str, str],
    file_tokens: dict[str, int],
) -> dict[str, Any]:
    tool_calls = 0
    tokens = 0
    returned: set[tuple[str, str]] = set()
    files: set[str] = set()

    def record(result: Any) -> dict[str, Any]:
        nonlocal tool_calls, tokens
        tool_calls += 1
        payload = result.structured_content or {}
        stable_payload = dict(_stable_payload(payload, root))
        stable_payload["sync_ms"] = 0.0
        tokens += count_tokens(json.dumps(stable_payload, sort_keys=True, default=str))
        return payload

    search = record(
        await server.call_tool(
            "search_symbols",
            {"query": trace.symptom, "limit": 20, "auto_sync": False},
        )
    )
    sink = next(
        (hit for hit in search.get("results", []) if hit["name"] == trace.sink_name),
        None,
    )
    if sink is None:
        return {
            "files_read": 0,
            "returned": 0,
            "true_positives": 0,
            "expected": len(trace.expected),
            "tool_calls": tool_calls,
            "tokens": tokens,
            "returned_symbols": [],
        }

    sink_rel = _relpath(root, sink["file_path"])
    returned.add((sink_rel, sink["name"]))
    files.add(sink_rel)
    body = record(await server.call_tool("get_symbol_body", {"symbol_id": sink["id"]}))
    assert body.get("symbol_id") == sink["id"]

    blast = record(
        await server.call_tool(
            "analyze_blast_radius",
            {"symbol_name": trace.sink_name, "max_depth": 5, "auto_sync": False},
        )
    )
    symbol_ids: set[int] = set()
    for level in blast.get("levels", []):
        for node in level["symbols"]:
            rel = _relpath(root, node["file_path"])
            returned.add((rel, node["name"]))
            files.add(rel)
            symbol_ids.add(int(node["symbol_id"]))
    for symbol_id in sorted(symbol_ids):
        record(await server.call_tool("get_symbol_body", {"symbol_id": symbol_id}))

    true_positives = returned & trace.expected
    return {
        "files_read": len(files),
        "true_positives": len(true_positives),
        "returned": len(returned),
        "expected": len(trace.expected),
        "tool_calls": tool_calls,
        "tokens": tokens,
        "verdict": blast.get("verdict"),
        "returned_symbols": sorted(f"{name}@{path}" for path, name in returned),
    }


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    returned = sum(row["returned"] for row in rows)
    true_positives = sum(row["true_positives"] for row in rows)
    expected = sum(row["expected"] for row in rows)
    total_tokens = sum(row["tokens"] for row in rows)
    total_calls = sum(row["tool_calls"] for row in rows)
    return {
        "precision": round(true_positives / returned, 4) if returned else 0.0,
        "recall": round(true_positives / expected, 4) if expected else 0.0,
        "tool_round_trips_total": total_calls,
        "tool_round_trips_avg": round(total_calls / max(1, len(rows)), 2),
        "tokens_total": total_tokens,
        "tokens_avg": round(total_tokens / max(1, len(rows)), 2),
        "files_read_total": sum(row["files_read"] for row in rows),
    }


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    check_available_ram(args.min_free_ram_mb)
    ram_before = available_ram_mb()
    rss_before = rss_mb()
    started = time.monotonic()
    workdir = Path(tempfile.mkdtemp(prefix="ast-squeeze-multihop-"))
    repo = workdir / "repo"
    repo.mkdir()
    traces = build_traces(repo)
    file_texts = {
        path.relative_to(repo).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(repo.rglob("*.py"))
    }
    file_tokens = {name: count_tokens(text) for name, text in file_texts.items()}

    db = Database(workdir / "index.db")
    try:
        index_started = time.perf_counter()
        index_result = Indexer(
            db,
            ResourceLimits(
                min_free_ram_mb=args.min_free_ram_mb,
                max_file_bytes=max(1, int(args.max_file_mb * 1024 * 1024)),
            ),
        ).index_repo(repo)
        index_seconds = time.perf_counter() - index_started
        server = create_server(database=db)

        naive_rows = [
            _naive_trace(repo, traces, trace, file_texts, file_tokens) for trace in traces
        ]
        mcp_rows = asyncio.run(_run_mcp_traces(server, repo, traces, file_texts, file_tokens))
        naive = _aggregate(naive_rows)
        mcp = _aggregate(mcp_rows)
        reduction = (
            round(100.0 * (naive["tokens_total"] - mcp["tokens_total"]) / naive["tokens_total"], 2)
            if naive["tokens_total"]
            else 0.0
        )
        round_trip_reduction = (
            round(
                100.0
                * (naive["tool_round_trips_total"] - mcp["tool_round_trips_total"])
                / naive["tool_round_trips_total"],
                2,
            )
            if naive["tool_round_trips_total"]
            else 0.0
        )
        per_trace = []
        for trace, naive_row, mcp_row in zip(traces, naive_rows, mcp_rows, strict=False):
            per_trace.append(
                {
                    "trace_id": trace.trace_id,
                    "depth": trace.depth,
                    "sink": trace.sink_name,
                    "naive": {k: v for k, v in naive_row.items() if k != "read_files"},
                    "ast_squeeze": {k: v for k, v in mcp_row.items() if k != "returned_symbols"},
                }
            )
        results = {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "benchmark": "multi-hop-cross-file-traces",
            "corpus": {
                "traces": len(traces),
                "depths": list(DEPTHS),
                "files": len(file_texts),
                "symbols": db.stats()["symbols"],
                "edges": db.stats()["edges"],
                "imports": db.stats()["imports"],
                "index_seconds": round(index_seconds, 3),
            },
            "verdicts": sorted({row.get("verdict") for row in mcp_rows if row.get("verdict")}),
            "naive_grep_full_file": naive,
            "ast_squeeze_mcp": mcp,
            "token_reduction_pct": reduction,
            "round_trip_reduction_pct": round_trip_reduction,
            "per_trace": per_trace,
            "memory": {
                "available_ram_mb_before": ram_before,
                "available_ram_mb_after": available_ram_mb(),
                "rss_mb_start": rss_before,
                "rss_mb_end": rss_mb(),
            },
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "ast_squeeze_version": __version__,
            },
            "index_result": index_result.as_dict(),
            "elapsed_sec": round(time.monotonic() - started, 2),
        }
        output = Path(args.output).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        results["_output"] = str(output)
        return results
    finally:
        if not args.keep_temp:
            shutil.rmtree(workdir, ignore_errors=True)


async def _run_mcp_traces(
    server: Any,
    root: Path,
    traces: list[Trace],
    file_texts: dict[str, str],
    file_tokens: dict[str, int],
) -> list[dict[str, Any]]:
    rows = []
    for trace in traces:
        rows.append(await _mcp_trace_async(server, root, trace, file_texts, file_tokens))
    return rows


def _print_summary(results: dict[str, Any]) -> None:
    naive = results["naive_grep_full_file"]
    ast = results["ast_squeeze_mcp"]
    print()
    print("Multi-hop cross-file trace benchmark (local only)")
    print(
        f"  corpus: {results['corpus']['traces']} traces, "
        f"depths={results['corpus']['depths']}, "
        f"{results['corpus']['files']} files, {results['corpus']['edges']} edges"
    )
    print(f"  {'metric':<26}{'naive grep':>14}{'ast-squeeze':>14}")
    print(f"  {'precision':<26}{naive['precision']:>14.4f}{ast['precision']:>14.4f}")
    print(f"  {'recall':<26}{naive['recall']:>14.4f}{ast['recall']:>14.4f}")
    print(
        f"  {'tool round-trips/query':<26}"
        f"{naive['tool_round_trips_avg']:>14.2f}{ast['tool_round_trips_avg']:>14.2f}"
    )
    print(f"  {'tokens/query':<26}{naive['tokens_avg']:>14.1f}{ast['tokens_avg']:>14.1f}")
    print(f"  {'tokens total':<26}{naive['tokens_total']:>14}{ast['tokens_total']:>14}")
    print(f"  token reduction: {results['token_reduction_pct']}%")
    print(f"  round-trip reduction: {results['round_trip_reduction_pct']}%")
    print(f"  results: {results['_output']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--min-free-ram-mb", type=int, default=512)
    parser.add_argument("--max-file-mb", type=float, default=2.0)
    parser.add_argument("--keep-temp", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    results = run_benchmark(args)
    _print_summary(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
