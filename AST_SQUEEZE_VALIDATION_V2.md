# AST Squeeze Validation V2

Validation date: 2026-12-12

Repository: `/Users/varada/Projects/ast-squeeze-mcp`

Scope: regression validation for schema v4 and the deleted-module and empty-file incremental fixes. Validation only. No production source, tests, or Git history were changed during this pass.

## Environment

| Item | Value |
| --- | --- |
| Git HEAD | `ff027a0` |
| Working tree at start | Modified source/tests from the v4 fixes; no commits made during validation |
| OS | macOS 26.7.3, build 25G342, arm64 |
| Python | 3.12.13 |
| SQLite | 3.54.1 |
| Test runner | pytest 9.2.0 |
| Package under test | Current working-tree code with schema v4 |

A genuine schema-v3 database was generated from `HEAD` using `git archive HEAD` in a temporary directory. The active development database was not used.

## 1. Schema v3 to v4 Migration

### Genuine v3 fixture

A temporary v3 repository contained:

```text
pkg/database.py
pkg/service.py
thirdparty.py
```

The v3 index contained:

```text
schema: 3
files: 3
symbols: 3
edges: 2
imports: 2
metadata rows: 6
EXACT_IMPORT: 1
EXTERNAL_OR_BUILTIN: 1
```

The third-party import was `import external_pkg`, with a call to `external_pkg.call()`.

### Migration results

| Check | Result | Evidence |
| --- | --- | --- |
| Open and migrate to v4 | PASS | `PRAGMA user_version = 4` |
| `imports.missing_internal` added | PASS | Column present exactly once |
| Symbols preserved | PASS | 3 before, 3 after; rows identical |
| Edges preserved | PASS | 2 before, 2 after; rows identical |
| Imports preserved | PASS | 2 before, 2 after; rows identical |
| Metadata preserved | PASS | 6 rows before and after; values identical |
| Existing imports default value | PASS | Both existing imports have `missing_internal = 0` |
| External import remains external | PASS | `external_pkg.call` remains `EXTERNAL_OR_BUILTIN` |
| Duplicate edges | PASS | 0 |
| Orphaned target IDs | PASS | 0 |
| Foreign key check | PASS | Empty |
| Reopen idempotence | PASS | 3 reopen cycles, all version 4, identical counts |
| Migration rerun corruption | PASS | No duplicate column, no edge or symbol changes |

Note: the v3-to-v4 migration intentionally clears `files.sha256` to force a reindex on the next indexing run. Symbols, edges, imports, and metadata are preserved.

## 2. Deleted and Recreated Internal Module

Temporary lifecycle fixture:

```python
# database.py
def fetch_value(value):
    return value

# service.py
from database import fetch_value as fv

def load_record(value):
    return fv(value)

# main.py
from service import load_record

def run():
    return load_record("test")
```

Additional controls:

- `thirdparty.py` with a genuine missing `import external_pkg`
- Empty `empty.py`
- Schema v4 database

Result: **26 PASS, 0 FAIL**.

| Phase | Check | Result |
| --- | --- | --- |
| Initial | `service.load_record -> fv` is `EXACT_IMPORT` to `fetch_value` | PASS |
| Initial | `main.run -> load_record` is `EXACT_IMPORT` | PASS |
| Initial | Third-party call is `EXTERNAL_OR_BUILTIN` | PASS |
| Initial | No duplicate or orphaned edges | PASS |
| Initial | Empty file has a manifest row with size 0 | PASS |
| Initial | `fast_changes` reports a clean tree | PASS |
| Delete | `fv` becomes `UNRESOLVED` | PASS |
| Delete | `missing_internal = 1` | PASS |
| Delete | Third-party call remains external | PASS |
| Delete | Deleted symbols and stale target IDs absent | PASS |
| Delete | No duplicate edges | PASS |
| Full relink | `fv` remains `UNRESOLVED` | PASS |
| Full relink | `missing_internal` remains 1 | PASS |
| Full relink | Third-party call remains external | PASS |
| Recreate | `fv` returns to `EXACT_IMPORT` to recreated `fetch_value` | PASS |
| Recreate | `missing_internal` clears to 0 | PASS |
| Recreate | Third-party call remains external | PASS |
| Recreate | No duplicate or orphaned edges | PASS |
| Callers | `find_callers("fetch_value")` returns `load_record` with `EXACT_IMPORT` | PASS |
| Blast radius | `fetch_value` has 2 affected symbols in 2 files | PASS |
| Blast radius | Verdict is `SAFE` for 2 transitive callers | PASS |
| Clean scan | `fast_changes` reports no changes | PASS |
| Auto-sync false | Clean repository returns `stale=false`, `auto_synced=false` | PASS |
| Auto-sync true | Clean repository returns `stale=false`, `auto_synced=false` | PASS |
| Schema | `user_version = 4` and `missing_internal` present | PASS |
| Final integrity | No duplicates or orphaned edges | PASS |

The initial full index had one exact local edge, one exact transitive edge, and one external third-party edge.

## 3. Third-Party Import Control

The missing third-party import remained `EXTERNAL_OR_BUILTIN` in every phase:

- Before deleting `database.py`
- After deleting `database.py`
- After a full relink pass
- After recreating `database.py`
- After final incremental indexing

It was never reclassified as `UNRESOLVED` and never acquired a `callee_symbol_id`.

## 4. Final Verification

| Check | Result | Evidence |
| --- | --- | --- |
| `ruff check src benchmarks tests` | PASS | All checks passed |
| `pip check` | PASS | No broken requirements found |
| Full test suite | PASS | 66 passed in 8.33 s |
| Targeted regressions | PASS | 4 selected tests passed |
| Schema version | PASS | 4 |
| `missing_internal` column | PASS | Present |
| Empty-file behavior | PASS | Manifest row, clean scan, auto-sync checks |
| Clean repository `fast_changes` | PASS | `dirty=false`, no new/modified/deleted files, 16 scanned |
| `auto_sync=false` | PASS | `stale=false`, `auto_synced=false` |
| `auto_sync=true` | PASS | `stale=false`, `auto_synced=false` |

`doctor` reported:

```text
Schema: 4
FTS5: True
Files: 16
Symbols: 327
Edges: 2916
Imports: 236
Git HEAD: ff027a0
```

Current index tier counts:

```text
DYNAMIC_ATTRIBUTE=2
DYNAMIC_CALLBACK=2
EXACT_IMPORT=157
EXTERNAL_OR_BUILTIN=2225
NAME_FALLBACK=157
SAME_CLASS_OR_FILE=373
UNRESOLVED=0
```

## 5. Failures and Limitations

No product failures were found in this validation pass.

One validation-script expectation was corrected during the run: a target with two transitive callers correctly classifies as `SAFE`, not `CAUTION`.

Limitations:

- The v3 migration fixture is small and synthetic, generated from HEAD. It is not a production-sized database.
- The migration intentionally clears file hashes, so the next index reparses files.
- This validation does not cover real fastembed model loading, Windows or Linux, large repositories, or concurrent WAL writers.
- These checks do not independently establish overall release readiness.

## 6. Final Git Status

```text
HEAD: ff027a0

 M README.md
 M src/ast_squeeze_mcp/cli.py
 M src/ast_squeeze_mcp/db.py
 M src/ast_squeeze_mcp/indexer.py
 M tests/test_cli.py
 M tests/test_indexer.py
 M tests/test_server.py
?? AST_SQUEEZE_VALIDATION.md
?? AST_SQUEEZE_VALIDATION_V2.md
```

No commit, push, Git initialization, or upload was performed. The v3 archive and all fixtures remained outside the repository.

## Conclusion

**PASS** for the additional schema v4 and incremental-index regression validation.

This conclusion is limited to the checks above and does not by itself certify overall release readiness.
