"""Optional local hybrid retrieval: FTS5 BM25 + fastembed dense RRF.

Lexical mode is the zero-download default.  Hybrid mode lazily imports
``fastembed``, refuses to start below a free-RAM floor, and caches 384-dim
vectors in SQLite so repeated queries do not re-embed the corpus.
"""

from __future__ import annotations

import array
import math
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from .db import Database
from .memory import available_ram_mb

MODEL_NAME = "BAAI/bge-small-en-v1.5"
RRF_K = 60
MIN_HYBRID_RAM_MB = 1024
MAX_DENSE_DOCS = 20_000
EMBED_BATCH = 64

Embedder = Callable[[list[str]], Sequence[Sequence[float]]]
_model: Any | None = None
_model_lock = threading.Lock()


class HybridUnavailable(RuntimeError):
    """Raised when hybrid retrieval cannot start safely or is not installed."""


@dataclass(slots=True)
class HybridSearchResult:
    rows: list[dict[str, Any]]
    mode: str
    fallback_reason: str | None = None


def rrf_fuse(
    lexical_ids: Sequence[int], dense_ids: Sequence[int], *, k: int = RRF_K
) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion with 1-based ranks: ``1 / (k + rank)``."""
    if k < 0:
        raise ValueError("k must be >= 0")
    scores: dict[int, float] = {}
    for rank, symbol_id in enumerate(lexical_ids, start=1):
        scores[int(symbol_id)] = scores.get(int(symbol_id), 0.0) + 1.0 / (k + rank)
    for rank, symbol_id in enumerate(dense_ids, start=1):
        scores[int(symbol_id)] = scores.get(int(symbol_id), 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def pack_vector(vector: Sequence[float]) -> tuple[int, bytes]:
    values = array.array("f", [float(value) for value in vector])
    return len(values), values.tobytes()


def unpack_vector(blob: bytes) -> array.array[float]:
    values = array.array("f")
    values.frombytes(blob)
    return values


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for a, b in zip(left, right, strict=False):
        dot += a * b
        left_norm += a * a
        right_norm += b * b
    if left_norm <= 0.0 or right_norm <= 0.0:
        return 0.0
    return dot / math.sqrt(left_norm * right_norm)


def _load_model() -> Any:
    global _model
    with _model_lock:
        if _model is not None:
            return _model
        if available_ram_mb() <= MIN_HYBRID_RAM_MB:
            raise HybridUnavailable(
                f"hybrid mode requires more than {MIN_HYBRID_RAM_MB} MiB free RAM"
            )
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:  # pragma: no cover - depending on install extras
            raise HybridUnavailable(
                "fastembed is not installed; install with `pip install -e '.[hybrid]'`"
            ) from exc
        try:
            _model = TextEmbedding(model_name=MODEL_NAME)
        except Exception as exc:  # noqa: BLE001 - network/model failure falls back to lexical
            raise HybridUnavailable(f"fastembed could not load {MODEL_NAME}: {exc}") from exc
        return _model


def _embed_texts(texts: list[str], embedder: Embedder | None = None) -> list[list[float]]:
    if embedder is not None:
        return [[float(value) for value in vector] for vector in embedder(texts)]
    model = _load_model()
    return [[float(value) for value in vector] for vector in model.embed(texts)]


def _dense_rank(query_vector: Sequence[float], vectors: dict[int, array.array[float]]) -> list[int]:
    if not vectors:
        return []
    try:
        import numpy as np
    except ImportError:  # pragma: no cover - fastembed installs numpy
        scored = [
            (cosine(query_vector, vector), symbol_id) for symbol_id, vector in vectors.items()
        ]
    else:
        ids = list(vectors)
        matrix = np.asarray(
            [np.frombuffer(vector.tobytes(), dtype=np.float32) for vector in vectors.values()],
            dtype=np.float32,
        )
        query = np.asarray(query_vector, dtype=np.float32)
        scores = matrix @ query
        order = np.argsort(-scores, kind="stable")
        return [ids[int(index)] for index in order]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [symbol_id for _score, symbol_id in scored]


def hybrid_search(
    database: Database,
    query: str,
    *,
    kind: str | None = None,
    limit: int = 15,
    embedder: Embedder | None = None,
    min_free_ram_mb: int = MIN_HYBRID_RAM_MB,
) -> HybridSearchResult:
    """Fuse FTS5 and dense ranks.  Any unavailable path falls back to lexical."""
    query = (query or "").strip()
    limit = max(1, min(int(limit), 200))
    if not query:
        return HybridSearchResult([], "lexical", None)

    lexical_pool = database.search_symbols(query, kind=kind, limit=max(limit * 20, 100))
    if available_ram_mb() <= min_free_ram_mb:
        return HybridSearchResult(
            lexical_pool[:limit],
            "lexical",
            f"hybrid requires more than {min_free_ram_mb} MiB free RAM",
        )

    docs = database.embedding_documents(kind=kind, limit=MAX_DENSE_DOCS + 1)
    if not docs:
        return HybridSearchResult([], "lexical", None)

    fallback_reason: str | None = None
    if len(docs) > MAX_DENSE_DOCS:
        # Keep the optional path bounded on very large repositories.  Lexical
        # candidates still participate in the fusion.
        docs = docs[:MAX_DENSE_DOCS]
        fallback_reason = f"dense ranking capped at {MAX_DENSE_DOCS} symbols"

    symbol_ids = [int(row["id"]) for row in docs]
    stored = database.stored_embeddings(MODEL_NAME, symbol_ids)
    vectors: dict[int, array.array[float]] = {
        symbol_id: unpack_vector(blob) for symbol_id, (_dim, blob) in stored.items()
    }

    try:
        missing = [row for row in docs if int(row["id"]) not in vectors]
        for offset in range(0, len(missing), EMBED_BATCH):
            batch = missing[offset : offset + EMBED_BATCH]
            texts = [
                " ".join(
                    filter(
                        None,
                        [
                            str(row["name"]),
                            str(row["qualified_name"]),
                            str(row["signature"]),
                            str(row["docstring"]),
                        ],
                    )
                )[:2_000]
                for row in batch
            ]
            embedded = _embed_texts(texts, embedder)
            rows_to_store: list[tuple[int, int, bytes]] = []
            for row, vector in zip(batch, embedded, strict=False):
                dim, blob = pack_vector(vector)
                symbol_id = int(row["id"])
                vectors[symbol_id] = array.array("f", [float(value) for value in vector])
                rows_to_store.append((symbol_id, dim, blob))
            database.store_embeddings(MODEL_NAME, rows_to_store)

        query_vector = _embed_texts([query], embedder)[0]
        dense_ids = _dense_rank(query_vector, vectors)
    except HybridUnavailable as exc:
        return HybridSearchResult(lexical_pool[:limit], "lexical", str(exc))
    except Exception as exc:  # noqa: BLE001 - optional path must never break search
        return HybridSearchResult(lexical_pool[:limit], "lexical", f"hybrid error: {exc}")

    lexical_ids = [int(row["id"]) for row in lexical_pool]
    fused = rrf_fuse(lexical_ids, dense_ids, k=RRF_K)
    top_ids = [symbol_id for symbol_id, _score in fused[:limit]]
    rows_by_id = {int(row["id"]): row for row in database.symbols_by_ids(top_ids)}
    lexical_rank = {symbol_id: rank for rank, symbol_id in enumerate(lexical_ids, 1)}
    dense_rank = {symbol_id: rank for rank, symbol_id in enumerate(dense_ids, 1)}

    rows: list[dict[str, Any]] = []
    for symbol_id, score in fused[:limit]:
        row = rows_by_id.get(symbol_id)
        if row is None:
            continue
        row = dict(row)
        row["score"] = score
        row["lexical_rank"] = lexical_rank.get(symbol_id)
        row["dense_rank"] = dense_rank.get(symbol_id)
        row["doc_snippet"] = ""
        rows.append(row)
    return HybridSearchResult(rows, "hybrid", fallback_reason)
