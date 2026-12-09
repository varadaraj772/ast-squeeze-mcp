---
name: ast-squeeze
description: Use ast-squeeze-mcp for token-minimal code navigation: search symbols, check blast radius and verdict, then read only the relevant symbol body. Prefer this over full-file reads or repository-wide grep.
---

# ast-squeeze

Use this skill when you need to understand unfamiliar code, trace a bug across files, or estimate the impact of a change.

## Preconditions

1. Confirm the MCP server `ast-squeeze` is connected.
2. Index the workspace once:

```text
index_repo(repo_path=".", force=false, min_free_ram_mb=512)
```

Indexing is incremental. Query tools can auto-sync changed files when `auto_sync=true` (the default).

## Token-minimal workflow

Follow this order. Stop as soon as you have enough evidence.

### 1. Find the symbol

```text
search_symbols(query="billing validate token", kind=null, limit=10, mode="lexical")
```

- Start with `mode="lexical"`. It is local, deterministic, and needs no model download.
- Use `mode="hybrid"` only when lexical misses semantic matches and the optional `fastembed` extra is installed.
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
get_symbol_body(qualified_name="BillingService.validate", context_lines=2)
```

Use a `symbol_id` from a graph result when names collide. The response is capped at 800 lines and 2 MiB.

### 4. Compress terminal evidence

```text
run_compact_cmd(command="pytest -q tests/test_billing.py", cwd=".", timeout_sec=60, max_tokens=1200)
```

This strips ANSI, collapses repeated frames and logs, preserves error heads/tails, and returns a token-bounded transcript. Check `compression.saved_pct` and `exit_code`.

## Rules

- Do not read full files to find a definition. Use `get_symbol_body`.
- Do not run repository-wide `grep` first. Search the symbol index.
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
