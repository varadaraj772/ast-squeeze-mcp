# AST Squeeze Release Validation

Validation date: 2026-12-12

Repository: `/Users/varada/Projects/ast-squeeze-mcp`

Validation scope: release-readiness only. No production source, tests, Git history, or external repositories were modified.

## Release Decision

**Release readiness: FAIL / NOT READY.**

The core suite, wheel install, MCP stdio handshake, real Python index, TypeScript barrel resolution, dynamic tiers, and performance checks passed. Two correctness findings remain:

1. Deleting a local module misclassifies its now-missing absolute import as `EXTERNAL_OR_BUILTIN` instead of `UNRESOLVED`.
2. Empty source files are never recorded in the manifest, so `fast_changes` reports them as new on every scan. With `auto_sync=false` this produces `stale=true`; with `auto_sync=true` it safely clears stale but repeats work on every query.

The optional real fastembed model, Windows, and large-repository scale were not validated.

## 1. Baseline

### Environment

| Item | Value |
| --- | --- |
| OS | macOS 26.7.3, build 25G342 |
| Kernel | Darwin 25.6.0, arm64 |
| Hardware | Apple arm64, 15 CPUs, 24,576 MiB RAM |
| Python | 3.12.13, Clang 21.0.0 |
| SQLite | 3.54.1 |
| Git HEAD | `ff027a0` |
| Working tree | Clean at baseline |
| MCP SDK | 2.3.0 |
| Tree-sitter | 0.27.0 |
| tree-sitter-python | 0.25.0 |
| tree-sitter-typescript | 0.23.2 |
| tree-sitter-javascript | 0.25.0 |
| Pydantic | 2.14.4 |
| tiktoken | 0.14.0 |
| psutil | 7.2.2 |

`pytest-cov` 7.1.0 and `coverage` 7.18.0 were installed into the local validation virtual environment to measure coverage. No repository files were changed.

### Quality gates

| Check | Result | Evidence |
| --- | --- | --- |
| `pytest -q` | PASS | 63 passed in 5.74 s |
| Test peak RSS | PASS | 143,327,232 bytes, 136.71 MiB |
| Coverage | PASS | 83% total |
| `ruff check src benchmarks tests` | PASS | All checks passed |
| `pip check` | PASS | No broken requirements |

### Coverage by module

| Module | Coverage |
| --- | ---: |
| `cli.py` | 67% |
| `compressor.py` | 86% |
| `db.py` | 87% |
| `indexer.py` | 83% |
| `memory.py` | 88% |
| `search.py` | 68% |
| `server.py` | 90% |
| Total | 83% |

Coverage command:

```bash
.venv/bin/pytest --cov=ast_squeeze_mcp --cov-report=term-missing:skip-covered
```

## 2. Incremental Linker Validation

Temporary repository:

```text
main.py -> service.py -> repository.py -> database.py
unrelated.py
```

All fixtures and databases were created outside the repository under the approved temporary directory.

Result: **24 PASS, 1 FAIL**.

| Check | Result | Detail |
| --- | --- | --- |
| Initial chain indexed | PASS | 3 chain edges, 3 `EXACT_IMPORT`, plus 1 unrelated same-file edge |
| Initial duplicate edges | PASS | 0 duplicates |
| No-change sync | PASS | 0 files parsed, 5 unchanged, edge snapshot identical |
| Database signature modification | PASS | Changed file detected; chain targets preserved |
| Unrelated edge stability after database edit | PASS | Unchanged |
| Add exported symbol and use it | PASS | `repository -> fetch_new` became `EXACT_IMPORT` |
| Transitive callers after export add | PASS | `main` and `service` unchanged |
| Duplicate edges after addition | PASS | 0 |
| Delete exported symbol | PASS | Edge became `UNRESOLVED`, target ID `NULL` |
| Deleted symbol absent | PASS | No stale target symbol |
| Import alias modification | PASS | `fv` resolved to `fetch_value`, `EXACT_IMPORT` |
| Transitive importers after alias edit | PASS | Unchanged |
| Function rename | PASS | `service -> load_record_v2` became `EXACT_IMPORT` |
| Main edge after rename | PASS | Unchanged |
| Stale old rename target | PASS | No old `load_record` target |
| Unrelated edges through all edits | PASS | Identical snapshot |
| Duplicates after all edits | PASS | 0 |
| Delete module | FAIL | Edge became `EXTERNAL_OR_BUILTIN`, expected `UNRESOLVED` |
| Deleted module symbols absent | PASS | No symbols or callers from deleted file |
| Transitive callers after module delete | PASS | `main` and `service` unchanged |
| Duplicates after module delete | PASS | 0 |

### FAIL reproduction: deleted local module

Fixture:

```python
# repository.py
from database import fetch_value as fv

def load_record_v2(x):
    return fv(x)
```

Steps:

1. Index the repository while `database.py` exists.
2. Verify `fv` is `EXACT_IMPORT` to `fetch_value`.
3. Delete `database.py`.
4. Run `index_paths` with the deletion.

Observed edge:

```text
caller=load_record_v2
callee=fv
tier=EXTERNAL_OR_BUILTIN
callee_symbol_id=NULL
```

Expected: `UNRESOLVED`, because this was an internal module that disappeared. The classifier treats a missing non-relative import target as third-party. This can distort caller and blast-radius interpretation after a module deletion.

## 3. Dynamic Resolution Validation

Temporary fixture covered callbacks, optional callbacks, `getattr`, argparse dispatch, bound methods, and aliases.

Result: **14 PASS, 0 FAIL**.

| Case | Observed tier | Target | Result |
| --- | --- | --- | --- |
| Callable parameter `cb` in `run_cb` | `DYNAMIC_CALLBACK` | `NULL` | PASS |
| Optional callback `cb` | `DYNAMIC_CALLBACK` | `NULL` | PASS |
| `getattr` selected `fn` | `DYNAMIC_ATTRIBUTE` | `NULL` | PASS |
| `getattr` expression itself | `EXTERNAL_OR_BUILTIN` | `NULL` | PASS |
| `args.func` dispatch | `DYNAMIC_ATTRIBUTE` | `NULL` | PASS |
| Local bound alias `fn = obj.method` | `DYNAMIC_CALLBACK` | `NULL` | PASS |
| Bound call `obj.method()` | `NAME_FALLBACK` | `Base.method` | PASS with limitation |
| Multiple call sites of `run_cb` | `SAME_CLASS_OR_FILE` to `run_cb` | `run_cb` | PASS |

The callback parameter is not falsely represented as a confirmed static edge to any of its concrete call sites. Multi-target callback expansion is not implemented; callbacks remain explicitly dynamic.

The inherited bound method uses lower-confidence `NAME_FALLBACK`, not `EXACT_IMPORT` or `SAME_CLASS_OR_FILE`. It is therefore not represented as a confirmed static edge, but inheritance-aware exact resolution is not available.

## 4. Wheel Installation Validation

Build artifact: `ast_squeeze_mcp-0.1.0-py3-none-any.whl`, 62 KiB.

The wheel was built outside the repository and installed into a fresh virtual environment outside the repository. `HOME`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, and pip cache were isolated under the temporary validation directory.

| Check | Result | Evidence |
| --- | --- | --- |
| Wheel built | PASS | Wheel produced successfully |
| Fresh venv install | PASS | All runtime dependencies installed |
| `ast-squeeze-mcp --version` | PASS | `ast-squeeze-mcp 0.1.0` |
| `ast-squeeze-mcp doctor` | PASS | Exit 0, schema 3, FTS5 enabled |
| Skill installation | PASS | `.opencode/skills/ast-squeeze/SKILL.md` created |
| Installed skill content | PASS | Contains `name: ast-squeeze` |
| Documentation resources | PASS | `architecture.svg` 3,658 bytes; `trace_demo.svg` 3,868 bytes |
| Sample indexing | PASS | 1 file, 1 symbol, 0 edges |
| Search from installed wheel | PASS | `greet` returned with count 1 |
| MCP stdio handshake | PASS | Server `ast-squeeze-mcp 0.1.0` |
| MCP tool catalog | PASS | 8 tools listed |
| MCP search call | PASS | `is_error=false`, count 1 |
| Real fastembed model | NOT TESTED | Optional dependency not installed in fresh wheel |

### Empty-file stale finding

The sample project included an empty `pkg/__init__.py`.

Observations:

```text
fast_changes -> new=[pkg/__init__.py]
auto_sync=false -> stale=true
auto_sync=true  -> stale=false, auto_synced=false
next fast_changes -> new=[pkg/__init__.py] again
```

The empty file is skipped during indexing and never gets a manifest row. It is therefore reported as new on every scan. This is a FAIL for sync cleanliness and can cause repeated unnecessary sync attempts on projects with empty `__init__.py` files.

## 5. Real Repository Validation

### Python repository

The current repository was indexed with a temporary database. No source was changed.

Observed index:

```text
16 files, 323 symbols, 2,845 edges
DYNAMIC_ATTRIBUTE=2
DYNAMIC_CALLBACK=2
EXACT_IMPORT=155
EXTERNAL_OR_BUILTIN=2,167
NAME_FALLBACK=150
SAME_CLASS_OR_FILE=369
UNRESOLVED=0
```

| Check | Result | Evidence |
| --- | --- | --- |
| Cross-module imports | PASS | `run_benchmark` imports resolve to memory, database, indexer, compressor modules |
| Aliases and re-exports | PASS | Python aliases and barrels resolve to `EXACT_IMPORT` |
| Dynamic dispatch | PASS | 4 dynamic edges, no false confirmed targets |
| Search | PASS | `link_edges` returned count 1 |
| Caller retrieval | PASS | One caller, `Indexer.index_repo`, `SAME_CLASS_OR_FILE` |
| Blast radius / multi-hop | PASS | `link_edges`: 30 affected symbols in 10 files, verdict `UNSAFE` |
| Git provenance | PASS | Index metadata recorded HEAD `ff027a0` |

### TypeScript fixture

Temporary TypeScript fixture, no external repository was downloaded or modified.

| Check | Result | Evidence |
| --- | --- | --- |
| Barrel named alias | PASS | `use -> mul` resolved `EXACT_IMPORT` to `math.ts:multiply` |
| Inheritance / bound method | PASS with limitation | `child.method` was `NAME_FALLBACK` to `Base.method`, not exact |
| Local bound alias | FAIL / limitation | `bound = new B().method; bound()` stayed `UNRESOLVED` |

TypeScript local binding tracking is not implemented. This did not produce a falsely confirmed edge, but it also did not classify the alias as dynamic.

## 6. Performance

Five repeated measurements were taken on a temporary copy of the repository plus one target file for incremental edits.

| Metric | Median | Q1 | Q3 | IQR |
| --- | ---: | ---: | ---: | ---: |
| Initial index | 0.0917 s | 0.0915 s | 0.0944 s | 0.0029 s |
| No-change sync | 0.0340 s | 0.0340 s | 0.0341 s | 0.0001 s |
| Incremental sync | 0.0170 s | 0.0169 s | 0.0172 s | 0.0003 s |
| Search latency | 0.4447 ms | 0.4328 ms | 0.4590 ms | 0.0263 ms |
| Graph caller query | 0.3705 ms | 0.3613 ms | 0.3810 ms | 0.0197 ms |

Raw values:

```text
Initial index:       0.0984, 0.0917, 0.0914, 0.0915, 0.0944 s
No-change sync:      0.0341, 0.0346, 0.0340, 0.0340, 0.0340 s
Incremental sync:    0.0172, 0.0181, 0.0168, 0.0169, 0.0170 s
Search:              0.5061, 0.4328, 0.4590, 0.4447, 0.4179 ms
Graph:               0.3705, 0.3830, 0.3613, 0.3534, 0.3810 ms
```

Peak RSS:

```text
resource.getrusage: 76.47 MiB
/usr/bin/time -l:   80,183,296 bytes maximum resident set size
```

Indexed performance fixture:

```text
17 files, 324 symbols, 2,845 edges
```

Compression measurement on a synthetic repetitive log:

```text
20,003 raw tokens -> 22 compressed tokens
99.89% token reduction
```

Existing benchmark artifacts, not rerun during this validation:

```text
CodeSearchNet 500: 75.77% token reduction
Multi-hop traces:  70.94% token reduction
```

Large-repository performance, hybrid fastembed latency, and multi-process contention were not measured.

## 7. Findings

### FAIL

1. Deleted local modules are classified `EXTERNAL_OR_BUILTIN` when an absolute local import target disappears. This should be `UNRESOLVED` or a dedicated missing-internal tier.
2. Empty files are never added to the manifest and are reported as new on every `fast_changes` scan. This causes `stale=true` with `auto_sync=false` and repeated sync work with `auto_sync=true`.
3. TypeScript local aliases assigned from `new Class().method` remain `UNRESOLVED`; TypeScript local binding tracking is absent.
4. Inheritance-aware calls such as `child.method()` use `NAME_FALLBACK` to a base-class method instead of a confirmed inheritance resolution.
5. Real hybrid search with fastembed and the optional ONNX model was not validated.

### PASS

- Full test suite and memory test.
- Ruff and pip check.
- Coverage measurement.
- No duplicate edges in the incremental fixture.
- No stale target IDs after symbol and module deletion.
- Incremental updates for signatures, exports, imports, renames, and transitive importers.
- Dynamic callback, optional callback, getattr, argparse, bound-alias, and bound-method classification.
- Wheel build and fresh install.
- Skill and documentation packaging.
- Installed-wheel indexing and search.
- MCP stdio handshake and tool catalog.
- Real Python cross-module imports, search, callers, and blast radius.
- TypeScript barrel export resolution.
- Repeated performance measurements.

### NOT TESTED

- Hybrid search with a real fastembed model and ONNX download.
- Windows and Linux platforms.
- Large repositories and high symbol counts.
- Concurrent writers and WAL contention.
- HTTP MCP transport and authentication.
- Python/TypeScript malformed-file fuzzing.
- Long-running memory stability beyond the existing regression test.

## 8. Known Limitations

- Deleted-module imports can be confused with third-party imports.
- Empty files are repeatedly treated as new.
- Multi-target callback call sites are not expanded into concrete edges.
- Inherited and bound methods are lower-confidence name matches unless same-file or same-class.
- TypeScript local assignment aliases are not tracked.
- Coverage remains lower in `cli.py` and `search.py`.
- Validation was performed on macOS arm64 only.

## 9. Reproducibility

Baseline:

```bash
cd /Users/varada/Projects/ast-squeeze-mcp
.venv/bin/ruff check src benchmarks tests
.venv/bin/pip check
.venv/bin/pytest -q
.venv/bin/pytest --cov=ast_squeeze_mcp --cov-report=term-missing:skip-covered
git rev-parse --short HEAD
git status --short
```

Incremental fixture:

1. Create `main.py`, `service.py`, `repository.py`, `database.py`, and `unrelated.py` as described in section 2.
2. Index with `Indexer`.
3. Snapshot edges with a read-only SQLite query joining `edges`, `symbols`, and target symbols.
4. Modify files and run `Indexer.fast_changes` followed by `Indexer.index_paths`.
5. Assert edge targets, tiers, duplicate counts, and unrelated snapshots after each step.

Wheel:

```bash
.venv/bin/pip wheel . --no-deps -w /tmp/ast-squeeze-wheels
python3 -m venv /tmp/ast-squeeze-venv
HOME=/tmp/ast-squeeze-home \
XDG_CONFIG_HOME=/tmp/ast-squeeze-config \
XDG_CACHE_HOME=/tmp/ast-squeeze-cache \
/tmp/ast-squeeze-venv/bin/pip install /tmp/ast-squeeze-wheels/ast_squeeze_mcp-0.1.0-py3-none-any.whl
/tmp/ast-squeeze-venv/bin/ast-squeeze-mcp --version
/tmp/ast-squeeze-venv/bin/ast-squeeze-mcp doctor
/tmp/ast-squeeze-venv/bin/ast-squeeze-mcp install-skill
```

MCP handshake:

```python
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
```

Start `ast-squeeze-mcp serve --db <index.db>`, call `initialize`, `list_tools`, then `search_symbols`.

Performance:

```bash
/usr/bin/time -l .venv/bin/python perf.py
```

The performance script indexed a temporary copy, repeated five fresh databases, measured no-change and incremental sync, searched `link_edges`, queried its callers, and computed median and IQR. The validation scripts were stored under the approved temporary directory, not in the repository.

Final Git status after validation: `AST_SQUEEZE_VALIDATION.md` is a new untracked report. No tracked source or test files were modified, and no commit, push, or history change was made.

## 10. Final Classification

| Area | Classification |
| --- | --- |
| Baseline quality gates | PASS |
| Coverage | PASS, 83% |
| Incremental linker | FAIL, 1 of 25 checks |
| Dynamic resolution | PASS, 14 of 14 checks |
| Wheel install | PASS |
| Empty-file sync behavior | FAIL |
| Real Python repository | PASS |
| TypeScript barrel | PASS |
| TypeScript inheritance and local aliases | FAIL, documented limitation |
| Performance measurements | PASS |
| Real hybrid search | NOT TESTED |
| Cross-platform validation | NOT TESTED |
| Large-scale validation | NOT TESTED |
| Release readiness | FAIL / NOT READY |

No production source code, tests, Git history, or external repositories were changed during this validation and no commit or push was performed.

## Post-validation remediation (2026-12-12)

The two critical findings above were addressed after the validation run:

- Deleted local modules now retain a persisted `missing_internal` import flag and resolve as `UNRESOLVED`, while genuine third-party imports remain `EXTERNAL_OR_BUILTIN`.
- Empty files now receive manifest rows with the empty-content SHA-256 and remain unchanged across scans.
- The incremental fixture passes all 25 checks.
- Schema migrated to v4.
- The full suite passes 66 tests.

The historical validation measurements and findings above are retained as the original validation record.
