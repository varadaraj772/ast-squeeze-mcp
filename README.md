# ast-squeeze-mcp

[![CI](https://github.com/varadaraj772/ast-squeeze-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/varadaraj772/ast-squeeze-mcp/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP-compatible-blueviolet.svg)](https://modelcontextprotocol.io/)
[![AST Squeeze MCP server](https://mcprush.com/badge/ast-squeeze-mcp/card.svg?theme=light)](https://mcprush.com/to/ast-squeeze-mcp?ref=badge)

**Local, zero-setup MCP context for coding agents with a session-level candidate audit.** No LSP fleet, daemon, hosted service, embedding API key, or cloud code index required.

**Docs:** https://varadaraj772.github.io/ast-squeeze-mcp/ · **MCP Registry:** `io.github.varadaraj772/ast-squeeze-mcp` · **Release:** https://github.com/varadaraj772/ast-squeeze-mcp/releases/tag/v0.2.2

An MCP server that indexes a codebase into a SQLite/FTS5 symbol graph, resolves imports across files, and serves **symbol-level context slices** instead of whole files. It also compresses terminal output and JSON payloads deterministically before they enter an agent's context window.

The problem: code agents usually retrieve context by reading whole files or grepping for text. That burns tokens, loses structure, and scales badly. `ast-squeeze-mcp` extracts definitions and import-aware call edges once, updates them incrementally by content hash, and answers structural queries with bounded slices.

**Best fit:** small-to-medium engineering teams and enterprise platform teams that need private, zero-setup local context for coding agents in fresh, CI, sandbox, or small/medium workspaces—especially multi-file issue-to-edit localization with session-level candidate auditing so agents inspect surfaced candidates and do not drop relevant files from the final answer. It is not an LSP/refactoring replacement, full enterprise cross-repo search platform, or 100+ language graph. See [PRODUCT.md](PRODUCT.md) for positioning and [docs/ALTERNATIVES.md](docs/ALTERNATIVES.md) for an honest comparison with Serena, Sourcegraph, code-review-graph, codebase-memory-mcp, and Aider. AI/agent integrations can read [llms.txt](llms.txt).

- Incremental Tree-sitter indexer for Python, TypeScript/TSX, and JavaScript.
- Import-aware linker with `SAME_CLASS_OR_FILE`, `EXACT_IMPORT`, `NAME_FALLBACK`, `DYNAMIC_CALLBACK`, `DYNAMIC_ATTRIBUTE`, `EXTERNAL_OR_BUILTIN`, and `UNRESOLVED` tiers.
- Barrel re-export resolution for Python `__init__.py` and TypeScript `index.ts`.
- SQLite FTS5 search over names, signatures, docstrings, and bounded leading/body comments and string literals for issue-to-edit matching.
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

Install directly from the GitHub release wheel (PyPI publication pending):

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install https://github.com/varadaraj772/ast-squeeze-mcp/releases/download/v0.2.2/ast_squeeze_mcp-0.2.2-py3-none-any.whl
```

Or clone and install from source:

```bash
git clone https://github.com/varadaraj772/ast-squeeze-mcp.git
cd ast-squeeze-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install .                        # runtime server
```

For local development/tests:

```bash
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
# One-command OpenCode setup: skill, MCP server, instructions, and safe permissions
ast-squeeze-mcp install

# Config to merge into global ~/.config/opencode instead
ast-squeeze-mcp install --global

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

`ast-squeeze-mcp install` copies the skill to `.opencode/skills/ast-squeeze/SKILL.md`, writes the compact routing instruction `.opencode/ast-squeeze.md`, safely merges the `ast-squeeze` MCP server (`codemode: false` for direct tools), instruction path, `run_compact_cmd` `ask` permission, and a deny rule preventing duplicate loading of the full `ast-squeeze` skill tool into the project's `opencode.json`/`.jsonc` (preserving other settings and writing a `.bak` backup), and adds `.ast-squeeze/` to an existing `.gitignore`. Query tools auto-index the current workspace on the first `auto_sync=true` call when no index exists, so explicit `index` is optional; set `auto_sync=false` if you want to prevent writes until you index manually.

### Other MCP clients

After `pip install .`, `ast-squeeze-mcp install --client <client>` configures the supported clients automatically:

```bash
ast-squeeze-mcp install --client opencode      # OpenCode project config + skill + instructions
ast-squeeze-mcp install --client claude-code   # .mcp.json + .claude skill + CLAUDE.md instructions
ast-squeeze-mcp install --client cursor        # .cursor/mcp.json + rules + skill
ast-squeeze-mcp install --client codex         # ~/.codex/config.toml + AGENTS.md + skill
```

Add `--no-shell` to configure `AST_SQUEEZE_DISABLE_SHELL=1`/deny the shell tool; use `--global` or `--config <path>` for global/custom config locations. The workspace is the directory you launch the client from; `serve` accepts the database path through `--db` or `AST_SQUEEZE_DB` (default `./.ast-squeeze/index.db`).

**Claude Code manual alternative:**

```bash
claude mcp add ast-squeeze -- /absolute/path/to/ast-squeeze-mcp serve
```

**Generic MCP JSON (`mcpServers` clients such as Claude Desktop/Cursor-style configs):**

```json
{
  "mcpServers": {
    "ast-squeeze": {
      "command": "/absolute/path/to/ast-squeeze-mcp",
      "args": ["serve"],
      "cwd": "."
    }
  }
}
```

**Codex CLI (`~/.codex/config.toml`):**

```toml
[mcp_servers.ast-squeeze]
command = "/absolute/path/to/ast-squeeze-mcp"
args = ["serve"]
```

Use the absolute path from `which ast-squeeze-mcp` inside the same virtual environment. OpenCode users can use the one-command installer below, which also installs the bundled skill and compact project instructions.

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

`cwd: "."` resolves to the workspace, so `index_repo()` with its default `repo_path="."` indexes the project. Under V2 Code Mode, verified with OpenCode 2.1.4, the server tools are addressed as `tools["ast-squeeze"].index_repo(...)` and `tools["ast-squeeze"].search_symbols(...)`. Add `"codemode": false` to the server object to expose native names instead.

To require approval before the shell-backed `run_compact_cmd` tool runs, add this to the same `opencode.json`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "permissions": [
    { "action": "ast-squeeze_run_compact_cmd", "resource": "*", "effect": "ask" }
  ]
}
```

Use `"effect": "deny"` to block shell execution entirely. MCP tool permission actions keep hyphens in the server name. The read-only graph and search calls are unaffected. The compact command remains a local shell capability, so review the skill and permission rules before using it in an untrusted workspace.

The repository's local dogfood `opencode.json` uses `"effect": "ask"` for `ast-squeeze_run_compact_cmd`. For a server-level hard off switch, set `AST_SQUEEZE_DISABLE_SHELL=1` in the server environment; `run_compact_cmd` then fails with a clear tool error. This is independent of client permissions.

### MCP tool annotations

Tools publish conservative MCP tool hints. Query tools default to `auto_sync=true` and can write the local index, so they are not advertised as read-only. `get_symbol_body`, `get_file_slice`, `audit_candidates`, and `get_token_savings` are read-only.

| Tool | `readOnlyHint` | `destructiveHint` | `idempotentHint` | `openWorldHint` |
| --- | ---: | ---: | ---: | ---: |
| `index_repo` | false | false | true | false |
| `search_symbols` | false | false | true | false |
| `search_files` | false | false | true | false |
| `investigate_issue` | false | false | true | false |
| `get_symbol_body` | true | false | true | false |
| `get_file_slice` | true | false | true | false |
| `find_callers` | false | false | true | false |
| `find_callees` | false | false | true | false |
| `analyze_blast_radius` | false | false | true | false |
| `run_compact_cmd` | false | true | false | true |
| `audit_candidates` | true | false | true | false |
| `get_token_savings` | true | false | true | false |

Clients should treat annotations as hints, not a security boundary. Pair them with OpenCode permissions and, where needed, `AST_SQUEEZE_DISABLE_SHELL=1`.

### Agent skill installation

The bundled skill teaches task routing, the `search_symbols`/`search_files` → graph tools → `get_symbol_body`/`get_file_slice` workflow, final candidate auditing via `audit_candidates`, and bounded use of `run_compact_cmd`. `install` copies the full skill to `.opencode/skills/ast-squeeze/SKILL.md`, writes a short routing instruction file to `.opencode/ast-squeeze.md`, and merges that instruction path into the project config so adoption does not depend on the model choosing the full skill tool on its own. The legacy `install-skill` command still prints an exact snippet; the skill is also packaged under `share/ast-squeeze-mcp/` for wheel installs:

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
  "instructions": [".opencode/ast-squeeze.md"],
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
| `index_repo` | `repo_path: str = "."`, `force: bool = False`, `min_free_ram_mb: int = 512` | `repo_root`, file/ symbol/ edge counts, skip and failure counters, `elapsed_sec`, `available_ram_mb`, `reused`, `aborted`, `abort_reason`, `git_head`, `resolution_counts`, `errors[]` |
| `search_symbols` | `query: str`, `kind: str \| None = None`, `limit: int = 10`, `mode: str = "lexical"`, `auto_sync: bool = True`, `response_format: "concise" \| "detailed" = "concise"` | `query`, `kind`, `count`, `results[]` (concise: `{id, name, qualified_name, kind, file_path, start_line, end_line, signature, docstring}`, with repo-relative `file_path`; detailed adds `score`, `doc_snippet`, `lexical_rank`, `dense_rank`), `mode`, `fallback_reason`, `stale`, `auto_synced`, `sync_ms` |
| `search_files` | `query: str`, `limit: int = 10`, `auto_sync: bool = True`, `response_format: "concise" \| "detailed" = "concise"` | `query`, `count`, `results[]` (concise: `{file_path, language, matched_in, match_line, snippet}`, repo-relative; detailed adds `score`, `content_chars`, `content_truncated`), `stale`, `auto_synced`, `sync_ms` |
| `investigate_issue` | `query: str`, `limit: int = 10`, `excerpt_lines: int = 30`, `max_tokens: int = 1200`, `auto_sync: bool = True` | `query`, `candidates[]` (`file_path`, `score`, `reasons`, `match_line`, `matched_symbols[]`, `related_files[]`, bounded excerpt line range/code), `other_candidates[]` (compact pointers: `file_path`, `reasons`, `match_line`), `related_files[]`, `warnings[]`, `next_step`, `stale`, `auto_synced`, `sync_ms` |
| `get_symbol_body` | `symbol_id: int \| None = None`, `qualified_name: str \| None = None`, `context_lines: int = 2`, `max_lines: int = 160` | `symbol_id`, `name`, `qualified_name`, `kind`, repo-relative `file_path`, `start_line`, `end_line`, `context_start`, `context_end`, `code`, `truncated`, `ambiguous_matches` (`max_lines` capped at 800) |
| `get_file_slice` | `file_path: str`, `start_line: int = 1`, `end_line: int \| None = None`, `max_lines: int = 120`, `max_tokens: int = 1200` | repo-relative `file_path`, `start_line`, `end_line`, `total_lines`, `code`, `truncated`, `truncated_reason` (`max_lines` capped at 400; `max_tokens` capped at 4000) |
| `find_callers` | `symbol_name: str`, `limit: int = 25`, `auto_sync: bool = True`, `response_format: "concise" \| "detailed" = "concise"` | `symbol_name`, `found`, `matched_symbols[]` (compacted by `response_format`), `count`, `callers[]`: `{symbol_id, name, qualified_name, kind, file_path, start_line, line_number, via_name, resolution_tier, callee_symbol_id}`, `verdict`, `stale`, `tokens_saved`, `git_head`, `sync_ms` |
| `find_callees` | `symbol_name: str`, `limit: int = 25`, `auto_sync: bool = True`, `response_format: "concise" \| "detailed" = "concise"` | `symbol_name`, `found`, `matched_symbols[]` (compacted by `response_format`), `count`, `callees[]`: `{callee_name, edge_type, line_number, resolved_symbol_id, resolved_qualified_name, resolved_file_path, resolution_tier}`, `verdict`, `stale`, `tokens_saved`, `git_head`, `sync_ms` |
| `analyze_blast_radius` | `symbol_name: str`, `max_depth: int = 3`, `auto_sync: bool = True`, `response_format: "concise" \| "detailed" = "concise"` | `symbol_name`, `found`, `matched_symbols[]` (compacted by `response_format`), `total_affected`, `files_affected`, `levels[]`: `{depth, count, symbols[]: {symbol_id, name, qualified_name, kind, file_path, via_name, resolution_tier, callee_symbol_id}}`, `verdict`, `stale`, `tokens_saved`, `git_head`, `auto_synced`, `sync_ms` |
| `run_compact_cmd` | `command: str`, `cwd: str = "."`, `timeout_sec: int = 30`, `max_tokens: int = 1500` | `exit_code`, `timed_out`, `truncated`, `text` (combined stdout and labelled stderr) |
| `audit_candidates` | `selected_files: list[str] \| None = None`, `strict: bool = False` | `repo_root`, `surfaced[]`, `inspected[]`, `uninspected[]`, `top_uninspected[]`, `selected[]`, `omitted_inspected[]`, `review_omitted[]`, `unsupported_selected[]`, `warnings[]`, `clean`, `strict_failed`, `next_step`, `final_files[]` |
| `get_token_savings` | none | `runs`, `raw_tokens`, `compressed_tokens`, `saved_tokens`, `saved_pct`, `by_tool[]`, `recent[]` |

Notes:

- `investigate_issue` is the high-level issue-to-edit entry point: it decomposes the issue into high-signal queries, merges `search_files`/`search_symbols`, ranks candidates with sum-of-reciprocal-rank support fusion, expands high-confidence caller/callee files, returns bounded excerpts for top candidates plus compact `other_candidates` pointers for shortlisted files, and records inspection/surfacing state for `audit_candidates`.
- `search_symbols` defaults to `mode="lexical"`: zero model download, FTS5 BM25, then OR and `LIKE` fallbacks. `score` is BM25; lower is better. Empty queries return no rows. `search_files` includes `match_line` (best matching line, preferring lines matching the most query terms) for direct slice targeting.
- Query tools default to `response_format="concise"` to reduce agent context tokens; pass `"detailed"` only when scores, snippets, or rank metadata are needed. Concise hits omit empty fields and duplicate doc snippets, return repo-relative paths, and truncate long signature/docstring text to 160 characters.
- `search_symbols` searches only indexed symbols (names, qualified names, signatures, docstrings, bounded symbol context) and keeps its existing ranking. `search_files` is a separate additive interface over indexed file names, import lines, and a bounded 16,000-character source excerpt per file; it surfaces files with no symbols such as import-only files, setup/config chunks, and glue code. Queries use FTS5 with AND-first, OR-supplement natural-language/literal matching and concise bounded snippets.
- `index_repo` detects an already-complete index whose file manifest and skipped-file cache are unchanged and returns `reused=true` without re-hashing, reparsing, or relinking. Incomplete/failed indexes are never reused; changed or deleted files fall back to the incremental update path.
- `get_file_slice` reads a workspace-constrained line range from a text file, rejects path/symlink escapes outside the resolved active root, enforces the configured file-size cap plus `max_lines`/`max_tokens` limits, and reports `truncated_reason` (`line_limit` or `token_limit`). It is for source inspection without shell `sed`/`cat`.
- `get_symbol_body` accepts `symbol_id`, `qualified_name`, or a matching pair for compatibility; conflicting pairs are rejected. `file.py::symbol` hints are supported for duplicate names. Ambiguous matches return candidate ids/paths, nonexistent names return a search hint, and `symbol_id` must be positive; `max_lines` caps at 800.
- `mode="hybrid"` fuses BM25 and `fastembed` ranks with Reciprocal Rank Fusion (`1 / (60 + rank)`). It requires more than 1,024 MiB free RAM; failures fall back to lexical with `fallback_reason`.
- `get_symbol_body` requires exactly one of `symbol_id` / `qualified_name`. Qualified names use nesting, e.g. `Engine.run`, `Calculator.add`. If the qualified name is not unique, `ambiguous_matches` reports the candidate count.
- Call edges store the full receiver chain (`self.auth.validate`, `billing.validate`, `validate`) and are linked to a concrete `callee_symbol_id` when possible.
- `find_callers` and `analyze_blast_radius` query resolved edge IDs, so an exact import target is not replaced by a same-named symbol in another module. `NAME_FALLBACK` and `UNRESOLVED` remain visible in the tier field.
- `analyze_blast_radius` is a breadth-first walk over resolved reverse edges, depth-capped at 5.
- `run_compact_cmd` executes a shell command with `start_new_session=True`, caps captured stdout/stderr at 4 MiB each, kills the process group on timeout/overflow, labels stderr with `[stderr]` when present, and deterministically compresses long output within `max_tokens`. Short outputs bypass compression. Compression telemetry stays available through `get_token_savings`. It is a local terminal capability: only expose the server to workspaces you trust.
- `audit_candidates` is a session-scoped retrieval-funnel check. It records files surfaced by `search_symbols`, `search_files`, `investigate_issue`, `find_callers`, `find_callees`, and `analyze_blast_radius`, and files inspected via `get_symbol_body`/`get_file_slice`/`investigate_issue`; explicit `index_repo` calls reset the audit. `top_uninspected` prioritizes candidates surfaced repeatedly or through call-graph tools. Pass your planned final filenames as `selected_files` to flag unsupported selected files and uninspected prioritized candidates; `strict=true` additionally reports every uninspected surfaced candidate and every inspected-but-omitted file, setting `strict_failed=true` alongside `clean=false`/warnings without hiding the payload behind a tool error. `review_omitted` lists up to five explicitly inspected, non-related, repeatedly surfaced candidate files omitted from selection and adds an actionable warning so agents include supported files instead of finalizing a single-match subset. `final_files` echoes the audited selection, adding explicitly inspected primary candidates omitted from it, and `next_step` directs agents to use `final_files` as their final JSON answer without silently dropping files.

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
| `file_path` | Canonical absolute path in SQLite; tool responses use repo-relative paths under the active root |
| `start_line`, `end_line` | 1-based definition span, including decorators |
| `signature` | Normalized declaration head, capped at 500 chars |
| `docstring` | Python docstring or leading JSDoc, capped at 1,000 chars |

### Incremental cache

- `files(path PK, sha256, mtime, size_bytes, language, indexed_at)`.
- `file_search(id PK, file_path UNIQUE FK, file_name, language, imports, content, content_chars, content_truncated)` plus FTS5 `file_search_fts` over file name, formatted import lines, and a bounded 16,000-character source excerpt. Deletes/updates cascade with `files` and maintain FTS triggers.
- Unchanged content hash + size → skip the file; mtime-only changes update the manifest without reparsing.
- Changed file → delete its old file row (cascades symbols, edges, imports, embeddings), insert fresh rows.
- Deleted file → remove its row; `ON DELETE CASCADE` plus FTS delete triggers purge search entries.
- `force=True` reparses everything.
- Schema v1–v4 databases migrate to v5 in place, create file/import search tables, and force a re-index for link and search data.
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
| Body/file reads | 2 MiB / 160 lines default, 800 cap | `get_symbol_body`/`get_file_slice` read only target files; file slices default 120 lines, cap 400 lines and 4,000 tokens, with explicit truncation reasons |

Streaming guarantees:

- Files are hashed in 256 KiB chunks. A changed file is then read once, bounded by the cap.
- One `tree_sitter.Tree` and one source buffer exist at a time. Extraction converts nodes to plain dataclasses before the next file.
- Raw bytes and trees are explicitly dropped; parser and query caches are bounded.
- No full repository files are stored in SQLite; only metadata, symbols, signatures, docstrings, bounded search context (comments and string literals), imports, edges, and optional vectors.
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

### 1. Local retrieval benchmark: CodeSearchNetRetrieval, 500 queries

`benchmarks/run_bench.py` streams the Python configs, materializes matching snippets, indexes them, and compares whole-file retrieval with symbol-slice retrieval. This is a direct retrieval comparison, not an OpenCode agent run.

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

### 2. Local multi-hop trace benchmark (generated fixtures)

`benchmarks/run_multihop_bench.py` generates 6 traces at depths 3, 4, and 5. Every trace includes three colliding `validate` modules and reuses the method name `handle` across files. The linker must use imports, not name guesses, to return the true upstream chain. This uses generated fixtures and direct MCP calls, not an OpenCode agent run.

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

### 3. Real agentic benchmark: OpenCode on CORE-Bench Level-2 and CoIR CoSQA

`benchmarks/run_agentic_bench.py` materializes real CORE-Bench Level-2 issue-to-edit localization corpora and a deterministic CoIR CoSQA test subset, then runs each task through `opencode run --standalone --format json` with two arms: OpenCode built-in tools only (`baseline`) versus OpenCode plus the ast-squeeze MCP server and installed skill (`ast_squeeze`).

```bash
# Inspect task selection and planned runs without calling a model
.venv/bin/python benchmarks/run_agentic_bench.py --dry-run

# Defaults to opencode-go/iceman-contributor-free (needs OpenCode >=2.5.1 and workspace data-training consent); caps tokens/cost and stops on quota errors.
# Use a fresh output path; the harness refuses to overwrite existing outputs/traces without a matching checkpoint.
.venv/bin/python benchmarks/run_agentic_bench.py --output benchmarks/agentic_results_local.json
```

The model is pinned only by alias (`opencode-go/iceman-contributor-free`); OpenCode does not expose an upstream model revision, provider request ID, or thinking-setting control, so treat results as alias-specific exploratory evidence rather than model-revision-independent confirmation. Raise `--max-total-tokens` and `--max-cost-usd` explicitly for a larger run. The tables below are from the original pre-fix run on 2026-12-18 with OpenCode v2.1.4 and `opencode-go/deepseek-v4.1-flash-fast`: 10 CORE-Bench Level-2 tasks (8 Python repositories, 136 to 657 documents each) plus 10 CoIR CoSQA test tasks (200 snippets per task: 10 gold + 190 deterministic decoys), 40 runs total, 0 failed runs. A paid post-fix rerun was aborted by the OpenCode Go quota; its incomplete raw JSON is local-only and not committed.

Post-fix free-model validation on 2026-12-19 used `opencode-go/subq-savant-1.4-free` at $0.00 reported cost: the 2-task CoSQA subset completed with both arms at Hit@1/Recall@5 = 1.0 (baseline 278,418 tokens, 17.5 tool calls/run; ast-squeeze organic 457,834 tokens, 15.0 tool calls/run, ast-squeeze used on 1/2 tasks). A 300 s bounded CORE-Bench run timed out on both arms. Rerunning with a 900 s timeout completed: baseline scored 0 (818,328 tokens, 52 tools, 411.3 s) while the organic arm scored Hit@1 = 1.0 (2,466,899 tokens, 127 tools, 630.9 s) but made 0 ast-squeeze calls, so it does not validate ast-squeeze usage. Raw evidence: `benchmarks/agentic_free_validation_coir.json`, `benchmarks/agentic_free_validation_core.json`, and `benchmarks/agentic_free_validation_core_900.json`; details in `benchmarks/AGENTIC_BENCH.md`.

The harness now defaults to `opencode-go/iceman-contributor-free` and selects the newest installed OpenCode CLI (it needs CLI 2.5.1 or newer because 2.1.4 hits a `reasoning_details` history protocol error). With OpenCode 2.5.1, a 1-task CoSQA probe solved the task at $0.00 cost in 32.38 s using 91,923 tokens and 12 tool calls. On 2026-12-20, a CORE-Bench validation on `core_theskumar__python_theskumar__python-dotenv-563` (136 files, 1 gold) also completed at $0.00: both arms scored Hit@1/Recall@5 = 1.0, baseline used 319,443 tokens, 21 tool calls and 292.71 s, while ast-squeeze organic used 198,529 tokens, 12 tool calls, 221.68 s, and made 8 ast-squeeze calls (used rate 1.0). That is a single-task directional result (37.85% fewer tokens, 42.86% fewer tool calls, 24.27% lower time), not a population estimate. Raw evidence: `benchmarks/agentic_free_validation_core_iceman.json`.

A second CORE-Bench free validation on `core_spulec__freezegun_spulec__freezegun-582` (227 files, 4 gold) completed at $0.00: both arms scored Hit@1 = 1.0, Recall@5 = 0.25, MRR@5 = 1.0; baseline used 219,603 tokens, 13 tool calls, 98.25 s; organic used 198,471 tokens, 15 tool calls, 93.47 s, and made 0 ast-squeeze calls. Raw evidence: `benchmarks/agentic_free_validation_core_freezegun582_iceman.json`.

After switching project instructions to the compact `.opencode/ast-squeeze.md` routing file, rerunning `freezegun-582` gave organic adoption: 4 ast-squeeze calls (used rate 1.0), Hit@1 = 1.0, Recall@5 = 0.25 vs baseline 0.75 (single-run recall regression), tokens 99,697 vs 202,076 (-50.66%), tool output tokens 2,401 vs 10,530 (-77.20%), tool calls 10 vs 17 (-41.18%), time 79.66 s vs 145.81 s (-45.37%). Raw evidence: `benchmarks/agentic_free_validation_core_freezegun582_iceman_v2.json`.

After strengthening the shared prompt and compact instructions to collect all relevant files up to five and make one targeted follow-up query, the next `freezegun-582` run completed at $0.00 with: Hit@1 = 1.0 for both arms; Recall@5 = 0.75 organic vs 0.25 baseline (+0.50); total tokens 128,448 vs 251,979 (-49.02%); tool output tokens 8,305 vs 14,583 (-43.05%); tool calls 7 vs 20 (-65.00%); time 95.33 s vs 122.84 s (-22.39%); 15 ast-squeeze calls (used rate 1.0). Raw evidence: `benchmarks/agentic_free_validation_core_freezegun582_iceman_v3.json`.

A 5-task free-model validation (3 CORE-Bench tasks across 3 repositories plus 2 CoSQA tasks, both arms, single run) completed at $0.00 cost with mixed results: Hit@1 0.80 vs 0.80, Hit@5 0.80 vs 0.80, Recall@5 0.65 baseline vs 0.55 ast-squeeze organic (-0.10, CI [-0.30, 0.00]), MRR@5 0.80 vs 0.80; total tokens 1,015,112 vs 1,099,649 (8.33% more), tool output tokens 7,581 vs 11,289 (+48.91% more), tool calls 17.80 vs 17.80, elapsed 129.04 s vs 116.34 s (-9.84% lower). Ast-squeeze was used on 5/5 tasks (6.80 calls/run) and skill tool loaded on 4/5. Single-run per-task variance was large (for example, the same freezegun-582 task varied from a 0.75 recall / 128k-token organic run earlier to 0.25 / 284k here). The multi-task evidence does not establish a stable token or accuracy win yet; repeats and more tasks are needed. Raw evidence: `benchmarks/agentic_iceman_multitask.json`.

| Dataset (tasks) | Arm | Hit@1 | Hit@5 | Recall@5 | MRR@5 | Total tokens | Tool calls / task | Elapsed s / task |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| CORE-Bench Level-2 (10) | baseline | 0.7000 | 0.9000 | 0.7583 | 0.7750 | 5,665,727 | 24.80 | 69.56 |
| CORE-Bench Level-2 (10) | ast-squeeze | 0.7000 | **1.0000** | **0.8083** | **0.8033** | **4,658,932** | **13.50** | **41.56** |
| CoIR CoSQA (10) | baseline | 0.9000 | 0.9000 | 0.9000 | 0.9000 | **663,377** | 8.20 | **6.76** |
| CoIR CoSQA (10) | ast-squeeze | 0.8000 | **1.0000** | **1.0000** | 0.9000 | 1,552,227 | **7.40** | 13.31 |

Across all 20 tasks, ast-squeeze raised Hit@5 from 0.9000 to 1.0000, Recall@5 from 0.8292 to 0.9042, and MRR@5 from 0.8375 to 0.8517, while cutting tool calls by 36.67% and wall time by 28.09%. Hit@1 moved from 0.8000 to 0.7500. Total processed tokens fell only 1.86% overall: CORE-Bench tokens fell 17.77%, while CoSQA tokens rose 133.99% on short queries where baseline grep already performed well. These are agent-run measurements with the remaining caveats documented in `benchmarks/AGENTIC_BENCH.md`.

Results and status: `benchmarks/AGENTIC_BENCH.md` and the free-model validation JSON files in `benchmarks/`.

### Local sanity run on this repository

```text
$ ast-squeeze-mcp index .
Index OK: .../ast-squeeze-mcp
  scanned=16 indexed=16 unchanged=0 deleted=0
  symbols=328 edges=2925 batches=1
  skipped: large=0 binary=0 empty=0 failed=0
  elapsed=0.13s available_ram=6228 MiB
  git_head=d623f0c
  tiers: DYNAMIC_ATTRIBUTE=2, DYNAMIC_CALLBACK=2, EXACT_IMPORT=157, EXTERNAL_OR_BUILTIN=2234, NAME_FALLBACK=157, SAME_CLASS_OR_FILE=373, UNRESOLVED=0
Indexed corpus: 16 files, 328 symbols, 2925 edges, 1.3 MiB on disk.
```

`ast-squeeze-mcp stats` reports the same counts plus FTS rows, imports, resolution tiers, language breakdown, and compression savings.

---

## Tests

```bash
.venv/bin/ruff check src benchmarks tests
.venv/bin/pytest -v
```

107 tests cover:

- Python/TypeScript/JavaScript extraction, qualified names, signatures, docstrings, and bounded comment/string context search for issue localization.
- GitHub Actions CI workflow (`.github/workflows/ci.yml`) for lint, dependency check, tests, package build, and installed-wheel smoke test.
- Import tables and exact alias resolution (`from a import validate as v`), relative imports, TS named/namespace imports.
- Python and TypeScript barrel re-exports to `EXACT_IMPORT`.
- External and builtin classification for stdlib, third-party imports, `logger.*`, common receiver methods, and pytest fixtures.
- Local alias bindings from imported symbols and module attributes.
- Dynamic callback and dynamic attribute tiers.
- CLI `doctor`, `unresolved`, and `explain-edge` diagnostics.
- MCP tool annotations and the `AST_SQUEEZE_DISABLE_SHELL` kill switch.
- `search_symbols`/`search_files` concise and detailed response formats, repo-relative paths, compact payload reduction, and body/file-slice limits.
- File/import FTS retrieval for symbol-less files, natural-language/literal queries, stale update/delete consistency, and bounded snippets.
- `get_file_slice` line/token caps, explicit truncation metadata, workspace containment/path-symlink rejection, range validation, and file-size limits.
- `get_symbol_body` compatibility/validation: matching `symbol_id`+`qualified_name`, conflicts, positive-id errors, `file.py::symbol` hints, ambiguity candidates, and search-hint errors.
- `run_compact_cmd` lean schema, short-output compression bypass, stdout/stderr labeling, exit status, truncation/cap behavior, timeout, and safety kill switch.
- `index_repo` complete-index reuse, skipped-file cache invalidation, stale/incomplete rebuilds, and incremental update correctness.
- Agentic benchmark scoring, prompt parity, quota detection, hierarchical repeated-measures bootstrap intervals, incomplete-pair exclusion, manifests, trace checksums, model-identity limitation capture, overwrite protection, and checkpoint/resume without duplicate runs.
- Installed-wheel skill data, legacy skill installation, and one-command OpenCode installer merging JSON/JSONC safely.
- First-query automatic workspace indexing with explicit `auto_sync=false` opt-out.
- Resolution tier precedence and rejection of cross-module collisions.
- Incremental skip, forced reindex, modified-file replacement, deleted-file purge, empty-file manifest persistence.
- Deleted local module imports remain internal `UNRESOLVED`, not third-party external.
- Schema v1–v4 to v5 migration and forced re-index including file/import FTS tables.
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

Contributions: see [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). Agent/LLM-readable project summary: [llms.txt](llms.txt) and [AGENTS.md](AGENTS.md). MCP registry metadata: [server.json](server.json).
