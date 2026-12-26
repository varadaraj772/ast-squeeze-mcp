# Final post-v0.2.1 quality pilot: 24 runs (v027, 2026-12-23)

**Classification:** alias-specific exploratory benchmark. Model `opencode-go/deepseek-v4.1-flash` (base alias; no immutable backend revision/snapshot). Results are alias-pinned, not backend-revision-pinned.

## Verdict

- **Recall@5 win:** mean task Recall@5 **0.6042 → 0.6458 (+0.0417)**. This is the second consecutive live Recall@5 win after v026 (`0.5764 → 0.6042`).
- **Task breakdown:** Freezegun **0.4167 → 0.7500 (3/3 runs at 0.75)**; MechanicalSoup **1.0000 → 1.0000 (3/3 perfect)**; Scrapy-Splash **0.3333 → 0.3333**; Asgiref **0.6667 → 0.5000** (baseline had one 1.0 run).
- **Cost/efficiency:** treatment still used **+26.0% more tokens** and **+70.4% more tool calls** than baseline, improved from +48% tokens / +96% calls in v026. Tool-output tokens rose +12.4%; median elapsed time fell 167.56→149.16s, while mean elapsed rose due to one 900s treatment timeout (23 completed, 1 timeout).
- **Adoption:** `investigate_issue` in 11/12 treatment runs, `audit_candidates` in 12/12; treatment had 1 recoverable tool error vs 0 baseline.
- **Conclusion:** the audit/`final_files` and bounded-exploration changes now give a repeatable multi-file recall win on these tasks; efficiency is still worse than baseline and must be improved before claiming an overall win.

## Changes tested

1. Candidate scoring uses weighted reciprocal-rank support fusion (`best + 0.35*(support-best)`).
2. Related-file expansion is limited to high-confidence `SAME_CLASS_OR_FILE` / `EXACT_IMPORT` edges, capped at 8, with corrected top-symbol ranking.
3. `audit_candidates` returns `final_files`, carries forward explicitly inspected candidate files omitted from selection, and emits actionable warnings; instructions require finalizing from `final_files` without further tool calls.
4. Exploration is bounded to primary candidates plus at most 3 strong `other_candidates` / ~12 distinct files, with no sequential scanning.

## Provenance and artifacts

| Item | Value |
|---|---|
| Benchmarked revision | `a7a0d71` (prior to v0.2.2 version bump and badge/docs commits) |
| Harness | `benchmarks/run_agentic_bench.py` — SHA-256 `06a39099b70ea24a4cec33b11399b37610cce1843383282a2cecdfe851a048b8` |
| Skill | `skills/ast-squeeze/SKILL.md` — SHA-256 `cd080a2fad62231290951cdb839799afc8439cdd48931ad6b21cd4e2a5e1142a` |
| Server | `src/ast_squeeze_mcp/server.py` — SHA-256 `51f1b79333b0bec5cf74d330d22367965139c462aea3da54300c38937fec0310` |
| CLI instructions | `src/ast_squeeze_mcp/cli.py` — SHA-256 `208964e5c36c3efe6fc19f9b60a2be906a39e9a9ac5c69e393575517c42c4d19` |
| Model / client | `opencode-go/deepseek-v4.1-flash`, OpenCode v2.5.1 |
| Schedule | 4 tasks × 2 arms × 3 repeats = 24; shuffled seed `20261218`; arm order counterbalanced (r0/r2 baseline-first, r1 treatment-first) |
| Execution | 12 parallel per-repeat harness invocations (`--repeats 1`); matched prompts, caps, and deadlines; separate manifests/experiment IDs per invocation |
| Caps | 40M tokens, $0.01, 900 s/run, `--continue-on-errors` |
| Results | `benchmarks/agentic_results_20261223_v027_<task>_r<repeat>.json` and `.checkpoint.json` (12 each) |
| Traces | `benchmarks/agentic_traces_20261223_v027_<task>_r<repeat>/` — hashes verified |
| Spend | $0.00 reported cost |

Completeness: 24/24 runs produced results (23 completed, 1 timeout); 0 workspace/task-state changes; 24 unique sessions; spawned sessions deleted; main session preserved. Historical benchmark artifacts/checksums unchanged.

## Aggregate results

| Metric | Baseline | AST Squeeze v027 | Delta |
|---|---:|---:|---:|
| Hit@1 | 1.0000 | 1.0000 | 0 |
| Hit@5 | 1.0000 | 1.0000 | 0 |
| **Recall@5** | 0.6042 | **0.6458** | **+0.0417** |
| MRR@5 | 1.0000 | 1.0000 | 0 |
| Total tokens | 5,985,004 | 7,541,845 | +26.0% |
| Tool calls/run | 25.33 | 43.17 | +70.4% |
| Tool-output tokens/run | 27,215.1 | 30,601.8 | +12.4% |
| Mean elapsed s/run | 161.30 | 197.99 | +22.7% (one 900s timeout) |
| Median elapsed s/run | 167.56 | 149.16 | −11.0% |

Per-task recall (3 repeats each):

| Task | Baseline runs | Treatment runs | Mean B → AST |
|---|---|---|---:|
| Freezegun-582 | `[0.75, 0.25, 0.25]` | `[0.75, 0.75, 0.75]` | 0.4167 → **0.7500** |
| MechanicalSoup-455 | `[1.0, 1.0, 1.0]` | `[1.0, 1.0, 1.0]` | 1.0000 → **1.0000** |
| Scrapy-Splash-324 | `[0.3333, 0.3333, 0.3333]` | `[0.3333, 0.3333, 0.3333]` | 0.3333 → 0.3333 |
| Asgiref-523 | `[0.5, 0.5, 1.0]` | `[0.5, 0.5, 0.5]` | 0.6667 → 0.5000 |

## Limitations

- 4 tasks × 3 repeats; alias-pinned model; no backend snapshot/request pinning.
- Hit@1/Hit@5/MRR are at ceiling; the evidence is Recall@5 only.
- Asgiref baseline won the repeat lottery with one 1.0 run; treatment did not retrieve the import-only `doc_0015.py` chunk.
- Efficiency is not yet a win (+26% tokens, +70% calls); one treatment run hit the 900s timeout.
- Parallel per-repeat invocations have separate experiment manifests rather than one combined config hash.
