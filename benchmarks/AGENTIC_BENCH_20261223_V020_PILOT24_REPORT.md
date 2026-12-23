# Targeted 24-run v0.2.0 product pilot (2026-12-23)

**Classification:** alias-specific exploratory benchmark. Model: `opencode-go/deepseek-v4.1-flash` (base alias; OpenCode does not expose an immutable backend revision/snapshot, request IDs, or thinking settings). Results are alias-pinned, not backend-revision-pinned.

## Verdict

- **Quality: directional improvement, not a clean win.** Mean Recall@5 rose **0.4792 → 0.5625 (+0.0833)** across the four targeted multi-gold tasks. Both Freezegun and MechanicalSoup improved by +0.1667 task recall; Scrapy-Splash and Asgiref were unchanged. The harness cluster CI was `[0.0000, +0.1667]`; hierarchical CI `[0.0000, +0.2500]`. Hit@1, Hit@5, and MRR@5 were 1.0 for both arms; no single-gold regression.
- **Cost/efficiency: mixed/regressed.** Treatment used **+16.05% more tokens**, **+41.43% more tool calls**, and **+28.19% more tool-output tokens**, despite **29.50% lower elapsed time** (hierarchical CI crosses zero). The extra token/tool cost came mainly from MechanicalSoup and Scrapy runs.
- **Adoption:** `investigate_issue` was called in 10/12 treatment runs; `audit_candidates` in 9/12. One treatment run (Scrapy r1) made zero AST-squeeze calls.
- **Reliability:** all 24 runs completed, but treatment had 6 recoverable tool errors vs 3 baseline, including one `strict=true` audit call that returned a tool error instead of warnings. That strict-audit behavior was fixed immediately after the run to return structured `warnings` + `strict_failed=true`.
- **Product conclusion:** v0.2.0 improves multi-file recall directionally but does not yet establish a product-level efficiency advantage; token/tool overhead must be reduced and Scrapy/Asgiref retrieval remain unsolved.

## Provenance and artifacts

| Item | Value |
|---|---|
| Experiment ID | `56c08649c912c8e3d346bda08570d731520895e63984191136823a699561da46` |
| Config SHA-256 | `e8878321d8b070af513e7885fc221122f96c2a0ba6a029feeac7b4a2a0b1d7d5` |
| Suite SHA-256 | `f8c358dd3ecd6c6ef4d765394516f54d58086681b72c81c45ae28db57d4f6c8a` |
| Harness script SHA-256 | `06a39099b70ea24a4cec33b11399b37610cce1843383282a2cecdfe851a048b8` |
| Skill SHA-256 | `ff03616276fc2f9992a7b8639f3bd1b1aac5c6a431d2554a7b990ef0f59319f2` |
| Agent instructions SHA-256 | `4c92a6218e0838781a94f1c06d0a709730f9b5b32d5fa1a1bbf99925284084bd` |
| Model | `opencode-go/deepseek-v4.1-flash`, OpenCode v2.5.1 |
| Tasks / schedule | 4 tasks × 2 arms × 3 repeats = 24; shuffled seed `20261218`; counterbalanced |
| Caps | 40M tokens, $0.01, 900 s/run, `--continue-on-errors` |
| Results | `benchmarks/agentic_results_20261223_multigold_pilot24_v020.json` — SHA-256 `cba5cfa0b6e3a75a8c5e8ddb9db51308fbfdbfbbd0f88956cc51dc59cbe1b372` |
| Checkpoint | `benchmarks/agentic_results_20261223_multigold_pilot24_v020.checkpoint.json` — SHA-256 `185c7a3454b7181a09bb0f24f45d9d6a801e44a373501d82756db1b31240ed78` |
| Traces | `benchmarks/agentic_traces_20261223_multigold_pilot24_v020/` — 24/24 archive + decompressed hashes verified |
| Runtime / spend | 82.05 min; 15,201,127 tokens; $0.00 reported cost |
| Historical integrity | Existing completed benchmark result/checkpoint/report checksums unchanged |

Completeness: 24/24 completed, 0 failures, 0 timeouts, 0 nonzero return codes, 0 workspace/task-state changes, checkpoint identical to results, 24 unique sessions. Historical artifacts untouched.

## Aggregate results

| Metric | Baseline | AST Squeeze v0.2.0 | Delta / CI |
|---|---:|---:|---|
| Hit@1 | 1.0000 | 1.0000 | 0 |
| Hit@5 | 1.0000 | 1.0000 | 0 |
| Recall@5 | 0.4792 | **0.5625** | **+0.0833**; cluster `[0, +0.1667]`, hierarchical `[0, +0.25]` |
| MRR@5 | 1.0000 | 1.0000 | 0 |
| Total tokens | 7,036,084 | 8,165,043 | **+16.05%**; geomean ratio 1.058 (CI `[0.862, 1.281]`; hierarchical `[0.583, 2.415]`) |
| Tool calls/run | 26.75 | 37.83 | +11.08 (+41.43%; hierarchical CI `[-5.25, +23.50]`) |
| Tool-output tokens/run | 27,986.2 | 35,875.3 | +7,889.1 (+28.19%; hierarchical CI `[-5,131.5, +22,424.3]`) |
| Elapsed s/run | 239.98 | 169.18 | −70.80 s (−29.50%; hierarchical CI `[-359.0, +204.8]`) |

Paired per-repeat recall deltas:

- Freezegun-582: `[0.00, 0.00, +0.50]`
- MechanicalSoup-455: `[+0.50, 0.00, 0.00]`
- Scrapy-Splash-324: `[0.00, 0.00, 0.00]`
- Asgiref-523: `[0.00, 0.00, 0.00]`

## Per-task results

| Task | Recall B → AST | Tokens total B → AST | Tokens/run B → AST | Elapsed s/run B → AST | Calls/run B → AST |
|---|---:|---:|---:|---:|---:|
| Freezegun-582 | 0.2500 → 0.4167 | 888,722 → 679,330 | 296,241 → 226,443 | 85.57 → 54.19 | 15.67 → 22.33 |
| MechanicalSoup-455 | 0.8333 → **1.0000** | 1,814,046 → 2,409,922 | 604,682 → 803,307 | 122.42 → 332.80 | 31.33 → 43.00 |
| Scrapy-Splash-324 | 0.3333 → 0.3333 | 3,168,142 → 3,914,374 | 1,056,047 → 1,304,791 | 276.22 → 187.41 | 40.67 → 60.33 |
| Asgiref-523 | 0.5000 → 0.5000 | 1,165,174 → 1,161,417 | 388,391 → 387,139 | 475.73 → 102.33 | 19.33 → 25.67 |

Predicted sets:

- Freezegun baseline: `[0223]`, `[0223]`, `[0223]`; treatment: `[0223]`, `[0223]`, `[0223, 0225, 0224]`.
- MechanicalSoup baseline: `[0078]`, `[0078, 0054]`, `[0078, 0054]`; treatment: `[0054, 0078]` ×3.
- Scrapy baseline and treatment both always include `0062` + `0089` plus noise; no symbol-less gold files.
- Asgiref baseline `[0016]` ×3; treatment `[0016]`, `[0016, 0017]`, `[0016]`.

## Tool adoption and overhead

Treatment tool mix (`12` runs, `454` total calls, `430,504` tool-output tokens):

| Tool | Calls | Runs used | Output tokens |
|---|---:|---:|---:|
| `get_file_slice` | 131 | 11/12 | 41,683 |
| `search_files` | 43 | 10/12 | 58,398 |
| `search_symbols` | 18 | 9/12 | 30,494 |
| `find_callers` | 10 | 7/12 | 7,484 |
| `investigate_issue` | 10 | 10/12 | 49,753 |
| `audit_candidates` | 9 | 9/12 | 12,540 |
| `find_callees` | 1 | 1/12 | 899 |
| `analyze_blast_radius` | 1 | 1/12 | 1,064 |
| `get_symbol_body` | 16 | 6/12 | 8,023 |
| Non-AST (`read`/`glob`/`grep`/`shell`/`execute`) | 215 | — | 220,166 |

- `investigate_issue` output averaged ~4,975 tokens/call; `audit_candidates` ~1,393 tokens/call.
- `strict=true` was attempted in one run and returned a tool error because warnings existed; fixed after the run to return warnings with `strict_failed=true` instead of hiding them in an error.
- Treatment had 6 recoverable tool errors vs 3 baseline; baseline errors were built-in `read` errors, treatment errors included one strict audit error plus two AST tool errors and three built-in read errors.

## Offline deterministic check (no model calls)

On the same four corpora, the fixed `investigate_issue` returned:

- **Primary excerpts:** 7/14 gold files (Freezegun 3/4, MechanicalSoup 1/2, Scrapy 2/6, Asgiref 1/2).
- **Including `other_candidates` shortlist:** 10/14 gold files (Freezegun 3/4, MechanicalSoup 2/2, Scrapy 4/6, Asgiref 1/2).
- Remaining unreachable: Freezegun `doc_0064`, Scrapy `doc_0075`/`doc_0078`, Asgiref `doc_0015`.
- Per-call latency across the four ~179–232-file corpora: ~0.04–0.14 s; output ~4.6–5.7k tokens depending task.

## Limitations

- Only 4 tasks, 3 repeats/arm; alias-pinned model; no backend revision/snapshot.
- All Hit@1/Hit@5/MRR metrics are at ceiling; evidence is Recall@5 only.
- Harness CIs for recall touch zero and efficiency CIs cross zero; do not claim confirmed superiority.
- `investigate_issue` candidate decomposition improves candidate coverage but its primary top-8 ranking still misses some symbol-less files; the compact `other_candidates` shortlist adds ~2.5–3k tokens.
- Live model behavior (tool selection, repeated reading, shell usage) contributes more overhead than tool latency alone; non-AST calls remain substantial.
