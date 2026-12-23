# Agentic Benchmark: CORE-Bench Level-2 and CoIR CoSQA through OpenCode

## Phase 2 repeated benchmark infrastructure

The harness now records a complete experiment manifest (`suite_sha256`, `config_sha256`, `experiment_id`), dataset snapshot/file hashes, prompt and instruction hashes, OpenCode binary hash/version, schedule, per-run status/error classification, workspace hashes before and after, tool-level token/char/duration measurements, gzip raw JSONL trajectory archives with raw/archive SHA-256 checksums, and atomic checkpoint/resume keyed by experiment identity. The treatment exposes AST Squeeze tools directly (`codemode: false`), loads compact `.opencode/ast-squeeze.md` instructions, denies duplicate loading of the full `ast-squeeze` skill tool, and freezes concise response defaults. Summary statistics include per-task/per-repeat SD and hierarchical task-then-repeat bootstrap CIs.

The 120-run repeated benchmark is **20 existing tasks x 2 arms x 3 repeats** (not yet executed). Use the unique output paths below so historical `benchmarks/agentic_results.json` is never overwritten:

```bash
.venv/bin/python benchmarks/run_agentic_bench.py \
  --core-limit 10 --coir-limit 10 --coir-datasets cosqa \
  --arms baseline,ast_squeeze_organic --repeats 3 \
  --task-order shuffled --schedule-seed 20261218 \
  --model opencode-go/iceman-contributor-free \
  --opencode-bin "$HOME/Library/Application Support/ai.opencode.desktop/cli/2.5.1-arm64/opencode-cli" \
  --timeout-sec 900 --max-total-tokens 40000000 --max-cost-usd 0.01 \
  --continue-on-errors \
  --trace-dir benchmarks/agentic_traces_20261220_free120 \
  --checkpoint benchmarks/agentic_results_20261220_free120.checkpoint.json \
  --output benchmarks/agentic_results_20261220_free120.json
```

Use `--dry-run` first to inspect the manifest and planned runs without calling a model. A matching checkpoint resumes automatically; pass `--no-resume` to start the schedule from scratch, and the harness refuses to overwrite an existing output file or non-empty trace directory without a matching checkpoint.

**Model reproducibility limitation:** OpenCode 2.5.1's JSON event stream and local model catalog expose only the model alias `opencode-go/iceman-contributor-free` (plus reasoning token counts). They do not expose an immutable upstream model identifier, revision/snapshot, provider request ID, or thinking-setting value. Results capture local OpenCode session/message/part/tool-call IDs and per-message OpenCode event timestamps, so the run is alias-pinned and auditable, but it is **not** pinned to an immutable backend model revision and should not be presented as model-independent or definitive confirmatory evidence. Treat this 120-run experiment as exploratory. Paired statistics use only matched baseline/treatment task repeats; incomplete one-sided pairs are excluded and reported in `pairing` fields rather than imputed as zero.


> Status note: the paid-model post-fix rerun on 2026-12-18 was aborted after hitting the OpenCode Go 5-hour usage limit. Its incomplete local JSON is not committed and must not be used as a finished benchmark. The tables below preserve the original pre-fix run record; a full post-fix rerun is still required before citing post-fix results.
>
> Free-model post-fix validation on 2026-12-19 used `opencode-go/subq-savant-1.4-free` at **$0.00 reported cost**. A 2-task CoSQA subset (192 files per task) completed with both arms at Hit@1/Recall@5 = 1.0; baseline used 278,418 tokens and 17.5 tool calls/run, ast-squeeze organic used 457,834 tokens, 15.0 tool calls/run, and made ast-squeeze calls on 1/2 tasks. A 300 s bounded CORE-Bench run timed out on both arms (baseline 620,567 tokens, ast-squeeze organic 1,171,525 tokens, both 0 hits). Rerunning that CORE-Bench task with a 900 s timeout completed at $0.00 cost: baseline scored 0 (818,328 tokens, 52 tool calls, 411.3 s), while the organic arm scored Hit@1 = 1.0 (2,466,899 tokens, 127 tool calls, 630.9 s) but made **0 ast-squeeze calls**. That result therefore does not validate ast-squeeze usage or benefit; the organic model did not invoke the installed MCP tools. Raw evidence: `benchmarks/agentic_free_validation_coir.json`, `benchmarks/agentic_free_validation_core.json`, and `benchmarks/agentic_free_validation_core_900.json`. Full CORE-Bench validation still needs a free model that follows the skill instructions or an explicitly guided arm.

Run date: 2026-12-18

Harness: OpenCode v2.1.4, `opencode run --standalone --format json --auto`, model `opencode-go/deepseek-v4.1-flash-fast`

Tasks: 10 CORE-Bench Level-2 issue-to-edit tasks and 10 CoIR CoSQA test tasks

Runs: 20 tasks x 2 arms = 40 runs, 0 failed runs, 1326.35 s total wall time

Free-validation evidence JSON: `benchmarks/agentic_free_validation_coir.json`, `benchmarks/agentic_free_validation_core.json`, `benchmarks/agentic_free_validation_core_900.json`. The aborted paid rerun JSON is local-only and not committed.

Harness script: `benchmarks/run_agentic_bench.py`

Reproduce:

```bash
.venv/bin/python benchmarks/run_agentic_bench.py --output benchmarks/agentic_results.json
```

The harness defaults to the working free model (`opencode-go/iceman-contributor-free`) and refuses non-free models unless `--allow-metered-model` is passed explicitly. The harness auto-selects the newest installed OpenCode CLI. `opencode-go/iceman-contributor-free` requires workspace data-training consent and OpenCode 2.5.1 or newer; with 2.5.1 a 1-task CoSQA probe succeeded at $0.00 cost in 32.38 s using 91,923 tokens and 12 tool calls, while CLI 2.1.4 fails with a `reasoning_details` history protocol error. `opencode/deepseek-v4.1-flash-free` is still signed out; `opencode-go/subq-savant-1.4-free` remains available as a fallback. Use `--dry-run` to inspect tasks and planned runs without calling a model.

On 2026-12-20, a CORE-Bench validation on `core_theskumar__python_theskumar__python-dotenv-563` (136 files, 1 gold) completed with `opencode-go/iceman-contributor-free` and OpenCode 2.5.1 at $0.00 cost. Both arms scored Hit@1/Recall@5 = 1.0. Baseline used 319,443 tokens, 21 tool calls, and 292.71 s; ast-squeeze organic used 198,529 tokens, 12 tool calls, 221.68 s, and made 8 ast-squeeze calls (used rate 1.0). Single-task directional result only: 37.85% fewer tokens, 42.86% fewer tool calls, 24.27% lower time. Raw evidence: `benchmarks/agentic_free_validation_core_iceman.json`.

A second CORE-Bench free validation on `core_spulec__freezegun_spulec__freezegun-582` (227 files, 4 gold) completed at $0.00 cost. Both arms scored Hit@1 = 1.0, Recall@5 = 0.25, and MRR@5 = 1.0. Baseline used 219,603 tokens, 13 tool calls, and 98.25 s; organic used 198,471 tokens, 15 tool calls, and 93.47 s, and made **0 ast-squeeze calls**, so this task does not validate tool benefit. Raw evidence: `benchmarks/agentic_free_validation_core_freezegun582_iceman.json`.

After switching project instructions to the compact `.opencode/ast-squeeze.md` routing file, rerunning `freezegun-582` gave organic adoption: 4 ast-squeeze calls (used rate 1.0), Hit@1 = 1.0, Recall@5 = 0.25 vs baseline 0.75 (single-run recall regression), tokens 99,697 vs 202,076 (-50.66%), tool output tokens 2,401 vs 10,530 (-77.20%), tool calls 10 vs 17 (-41.18%), and time 79.66 s vs 145.81 s (-45.37%). Raw evidence: `benchmarks/agentic_free_validation_core_freezegun582_iceman_v2.json`.

After strengthening the shared prompt and compact instructions to collect all relevant files up to five and make one targeted follow-up query, the next `freezegun-582` run completed at $0.00 with: Hit@1 = 1.0 for both arms; Recall@5 = 0.75 organic vs 0.25 baseline (+0.50); total tokens 128,448 vs 251,979 (-49.02%); tool output tokens 8,305 vs 14,583 (-43.05%); tool calls 7 vs 20 (-65.00%); time 95.33 s vs 122.84 s (-22.39%); 15 ast-squeeze calls (used rate 1.0). Raw evidence: `benchmarks/agentic_free_validation_core_freezegun582_iceman_v3.json`.

A 5-task free-model validation (3 CORE-Bench tasks across 3 repositories plus 2 CoSQA tasks, both arms, single run) completed at $0.00 cost with mixed results: Hit@1 0.80 vs 0.80, Hit@5 0.80 vs 0.80, Recall@5 0.65 baseline vs 0.55 ast-squeeze organic (-0.10, CI [-0.30, 0.00]), MRR@5 0.80 vs 0.80; total tokens 1,015,112 vs 1,099,649 (8.33% more), tool output tokens 7,581 vs 11,289 (+48.91% more), tool calls 17.80 vs 17.80, elapsed 129.04 s vs 116.34 s (-9.84% lower). Ast-squeeze was used on 5/5 tasks (6.80 calls/run) and skill tool loaded on 4/5. Single-run per-task variance was large (for example, the same freezegun-582 task varied from a 0.75 recall / 128k-token organic run earlier to 0.25 / 284k here). The multi-task evidence does not establish a stable token or accuracy win yet; repeats and more tasks are needed. Raw evidence: `benchmarks/agentic_iceman_multitask.json`.

## Method

Both arms use the same OpenCode version, model, standalone server mode, task text, workspace files, permissions, and answer format. Edits, web fetch, and web search are denied in both arms. The only differences are the tool guidance sentence and whether the ast-squeeze MCP server and skill are installed:

- `baseline`: OpenCode built-in `glob`, `grep`, `read`, and `shell` tools, with prompt guidance to use them.
- `ast_squeeze`: the same OpenCode harness plus the ast-squeeze MCP server and installed `ast-squeeze` skill, with prompt guidance to load the skill and use its MCP code navigation tools. The workspace index is built before each run; average pre-index time is 0.23 s per task and is excluded from agent token totals.

CORE-Bench Level-2 tasks use selected Python repository corpora from `zhangfw123/CORE-Bench` under `data/LEVEL-2/`. Every corpus document is materialized as a `doc_XXXX.py` file, and qrels map the query to its gold document files. The agent must return up to 5 filenames.

CoIR tasks use the first 10 positive qrels from the `CoIR-Retrieval/cosqa` test split. Each task workspace contains all 10 gold snippets plus 190 deterministic decoy snippets (seed 20261218), for 200 `doc_XXXX.py` files per task. The agent must identify the single gold snippet file.

Scoring:

- `Hit@1`: first predicted filename is a gold file.
- `Hit@5`: at least one gold file appears in the top 5 predictions.
- `Recall@5`: number of retrieved gold files in the top 5 divided by the total number of gold files. Tasks with more than 5 gold files cannot reach 1.0.
- `MRR@5`: reciprocal rank of the first gold file in the top 5.
- Tokens: sum of OpenCode `step_finish` token fields across all steps: input + cache read + cache write + output + reasoning. Cache reads are included because they reflect context processed by the model on every step. Cost is 0 for this OpenCode Go subscription and is not a dollar estimate.
- Tool calls: OpenCode `tool_use` events. `ast-squeeze calls` counts direct ast-squeeze tool names and calls made inside Code Mode `tools["ast-squeeze"].<tool>(...)` snippets.

## Overall results

| Metric | Baseline | ast-squeeze | Change |
| --- | ---: | ---: | ---: |
| Tasks | 20 | 20 | |
| Failed runs | 0 | 0 | |
| Hit@1 | 0.8000 | 0.7500 | -0.0500 |
| Hit@5 | 0.9000 | **1.0000** | **+0.1000** |
| Recall@5 | 0.8292 | **0.9042** | **+0.0750** |
| MRR@5 | 0.8375 | **0.8517** | +0.0142 |
| Total tokens (all steps) | 6,329,104 | 6,211,159 | 1.86% fewer |
| Avg tokens / task | 316,455.2 | 310,558.0 | 1.86% fewer |
| Avg tool calls / task | 16.50 | **10.45** | **36.67% fewer** |
| Avg ast-squeeze calls / task | 0.00 | 12.05 | |
| Skill loaded rate | 0.00 | 1.00 | |
| Avg elapsed sec / task | 38.16 | **27.44** | **28.09% lower** |

## CORE-Bench Level-2 (10 tasks)

| Metric | Baseline | ast-squeeze | Change |
| --- | ---: | ---: | ---: |
| Hit@1 | 0.7000 | 0.7000 | 0.0000 |
| Hit@5 | 0.9000 | **1.0000** | **+0.1000** |
| Recall@5 | 0.7583 | **0.8083** | **+0.0500** |
| MRR@5 | 0.7750 | **0.8033** | +0.0283 |
| Total tokens | 5,665,727 | **4,658,932** | **17.77% fewer** |
| Avg tokens / task | 566,572.7 | 465,893.2 | 17.77% fewer |
| Avg tool calls / task | 24.80 | **13.50** | **45.56% fewer** |
| Avg ast-squeeze calls / task | 0.00 | 16.70 | |
| Avg elapsed sec / task | 69.56 | **41.56** | **40.25% lower** |

On the issue-to-edit tasks, ast-squeeze improved top-5 recall and reduced tool calls, processed tokens, and wall time. Hit@1 was unchanged: both arms ranked the same first file on the tasks where they agreed, and ast-squeeze sometimes ranked a gold document second instead of first while still recovering it in the top 5.

## CoIR CoSQA test subset (10 tasks)

| Metric | Baseline | ast-squeeze | Change |
| --- | ---: | ---: | ---: |
| Hit@1 | 0.9000 | 0.8000 | -0.1000 |
| Hit@5 | 0.9000 | **1.0000** | **+0.1000** |
| Recall@5 | 0.9000 | **1.0000** | **+0.1000** |
| MRR@5 | 0.9000 | 0.9000 | 0.0000 |
| Total tokens | **663,377** | 1,552,227 | 133.99% more |
| Avg tokens / task | **66,337.7** | 155,222.7 | 133.99% more |
| Avg tool calls / task | 8.20 | **7.40** | 9.76% fewer |
| Avg ast-squeeze calls / task | 0.00 | 7.40 | |
| Avg elapsed sec / task | **6.76** | 13.31 | 96.89% higher |

The CoSQA subset has short natural-language queries and small single-function documents. Baseline `grep` and `read` already solved 9 of 10 tasks. ast-squeeze recovered the one baseline miss (`coir_q20107`) in the top 5 but ranked the gold snippet second on `coir_q20112`, so Hit@1 fell by 0.10 while Hit@5 rose by 0.10. Search and body tool calls also increased processed tokens on this subset. The overall token result is nearly flat because the CORE-Bench reduction is mostly offset by CoSQA overhead.

## Per-task details

Each cell shows `Hit@1 / Recall@5`, total tokens, and tool calls.

| Task | Files | Gold | Base H@1/R@5 | Base tokens | Base tools | Ast H@1/R@5 | Ast tokens | Ast tools |
| --- | ---: | ---: | :---: | ---: | ---: | :---: | ---: | ---: |
| `core_spulec__freezegun_spulec__freezegun-576` | 227 | 1 | 0/0.00 | 310,583 | 31 | 0/1.00 | 637,236 | 20 |
| `core_spulec__freezegun_spulec__freezegun-582` | 227 | 4 | 1/0.75 | 330,891 | 39 | 1/0.25 | 180,252 | 9 |
| `core_cyclotruc__gitingest_cyclotruc__gitingest-115` | 331 | 1 | 0/1.00 | 1,608,427 | 41 | 0/1.00 | 642,350 | 19 |
| `core_cyclotruc__gitingest_cyclotruc__gitingest-134` | 331 | 1 | 0/1.00 | 674,380 | 19 | 0/1.00 | 678,859 | 15 |
| `core_jazzband__tablib_jazzband__tablib-613` | 427 | 1 | 1/1.00 | 883,038 | 35 | 1/1.00 | 468,955 | 15 |
| `core_psf__requests_psf__requests-6644` | 657 | 1 | 1/1.00 | 111,560 | 8 | 1/1.00 | 257,578 | 9 |
| `core_MechanicalSoup__MechanicalSoup_MechanicalSoup__MechanicalSoup-455` | 232 | 2 | 1/1.00 | 421,578 | 21 | 1/1.00 | 470,963 | 14 |
| `core_scrapy_scrapy-plugins__scrapy-splash-324` | 179 | 6 | 1/0.33 | 769,973 | 24 | 1/0.33 | 1,056,494 | 20 |
| `core_theskumar__python_theskumar__python-dotenv-563` | 136 | 1 | 1/1.00 | 101,103 | 10 | 1/1.00 | 152,982 | 8 |
| `core_django__asgiref_django__asgiref-523` | 230 | 2 | 1/0.50 | 454,194 | 20 | 1/0.50 | 113,263 | 6 |
| `coir_q20105` | 200 | 1 | 1/1.00 | 8,017 | 2 | 1/1.00 | 132,369 | 8 |
| `coir_q20106` | 200 | 1 | 1/1.00 | 184,069 | 15 | 1/1.00 | 218,515 | 8 |
| `coir_q20107` | 200 | 1 | 0/0.00 | 76,435 | 10 | 0/1.00 | 639,563 | 21 |
| `coir_q20108` | 200 | 1 | 1/1.00 | 24,123 | 5 | 1/1.00 | 33,676 | 3 |
| `coir_q20109` | 200 | 1 | 1/1.00 | 70,073 | 7 | 1/1.00 | 72,364 | 5 |
| `coir_q20110` | 200 | 1 | 1/1.00 | 75,262 | 8 | 1/1.00 | 133,778 | 8 |
| `coir_q20111` | 200 | 1 | 1/1.00 | 36,594 | 5 | 1/1.00 | 66,029 | 5 |
| `coir_q20112` | 200 | 1 | 1/1.00 | 65,735 | 16 | 0/1.00 | 121,962 | 7 |
| `coir_q20113` | 200 | 1 | 1/1.00 | 39,327 | 5 | 1/1.00 | 65,979 | 5 |
| `coir_q20114` | 200 | 1 | 1/1.00 | 83,742 | 9 | 1/1.00 | 67,992 | 4 |

## Limitations

- This is a small, local subset (10 + 10 tasks, one model, one run per cell), not the full CORE-Bench or CoIR leaderboards.
- CORE-Bench documents are corpus chunks materialized as files, not a full checked-out repository with tests and build tooling. The task measures issue-to-file localization, not end-to-end code editing.
- The CoIR subset is CoSQA only, with 200 snippets per workspace (10 gold + 190 decoys). It does not cover the other CoIR task families or larger corpora.
- The arms use identical task text but different tool guidance sentences so each arm exercises its intended workflow. Model and workspace contents are otherwise identical.
- Token counts include cache reads and reflect processed context volume, not billed dollar cost.
- The earlier local retrieval and generated multi-hop benchmarks in the main README measure direct retrieval functions or direct MCP calls. They are not agentic OpenCode runs and should not be presented as such.
