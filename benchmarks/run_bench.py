#!/usr/bin/env python3
"""Reproducible local benchmark: naive grep vs AST symbol/slice retrieval.

Dataset: ``mteb/CodeSearchNetRetrieval`` (Python configs), streamed so only the
500-query slice and the required corpus documents enter memory.  If the Hub is
unavailable, a deterministic synthetic corpus of the same size is generated.

Nothing is uploaded.  Metrics are written to ``benchmarks/results.json``.
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import shutil
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ast_squeeze_mcp.compressor import count_tokens
from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.indexer import Indexer
from ast_squeeze_mcp.memory import (
    ResourceLimits,
    available_ram_mb,
    check_available_ram,
    memory_status,
    rss_mb,
)

DATASET_ID = "mteb/CodeSearchNetRetrieval"
DEFAULT_ITEMS = 500
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "results.json"
WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "for",
    "from",
    "how",
    "in",
    "is",
    "it",
    "its",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "using",
    "was",
    "were",
    "what",
    "when",
    "where",
    "which",
    "with",
}


@dataclass(frozen=True, slots=True)
class BenchItem:
    query_id: str
    query: str
    relevant_files: frozenset[str]


@dataclass(slots=True)
class MaterializedCorpus:
    root: Path
    items: list[BenchItem]
    file_texts: dict[str, str]
    source: str
    detail: str


def _terms(text: str) -> list[str]:
    return [
        token
        for token in WORD_RE.findall(text.lower())
        if len(token) > 1 and token not in STOPWORDS
    ]


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "code", "content"):
            if isinstance(value.get(key), str):
                return value[key]
    if isinstance(value, (list, tuple)) and value:
        return _as_text(value[0])
    return ""


def _iter_stream(config: str, split: str = "test") -> Iterator[dict[str, Any]]:
    from datasets import load_dataset

    dataset = load_dataset(DATASET_ID, config, split=split, streaming=True)
    yield from dataset


def load_mteb(limit: int) -> MaterializedCorpus:
    """Stream qrels + queries + corpus; keep only the 500-query working set."""
    from datasets import disable_progress_bars

    disable_progress_bars()
    query_to_docs: dict[str, set[str]] = {}
    needed_docs: set[str] = set()

    for row in _iter_stream("python-qrels"):
        try:
            score = float(row.get("score", 1))
        except (TypeError, ValueError):
            score = 1.0
        if score <= 0:
            continue
        query_id = str(row["query-id"])
        corpus_id = str(row["corpus-id"])
        if query_id not in query_to_docs:
            if len(query_to_docs) >= limit:
                continue
            query_to_docs[query_id] = set()
        query_to_docs[query_id].add(corpus_id)
        needed_docs.add(corpus_id)
        if len(query_to_docs) >= limit and len(needed_docs) >= limit:
            # Continue briefly in case the current query has multiple positives,
            # but stop once the next query would exceed the slice.
            break

    queries: dict[str, str] = {}
    for row in _iter_stream("python-queries"):
        query_id = str(row["id"])
        if query_id in query_to_docs:
            queries[query_id] = _as_text(row.get("text"))
        if len(queries) == len(query_to_docs):
            break

    docs: dict[str, str] = {}
    for row in _iter_stream("python-corpus"):
        corpus_id = str(row["id"])
        if corpus_id in needed_docs:
            docs[corpus_id] = _as_text(row.get("text"))
        if len(docs) == len(needed_docs):
            break

    root = Path(tempfile.mkdtemp(prefix="ast-squeeze-bench-"))
    doc_to_file: dict[str, str] = {}
    for corpus_id in sorted(needed_docs):
        if corpus_id not in docs or not docs[corpus_id].strip():
            continue
        file_name = f"doc_{len(doc_to_file):04d}.py"
        text = docs[corpus_id].replace("\x00", "")
        if not text.endswith("\n"):
            text += "\n"
        (root / file_name).write_text(text, encoding="utf-8")
        doc_to_file[corpus_id] = file_name

    items: list[BenchItem] = []
    for query_id, corpus_ids in query_to_docs.items():
        query = queries.get(query_id, "").strip()
        files = frozenset(doc_to_file[cid] for cid in corpus_ids if cid in doc_to_file)
        if query and files:
            items.append(BenchItem(query_id=query_id, query=query, relevant_files=files))
        if len(items) >= limit:
            break
    if len(items) < max(10, limit // 2):
        raise RuntimeError(
            f"Only {len(items)} usable MTEB items were materialized (requested {limit})"
        )
    file_texts = {path.name: path.read_text(encoding="utf-8") for path in root.glob("*.py")}
    return MaterializedCorpus(
        root=root,
        items=items,
        file_texts=file_texts,
        source="mteb/CodeSearchNetRetrieval",
        detail=f"python configs, streaming, {len(items)} queries / {len(file_texts)} docs",
    )


_SYNTHETIC_TOPICS = [
    "http",
    "json",
    "database",
    "cache",
    "token",
    "socket",
    "image",
    "video",
    "config",
    "parser",
    "session",
    "queue",
    "worker",
    "stream",
    "archive",
    "template",
    "billing",
    "search",
    "storage",
    "router",
    "metric",
    "upload",
]
_SYNTHETIC_ACTIONS = [
    "download",
    "serialize",
    "query",
    "invalidate",
    "refresh",
    "connect",
    "resize",
    "encode",
    "parse",
    "validate",
    "dispatch",
    "compress",
]


def load_synthetic(limit: int) -> MaterializedCorpus:
    root = Path(tempfile.mkdtemp(prefix="ast-squeeze-bench-synth-"))
    items: list[BenchItem] = []
    file_texts: dict[str, str] = {}
    for i in range(limit):
        topic = _SYNTHETIC_TOPICS[i % len(_SYNTHETIC_TOPICS)]
        action = _SYNTHETIC_ACTIONS[(i // len(_SYNTHETIC_TOPICS)) % len(_SYNTHETIC_ACTIONS)]
        name = f"{action}_{topic}_{i:04d}"
        doc = f"{action.title()} {topic} payload for request {i}."
        code = (
            f"def {name}(value):\n"
            f'    """{doc}"""\n'
            f"    normalized = prepare_{topic}(value)\n"
            f"    return normalize(normalized) + {i % 17}\n"
        )
        file_name = f"doc_{i:04d}.py"
        (root / file_name).write_text(code, encoding="utf-8")
        file_texts[file_name] = code
        items.append(
            BenchItem(
                query_id=str(i),
                query=f"How to {action} {topic} payload",
                relevant_files=frozenset({file_name}),
            )
        )
    return MaterializedCorpus(
        root=root,
        items=items,
        file_texts=file_texts,
        source="synthetic",
        detail=f"deterministic synthetic corpus, {len(items)} queries",
    )


def materialize(limit: int, *, offline: bool) -> tuple[MaterializedCorpus, str | None]:
    if offline:
        return load_synthetic(limit), "--offline requested"
    try:
        return load_mteb(limit), None
    except Exception as exc:  # noqa: BLE001 - network/HF failure triggers synthetic fallback
        return load_synthetic(limit), f"{type(exc).__name__}: {exc}"


def _retrieval_metrics(
    items: list[BenchItem],
    retrieve: Callable[[BenchItem], tuple[list[str], int]],
    *,
    k: int = 5,
) -> dict[str, Any]:
    recalls: list[float] = []
    reciprocal_ranks: list[float] = []
    total_tokens = 0
    hit_counts = 0
    for item in items:
        paths, tokens = retrieve(item)
        total_tokens += tokens
        rank = next(
            (index + 1 for index, path in enumerate(paths[:k]) if path in item.relevant_files),
            None,
        )
        recalls.append(1.0 if rank else 0.0)
        reciprocal_ranks.append(1.0 / rank if rank else 0.0)
        if rank:
            hit_counts += 1
    n = max(1, len(items))
    return {
        f"recall_at_{k}": round(sum(recalls) / n, 4),
        f"mrr_at_{k}": round(sum(reciprocal_ranks) / n, 4),
        "queries": len(items),
        "queries_hit": hit_counts,
        "tokens_total": total_tokens,
        "tokens_avg": round(total_tokens / n, 2),
    }


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    check_available_ram(args.min_free_ram_mb)
    started = time.monotonic()
    ram_before = available_ram_mb()
    rss_before = rss_mb()
    corpus, fallback_note = materialize(args.items, offline=args.offline)
    temp_db_dir: Path | None = None

    try:
        if args.db:
            db_path = Path(args.db).expanduser().resolve()
            db_path.parent.mkdir(parents=True, exist_ok=True)
            for suffix in ("", "-wal", "-shm"):
                Path(str(db_path) + suffix).unlink(missing_ok=True)
        else:
            temp_db_dir = Path(tempfile.mkdtemp(prefix="ast-squeeze-bench-db-"))
            db_path = temp_db_dir / "index.db"

        db = Database(db_path)
        limits = ResourceLimits(
            min_free_ram_mb=args.min_free_ram_mb,
            max_file_bytes=max(1, int(args.max_file_mb * 1024 * 1024)),
            batch_size=200,
        )
        index_started = time.monotonic()
        index_result = Indexer(db, limits).index_repo(corpus.root)
        index_seconds = time.monotonic() - index_started
        stats = db.stats()

        # --- naive grep baseline: rank full files by token-frequency overlap.
        doc_counters = {name: Counter(_terms(text)) for name, text in corpus.file_texts.items()}
        doc_tokens = {name: count_tokens(text) for name, text in corpus.file_texts.items()}
        all_files = sorted(corpus.file_texts)

        def naive_retrieve(item: BenchItem) -> tuple[list[str], int]:
            query_terms = set(_terms(item.query))
            scored = []
            for name in all_files:
                counter = doc_counters[name]
                score = sum(counter.get(term, 0) for term in query_terms)
                scored.append((score, name))
            scored.sort(key=lambda pair: (-pair[0], pair[1]))
            top = [name for _score, name in scored[:5]]
            return top, sum(doc_tokens[name] for name in top)

        # --- AST retrieval: FTS symbol ranking, materialized symbol slices.
        line_cache: dict[str, list[str]] = {}

        def lines_for(path: str) -> list[str]:
            if path not in line_cache:
                line_cache[path] = (
                    Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
                )
            return line_cache[path]

        def ast_retrieve(item: BenchItem) -> tuple[list[str], int]:
            rows = db.search_symbols(item.query, limit=20)
            seen: set[str] = set()
            paths: list[str] = []
            tokens = 0
            for row in rows:
                file_path = str(row["file_path"])
                if file_path in seen:
                    continue
                seen.add(file_path)
                paths.append(Path(file_path).name)
                symbol_lines = lines_for(file_path)
                start = max(1, int(row["start_line"]))
                end = min(len(symbol_lines), int(row["end_line"]))
                snippet = "\n".join(symbol_lines[start - 1 : end])
                tokens += count_tokens(snippet)
                if len(paths) >= 5:
                    break
            return paths, tokens

        naive = _retrieval_metrics(corpus.items, naive_retrieve)
        ast = _retrieval_metrics(corpus.items, ast_retrieve)
        reduction = (
            round(100.0 * (naive["tokens_total"] - ast["tokens_total"]) / naive["tokens_total"], 2)
            if naive["tokens_total"]
            else 0.0
        )

        results = {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "benchmark": "CodeSearchNetRetrieval-500 (Python)",
            "dataset": {
                "id": corpus.source,
                "detail": corpus.detail,
                "fallback_note": fallback_note,
            },
            "corpus": {
                "files": len(corpus.file_texts),
                "queries": len(corpus.items),
                "indexed_files": stats["files"],
                "symbols": stats["symbols"],
                "edges": stats["edges"],
                "index_seconds": round(index_seconds, 3),
            },
            "retrieval": {
                "naive_grep_full_file": naive,
                "ast_squeeze_symbol_slice": ast,
                "token_reduction_pct": reduction,
            },
            "memory": {
                "available_ram_mb_before": ram_before,
                "available_ram_mb_after": available_ram_mb(),
                "rss_mb_start": rss_before,
                "rss_mb_end": rss_mb(),
                "status": memory_status(limits.min_free_ram_mb).as_dict(),
            },
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "processor": platform.processor() or "unknown",
                "ast_squeeze_version": _package_version(),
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
        if temp_db_dir is not None:
            shutil.rmtree(temp_db_dir, ignore_errors=True)
        if not args.keep_temp:
            shutil.rmtree(corpus.root, ignore_errors=True)


def _package_version() -> str:
    try:
        from ast_squeeze_mcp import __version__

        return __version__
    except Exception:  # noqa: BLE001 - version metadata is cosmetic # pragma: no cover
        return "unknown"


def _print_summary(results: dict[str, Any]) -> None:
    naive = results["retrieval"]["naive_grep_full_file"]
    ast = results["retrieval"]["ast_squeeze_symbol_slice"]
    print()
    print("CodeSearchNetRetrieval benchmark (local only)")
    print(f"  dataset: {results['dataset']['id']} ({results['dataset']['detail']})")
    if results["dataset"]["fallback_note"]:
        print(f"  fallback: {results['dataset']['fallback_note']}")
    print(
        f"  corpus: {results['corpus']['files']} files, "
        f"{results['corpus']['symbols']} symbols, "
        f"{results['corpus']['edges']} edges, indexed in "
        f"{results['corpus']['index_seconds']}s"
    )
    print()
    print(f"  {'metric':<20}{'naive grep':>14}{'ast-squeeze':>16}")
    print(f"  {'Recall@5':<20}{naive['recall_at_5']:>14.4f}{ast['recall_at_5']:>16.4f}")
    print(f"  {'MRR@5':<20}{naive['mrr_at_5']:>14.4f}{ast['mrr_at_5']:>16.4f}")
    print(f"  {'avg tokens/query':<20}{naive['tokens_avg']:>14.1f}{ast['tokens_avg']:>16.1f}")
    print(f"  {'total tokens':<20}{naive['tokens_total']:>14}{ast['tokens_total']:>16}")
    print(f"  token reduction: {results['retrieval']['token_reduction_pct']}%")
    print(f"  results: {results['_output']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--items", type=int, default=DEFAULT_ITEMS)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--offline", action="store_true", help="Use the synthetic fallback")
    parser.add_argument("--min-free-ram-mb", type=int, default=512)
    parser.add_argument("--max-file-mb", type=float, default=2.0)
    parser.add_argument("--db", default=None, help="Optional persistent benchmark DB path")
    parser.add_argument("--keep-temp", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.items < 1:
        print("--items must be >= 1", file=sys.stderr)
        return 2
    results = run_benchmark(args)
    _print_summary(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
