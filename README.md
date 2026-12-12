# ast-squeeze-mcp

An MCP server that indexes a codebase into a SQLite/FTS5 symbol graph, resolves imports across files, and serves **symbol-level context slices** instead of whole files. It also compresses terminal output and JSON payloads deterministically before they enter an agent's context window.

The problem: code agents usually retrieve context by reading whole files or grepping for text. That burns tokens, loses structure, and scales badly. `ast-squeeze-mcp` extracts definitions and import-aware call edges once, updates them incrementally by content hash, and answers structural queries with bounded slices.

- Incremental Tree-sitter indexer for Python, TypeScript/TSX, and JavaScript.
- Import-aware linker with `SAME_CLASS_OR_FILE`, `EXACT_IMPORT`, `NAME_FALLBACK`, `DYNAMIC_CALLBACK`, `DYNAMIC_ATTRIBUTE`, `EXTERNAL_OR_BUILTIN`, and `UNRESOLVED` tiers.
- Barrel re-export resolution for Python `__init__.py` and TypeScript `index.ts`.
- SQLite FTS5 search over names, signatures, and docstrings.
- Optional local hybrid search: FTS5 BM25 fused with `fastembed` vectors via RRF.
- Call graph queries: callers, callees, and reverse-BFS blast radius with verdicts.
- Fast dirty-file auto-sync using `os.scandir` mtime checks.
- Git short-HEAD provenance stored in SQLite metadata.
- Deterministic log/stack-trace/JSON compression with `tiktoken` telemetry.
- Hard RAM limits: 512 MiB free-RAM floor, 2 MiB per-file cap, bounded batches.

![ast-squeeze-mcp v2 architecture](docs/architecture.svg)

---

## Architecture

```mermaid
flowchart LR
    REPO[Repository files] -->|one file at a time| IDX[indexer.py<br/>Tree-sitter]
    IDX -->|symbols, imports,<br/>raw calls| LINK[Import Linker]
    LINK -->|resolved edges + tiers| DB[(SQLite<br/>FTS5 + vectors)]
    DB -->|BM25 or RRF| SRV[server.py<br/>MCPServer v2]
    DB -->|graph SQL| SRV
    SRV -->|shell output| CMP[compressor.py<br/>logs, JSON, budget]
    CMP -->|compressed text| SRV
    CMP -->|telemetry| DB
    MEM[memory.py<br/>RAM guard] -.-> IDX
    MEM -.-> CMP
```

Indexing flow: walk → hash → skip unchanged → read one bounded file → parse → extract plain dataclasses → discard tree/bytes → commit rows in batches of 200 files → resolve imports and edges. Query flow: FTS5/RRF or graph SQL → read only the requested symbol's line range → return a token-bounded slice.

---

## Installation

Python 3.11+.

```bash
cd ast-squeeze-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"              # tests + benchmark dependencies
pip install -e ".[dev,hybrid]"       # optional fastembed hybrid search
```

Runtime server only:

```bash
pip install -e .
```

Dependencies: `mcp>=2.0`, `tree-sitter>=0.26.1`, `tree-sitter-python`, `tree-sitter-typescript`, `tree-sitter-javascript`, `pydantic>=2.10`, `tiktoken`, `psutil`. Hybrid mode adds `fastembed>=0.9.1` with its optimized ONNX runtime.

The Python `sqlite3` build must include FTS5. CPython's official macOS/Linux builds do; if your distribution disables it, the schema step raises a clear error.

---

## Quick start

```bash
# Index the current repository into ./.ast-squeeze/index.db
ast-squeeze-mcp index .

# Inspect counts, disk size, resolution tiers, and token savings
ast-squeeze-mcp stats

# Check schema, FTS5, RAM, optional features, and the skill
ast-squeeze-mcp doctor

# List unresolved or dynamic edges with source lines
ast-squeeze-mcp unresolved --include-dynamic

# Explain one edge and its import or binding evidence
ast-squeeze-mcp explain-edge 12345

# Run the stdio MCP server
ast-squeeze-mcp serve

# Install the bundled agent skill into ./.opencode/skills
ast-squeeze-mcp install-skill

# Install it globally under ~/.config/opencode/skills
ast-squeeze-mcp install-skill --global

# Re-index everything, ignoring hashes
ast-squeeze-mcp index . --force

# Point at another database
ast-squeeze-mcp index /path/to/repo --db /path/to/index.db
```

Default database path: `./.ast-squeeze/index.db`, overridable with `--db` or `AST_SQUEEZE_DB`. Paths stored in SQLite are absolute; moving a repository requires re-indexing.

### OpenCode configuration

**V2** nests local servers under `mcp.servers` and uses a `command` array. Replace the absolute paths, then place this in the project's `opencode.jsonc`:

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

**V1** places the server directly under `mcp.<name>` and uses `enabled`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "ast-squeeze": {
      "type": "local",
      "command": [
        "/absolute/path/to/ast-squeeze-mcp/.venv/bin/ast-squeeze-mcp",
        "serve",
        "--db",
        "/absolute/path/to/your/project/.ast-squeeze/index.db"
      ],
      "enabled": true
    }
  }
}
```

`cwd: "."` resolves to the workspace, so `index_repo()` with its default `repo_path="."` indexes the project. Under V2 Code Mode, tools are addressed as `tools.ast_squeeze.index_repo(...)`; add `"codemode": false` to expose native names instead.

### Agent skill installation

The bundled skill teaches the `search_symbols` → `analyze_blast_radius` → `get_symbol_body` → `run_compact_cmd` workflow. The installer copies the skill and prints an exact `opencode.json` snippet. The skill is also packaged under `share/ast-squeeze-mcp/` for wheel installs:

```bash
ast-squeeze-mcp install-skill
ast-squeeze-mcp install-skill --global
```

**OpenCode** discovers `.opencode/skills/<id>/SKILL.md` automatically, or you can register the bundled source directory:

```bash
mkdir -p .opencode/skills
cp -R skills/ast-squeeze .opencode/skills/
```

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "skills": ["./skills"]
}
```

**Claude Code** uses the compatibility path:

```bash
mkdir -p .claude/skills
cp -R skills/ast-squeeze .claude/skills/
```

`ast-squeeze-mcp serve` also appends `.ast-squeeze/` to an existing `.gitignore` when needed. It never runs a git command for this.

---

## MCP tools

All tools return Pydantic-validated structured content plus a JSON text block. Expected user errors (bad selector, missing symbol, RAM floor, invalid mode) are returned as tool errors rather than process crashes.

| Tool | Parameters | Return schema |
| --- | --- | --- |
| `index_repo` | `repo_path: str = "."`, `force: bool = False`, `min_free_ram_mb: int = 512` | `repo_root`, file/ symbol/ edge counts, skip and failure counters, `elapsed_sec`, `available_ram_mb`, `aborted`, `abort_reason`, `git_head`, `resolution_counts`, `errors[]` |
| `search_symbols` | `query: str`, `kind: str \| None = None`, `limit: int = 15`, `mode: str = "lexical"`, `auto_sync: bool = True` | `query`, `kind`, `count`, `results[]`: `{id, name, qualified_name, kind, file_path, start_line, end_line, signature, docstring, score, doc_snippet, lexical_rank, dense_rank}`, `mode`, `fallback_reason`, `stale`, `auto_synced`, `sync_ms` |
| `get_symbol_body` | `symbol_id: int \| None = None`, `qualified_name: str \| None = None`, `context_lines: int = 2` | `symbol_id`, `name`, `qualified_name`, `kind`, `file_path`, `start_line`, `end_line`, `context_start`, `context_end`, `code`, `truncated`, `ambiguous_matches` |
| `find_callers` | `symbol_name: str`, `limit: int = 25`, `auto_sync: bool = True` | `symbol_name`, `found`, `matched_symbols[]`, `count`, `callers[]`: `{symbol_id, name, qualified_name, kind, file_path, start_line, line_number, via_name, resolution_tier, callee_symbol_id}`, `verdict`, `stale`, `tokens_saved`, `git_head`, `sync_ms` |
| `find_callees` | `symbol_name: str`, `limit: int = 25`, `auto_sync: bool = True` | `symbol_name`, `found`, `matched_symbols[]`, `count`, `callees[]`: `{callee_name, edge_type, line_number, resolved_symbol_id, resolved_qualified_name, resolved_file_path, resolution_tier}`, `verdict`, `stale`, `tokens_saved`, `git_head`, `sync_ms` |
| `analyze_blast_radius` | `symbol_name: str`, `max_depth: int = 3`, `auto_sync: bool = True` | `symbol_name`, `found`, `matched_symbols[]`, `total_affected`, `files_affected`, `levels[]`: `{depth, count, symbols[]: {symbol_id, name, qualified_name, kind, file_path, via_name, resolution_tier, callee_symbol_id}}`, `verdict`, `stale`, `tokens_saved`, `git_head`, `auto_synced`, `sync_ms` |
| `run_compact_cmd` | `command: str`, `cwd: str = "."`, `timeout_sec: int = 30`, `max_tokens: int = 1500` | `command`, `cwd`, `exit_code`, `timed_out`, `duration_sec`, `raw_bytes`, `output_capped`, `compression`: `{raw_tokens, compressed_tokens, saved_tokens, saved_pct, truncated}`, `text` |
| `get_token_savings` | none | `runs`, `raw_tokens`, `compressed_tokens`, `saved_tokens`, `saved_pct`, `by_tool[]`, `recent[]` |

Notes:

- `search_symbols` defaults to `mode="lexical"`: zero model download, FTS5 BM25, then OR and `LIKE` fallbacks. `score` is BM25; lower is better. Empty queries return no rows.
- `mode="hybrid"` fuses BM25 and `fastembed` ranks with Reciprocal Rank Fusion (`1 / (60 + rank)`). It requires more than 1,024 MiB free RAM; failures fall back to lexical with `fallback_reason`.
- `get_symbol_body` requires exactly one of `symbol_id` / `qualified_name`. Qualified names use nesting, e.g. `Engine.run`, `Calculator.add`. If the qualified name is not unique, `ambiguous_matches` reports the candidate count.
- Call edges store the full receiver chain (`self.auth.validate`, `billing.validate`, `validate`) and are linked to a concrete `callee_symbol_id` when possible.
- `find_callers` and `analyze_blast_radius` query resolved edge IDs, so an exact import target is not replaced by a same-named symbol in another module. `NAME_FALLBACK` and `UNRESOLVED` remain visible in the tier field.
- `analyze_blast_radius` is a breadth-first walk over resolved reverse edges, depth-capped at 5.
- `run_compact_cmd` executes a shell command with `start_new_session=True`, caps captured output at 4 MiB, kills the process group on timeout/overflow, and compresses stdout+stderr within `max_tokens`. It is a local terminal capability: only expose the server to workspaces you trust.

---

## Import resolution and edge tiers

Import tables are extracted per file from Python and TypeScript/JavaScript syntax:

- Python: `import x`, `import x as a`, `from pkg.mod import fn`, `from pkg.mod import fn as alias`, relative `from .mod import ...`, wildcard imports.
- TypeScript/JavaScript: named imports with aliases, namespace imports, default imports, relative module paths, index files, and `export { fn } from './mod'` re-exports.
- Barrel files: Python `__init__.py` and TypeScript `index.ts` re-exports are followed recursively to the concrete symbol.
- Simple local aliases such as `local_alias = imported_mod.sym` or `local_alias = imported_sym` resolve through the import table to `EXACT_IMPORT`.
- Common pytest fixtures such as `monkeypatch.*`, `tmp_path.*`, and `capsys.*` are classified as external.

The post-index linker resolves edges in strict precedence:

| Tier | Meaning | Confidence |
| --- | --- | --- |
| `SAME_CLASS_OR_FILE` | Target lives in the same class, or same module with a bare/local call. | Highest |
| `EXACT_IMPORT` | Target resolved through imports, aliases, or barrel re-exports to a concrete module symbol. | High |
| `NAME_FALLBACK` | No import matched; a name match was chosen. | Lower; inspect before editing |
| `DYNAMIC_CALLBACK` | A call through a function parameter such as a callback or injected embedder. | Dynamic |
| `DYNAMIC_ATTRIBUTE` | A call through `getattr`, argparse dispatch, or another framework-selected attribute. | Dynamic |
| `EXTERNAL_OR_BUILTIN` | Python builtin or stdlib name, third-party import, `logger.*`, `console.*`, or a common receiver method such as `dict.get` or `list.append`. | Not internal |
| `UNRESOLVED` | A plausible internal target could not be linked, for example a missing barrel export. | None |

`index_repo` stores per-tier counts. `find_callers`, `find_callees`, and blast radius expose `resolution_tier` on every edge or node.

Imports that previously targeted an indexed local module keep a persisted `missing_internal` flag when that module is deleted. The linker classifies those calls as `UNRESOLVED`, while genuinely missing third-party imports remain `EXTERNAL_OR_BUILTIN`.

### Git provenance and auto-sync

- When inside a git work tree, indexing records `git rev-parse --short HEAD` under `metadata.git_head:<root>`. The server never runs `git init`.
- `index_repo` stores `active_root` and `indexed_at:<root>` metadata.
- `search_symbols`, `find_callers`, `find_callees`, and `analyze_blast_radius` call a fast `os.scandir` mtime/size check before querying. Clean trees typically scan in well under 10 ms.
- When dirty, only new/modified/deleted files plus their direct importers are re-indexed and re-linked. Set `auto_sync=false` to skip the refresh; responses then report `stale=true`.

### Verdicts

| Verdict | Rule |
| --- | --- |
| `NOT_FOUND` | The requested symbol is not indexed. |
| `SAFE` | At most 2 transitive callers. |
| `CAUTION` | 3 to 10 callers, or more than 10 callers in fewer than 3 files. |
| `UNSAFE` | More than 10 transitive callers across at least 3 files. |
| `INFO` | One-hop caller/callee response with no risk classification. |

`tokens_saved` estimates the full-file read cost avoided by the returned graph, bounded to a 512 KiB source budget.

---

## Hybrid search

Default lexical mode is always available:

```text
search_symbols(query="billing validate", mode="lexical")
```

Optional hybrid mode:

```bash
pip install -e ".[hybrid]"
```

```text
search_symbols(query="where invoice totals are recomputed", mode="hybrid")
```

- Model: `BAAI/bge-small-en-v1.5`, 384 dimensions, quantized ONNX (`Qdrant/bge-small-en-v1.5-onnx-Q`) via `fastembed`.
- Loaded lazily on the first hybrid request and only when available RAM is above 1,024 MiB.
- Vectors are cached in `symbol_embeddings(symbol_id, model, dim, vector)` and cascade-delete with symbols.
- BM25 and dense ranks are fused with RRF at `k=60`.
- Dense ranking is capped at 20,000 symbols; lexical ranks still participate when a repository exceeds the cap.
- The first run may download the model. If `fastembed` is missing, the model cannot load, or RAM is low, the response uses lexical mode and reports `fallback_reason`.

---

## Indexing details

### Extracted symbols

| Field | Description |
| --- | --- |
| `id` | SQLite row ID |
| `name` | Bare definition name |
| `qualified_name` | Nesting-aware name (`Class.method`, `outer.inner`) |
| `kind` | `function`, `method`, `class`, `interface`, `type`, `enum` |
| `enclosing_class` | Nearest class/interface/enum ancestor |
| `file_path` | Absolute path |
| `start_line`, `end_line` | 1-based definition span, including decorators |
| `signature` | Normalized declaration head, capped at 500 chars |
| `docstring` | Python docstring or leading JSDoc, capped at 1,000 chars |

### Incremental cache

- `files(path PK, sha256, mtime, size_bytes, language, indexed_at)`.
- Unchanged content hash + size → skip the file; mtime-only changes update the manifest without reparsing.
- Changed file → delete its old file row (cascades symbols, edges, imports, embeddings), insert fresh rows.
- Deleted file → remove its row; `ON DELETE CASCADE` plus FTS delete triggers purge search entries.
- `force=True` reparses everything.
- Schema v1, v2, and v3 databases migrate to v4 in place and force a re-index for import, binding, missing-internal, and link data.
- A SHA-256 and size match is authoritative; mtime alone is never trusted for content changes.

### Ignored paths

`.git`, `.hg`, `.svn`, `node_modules`, `.venv`, `venv`, `env`, `__pycache__`, `dist`, `build`, `.next`, `.nuxt`, `.ast-squeeze`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `coverage`, `target`, `vendor`.

Empty source files are indexed as manifest-only rows with no symbols, so they stay visible to change detection. Binary and oversized files are rejected.

![Raw context compared with squeezed context](docs/trace_demo.svg)

---

## RAM safety and memory guarantees

| Guard | Default | Behavior |
| --- | --- | --- |
| Free-RAM floor | 512 MiB | `check_available_ram()` raises `MemoryGuardError` with available/total/threshold MiB before indexing |
| Hybrid floor | 1,024 MiB | Hybrid search falls back to lexical unless available RAM is above this |
| Per-file cap | 2 MiB | Oversized files are skipped before parsing; counted as `files_skipped_large` |
| Batch size | 200 files | Commits in one transaction; also flushes at 20k symbols or 100k edges; `gc.collect()` after each batch |
| SQLite page cache | 16 MiB | `PRAGMA cache_size = -16000`; `temp_store = MEMORY`; `mmap_size = 0`; WAL for writes |
| Command capture | 4 MiB | `run_compact_cmd` kills the process group on overflow |
| Body reads | 2 MiB / 800 lines | `get_symbol_body` reads only the target file and caps the slice |

Streaming guarantees:

- Files are hashed in 256 KiB chunks. A changed file is then read once, bounded by the cap.
- One `tree_sitter.Tree` and one source buffer exist at a time. Extraction converts nodes to plain dataclasses before the next file.
- Raw bytes and trees are explicitly dropped; parser and query caches are bounded.
- No repository file contents are stored in SQLite; only metadata, symbols, signatures, docstrings, imports, edges, and optional vectors.
- If RAM drops below the floor mid-run, the current batch is flushed and indexing stops with `aborted=true`.

`tests/test_memory_leaks.py` runs repeated forced index, linker, mtime scan, terminal compression, and JSON compression cycles under `tracemalloc` and RSS sampling. It asserts:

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
3. Collapses consecutive duplicate or near-duplicate units (UUIDs, temp paths, hex values, durations, numbers) into `... [repeated Nx]`.
4. Preserves the first line of each group, the last distinct line, error lines, the overall head, and the overall tail.
5. Enforces the token budget by dropping middle ranges with `... [K lines omitted]`, truncating long lines, and applying a token-aware hard truncation.
6. Never returns a result larger than the input token count.

### JSON

`compress_json(raw_json, max_tokens=1200)`:

- Preserves object keys and JSON validity.
- Compacts large arrays to head + `"... [K items omitted]"` + tail.
- Truncates long strings with `... [K chars omitted]`.
- Escalates compaction in deterministic levels, then replaces oversized nested values with `"... [omitted ~N tokens]"` if needed.
- Raises `ValueError` on invalid JSON.

Every compression run records `(tool_name, raw_tokens, compressed_tokens, saved_tokens, timestamp)` in SQLite. `get_token_savings` returns cumulative and per-tool totals.

---

## Benchmarks

### 1. CodeSearchNetRetrieval, 500 queries

`benchmarks/run_bench.py` streams the Python configs, materializes matching snippets, indexes them, and compares whole-file retrieval with symbol-slice retrieval.

```bash
.venv/bin/python benchmarks/run_bench.py --items 500
ast-squeeze-mcp bench --items 500
ast-squeeze-mcp bench --multihop
.venv/bin/python benchmarks/run_bench.py --items 500 --offline
```

Run on 2026-12-10, Python 3.12.13, macOS arm64. Index: 542 symbols, 3,912 edges, 0.34 s.

| Metric | Naive grep (full file) | ast-squeeze (symbol slice) |
| --- | ---: | ---: |
| Recall@5 | 0.3080 | **0.6160** |
| MRR@5 | 0.1771 | **0.4660** |
| Queries with a hit | 154 / 500 | **308 / 500** |
| Avg tokens returned / query | 3,715.5 | **900.5** |
| Total tokens returned | 1,857,769 | **450,230** |
| Token reduction |  | **75.77%** |

Results: `benchmarks/results.json`.

### 2. Multi-hop cross-file traces

`benchmarks/run_multihop_bench.py` generates 6 traces at depths 3, 4, and 5. Every trace includes three colliding `validate` modules and reuses the method name `handle` across files. The linker must use imports, not name guesses, to return the true upstream chain.

```bash
.venv/bin/python benchmarks/run_multihop_bench.py
ast-squeeze-mcp bench --multihop
```

Run on 2026-12-10, Python 3.12.13, macOS arm64. Corpus: 48 files, 444 symbols, 42 edges, 36 imports. All 42 call edges resolved as `EXACT_IMPORT`; external, fallback, and unresolved counts are 0.

| Metric | Naive grep + full files | ast-squeeze MCP |
| --- | ---: | ---: |
| Precision | 0.2000 | **1.0000** |
| Recall | 1.0000 | **1.0000** |
| Tool round-trips / trace | 30.00 | **7.00** |
| Tokens / trace | 6,616.0 | **1,922.7** |
| Total tokens | 39,696 | **11,536** |
| Token reduction |  | **70.94%** |
| Round-trip reduction |  | **76.67%** |

Results: `benchmarks/multihop_results.json`.

### Local sanity run on this repository

```text
$ ast-squeeze-mcp index .
Index OK: .../ast-squeeze-mcp
  scanned=16 indexed=16 unchanged=0 deleted=0
  symbols=327 edges=2916 batches=1
  skipped: large=0 binary=0 empty=0 failed=0
  elapsed=0.16s available_ram=5840 MiB
  git_head=ff027a0
  tiers: DYNAMIC_ATTRIBUTE=2, DYNAMIC_CALLBACK=2, EXACT_IMPORT=157, EXTERNAL_OR_BUILTIN=2225, NAME_FALLBACK=157, SAME_CLASS_OR_FILE=373, UNRESOLVED=0
Indexed corpus: 16 files, 327 symbols, 2916 edges, 1.3 MiB on disk.
```

`ast-squeeze-mcp stats` reports the same counts plus FTS rows, imports, resolution tiers, language breakdown, and compression savings.

---

## Tests

```bash
.venv/bin/ruff check src benchmarks tests
.venv/bin/pytest -v
```

66 tests cover:

- Python/TypeScript/JavaScript extraction, qualified names, signatures, docstrings.
- Import tables and exact alias resolution (`from a import validate as v`), relative imports, TS named/namespace imports.
- Python and TypeScript barrel re-exports to `EXACT_IMPORT`.
- External and builtin classification for stdlib, third-party imports, `logger.*`, common receiver methods, and pytest fixtures.
- Local alias bindings from imported symbols and module attributes.
- Dynamic callback and dynamic attribute tiers.
- CLI `doctor`, `unresolved`, and `explain-edge` diagnostics.
- Installed-wheel skill data and project or global skill installation.
- Resolution tier precedence and rejection of cross-module collisions.
- Incremental skip, forced reindex, modified-file replacement, deleted-file purge, empty-file manifest persistence.
- Deleted local module imports remain internal `UNRESOLVED`, not third-party external.
- Schema v1, v2, and v3 to v4 migration and forced re-index.
- Multi-root deletion scoping and row-capped batch flushing.
- End-to-end auto-sync for signature edits, barrel-added calls, and deletions.
- CLI skill installer and `.gitignore` protection without git commands.
- Mid-run RAM abort with partial-batch commit, plus SQLite PRAGMA bounds.
- FTS partial-token matching, kind filters, empty queries.
- `SAFE` / `CAUTION` / `UNSAFE` / `NOT_FOUND` blast verdicts.
- Auto-sync dirty-file detection and stale response fields.
- Git short-HEAD provenance written to SQLite metadata.
- RRF fusion math and hybrid search with offline mock vectors.
- ANSI stripping, duplicate/near-duplicate collapse, stack frames, token budgets.
- JSON schema preservation, array/string compaction, validity, determinism.
- MCP tool surface, structured round-trips, caller/callee/blast-radius queries.
- Command timeout, output overflow, validation errors.
- Repeated index/link/compression cycles under `tracemalloc` + RSS bounds.

---

## Limitations

- Python, TypeScript/TSX, and JavaScript only. Other languages are ignored.
- Call edges are static and syntactic. Dynamic dispatch, reflection, monkey-patching, and cross-language calls are not resolved.
- A known import alias with a missing target is intentionally `UNRESOLVED`; the linker does not guess another module.
- `NAME_FALLBACK` edges are lower confidence and should be checked before refactoring.
- Symbol IDs and embeddings are index-generation-scoped; re-indexing replaces rows.
- Hybrid search may download the ONNX model on first use and is slower than lexical mode. It is never enabled implicitly.
- Symbols are addressed by absolute file path; moving or renaming the repository requires a reindex.
- Function bodies are read from disk on demand, so `get_symbol_body` fails cleanly if the file was deleted after indexing.
- `run_compact_cmd` is intentionally a shell execution tool; apply workspace trust and MCP permissions accordingly.

## License

MIT. See `LICENSE`.
