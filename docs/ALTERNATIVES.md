# Alternatives and when to use something else

`ast-squeeze-mcp` is a narrow tool, not a universal code-intelligence platform. Use this page to decide whether it fits your coding-agent workflow.

## Quick comparison

| Need | Better fit | Why |
|---|---|---|
| Instead of `ast-squeeze-mcp` | Built-in grep/read in your coding agent | Zero setup, always fresh, fine for one-hop lookups in small files or single-file fixes. Add ast-squeeze when you need structural relationships, bounded symbol slices, or multi-file candidate coverage. |
| LSP symbol retrieval/editing/refactoring/diagnostics across many languages | [Serena](https://github.com/oraios/serena) | Serena drives language servers (and an optional JetBrains backend) for symbol-level editing/refactoring across 40+ languages. It requires `uv` plus language-server dependencies and per-project state; ast-squeeze intentionally does not replace it. |
| Enterprise cross-repo search, Deep Search, history, RBAC | [Sourcegraph MCP](https://sourcegraph.com/docs/api/mcp) | Sourcegraph connects agents to a Sourcegraph instance for large-scale, cross-repo code search/navigation. It requires an instance/auth and is heavier than a local single-repo MCP server. |
| Local persistent graph for code review/change impact across many languages | [code-review-graph](https://github.com/tirth8205/code-review-graph) | Persistent SQLite graph, explicit `build`, hooks/watch, impact and review workflows, 35+ languages. The project itself notes it is less worthwhile for sub-few-hundred-file repos or one-off tasks. |
| Broad local knowledge graph including docs, infra, containers, 165 languages | [codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp) | Native graph backend, daemon/session coordination, hooks, skills, architecture/CI features. Strong for large, long-lived repositories; heavier than a zero-daemon ephemeral MCP server. |
| Token-budgeted repository summary for Aider | [Aider repo map](https://github.com/Aider-AI/aider/blob/main/aider/website/docs/repomap.md) | Tree-sitter symbol map ranked with graph heuristics and sent as Aider context. It is a context map, not a standalone MCP retrieval/audit server. |

## What ast-squeeze-mcp does differently

1. **Auto-indexed, zero-build local setup:** SQLite + Tree-sitter, no LSP, daemon, embeddings/API key, or hosted index; works in fresh checkouts, CI, sandboxes, and worktrees.
2. **Issue-to-edit multi-file coverage:** `search_symbols` + `search_files` cover symbols and symbol-less chunks (imports, setup/config, glue), with bounded slices and call-graph queries.
3. **Session-level candidate audit:** `audit_candidates(selected_files=[...])` reports surfaced vs inspected vs selected files, catching surfaced-but-uninspected and inspected-but-omitted candidates before an agent answers.
4. **Bounded context by contract:** concise results, repo-relative paths, token-bounded file slices, and compact shell output.

## Current limits

- Python, TypeScript/TSX, and JavaScript only.
- Not an LSP/refactoring/diagnostics engine.
- Not a cross-repo/enterprise search platform.
- Single-repo local server; no built-in daemon, watch mode, SSO/RBAC, or hosted UI.
- Evaluation evidence is currently small and alias-specific; see `PRODUCT.md` and `benchmarks/`.

If your primary need is one of the "Better fit" rows above, use that tool—or combine it with ast-squeeze only where the zero-setup multi-file candidate audit clearly helps.
