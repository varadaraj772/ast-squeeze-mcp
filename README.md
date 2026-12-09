# ast-squeeze-mcp

An MCP server that indexes a codebase into a SQLite/FTS5 symbol and call graph, then serves **symbol-level context slices** instead of whole files. It also compresses terminal output and JSON payloads deterministically before they enter an agent's context window.

The problem: code agents usually retrieve context by reading whole files or grepping for text. That burns tokens, loses structure, and scales badly. `ast-squeeze-mcp` extracts definitions and static call edges once, updates them incrementally by content hash, and answers structural queries with bounded slices.

- Incremental Tree-sitter indexer for Python, TypeScript/TSX, and JavaScript.
- SQLite FTS5 search over names, signatures, and docstrings.
- Call graph queries: callers, callees, and reverse-BFS blast radius.
- Deterministic log/stack-trace/JSON compression with `tiktoken` telemetry.
- Hard RAM limits: 512 MiB free-RAM floor, 2 MiB per-file cap, bounded batches.
- No daemon, no external database, and no network calls for indexing or search. (The compressor's `tiktoken` BPE is cached locally after first use; a deterministic heuristic keeps compression working if the BPE is unavailable.)

---

## Architecture

```mermaid
flowchart LR
    REPO[Repository files] -->|one file at a time| IDX[indexer.py<br/>Tree-sitter queries]
    IDX -->|symbols + call edges<br/>SHA-256 manifest| DB[(SQLite + FTS5<br/>files · symbols · edges)]
    DB -->|BM25 search + graph SQL| CMP[compressor.py<br/>slice/log/JSON assembly<br/>+ token budget]
    CMP --> SRV[server.py<br/>MCPServer v2]
    SRV --> CLIENT[MCP client]
    SRV -->|callers / callees / blast radius| DB
    CMP -->|compression telemetry| DB
    MEM[memory.py<br/>RAM guard] -.-> IDX
    MEM -.-> CMP
```

Indexing flow: walk → hash → skip unchanged → read one bounded file → parse → extract plain dataclasses → discard tree/bytes → commit rows in batches of 200 files. Query flow: FTS5/BM25 or graph SQL → read only the requested symbol's line range → return a token-bounded slice.

---

## Installation

Python 3.11+.

```bash
cd ast-squeeze-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"        # includes pytest, datasets, huggingface_hub
```

For only the runtime server:

```bash
pip install -e .
```

Dependencies: `mcp>=2.0`, `tree-sitter>=0.26.1`, `tree-sitter-python`, `tree-sitter-typescript`, `tree-sitter-javascript`, `pydantic>=2.10`, `tiktoken`, `psutil`.

The Python `sqlite3` build must include FTS5. CPython's official macOS/Linux builds do; if your distribution disables it, the schema step raises a clear error.

---

## Quick start

```bash
# Index the current repository into ./.ast-squeeze/index.db
ast-squeeze-mcp index .

# Inspect counts, disk size, and token savings
ast-squeeze-mcp stats

# Run the stdio MCP server
ast-squeeze-mcp serve

# Re-index everything, ignoring hashes
ast-squeeze-mcp index . --force

# Point at another database
ast-squeeze-mcp index /path/to/repo --db /path/to/index.db
```

Default database path: `./.ast-squeeze/index.db`, overridable with `--db` or `AST_SQUEEZE_DB`. Paths stored in SQLite are absolute; moving a repository requires re-indexing.

### OpenCode configuration (V2)

OpenCode V2 nests local servers under `mcp.servers` and uses a `command` array. Replace the absolute paths, then place this in the project's `opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "ast-squeeze": {
        "type": "local",
        "command": [
          "/absolute/path/to/ast-squeeze-mcp/.venv/bin/ast-squeeze-mcp",
          "serve",
          "--db",
          "/absolute/path/to/your/project/.ast-squeeze/index.db"
        ],
        "cwd": "."
      }
    }
  }
}
```

`cwd: "."` resolves to the workspace, so `index_repo()` with its default `repo_path="."` indexes the project. Under OpenCode's default Code Mode, tools are addressed as `tools.ast_squeeze.index_repo(...)`; add `"codemode": false` to the server object if you want native tool names instead.

---

## MCP tools

All tools return Pydantic-validated structured content plus a JSON text block. Expected user errors (bad selector, missing symbol, RAM floor) are returned as tool errors rather than process crashes.

| Tool | Parameters | Return schema |
| --- | --- | --- |
| `index_repo` | `repo_path: str = "."`, `force: bool = False`, `min_free_ram_mb: int = 512` | `repo_root`, `files_scanned`, `files_indexed`, `files_unchanged`, `files_deleted`, `files_skipped_large`, `files_skipped_binary`, `files_skipped_empty`, `files_failed`, `symbols_indexed`, `edges_indexed`, `batches_committed`, `elapsed_sec`, `available_ram_mb`, `aborted`, `abort_reason`, `errors[]` |
| `search_symbols` | `query: str`, `kind: str \| None = None`, `limit: int = 15` | `query`, `kind`, `count`, `results[]`: `{id, name, qualified_name, kind, file_path, start_line, end_line, signature, docstring, score, doc_snippet}` |
| `get_symbol_body` | `symbol_id: int \| None = None`, `qualified_name: str \| None = None`, `context_lines: int = 2` | `symbol_id`, `name`, `qualified_name`, `kind`, `file_path`, `start_line`, `end_line`, `context_start`, `context_end`, `code`, `truncated`, `ambiguous_matches` |
| `find_callers` | `symbol_name: str`, `limit: int = 25` | `symbol_name`, `found`, `matched_symbols[]`, `count`, `callers[]`: `{symbol_id, name, qualified_name, kind, file_path, start_line, line_number, via_name}` |
| `find_callees` | `symbol_name: str`, `limit: int = 25` | `symbol_name`, `found`, `matched_symbols[]`, `count`, `callees[]`: `{callee_name, edge_type, line_number, resolved_symbol_id, resolved_qualified_name, resolved_file_path}` |
| `analyze_blast_radius` | `symbol_name: str`, `max_depth: int = 3` | `symbol_name`, `found`, `matched_symbols[]`, `total_affected`, `files_affected`, `levels[]`: `{depth, count, symbols[]: {symbol_id, name, qualified_name, kind, file_path, via_name}}` |
| `run_compact_cmd` | `command: str`, `cwd: str = "."`, `timeout_sec: int = 30`, `max_tokens: int = 1500` | `command`, `cwd`, `exit_code`, `timed_out`, `duration_sec`, `raw_bytes`, `output_capped`, `compression`: `{raw_tokens, compressed_tokens, saved_tokens, saved_pct, truncated}`, `text` |
| `get_token_savings` | none | `runs`, `raw_tokens`, `compressed_tokens`, `saved_tokens`, `saved_pct`, `by_tool[]`, `recent[]` |

Notes:

- `search_symbols` first requires all query terms (FTS AND), then falls back to OR ranking for natural-language queries, then to `LIKE` for punctuation-heavy input. `score` is SQLite `bm25`; lower is better. Search-result docstrings are capped at 500 characters; querying an empty string returns no rows.
- `get_symbol_body` requires exactly one of `symbol_id` / `qualified_name`. Qualified names use nesting, e.g. `Engine.run`, `Calculator.add`. If the exact qualified name is not unique, `ambiguous_matches` reports how many candidates exist.
- Call edges store the syntactic callee (`self.run`, `obj.method`, `new Foo()`). Lookups match the full text and the trailing attribute name, so `find_callers("run")` finds `self.run` and `run()`.
- `analyze_blast_radius` is a breadth-first walk over reverse edges, depth-capped at 5, with deduplication across levels.
- `run_compact_cmd` executes a shell command with `start_new_session=True`, caps captured output at 4 MiB, kills the process group on timeout/overflow, and compresses stdout+stderr within `max_tokens`. It is a local terminal capability: only expose the server to workspaces you trust.

---

## Indexing details

### Extracted symbols

| Field | Description |
| --- | --- |
| `id` | SQLite row ID |
| `name` | Bare definition name |
| `qualified_name` | Nesting-aware name (`Class.method`, `outer.inner`) |
| `kind` | `function`, `method`, `class`, `interface`, `type`, `enum` |
| `file_path` | Absolute path |
| `start_line`, `end_line` | 1-based definition span, including decorators |
| `signature` | Normalized declaration head, capped at 500 chars |
| `docstring` | Python docstring or leading JSDoc, capped at 1,000 chars |

### Extracted edges

`edges(caller_id, callee_name, edge_type, line_number)` where `edge_type` is `call` or `constructor`. Calls are attached to the innermost enclosing definition.

### Incremental cache

- `files(path PK, sha256, mtime, size_bytes, language, indexed_at)`.
- Unchanged content hash + size → skip the file; mtime-only changes update the manifest without reparsing.
- Changed file → delete its old file row (cascades symbols/edges), insert fresh rows.
- Deleted file → remove its row; `ON DELETE CASCADE` plus FTS delete triggers purge symbols, edges, and search entries.
- `force=True` reparses everything.
- A SHA-256 and size match is authoritative; mtime alone is never trusted for content changes.

### Ignored paths

`.git`, `.hg`, `.svn`, `node_modules`, `.venv`, `venv`, `env`, `__pycache__`, `dist`, `build`, `.next`, `.nuxt`, `.ast-squeeze`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `coverage`, `target`, `vendor`.

Files are also rejected if they are empty, contain NUL bytes (binary), or exceed `max_file_bytes` (default 2 MiB).

---

## RAM safety and memory guarantees

The server is designed to run beside an IDE, not to consume the machine.

| Guard | Default | Behavior |
| --- | --- | --- |
| Free-RAM floor | 512 MiB | `check_available_ram()` raises `MemoryGuardError` with available/total/threshold MiB before indexing |
| Per-file cap | 2 MiB | Oversized files are skipped before parsing; counted as `files_skipped_large` |
| Batch size | 200 files | Rows committed in one transaction; also flushes at 20k symbols or 100k edges; `gc.collect()` after each batch |
| SQLite page cache | 16 MiB | `PRAGMA cache_size = -16000`; `temp_store = MEMORY`; `mmap_size = 0` |
| Command capture | 4 MiB | `run_compact_cmd` kills the process group on overflow |
| Body reads | 2 MiB / 800 lines | `get_symbol_body` reads only the target file and caps the slice |

Streaming guarantees:

- Files are hashed in 256 KiB chunks. A changed file is then read once, bounded by the cap.
- One `tree_sitter.Tree` and one source buffer exist at a time. Extraction converts nodes to plain dataclasses before the next file.
- Raw bytes and trees are explicitly dropped; the parser and compiled queries are the only cached language objects.
- No repository file contents are stored in SQLite; only metadata, symbols, signatures, docstrings, and edges.
- If RAM drops below the floor mid-run, the current batch is flushed, indexing stops, and the result reports `aborted=true` with the reason. Deletion sync is skipped for an incomplete walk.

`tests/test_memory_leaks.py` runs repeated forced index + terminal + JSON compression cycles under `tracemalloc` and RSS sampling. It asserts:

- traced Python allocation growth < 10 MiB,
- traced peak growth < 30 MiB,
- process RSS growth < 64 MiB,
- final RSS < 512 MiB.

These are regression bounds, not a claim that allocator behavior is mathematically zero.

---

## Deterministic compressor

### Terminal output

`compress_terminal_output(text, max_tokens=1500)`:

1. Strips ANSI CSI/OSC sequences and carriage-return redraw frames.
2. Groups Python `File "...", line N, in fn` frames with their source line, and recognizes Node `at ...:line:col` frames.
3. Collapses consecutive duplicate or near-duplicate units (UUIDs, temp paths, hex values, durations, and numbers normalized) into `... [repeated Nx]`.
4. Preserves the first line of each group, the last distinct line, error/exception lines, the overall head, and the overall tail.
5. Enforces the token budget by dropping middle ranges with `... [K lines omitted]`, truncating long lines, and finally applying a token-aware hard truncation.
6. Never returns a result larger than the input token count.

### JSON

`compress_json(raw_json, max_tokens=1200)`:

- Preserves object keys and JSON validity.
- Compacts large arrays to head + `"... [K items omitted]"` + tail.
- Truncates long strings with `... [K chars omitted]`.
- Escalates compaction in deterministic levels, then replaces oversized nested values with `"... [omitted ~N tokens]"` if needed.
- Raises `ValueError` on invalid JSON.

Every run records `(tool_name, raw_tokens, compressed_tokens, saved_tokens, timestamp)` in SQLite. `get_token_savings` returns cumulative and per-tool totals.

---

## Benchmark

`benchmarks/run_bench.py` streams a 500-item slice of
`mteb/CodeSearchNetRetrieval` (`python-queries`, `python-qrels`, `python-corpus`),
materializes the matching function snippets as a temporary repository, indexes
it, and compares:

- **Naive grep:** rank whole files by query-token frequency; return the top 5 full files.
- **ast-squeeze:** FTS5 symbol ranking; return one bounded symbol slice per file for the top 5 files.

Metrics are Recall@5, MRR@5, and tokens returned. The benchmark is local-only:
it writes `benchmarks/results.json` and uploads nothing.

```bash
.venv/bin/python benchmarks/run_bench.py --items 500
# Or through the CLI:
ast-squeeze-mcp bench --items 500
# If the Hub is unavailable, or to force a deterministic run:
.venv/bin/python benchmarks/run_bench.py --items 500 --offline
```

### Measured results (500 queries, 500 Python docs)

Run on 2026-12-09, Python 3.12.13, macOS arm64. Source: `mteb/CodeSearchNetRetrieval` streaming Python configs. Index: 542 symbols, 3,912 call edges, 0.17 s.

| Metric | Naive grep (full file) | ast-squeeze (symbol slice) |
| --- | ---: | ---: |
| Recall@5 | 0.3080 | **0.6160** |
| MRR@5 | 0.1771 | **0.4660** |
| Queries with a hit | 154 / 500 | **308 / 500** |
| Avg tokens returned / query | 3,715.5 | **900.5** |
| Total tokens returned | 1,857,769 | **450,230** |
| Token reduction | — | **75.77%** |

Interpretation: on this slice, symbol-level retrieval doubled Recall@5 and cut returned tokens by roughly three quarters. This is a retrieval proxy, not a leaderboard submission; dataset sampling and query wording materially affect absolute scores.

### Local sanity run on this repository

```text
$ ast-squeeze-mcp index .
Index OK: .../ast-squeeze-mcp
  scanned=13 indexed=13 unchanged=0 deleted=0
  symbols=200 edges=1483 batches=1
  skipped: large=0 binary=0 empty=0 failed=0
  elapsed=0.03s available_ram=9050 MiB
Indexed corpus: 13 files, 200 symbols, 1483 edges, 0.3 MiB on disk.
```

`ast-squeeze-mcp stats` reports the same counts plus FTS rows, language breakdown, and compression savings.

---

## Tests

```bash
.venv/bin/pytest -v
```

41 tests cover:

- Python/TypeScript/JavaScript extraction, qualified names, signatures, docstrings.
- Incremental skip, forced reindex, modified-file replacement, deleted-file purge.
- Empty-file purge and multi-root deletion scoping.
- Row-capped batch flushing (symbol/edge limits).
- Mid-run RAM abort with partial-batch commit, plus SQLite PRAGMA bounds.
- FTS partial-token matching (`config` → `parse_config`), kind filters, empty queries.
- Oversized/binary/ignored-path skipping.
- RAM guard errors with concrete numbers.
- ANSI stripping, duplicate/near-duplicate collapse, stack frames, token budgets.
- JSON schema preservation, array/string compaction, validity, determinism.
- MCP tool surface, structured round-trips, caller/callee/blast-radius queries.
- Command timeout, output overflow, and validation errors.
- Repeated index/compression cycles under `tracemalloc` + RSS bounds.

---

## Limitations

- Python, TypeScript/TSX, and JavaScript only. Other languages are ignored.
- Call edges are static and syntactic. Dynamic dispatch, reflection, metaprogramming, and cross-language calls are not resolved.
- Symbols are addressed by absolute file path; moving or renaming the repository requires a reindex.
- Function bodies are read from disk on demand, so `get_symbol_body` fails cleanly if the file was deleted after indexing.
- `run_compact_cmd` is intentionally a shell execution tool; apply workspace trust and MCP permissions accordingly.
- The benchmark's naive baseline loads the 500-document slice into memory for scoring; the indexer itself remains streaming and bounded.

## License

MIT. See `LICENSE`.
