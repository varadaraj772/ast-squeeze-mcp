---
name: ast-squeeze
description: Use for structural code navigation and issue-to-edit localization: find symbol definitions, locate files to change for an issue or feature request, trace callers or callees, resolve ambiguous names, check change impact and blast radius, or search a large codebase without reading full files. For short exact literal lookups in small files, built-in grep is cheaper.
---

# ast-squeeze

Use this skill when you need to understand unfamiliar code, trace a call chain across files, or estimate the impact of a change. Do not invoke it only to search one literal string in a small workspace.

## Preconditions

1. Confirm the MCP server `ast-squeeze` is connected.
2. Query tools with `auto_sync=true` (the default) initialize and refresh the workspace automatically. Do not call `index_repo` by default; call it only for an explicit pre-index or retry after an indexing error:

```text
index_repo(repo_path=".", force=false, min_free_ram_mb=512)
```

If an index is already complete and the workspace manifest is unchanged, `index_repo` reuses it without rebuilding. Query tools auto-sync changed files.

The compact project routing instructions are usually already loaded. Do not reload this full skill unless you need a detailed workflow reference. Call the ast-squeeze tools directly; do not use `search()` or another discovery tool to find them.

## Route by task

- Short literal query, exact string, small file set, or an obvious single file: use OpenCode built-in `grep`, `glob`, or `read` directly. Do not call `search_symbols` just to confirm one literal hit.
- Symbol definition, ambiguous name, cross-file callers or callees, import-aware navigation, or blast radius: use ast-squeeze.
- Long test, build, or log output: use `run_compact_cmd`; do not use shell or `run_compact_cmd` for `sed`/`cat`, `ls`, `find`, or code search. Use shell when a command genuinely needs execution or AST tools cannot answer.

## Workflow

Follow this order and stop when you have enough evidence.

### 1. Investigate the issue and find the symbol

For issue-to-edit localization, start with the high-level bounded investigation:

```text
investigate_issue(query="billing validate token retry", limit=10, excerpt_lines=30, max_tokens=1200)
```

It decomposes the issue into high-signal queries, merges `search_files` and `search_symbols` candidates, expands caller/callee files, returns source excerpts for top candidates plus compact `other_candidates` pointers, and records inspected/surfaced state for `audit_candidates`. Treat non-empty excerpts as already inspected—do not re-read the same files with `read`/`sed` or another slice unless missing/truncated or needing a different range. Review `other_candidates` for additional supported files, but do not exhaustively read low-signal surfaced paths. Prefer AST/file tools over built-in grep/read/glob and keep total exploration bounded: inspect the primary candidates plus at most 3 strong `other_candidates` (about 12 distinct files total); do not scan files sequentially or explore unrelated chunks. When multiple files may be involved, include all supported candidates up to five—do not stop at the first or primary match. After `audit_candidates` returns `final_files`, finalize with those files and do not keep calling tools. If any tool response includes `session_hint` saying the exploration budget is reached, stop exploring and finalize with audited candidates.

For targeted follow-up:

```text
search_symbols(query="billing validate token", kind=null, limit=10, mode="lexical")
```

- Query tools default to `response_format="concise"`, which returns essential fields and repo-relative paths. Request `"detailed"` only if you need scores, snippets, or rank metadata.
- `search_symbols` searches indexed symbol names/qualified names/signatures/docstrings and bounded symbol context, not arbitrary file text. Use targeted queries rather than repeated speculative reformulations. There is no fixed query cap: run additional targeted queries when each has a clear purpose, but do not issue more than two near-duplicate searches for the same concept. Once the same concept keeps being searched, inspect the strongest candidates already returned or switch from unproductive name-guessing to `search_files` or graph tools.
- Use `search_files` for file names, imports, and bounded source text, especially files with no symbols (import-only files, setup/config chunks, glue). Natural-language and literal queries are supported; paths are repo-relative. Results include bounded snippets: treat every top result whose snippet matches the issue as a candidate, not only rank 1. Inspect plausible hits (especially version conditionals, imports, setup/config, and wrapper/helper code) with `get_file_slice`/`get_symbol_body` before issuing another search; never keep issuing near-duplicate searches while a plausible hit is still uninspected.
- Start with `mode="lexical"` for symbol queries. Use `mode="hybrid"` only when lexical misses semantic matches and the optional `fastembed` extra is installed.
- For issue-to-edit tasks that may touch multiple files, do not stop at the first match: check related symbols, sibling handlers/variants, callers/callees, and direct imports/reexports, then include every distinct file whose relevance is supported, up to five. For bugs in a shared helper called by multiple wrappers, decorators, or handlers, follow callers and include every wrapper/handler in a separate file that calls the helper with the same problematic pattern; do not stop at only the deepest helper or the first wrapper.

### 2. Measure the graph around it

```text
find_callers(symbol_name="BillingService.validate", limit=20)
find_callees(symbol_name="BillingService.validate", limit=20)
analyze_blast_radius(symbol_name="BillingService.validate", max_depth=3)
```

Read the verdict first:

| Verdict | Meaning |
| --- | --- |
| `SAFE` | At most 2 transitive callers. |
| `CAUTION` | 3 to 10 callers, or a wide graph in fewer than 3 files. |
| `UNSAFE` | More than 10 callers across at least 3 files. |
| `NOT_FOUND` | No indexed symbol matched. |

Trust `resolution_tier`:

- `SAME_CLASS_OR_FILE`: highest precision.
- `EXACT_IMPORT`: resolved through an import or alias.
- `NAME_FALLBACK`: ambiguous name-only match; inspect before editing.
- `UNRESOLVED`: no symbol was linked; do not treat it as a confirmed call.

### 3. Read only the needed body

```text
get_symbol_body(qualified_name="BillingService.validate", context_lines=2, max_lines=160)
get_file_slice(file_path="path/to/file.py", start_line=1, end_line=80)
```

Use a `symbol_id` from a graph result when names collide. Do not pass both `symbol_id` and `qualified_name` unless they refer to the same symbol; a `file.py::symbol` hint is accepted when needed. Use `get_symbol_body` instead of `sed`, `cat`, or full-file reads for definitions. `max_lines` defaults to 160 and is capped at 800; request more only if `truncated=true`. Use `get_file_slice` for bounded ranges, symbol-less chunks, or import-only files; it enforces workspace-root containment, line/token caps, and reports truncation explicitly.

### 4. Audit candidates before final answer

For multi-file issues, enumerate every distinct file whose symbols or contents were retrieved/inspected and every file from graph results. Inspect `top_uninspected` and plausible uninspected candidates first, verify each independently supports the issue, follow callers/callees and sibling handlers/variants where relevant, account for strong candidates, and include every supported file up to five. Call `audit_candidates(selected_files=[...])` once near the end and resolve its warnings: review `top_uninspected`/plausible candidates and include inspected files on the failing path that support the issue; drop unsupported selections instead of reading every low-signal surfaced path. Use `audit_candidates(selected_files=[...], strict=true)` only for an exhaustive final verification after resolving warnings. Use the audit's `final_files` as your final JSON files list (plus any supported `review_omitted` files); do not silently drop audited selections, and finalize immediately without more tool calls after audit. An inspected file on the failing path must be included unless it is clearly unrelated or a false positive. Do not omit a relevant file merely because another appears primary, and do not include files without evidence.

### 5. Compress terminal evidence

```text
run_compact_cmd(command="pytest -q tests/test_billing.py", cwd=".", timeout_sec=60, max_tokens=1200)
```

Use only for executable commands, tests, builds, and logs. This strips ANSI, collapses repeated frames and logs, keeps stdout and stderr labeled, preserves error heads/tails, and returns a token-bounded transcript. Check `truncated`, `timed_out`, and `exit_code`. Do not use it for source reading or file listing; use the AST body/slice tools.

## Rules

- Do not read full files to find a definition. Use `get_symbol_body`/`get_file_slice`.
- Do not run a repository-wide grep before checking whether a structural/file query fits. For simple literal regex lookups, built-in grep is appropriate.
- Do not call ast-squeeze for a single short lookup under about eight words with no identifier, file path, caller question, or cross-file relation. Use built-in grep/glob/read; switch to ast-squeeze only after grep shows the problem is structural or ambiguous.
- Do not trust `NAME_FALLBACK` as proof of a call edge without checking the body.
- If `stale=true`, the graph changed during the query. Re-run with `auto_sync=true`.
- If `fallback_reason` is set on a hybrid search, the result came from lexical mode.
- Keep `max_tokens` between 400 and 2000 for normal agent context.
- Treat `run_compact_cmd` as shell access to the local workspace; safety checks and `AST_SQUEEZE_DISABLE_SHELL` still apply.
- Keep shell available for tests, builds, git/tooling, or commands that genuinely need execution; do not shell out for source reads, file listings, or relationship tracing.

## Minimal example

```text
investigate_issue(query="invoice total retry configuration", limit=10)
search_symbols(query="invoice total retry", limit=5)
search_files(query="install_requires setup retry configuration")
find_callers(symbol_name="InvoiceService.recompute_invoice_total")
analyze_blast_radius(symbol_name="recompute_invoice_total", max_depth=4)
get_symbol_body(qualified_name="InvoiceService.recompute_invoice_total")
get_file_slice(file_path="setup.py", start_line=1, end_line=80)
run_compact_cmd(command="pytest -q tests/test_invoice.py", max_tokens=1000)
```
