---
name: ast-squeeze
description: Use for structural code navigation and issue-to-edit localization: find symbol definitions, locate files to change for an issue or feature request, trace callers or callees, resolve ambiguous names, check change impact and blast radius, or search a large codebase without reading full files. For short exact literal lookups in small files, built-in grep is cheaper.
---

# ast-squeeze

Use this skill when you need to understand unfamiliar code, trace a call chain across files, or estimate the impact of a change. Do not invoke it only to search one literal string in a small workspace.

## Preconditions

1. Confirm the MCP server `ast-squeeze` is connected.
2. The first query with `auto_sync=true` initializes the workspace automatically. To index explicitly or re-index:

```text
index_repo(repo_path=".", force=false, min_free_ram_mb=512)
```

Indexing is incremental. Query tools auto-sync changed files when `auto_sync=true`.

## Route by task

- Short literal query, exact string, small file set, or an obvious single file: use OpenCode built-in `grep`, `glob`, or `read` directly. Do not call `search_symbols` just to confirm one literal hit.
- Symbol definition, ambiguous name, cross-file callers or callees, import-aware navigation, or blast radius: use ast-squeeze.
- Long test, build, or log output: use `run_compact_cmd`; do not use it for `ls`, `find`, or `cat` as a search substitute.

## Workflow

Follow this order and stop when you have enough evidence.

### 1. Find the symbol

```text
search_symbols(query="billing validate token", kind=null, limit=10, mode="lexical")
```

- Query tools default to `response_format="concise"`, which returns essential fields. Request `"detailed"` only if you need scores, snippets, or rank metadata.
- Use at most two targeted `search_symbols` queries. Do not keep rephrasing the same query. If results are weak, inspect one candidate or fall back to built-in grep.
- For issue-to-edit tasks that may touch multiple files, do not stop at the first match: after finding one relevant symbol, make one targeted follow-up query for related symbols or terms and include every distinct relevant file you can justify, up to five.
- Start with `mode="lexical"`. Use `mode="hybrid"` only when lexical misses semantic matches and the optional `fastembed` extra is installed.
- Prefer exact names or qualified names in later calls: `BillingService.validate`.

### 2. Measure the graph around it

```text
analyze_blast_radius(symbol_name="BillingService.validate", max_depth=3)
```

Read the verdict first:

| Verdict | Meaning |
| --- | --- |
| `SAFE` | At most 2 transitive callers. |
| `CAUTION` | 3 to 10 callers, or a wide graph in fewer than 3 files. |
| `UNSAFE` | More than 10 callers across at least 3 files. |
| `NOT_FOUND` | No indexed symbol matched. |

Use `find_callers` and `find_callees` for one-hop questions:

```text
find_callers(symbol_name="validate", limit=20)
find_callees(symbol_name="BillingService.validate", limit=20)
```

Trust `resolution_tier`:

- `SAME_CLASS_OR_FILE`: highest precision.
- `EXACT_IMPORT`: resolved through an import or alias.
- `NAME_FALLBACK`: ambiguous name-only match; inspect before editing.
- `UNRESOLVED`: no symbol was linked; do not treat it as a confirmed call.

### 3. Read only the needed body

```text
get_symbol_body(qualified_name="BillingService.validate", context_lines=2, max_lines=160)
```

Use a `symbol_id` from a graph result when names collide. `max_lines` defaults to 160 and is capped at 800; request more only if the response is `truncated=true` and the full body is needed.

### 4. Compress terminal evidence

```text
run_compact_cmd(command="pytest -q tests/test_billing.py", cwd=".", timeout_sec=60, max_tokens=1200)
```

This strips ANSI, collapses repeated frames and logs, preserves error heads/tails, and returns a token-bounded transcript. Check `compression.saved_pct` and `exit_code`.

## Rules

- Do not read full files to find a definition. Use `get_symbol_body`.
- Do not run a repository-wide grep before checking whether a structural query fits. For simple literal lookups, built-in grep is appropriate.
- Do not call ast-squeeze for a single short lookup under about eight words with no identifier, file path, caller question, or cross-file relation. Use built-in grep/glob/read; switch to ast-squeeze only after grep shows the problem is structural or ambiguous.
- Do not trust `NAME_FALLBACK` as proof of a call edge without checking the body.
- If `stale=true`, the graph changed during the query. Re-run with `auto_sync=true`.
- If `fallback_reason` is set on a hybrid search, the result came from lexical mode.
- Keep `max_tokens` between 400 and 2000 for normal agent context.
- Treat `run_compact_cmd` as shell access to the local workspace.

## Minimal example

```text
search_symbols(query="invoice total retry", limit=5)
analyze_blast_radius(symbol_name="recompute_invoice_total", max_depth=4)
get_symbol_body(qualified_name="InvoiceService.recompute_invoice_total")
run_compact_cmd(command="pytest -q tests/test_invoice.py", max_tokens=1000)
```
