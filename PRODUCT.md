# Product position: team-ready context + candidate audit for coding agents

## One-line pitch

**Open-source, self-hosted local context and candidate coverage auditing for coding agents—no LSP fleet, daemon, or external code index required—for small-to-medium engineering teams and enterprise platform teams working across repos, CI, and sandboxes.**

## Target users (teams first)

**Primary teams:** engineering-platform, developer-productivity, and AI-tooling teams at small-to-medium companies and enterprises rolling out coding agents (OpenCode, Claude Code, Codex, CI agents, internal agents).

**Primary users:** developers and agent-platform engineers who need code-context retrieval to be:

- private and local/self-hosted by default, with no API key or cloud index dependency,
- reproducible across fresh checkouts, CI jobs, sandboxes, eval harnesses, and developer machines,
- easy to deploy without installing and maintaining a language-server fleet per repo,
- measurable in quality and context/token cost,
- auditable: which files were surfaced, inspected, and finally selected for an agent answer.

**Individual developers:** can use the MIT-licensed OSS core, but adoption and design should prioritize team workflows and team-scale deployment—not individual convenience alone.

**Secondary use case:** agent-platform and evaluation/CI teams that need a deterministic, offline context server for ephemeral workers and trace-level candidate-coverage checks.

## The gap compared with existing tools

The market is crowded, but existing tools optimize for different workflows:

| Alternative | Strength | Gap we can target |
|---|---|---|
| [Sourcegraph MCP](https://sourcegraph.com/docs/api/mcp) | Enterprise cross-repo search, Deep Search, Code Finder, RBAC | Requires a Sourcegraph instance and enterprise deployment; heavy for local/ephemeral repos and teams that only need private local agent context |
| [Serena](https://github.com/oraios/serena) | Deep LSP symbol navigation/editing/refactoring across 40+ languages | Requires `uv`, language servers and per-language dependencies; startup/state/worktree overhead; issue tracker shows startup hangs/timeouts and duplicate-instance costs |
| [code-review-graph](https://github.com/tirth8205/code-review-graph) | Local persistent SQLite graph, impact/review workflow, hooks/watch, MCP | Requires explicit build and hooks; FAQ says it is not worthwhile for repos under a few hundred files or one-off tasks; review/impact-oriented, not issue-to-edit candidate coverage |
| [codebase-memory-mcp](https://github.com/DeusData/codebase-memory-mcp) | Native local graph, 165 languages, semantic/BM25 search, docs/infra, 17 tools, daemon, hooks/skills | Large product surface (installer, daemon coordination, hooks, coverage machinery); overkill for one-shot/ephemeral agent sandboxes |
| [Aider repo map](https://github.com/Aider-AI/aider/blob/main/aider/website/docs/repomap.md) | Token-budgeted symbol map with graph ranking | Context map for Aider rather than a standalone MCP search/retrieval/audit server |
| Built-in grep/read | Zero setup, fresh, good for one-hop lookups | No structural relationships; agent often skips candidate inspection or drops multi-file siblings; tool-use quality varies |

## Where ast-squeeze-mcp should differentiate

1. **Zero-build, zero-daemon, zero-external-service setup.**
   Auto-index on the first query, one local Python process, SQLite only, no LSP, no embeddings/API keys, no hooks or persistent daemon. Explicit `install` configures OpenCode.

2. **Issue-to-edit multi-file coverage, not just code search.**
   Optimize for “which files must change for this issue?” including sibling wrappers/handlers, imports, setup/config, and symbol-less chunks. Do not compete on refactoring, diagnostics, infrastructure graphs, or 100+ language coverage.

3. **Candidate-funnel audit as a first-class tool.**
   `audit_candidates(selected_files=[...])` records files surfaced by search/call-graph tools, files inspected via `get_symbol_body`/`get_file_slice`, and warns about:

   - surfaced candidates never inspected,
   - selected files not inspected through the server,
   - inspected files omitted from the planned final answer.

   This directly targets observed agent failures: skipping a surfaced candidate and dropping already-inspected sibling files. It is also useful for team-level agent evaluation and troubleshooting: teams can compare retrieved/inspected/selected behavior across models, prompts, and agent configurations.

4. **Bounded context by contract.**
   Concise search results, repo-relative paths, token-bounded file slices and compact terminal output; no unbounded file dumps. Useful where teams need predictable per-agent context and CI/sandbox reproducibility.

## Team/enterprise deployment requirements (not all built yet)

A credible team deployment eventually needs:

- deterministic single-command/container deployment into CI/sandboxes and developer machines (no hosted service required),
- exportable candidate-audit/run reporting with source/privacy controls (no source content or secrets in telemetry),
- org-level config profiles for retrieval budget, tool allowlists, and agent instructions,
- integration with agent harnesses/eval pipelines and CI,
- for larger enterprises: SSO/RBAC/audit-log retention and security review artifacts.

Do not claim enterprise readiness until those gaps are actually built and validated with design partners.

## What not to build

- A general-purpose 40–165 language code-intelligence platform.
- LSP symbol editing/refactoring/diagnostics.
- Full enterprise cross-repo search/monitoring (Sourcegraph’s core).
- A persistent daemon/watcher/hook platform like codebase-memory-mcp.
- More model benchmarks before a head-to-head product comparison with existing tools.

## Evidence from existing traces (no new model calls)

Retrospective trace replay of the completed 24-run treatment arm (12 runs, 42 gold-run observations) shows the candidate audit would have flagged **12 of 22 missed gold observations (54.5%)**:

- **8 inspected-but-omitted** gold observations (all in Freezegun sibling wrappers and one Asgiref import chunk),
- **4 surfaced-but-uninspected** gold observations (Scrapy `doc_0076`/`doc_0077`),
- **10 never-surfaced** observations remain a retrieval/indexing gap (mostly Scrapy `doc_0075`/`doc_0078` and Asgiref `doc_0015`).

This turns the new `audit_candidates` tool from a generic idea into a directly testable fix for more than half of the observed treatment failures.

## Validation plan and kill criteria

Before further feature expansion:

1. Head-to-head comparison on real repositories/tasks against at least one of:
   - built-in grep/read,
   - `code-review-graph` (local graph baseline),
   - optionally Serena or codebase-memory-mcp.
2. Measure cold start/index time, install/dependency footprint, multi-file issue-to-edit recall, token/tool cost, candidate-audit catch rate, and repeatability across fresh CI/sandbox workspaces.
3. Validate with **team users**: engineering-platform/dev-productivity teams at SMB/enterprise companies, plus 2–3 design partners running coding agents in CI/sandboxes. Ask what they use today, rollout/security constraints, and whether candidate-audit/run reporting solves a real quality or governance problem.

**Kill criterion:** if ast-squeeze-mcp does not match or beat built-in tools on localization quality while offering a clear deployment/cost/audit advantage over an existing local graph or enterprise tool, stop treating it as a standalone product. Keep the useful candidate-audit idea only as an internal utility or contribute it to an existing tool.
