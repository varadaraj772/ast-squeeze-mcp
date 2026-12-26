# Final efficiency+quality pilot: 24 runs (v028, 2026-12-23)

**Classification:** alias-specific exploratory benchmark. Model `opencode-go/deepseek-v4.1-flash` (base alias; no immutable backend revision/snapshot).

## Verdict

**Decisive quality and efficiency win on this 24-run pilot.**

- **Recall@5:** mean task Recall@5 **0.5208 → 0.6458 (+0.1250)**.
  - Freezegun-582: **0.4167 → 0.7500** (treatment 0.75 in all 3 runs)
  - MechanicalSoup-455: **0.8333 → 1.0000** (treatment perfect 3/3)
  - Scrapy-Splash-324: 0.3333 → 0.3333
  - Asgiref-523: 0.5000 → 0.5000
- **Tokens:** **7,069,735 → 5,022,916 (−28.95%)**.
- **Tool calls/run:** **29.25 → 29.58 (+1.1%)**.
- **Tool-output tokens/run:** **27,110.6 → 23,781.0 (−12.3%)**.
- **Elapsed time/run:** **219.69 → 93.66s (−57.4%)**; median 187.25 → 82.94s.
- **Reliability:** treatment **0 timeouts, 0 tool errors**; baseline had 1 timeout and 2 tool errors.
- **Limitations:** 4 tasks × 3 repeats, alias-pinned model; Scrapy/Asgiref symbol-less chunks remain unchanged; run-to-run baseline variance is still large.

## Changes tested

- Session **exploration budget hint** returned in slice/search/body responses after 10+ distinct explicitly inspected files (or 15+ inspected), instructing agents to stop and finalize via audit.
- `other_candidates` default cap reduced **24 → 16**.
- Instructions require obeying `session_hint` and finalizing immediately from audit `final_files`.
- Prior changes retained: support fusion, high-confidence related expansion, actionable audit warnings, `final_files`.

## Provenance and artifacts

| Item | Value |
|---|---|
| Harness | `benchmarks/run_agentic_bench.py` — SHA-256 `06a39099b70ea24a4cec33b11399b37610cce1843383282a2cecdfe851a048b8` |
| Skill | `skills/ast-squeeze/SKILL.md` — SHA-256 `ab25e0238c0559949c04e23b52af6a8678ec1520e3a9be53a33af8877f2e0fef` |
| Server | `src/ast_squeeze_mcp/server.py` — SHA-256 `cd2c70d7f323e4831fbd47e85bf629f58e5d39fb7074e5ce46ba194b308b03b9` |
| CLI instructions | `src/ast_squeeze_mcp/cli.py` — SHA-256 `1224fba42d0fc8279e7302f938e2a655732ca482b1d165e9de9d02de42b0828a` |
| Model / client | `opencode-go/deepseek-v4.1-flash`, OpenCode v2.5.1 |
| Schedule | 4 tasks × 2 arms × 3 repeats = 24; shuffled seed `20261218`; arm order counterbalanced |
| Execution | 12 parallel per-repeat harness invocations (`--repeats 1`); matched prompts, caps, deadlines; separate manifests |
| Caps | 40M tokens, $0.01, 900 s/run, `--continue-on-errors` |
| Results | `benchmarks/agentic_results_20261223_v028_<task>_r<repeat>.json` and `.checkpoint.json` |
| Traces | `benchmarks/agentic_traces_20261223_v028_<task>_r<repeat>/` |
| Spend | $0.00 reported cost |

Completeness: 24/24 result files; 23 completed + 1 baseline timeout; 0 workspace/task-state changes; 24 unique sessions; spawned sessions deleted; main session preserved. Historical artifacts unchanged.

## Aggregate table

| Metric | Baseline | AST Squeeze v028 | Delta |
|---|---:|---:|---:|
| Hit@1 | 1.0000 | 1.0000 | 0 |
| Hit@5 | 1.0000 | 1.0000 | 0 |
| **Recall@5** | 0.5208 | **0.6458** | **+0.1250** |
| MRR@5 | 1.0000 | 1.0000 | 0 |
| Total tokens | 7,069,735 | 5,022,916 | **−28.95%** |
| Tool calls/run | 29.25 | 29.58 | +1.1% |
| Tool-output tokens/run | 27,110.6 | 23,781.0 | −12.3% |
| Elapsed s/run | 219.69 | 93.66 | **−57.4%** |
| Timeouts / errors | 1 / 2 | **0 / 0** | improved |

Per-task recall:

| Task | Baseline runs | Treatment runs | Mean B → AST |
|---|---|---|---:|
| Freezegun-582 | `[0.75, 0.25, 0.25]` | `[0.75, 0.75, 0.75]` | 0.4167 → **0.7500** |
| MechanicalSoup-455 | `[0.5, 1.0, 1.0]` | `[1.0, 1.0, 1.0]` | 0.8333 → **1.0000** |
| Scrapy-Splash-324 | `[0.3333, 0.3333, 0.3333]` | `[0.3333, 0.3333, 0.3333]` | 0.3333 → 0.3333 |
| Asgiref-523 | `[0.5, 0.5, 0.5]` | `[0.5, 0.5, 0.5]` | 0.5000 → 0.5000 |

Treatment tool mix: `audit_candidates` 13 calls, `get_file_slice` 125, `search_files` 39, `search_symbols` 23, `get_symbol_body` 19, `investigate_issue` 11, `find_callers` 4, `find_callees` 1; 117 unit tests passing.
