# Post-v0.2.1 product iteration: 24-run pilot (2026-12-23)

**Classification:** alias-specific exploratory benchmark. Model: `opencode-go/deepseek-v4.1-flash` (base alias; OpenCode does not expose an immutable backend revision/snapshot, request IDs, or thinking settings). Results are alias-pinned, not backend-revision-pinned.

## Verdict

- **Quality: directional improvement, not a confirmed win.** Mean Recall@5 rose **0.5625 → 0.6180 (+0.0556)** across the four targeted multi-gold tasks. Freezegun improved **+0.3333**, Scrapy-Splash **+0.0556**, and Asgiref **+0.1667**; MechanicalSoup regressed **−0.3333** because two treatment runs missed `doc_0054.py`. Hit@1, Hit@5, and MRR@5 were 1.0 for both arms. Cluster bootstrap CI was `[-0.2083, +0.1528]`; hierarchical CI `[-0.2361, +0.1667]`; both cross zero.
- **Cost/efficiency: mixed.** Treatment used **−5.04% fewer total tokens** and **−27.97% less elapsed time**, but **+31.3% more tool calls** and **+1.8% more tool-output tokens**. Baseline token/time variance was large; do not claim a confirmed efficiency win.
- **Adoption:** `investigate_issue` was called in **11/12** treatment runs; `audit_candidates` in **10/12**. One treatment run requested detailed search output.
- **Reliability:** all 24 runs completed, but treatment had **3 recoverable tool errors vs 0 baseline**: ambiguous `qualified_name='__call__'` for `get_symbol_body`, missing `doc_0054.py::_request`, and a missing `doc_0180.py` slice.
- **Product conclusion:** the compact candidate payload, 10-candidate default, balanced instructions, and actionable audit semantics improved multi-gold recall directionally while reducing tokens/time. MechanicalSoup and symbol-less Scrapy/Asgiref chunks remain retrieval gaps, and the sample is too small for a population claim.

## Product changes tested

1. `investigate_issue` defaults to **10 primary candidates** (was 8) and returns compact `other_candidates` pointers containing only `file_path`, `reasons`, and `match_line` (removed `score`/`symbols`), capped at 24 (was 32).
2. `audit_candidates` returns `next_step`. With `selected_files`, normal mode flags unsupported selections and uninspected prioritized candidates; `strict=true` additionally reports every uninspected surfaced candidate and every inspected-but-omitted file. This avoids scolding agents for exploratory reads while keeping exhaustive strict verification.
3. Agent instructions/skill were rebalanced: excerpts count as inspected and should not be re-read, but agents must review additional supported candidates and include all supported files up to five rather than stopping at the primary match.
4. Deterministic offline check on trace-derived queries: primary coverage **25/56 → 29/56**, average `investigate_issue` output ~**4,000 tokens**; full-query four-task coverage maintained at **7/14 primary / 10/14 candidate pool**. Tests: **116 passed**; ruff and `pip check` clean.

## Provenance and artifacts

| Item | Value |
|---|---|
| Harness | `benchmarks/run_agentic_bench.py` — SHA-256 `06a39099b70ea24a4cec33b11399b37610cce1843383282a2cecdfe851a048b8` |
| Skill | `skills/ast-squeeze/SKILL.md` — SHA-256 `5354bc93857def746ee6bd6334ae67b255e5079a170e10a824fb494a30ef1e32` |
| Server | `src/ast_squeeze_mcp/server.py` — SHA-256 `0fa6f034f1385d5f4ea1336c47f3a5c78e0429c3afeedf9da7baff3c29416b52` |
| CLI instructions | `src/ast_squeeze_mcp/cli.py` — SHA-256 `d25b26a996741b3878e4c95960bf35f1e9bd864e74ea07cf160f89f882793acd` |
| Model / client | `opencode-go/deepseek-v4.1-flash`, OpenCode v2.5.1 |
| Tasks / schedule | 4 tasks × 2 arms × 3 repeats = 24; shuffled seed `20261218`; arm order counterbalanced (r0/r2 baseline-first, r1 treatment-first) |
| Execution | 12 parallel per-repeat harness invocations (`--repeats 1`, one task each); same tasks, prompts, model, caps, and deadlines; each invocation has its own manifest/experiment ID, so there is no single combined experiment ID/config SHA |
| Caps | 40M tokens, $0.01, 900 s/run, `--continue-on-errors` |
| Results | `benchmarks/agentic_results_20261223_v023_<task>_r<repeat>.json` (12 files) and matching `.checkpoint.json` files |
| Traces | `benchmarks/agentic_traces_20261223_v023_<task>_r<repeat>/` — 24/24 archive + decompressed hashes verified |
| Runtime / spend | ~8.75 min wall time; 15,077,500 tokens total; $0.00 reported cost |
| Historical integrity | Existing completed benchmark result/checkpoint/report checksums unchanged |

Completeness: 24/24 completed, 0 failures, 0 timeouts, 0 workspace/task-state changes, 24 unique sessions. Spawned sessions were deleted; the main session was preserved.

## Aggregate results

| Metric | Baseline | AST Squeeze iteration | Delta |
|---|---:|---:|---:|
| Hit@1 | 1.0000 | 1.0000 | 0 |
| Hit@5 | 1.0000 | 1.0000 | 0 |
| Recall@5 | 0.5625 | **0.6180** | **+0.0556**; cluster CI `[-0.2083, +0.1528]`, hierarchical `[-0.2361, +0.1667]` |
| MRR@5 | 1.0000 | 1.0000 | 0 |
| Total tokens | 7,733,562 | 7,343,938 | **−5.04%** |
| Tokens/run | 644,463.5 | 611,994.8 | −32,468.7 |
| Tool calls/run | 32.17 | 42.25 | +10.08 (+31.3%) |
| Tool-output tokens/run | 30,671.9 | 31,226.3 | +554.4 (+1.8%) |
| Elapsed s/run | 362.15 | 260.86 | −101.29 s (−27.97%) |

Paired per-repeat recall deltas (treatment − baseline):

- Freezegun-582: `[+0.50, 0.00, +0.50]`
- MechanicalSoup-455: `[-0.50, -0.50, 0.00]`
- Scrapy-Splash-324: `[0.00, +0.1667, 0.00]`
- Asgiref-523: `[0.00, 0.00, +0.50]`

## Per-task results

| Task | Recall B → AST | Tokens total B → AST | Tokens/run B → AST | Elapsed s/run B → AST | Calls/run B → AST |
|---|---:|---:|---:|---:|---:|
| Freezegun-582 | 0.4167 → **0.7500** | 2,744,451 → 1,857,912 | 914,817 → 619,304 | 428.69 → 267.95 | 40.33 → 50.00 |
| MechanicalSoup-455 | 1.0000 → 0.6667 | 894,175 → 1,272,149 | 298,058 → 424,050 | 266.51 → 245.66 | 25.67 → 38.00 |
| Scrapy-Splash-324 | 0.3333 → **0.3889** | 3,123,492 → 3,313,375 | 1,041,164 → 1,104,458 | 420.17 → 356.30 | 49.33 → 62.00 |
| Asgiref-523 | 0.5000 → **0.6667** | 971,444 → 900,502 | 323,815 → 300,167 | 333.23 → 173.51 | 13.33 → 19.00 |

Predicted sets:

- Freezegun baseline: `[0223]`, `[0223, 0224, 0225]`, `[0223]`; treatment: `[0223, 0225, 0224]` ×3.
- MechanicalSoup baseline: `[0054, 0078]` ×3; treatment: `[0078]`, `[0078]`, `[0054, 0078]`.
- Scrapy baseline: always `0062` + `0089` + noise; treatment: `0062` + `0089` + noise, with `0076` added in r1 (recall 0.5).
- Asgiref baseline: `[0016, 0017]`, `[0016]`, `[0016]`; treatment: `[0016]`, `[0016, 0017]`, `[0016, 0015, 0017]`.

## Tool adoption and overhead

Treatment tool mix (`12` runs, `507` total calls, `374,716` tool-output tokens):

| Tool | Calls | Output tokens |
|---|---:|---:|
| `get_file_slice` | 232 | 73,846 |
| `search_files` | 83 | 93,453 |
| `search_symbols` | 26 | 26,981 |
| `investigate_issue` | 11 | 50,682 |
| `audit_candidates` | 10 | 16,065 |
| `get_symbol_body` | 11 | 5,023 |
| `find_callers` | 6 | 8,819 |
| `get_token_savings` | 1 | 54 |
| Non-AST (`read`/`grep`/`glob`/`shell`/`execute`) | 127 | 99,793 |

- `investigate_issue` output averaged ~4,607 tokens/call; `audit_candidates` ~1,607 tokens/call.
- Freezegun treatment selected 3 gold files in all three runs and kept them after audit; the earlier intermediate run had dropped 2 of 3 after noisy audit omission warnings.
- MechanicalSoup treatment missed `doc_0054.py` in r0/r1 because it was not in the primary candidate list (r0 had it only as an `other_candidates` pointer; r1 did not surface it in the top 10 pointers); r2 had it in primary and predicted both gold files.
- One treatment run made no `investigate_issue` call; one requested detailed search output.

## Iteration note

An intermediate 24-run iteration (`benchmarks/agentic_results_20261223_v022_*`) used the compact pointers/default-10 changes but still warned on every inspected-but-omitted file. It scored Recall@5 `0.6042 → 0.5347` and exposed the audit-noise failure mode (agents selected 3 gold files, then dropped 2 after audit warnings). The normal-vs-strict audit split was implemented before the final v023 run above.

## Limitations

- Only 4 tasks, 3 repeats/arm; alias-pinned model; no backend revision/snapshot.
- All Hit@1/Hit@5/MRR metrics are at ceiling; evidence is Recall@5 only.
- Cluster and hierarchical CIs cross zero; do not claim confirmed superiority.
- Parallel per-repeat invocations have separate manifests/experiment IDs; conditions are matched by explicit flags and hashes, not one combined experiment ID.
- MechanicalSoup regression and symbol-less Scrapy/Asgiref chunks remain unsolved; `doc_0064.py` (Freezegun coroutine wrapper) and `doc_0015.py` (Asgiref import chunk) are still hard for lexical retrieval.
- Audit warnings still list many “prioritized” call-graph-related candidates; further narrowing priority semantics is future work.
