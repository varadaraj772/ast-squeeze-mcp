---
layout: default
title: ast-squeeze-mcp
---

# ast-squeeze-mcp

**Local, zero-setup MCP context for coding agents—with a session-level candidate audit. No LSP fleet, daemon, hosted service, embedding API key, or cloud code index required.**

[GitHub repository](https://github.com/varadaraj772/ast-squeeze-mcp) · [README](https://github.com/varadaraj772/ast-squeeze-mcp/blob/main/README.md) · [MCP listing](https://mcprush.com/to/ast-squeeze-mcp?ref=badge) · [Comparisons](https://github.com/varadaraj772/ast-squeeze-mcp/blob/main/docs/ALTERNATIVES.md) · [Product position](https://github.com/varadaraj772/ast-squeeze-mcp/blob/main/PRODUCT.md)

[![AST Squeeze MCP server](https://mcprush.com/badge/ast-squeeze-mcp/card.svg?theme=light)](https://mcprush.com/to/ast-squeeze-mcp?ref=badge)

## What it does

- Tree-sitter + SQLite index for Python, TypeScript/TSX, and JavaScript.
- Auto-indexes on the first query; incremental updates by content hash.
- `investigate_issue` one-call candidate ranking + excerpts + related files, symbol/file/import search with match lines, callers/callees/blast radius, bounded source slices, and compact terminal output.
- **`audit_candidates(selected_files=[...])`** catches files an agent surfaced but never inspected, selected without inspection, or inspected but omitted from the final answer; prioritized `top_uninspected` and optional `strict=true`.
- One-command setup for OpenCode, Claude Code, Codex, and Cursor with optional `--no-shell`.

## Install (v0.2.1 release)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install https://github.com/varadaraj772/ast-squeeze-mcp/releases/download/v0.2.1/ast_squeeze_mcp-0.2.1-py3-none-any.whl
ast-squeeze-mcp install
```

Or clone https://github.com/varadaraj772/ast-squeeze-mcp and `pip install .`. Then run `ast-squeeze-mcp index .` and connect your MCP client to `ast-squeeze-mcp serve`. See the [README](https://github.com/varadaraj772/ast-squeeze-mcp/blob/main/README.md#installation) for OpenCode, Claude Code, Codex, and generic MCP setup. Official MCP Registry name: `io.github.varadaraj772/ast-squeeze-mcp`.

## Best fit

Small-to-medium engineering teams and enterprise platform teams deploying coding agents in fresh checkouts, CI, sandboxes, worktrees, or small/medium workspaces—especially multi-file issue-to-edit localization.

**Not a replacement for** Serena (LSP symbol editing/refactoring), Sourcegraph (enterprise cross-repo search), code-review-graph/codebase-memory-mcp (large-repo persistent graph/review platforms), or Aider's repo map. See [Alternatives](https://github.com/varadaraj772/ast-squeeze-mcp/blob/main/docs/ALTERNATIVES.md) for an honest comparison.

## Core tools

| Tool | Purpose |
|---|---|
| `investigate_issue` | One-call ranked candidates, excerpts, related files |
| `search_symbols` | Indexed symbol names, signatures, docstrings |
| `search_files` | File names, imports, bounded source text including symbol-less chunks + `match_line` |
| `get_symbol_body` / `get_file_slice` | Bounded source slices |
| `find_callers` / `find_callees` / `analyze_blast_radius` | Import-aware graph relationships |
| `audit_candidates` | Session retrieval-funnel audit and final coverage warnings |
| `run_compact_cmd` | Compact executable test/build/log output |

MIT licensed. Source and issues: [github.com/varadaraj772/ast-squeeze-mcp](https://github.com/varadaraj772/ast-squeeze-mcp).
