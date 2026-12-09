from __future__ import annotations

import gc
import json
import tracemalloc
from pathlib import Path

import psutil

from ast_squeeze_mcp.compressor import (
    compress_json,
    compress_terminal_output,
    count_tokens,
)
from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.indexer import Indexer
from ast_squeeze_mcp.memory import ResourceLimits, rss_mb

MB = 1024 * 1024


def _build_corpus(root: Path) -> int:
    root.mkdir()
    files = 24
    for i in range(files):
        lines = ['"""Generated module for leak testing."""', ""]
        for j in range(12):
            lines.extend(
                [
                    f"def fn_{i}_{j}(value):",
                    f'    """Compute {i}/{j}."""',
                    f"    if value > {j}:",
                    f"        return fn_{i}_{max(j - 1, 0)}(value - 1)",
                    f"    return helper_{i}(value) + {j}",
                    "",
                ]
            )
        lines.extend([f"def helper_{i}(value):", f"    return value + {i}", ""])
        (root / f"mod_{i}.py").write_text("\n".join(lines), encoding="utf-8")
    return files


def _build_payloads() -> tuple[str, str]:
    log_lines = ["Traceback (most recent call last):"]
    for _ in range(60):
        log_lines.append('  File "/tmp/leak.py", line 20, in recurse')
        log_lines.append("    return recurse()")
    log_lines.append("RecursionError: maximum recursion depth exceeded")
    log_lines.extend(
        f"2026-01-01 INFO request_id={i} elapsed={i}ms status=200" for i in range(2_000)
    )
    log_lines.append("FATAL: tail")
    log_text = "\n".join(log_lines)

    payload = {
        "schema": {"id": "int", "payload": "object"},
        "items": [
            {"id": i, "name": f"item-{i}", "body": "x" * 300, "nested": {"ok": True}}
            for i in range(200)
        ],
        "meta": {"version": 1, "source": "leak-test"},
    }
    return log_text, json.dumps(payload, indent=2)


def test_memory_stays_flat_across_index_and_compression_cycles(tmp_path: Path):
    repo = tmp_path / "corpus"
    files = _build_corpus(repo)
    db = Database(tmp_path / "leak.db")
    indexer = Indexer(db, ResourceLimits(batch_size=8, max_file_bytes=2 * MB))
    log_text, json_text = _build_payloads()

    def cycle() -> None:
        result = indexer.index_repo(repo, force=True)
        assert result.files_indexed == files, result
        assert result.aborted is False
        log_out = compress_terminal_output(log_text, max_tokens=600)
        json_out = compress_json(json_text, max_tokens=500)
        scan = indexer.fast_changes(repo)
        assert scan.is_dirty is False
        assert scan.elapsed_ms < 50.0
        assert count_tokens(log_out) <= 700
        assert count_tokens(json_out) <= 600
        assert count_tokens(log_out) < count_tokens(log_text)
        assert count_tokens(json_out) < count_tokens(json_text)
        gc.collect()

    # Warm language/query/parser caches, SQLite page cache, and tiktoken BPE.
    cycle()
    gc.collect()

    tracemalloc.start()
    baseline_current, _ = tracemalloc.get_traced_memory()
    baseline_rss = rss_mb()
    try:
        for _ in range(6):
            cycle()
        gc.collect()
        current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    python_growth_mb = (current - baseline_current) / MB
    peak_growth_mb = (peak - baseline_current) / MB
    rss_growth_mb = rss_mb() - baseline_rss

    assert db.stats()["files"] == files
    # Python allocations must not accumulate; C-side Tree-sitter memory is
    # covered by the RSS bound below.
    assert python_growth_mb < 10.0, f"tracemalloc growth {python_growth_mb:.1f} MiB"
    assert peak_growth_mb < 30.0, f"tracemalloc peak growth {peak_growth_mb:.1f} MiB"
    assert rss_growth_mb < 64.0, f"RSS growth {rss_growth_mb:.1f} MiB"

    process = psutil.Process()
    assert process.memory_info().rss < 512 * MB
