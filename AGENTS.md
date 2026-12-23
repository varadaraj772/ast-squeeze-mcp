# AGENTS.md

## Project summary

`ast-squeeze-mcp` is an MIT-licensed local MCP server for coding agents: a zero-setup Tree-sitter/SQLite AST, import, and file-search index with call-graph queries, bounded source slices, compact shell output, and a session-level candidate audit for multi-file issue-to-edit localization.

## Audience and positioning

- Built for small-to-medium engineering teams and enterprise platform teams using coding agents in fresh checkouts, CI, sandboxes, worktrees, or small/medium workspaces.
- Differentiators: no LSP fleet, daemon, hosted service, embedding API key, or cloud index; auto-index on first query; `investigate_issue` gives one-call ranked candidates/excerpts/related files; `audit_candidates` catches surfaced-but-uninspected and inspected-but-omitted files with prioritized `top_uninspected` and optional strict mode.
- Current language support: Python, TypeScript/TSX, JavaScript.
- Do not reposition it as an LSP/refactoring replacement (Serena), enterprise cross-repo search (Sourcegraph), or 35–165 language graph platform (code-review-graph/codebase-memory-mcp). See `PRODUCT.md` and `docs/ALTERNATIVES.md`.
- No monetization/pricing content in this repo.

## Architecture

- `src/ast_squeeze_mcp/indexer.py` — Tree-sitter symbol/import/call extraction, incremental SHA-256 updates.
- `src/ast_squeeze_mcp/db.py` — SQLite schema, FTS5, linker, file search, compression telemetry.
- `src/ast_squeeze_mcp/server.py` — MCP v2 server/tool definitions, annotations, candidate audit tracker.
- `src/ast_squeeze_mcp/cli.py` — CLI, OpenCode install/config, compact `AGENT_INSTRUCTIONS`.
- `src/ast_squeeze_mcp/compressor.py` / `memory.py` — deterministic compression + resource guards.
- `skills/ast-squeeze/SKILL.md` — full agent workflow guidance.
- `benchmarks/` — benchmark harnesses and evidence (results are observational; do not overclaim significance).

## Development commands

```bash
.venv/bin/ruff check src benchmarks tests
.venv/bin/pytest -q
.venv/bin/pip check
.venv/bin/ast-squeeze-mcp --version
```

## Conventions

- Keep everything local-first: no hidden network calls, telemetry, or required external services/API keys.
- Keep search/slice outputs repo-relative and bounded; add tests for new tool contracts and errors.
- Keep `AGENT_INSTRUCTIONS`, `skills/ast-squeeze/SKILL.md`, server instructions, and README tool tables consistent.
- Preserve MCP tool annotations: only truly read-only tools get `readOnlyHint=True`; query tools default to `auto_sync=true` and may write the index.
- Prefer concise, actionable docs with honest limits. Use `llms.txt` and `docs/ALTERNATIVES.md` for agent/team discovery.
