#!/usr/bin/env python3
"""Real agentic benchmark through OpenCode: baseline vs ast-squeeze MCP.

The primary comparison is organic: baseline and ast-squeeze use the exact same
prompt; the treatment arm additionally has the MCP server and skill installed
and advertised. A separate guided arm explicitly asks the model to load the
skill and reports a ceiling separately.

Datasets:
* CORE-Bench Level-2 (``zhangfw123/CORE-Bench``): issue-to-edit localization.
* CoIR subsets (``CoIR-Retrieval/cosqa`` and optionally ``CoIR-Retrieval/apps``):
  natural-language retrieval over deterministic snippet corpora with decoys.

Every run uses a fresh workspace and OpenCode session. Arms are counterbalanced
within tasks and repeats, tool results and token classes are recorded, and
paired differences include bootstrap confidence intervals.

Nothing is uploaded. Results are written to ``benchmarks/agentic_results.json``.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import math
import os
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ast_squeeze_mcp import __version__
from ast_squeeze_mcp.cli import AGENT_INSTRUCTIONS
from ast_squeeze_mcp.compressor import count_tokens
from ast_squeeze_mcp.memory import (
    available_ram_mb,
    check_available_ram,
    memory_status,
)

CORE_DATASET_ID = "zhangfw123/CORE-Bench"
COIR_DATASETS = {
    "cosqa": "CoIR-Retrieval/cosqa",
    "apps": "CoIR-Retrieval/apps",
}
DEFAULT_CORE_LIMIT = 10
DEFAULT_COIR_LIMIT = 10
DEFAULT_COIR_DECOYS = 190
DEFAULT_SEED = 20261218
DEFAULT_RUN_TIMEOUT_SEC = 300
DEFAULT_REPEATS = 1
DEFAULT_BOOTSTRAP_DRAWS = 4000
DEFAULT_OUTPUT = Path(__file__).resolve().parent / "agentic_results.json"
DEFAULT_FREE_MODEL = "opencode-go/iceman-contributor-free"
CHECKPOINT_SCHEMA_VERSION = 1
ALL_ARMS = ("baseline", "ast_squeeze_organic", "ast_squeeze_guided")
DEFAULT_ARMS = "baseline,ast_squeeze_organic"

# Selected Python repositories and test queries from CORE-Bench Level-2.
CORE_TASK_SPECS: tuple[tuple[str, str], ...] = (
    ("SWE-bench-Live/spulec__freezegun", "spulec__freezegun-576"),
    ("SWE-bench-Live/spulec__freezegun", "spulec__freezegun-582"),
    ("SWE-bench-Live/cyclotruc__gitingest", "cyclotruc__gitingest-115"),
    ("SWE-bench-Live/cyclotruc__gitingest", "cyclotruc__gitingest-134"),
    ("SWE-bench-Live/jazzband__tablib", "jazzband__tablib-613"),
    ("SWE-bench-Live/psf__requests", "psf__requests-6644"),
    ("SWE-bench-Live/MechanicalSoup__MechanicalSoup", "MechanicalSoup__MechanicalSoup-455"),
    ("SWE-bench-Live/scrapy", "scrapy-plugins__scrapy-splash-324"),
    ("SWE-bench-Live/theskumar__python", "theskumar__python-dotenv-563"),
    ("SWE-bench-Live/django__asgiref", "django__asgiref-523"),
)

GLOBAL_MCP_SERVERS = ("context7", "next-devtools", "shadcn")
DOC_RE = re.compile(r"doc_\d{4}\.py")
AST_TOOL_RE = re.compile(
    r"""tools\[["']ast-squeeze["']\]\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)"""
)
CLEAN_ENV_KEYS = (
    "OPENCODE",
    "OPENCODE_SESSION_ID",
    "OPENCODE_CLIENT",
    "OPENCODE_TERMINAL",
    "AI_AGENT",
    "__CFBundleIdentifier",
)
METRIC_KEYS = ("hit_at_1", "hit_at_5", "recall_at_5", "mrr_at_5")
BINARY_METRICS = ("hit_at_1", "hit_at_5")
TOKEN_KEYS = ("input", "cache_read", "cache_write", "output", "reasoning", "total")


class BenchmarkAbort(RuntimeError):
    """Raised when a usage cap, quota error, or repeated failure stops a run."""


@dataclass(slots=True)
class AgentTask:
    task_id: str
    dataset: str
    source: str
    query_id: str
    query: str
    corpus_docs: dict[str, str]
    gold_files: frozenset[str]
    detail: str
    source_provenance: dict[str, dict[str, Any]] = field(default_factory=dict)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "code", "content"):
            if isinstance(value.get(key), str):
                return value[key]
    return ""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def _sha256_json(value: Any) -> str:
    return _sha256_text(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_file_info(dataset_id: str, path: str, local: str) -> dict[str, Any]:
    local_path = Path(local)
    snapshot_match = re.search(r"/snapshots/([0-9a-f]{40})/", str(local_path))
    return {
        "dataset": dataset_id,
        "path": path,
        "sha256": _sha256_file(local_path),
        "size_bytes": local_path.stat().st_size,
        "snapshot_revision": snapshot_match.group(1) if snapshot_match else None,
    }


def _download_jsonl(
    dataset_id: str,
    path: str,
    provenance: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    from huggingface_hub import hf_hub_download

    local = hf_hub_download(dataset_id, path, repo_type="dataset")
    if provenance is not None:
        provenance[path] = _source_file_info(dataset_id, path, local)
    with open(local, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _download_parquet(
    dataset_id: str,
    path: str,
    provenance: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    import pyarrow.parquet as pq
    from huggingface_hub import hf_hub_download

    local = hf_hub_download(dataset_id, path, repo_type="dataset")
    if provenance is not None:
        provenance[path] = _source_file_info(dataset_id, path, local)
    return list(pq.read_table(local).to_pylist())


def _workspace_manifest(path: Path) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    total_bytes = 0
    if path.is_dir():
        for file_path in sorted(p for p in path.rglob("*") if p.is_file()):
            try:
                size = file_path.stat().st_size
                digest = _sha256_file(file_path)
            except OSError:
                continue
            relative = file_path.relative_to(path).as_posix()
            files.append({"path": relative, "size_bytes": size, "sha256": digest})
            total_bytes += size
    return {
        "sha256": _sha256_json(files),
        "file_count": len(files),
        "bytes": total_bytes,
        "files": files,
    }


def _task_state_manifest(path: Path, task: AgentTask) -> dict[str, Any]:
    """Hash only the task corpus files, excluding harness/treatment metadata."""
    files: list[dict[str, Any]] = []
    total_bytes = 0
    for filename in sorted(task.corpus_docs):
        file_path = path / filename
        size = file_path.stat().st_size
        files.append(
            {
                "path": filename,
                "size_bytes": size,
                "sha256": _sha256_file(file_path),
            }
        )
        total_bytes += size
    return {
        "sha256": _sha256_json(files),
        "file_count": len(files),
        "bytes": total_bytes,
    }


def _clean_doc(text: str) -> str:
    text = text.replace("\x00", "")
    if not text.endswith("\n"):
        text += "\n"
    return text


def _safe_id(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("_")


def load_core_tasks(limit: int) -> list[AgentTask]:
    """Materialize selected CORE-Bench Level-2 issue-to-edit localization tasks."""
    selected = CORE_TASK_SPECS[:limit] if limit > 0 else CORE_TASK_SPECS
    by_repo: dict[str, list[str]] = {}
    for repo, query_id in selected:
        by_repo.setdefault(repo, []).append(query_id)

    tasks: list[AgentTask] = []
    for repo, query_ids in by_repo.items():
        base = f"data/LEVEL-2/{repo}/"
        provenance: dict[str, dict[str, Any]] = {}
        corpus = _download_jsonl(
            CORE_DATASET_ID, base + "corpus.jsonl", provenance=provenance
        )
        queries = _download_jsonl(
            CORE_DATASET_ID, base + "queries.jsonl", provenance=provenance
        )
        qrels = _download_jsonl(
            CORE_DATASET_ID, base + "qrels.jsonl", provenance=provenance
        )

        id_to_file: dict[str, str] = {}
        corpus_docs: dict[str, str] = {}
        for index, doc in enumerate(corpus, start=1):
            doc_id = str(doc.get("_id"))
            filename = f"doc_{index:04d}.py"
            id_to_file[doc_id] = filename
            corpus_docs[filename] = _clean_doc(_as_text(doc.get("text")))

        query_map = {str(row.get("_id")): row for row in queries}
        gold_by_query: dict[str, set[str]] = {}
        for row in qrels:
            try:
                score = float(row.get("score", 1))
            except (TypeError, ValueError):
                score = 1.0
            if score <= 0:
                continue
            gold_by_query.setdefault(str(row.get("query_id")), set()).add(
                str(row.get("corpus_id"))
            )

        for query_id in query_ids:
            if query_id not in query_map:
                raise RuntimeError(f"CORE-Bench query not found: {repo} {query_id}")
            gold_ids = gold_by_query.get(query_id, set())
            gold_files = frozenset(
                id_to_file[corpus_id] for corpus_id in gold_ids if corpus_id in id_to_file
            )
            if not gold_files:
                raise RuntimeError(f"CORE-Bench query has no usable qrels: {query_id}")
            query = _as_text(query_map[query_id].get("text")).strip()
            if not query:
                raise RuntimeError(f"CORE-Bench query has empty text: {query_id}")
            tasks.append(
                AgentTask(
                    task_id=f"core_{_safe_id(repo.split('/')[-1])}_{_safe_id(query_id)}",
                    dataset="core_bench_l2",
                    source=repo,
                    query_id=query_id,
                    query=query,
                    corpus_docs=corpus_docs,
                    gold_files=gold_files,
                    detail=f"{len(corpus_docs)} corpus documents",
                    source_provenance=dict(provenance),
                )
            )
    return tasks


def load_coir_tasks(
    limit: int, *, decoys: int, seed: int, dataset: str = "cosqa"
) -> list[AgentTask]:
    """Materialize CoIR test queries against a fixed gold+decoy snippet corpus."""
    if dataset not in COIR_DATASETS:
        raise RuntimeError(f"Unknown CoIR dataset: {dataset}")
    dataset_id = COIR_DATASETS[dataset]
    provenance: dict[str, dict[str, Any]] = {}
    queries = _download_parquet(
        dataset_id,
        "queries/queries-00000-of-00001.parquet",
        provenance=provenance,
    )
    corpus = _download_parquet(
        dataset_id,
        "corpus/corpus-00000-of-00001.parquet",
        provenance=provenance,
    )
    test = _download_parquet(
        dataset_id,
        "data/test-00000-of-00001.parquet",
        provenance=provenance,
    )

    query_map = {
        str(row.get("_id")): _as_text(row.get("text")).strip() for row in queries
    }
    corpus_map = {str(row.get("_id")): _as_text(row.get("text")) for row in corpus}

    qrels = []
    for row in test:
        try:
            score = float(row.get("score", 1))
        except (TypeError, ValueError):
            score = 1.0
        if score > 0:
            qrels.append(row)
    selected_qrels = qrels[:limit] if limit > 0 else qrels
    if not selected_qrels:
        raise RuntimeError(f"No CoIR {dataset} test queries selected")

    gold_ids = list(dict.fromkeys(str(row["corpus-id"]) for row in selected_qrels))
    missing = [corpus_id for corpus_id in gold_ids if corpus_id not in corpus_map]
    if missing:
        raise RuntimeError(f"CoIR gold corpus ids missing from {dataset}: {missing[:3]}")

    gold_set = set(gold_ids)
    remaining = [corpus_id for corpus_id in corpus_map if corpus_id not in gold_set]
    rng = random.Random(f"{seed}:{dataset}")
    decoy_ids = rng.sample(remaining, min(max(0, decoys), len(remaining)))
    chosen = list(dict.fromkeys([*gold_ids, *decoy_ids]))
    rng.shuffle(chosen)

    id_to_file: dict[str, str] = {}
    corpus_docs: dict[str, str] = {}
    for index, corpus_id in enumerate(chosen, start=1):
        filename = f"doc_{index:04d}.py"
        id_to_file[corpus_id] = filename
        corpus_docs[filename] = _clean_doc(corpus_map[corpus_id])

    tasks: list[AgentTask] = []
    for row in selected_qrels:
        query_id = str(row["query-id"])
        query = query_map.get(query_id, "")
        if not query:
            raise RuntimeError(f"CoIR {dataset} query has empty text: {query_id}")
        gold_id = str(row["corpus-id"])
        tasks.append(
            AgentTask(
                task_id=f"coir_{dataset}_{_safe_id(query_id)}",
                dataset=f"coir_{dataset}",
                source=dataset_id,
                query_id=query_id,
                query=query,
                corpus_docs=corpus_docs,
                gold_files=frozenset({id_to_file[gold_id]}),
                detail=(
                    f"{len(corpus_docs)} corpus documents "
                    f"({len(decoy_ids)} deterministic decoys)"
                ),
                source_provenance=dict(provenance),
            )
        )
    return tasks


def _task_corpus_sha256(task: AgentTask) -> str:
    files = [
        {"path": name, "sha256": _sha256_text(text)}
        for name, text in sorted(task.corpus_docs.items())
    ]
    return _sha256_json(files)


def _task_manifest_entry(task: AgentTask, arms: list[str]) -> dict[str, Any]:
    corpus_sha = _task_corpus_sha256(task)
    prompt_hashes = {
        arm: {
            "sha256": _sha256_text(build_prompt(task, arm)),
            "chars": len(build_prompt(task, arm)),
        }
        for arm in arms
    }
    return {
        "task_id": task.task_id,
        "dataset": task.dataset,
        "source": task.source,
        "query_id": task.query_id,
        "detail": task.detail,
        "corpus_files": len(task.corpus_docs),
        "corpus_sha256": corpus_sha,
        "query_sha256": _sha256_text(task.query),
        "gold_files": sorted(task.gold_files),
        "prompt_hashes": prompt_hashes,
        "source_provenance": task.source_provenance,
    }


def _treatment_config_template() -> dict[str, Any]:
    base_servers = {
        name: {"type": "local", "command": ["true"], "disabled": True}
        for name in GLOBAL_MCP_SERVERS
    }
    return {
        "mcp": {
            "servers": {
                **base_servers,
                "ast-squeeze": {
                    "type": "local",
                    "command": ["<ast-squeeze-mcp>", "serve", "--db", "<index.db>"],
                    "cwd": "repo",
                    "codemode": False,
                },
            }
        },
        "instructions": [".opencode/ast-squeeze.md"],
        "permissions": [
            {"action": "edit", "resource": "*", "effect": "deny"},
            {"action": "webfetch", "resource": "*", "effect": "deny"},
            {"action": "websearch", "resource": "*", "effect": "deny"},
            {"action": "skill", "resource": "ast-squeeze", "effect": "deny"},
        ],
    }


def _baseline_config_template() -> dict[str, Any]:
    return {
        "mcp": {
            "servers": {
                name: {"type": "local", "command": ["true"], "disabled": True}
                for name in GLOBAL_MCP_SERVERS
            }
        },
        "permissions": [
            {"action": "edit", "resource": "*", "effect": "deny"},
            {"action": "webfetch", "resource": "*", "effect": "deny"},
            {"action": "websearch", "resource": "*", "effect": "deny"},
        ],
    }


def _model_identity(model: str) -> dict[str, Any]:
    provider_alias, separator, model_alias = model.partition("/")
    if not separator:
        provider_alias, model_alias = "", model
    return {
        "alias": model,
        "provider_alias": provider_alias or None,
        "model_alias": model_alias,
        "variant": None,
        "options": {},
        "thinking_settings": None,
        "upstream_model_id": None,
        "revision": None,
        "snapshot": None,
        "limitations": (
            "OpenCode 2.5.1's JSON event stream and local model catalog expose only "
            "the configured model alias (plus OpenAI-compatible reasoning token "
            "counts); no backend model identifier, immutable revision/snapshot, "
            "provider request identifier, or thinking-setting value was present. "
            "Per-message timestamps in results are OpenCode event timestamps, not "
            "provider HTTP request timestamps. Results are alias-pinned, not "
            "backend-model-revision-pinned."
        ),
    }


def _build_experiment_manifest(
    *,
    args: argparse.Namespace,
    tasks: list[AgentTask],
    arms: list[str],
    coir_datasets: list[str],
    opencode_bin: Path,
    mcp_bin: Path,
    skill_text: str,
    opencode_version: str,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    task_entries = [_task_manifest_entry(task, arms) for task in tasks]
    scoring_spec = {
        "metrics": list(METRIC_KEYS),
        "top_k": 5,
        "recall_at_5": "hits / len(gold_files)",
        "mrr_at_5": "1 / first_gold_rank",
    }
    suite_sha = _sha256_json(
        {
            "tasks": sorted(task_entries, key=lambda entry: entry["task_id"]),
            "scoring": scoring_spec,
        }
    )
    prompt_templates = {
        arm: build_prompt(
            AgentTask(
                task_id="template",
                dataset="core_bench_l2",
                source="",
                query_id="",
                query="{query}",
                corpus_docs={},
                gold_files=frozenset(),
                detail="",
            ),
            arm,
        )
        for arm in arms
    }
    baseline_config = _baseline_config_template()
    treatment_config = _treatment_config_template()
    model_identity = _model_identity(args.model)
    config_identity = {
        "model": args.model,
        "model_identity": model_identity,
        "opencode": {
            "path": str(opencode_bin.resolve()),
            "version": opencode_version,
            "sha256": _sha256_file(opencode_bin),
        },
        "mcp_bin": {"path": str(mcp_bin.resolve()), "sha256": _sha256_file(mcp_bin)},
        "harness_script_sha256": _sha256_file(Path(__file__).resolve()),
        "skill_sha256": _sha256_text(skill_text),
        "agent_instructions_sha256": _sha256_text(AGENT_INSTRUCTIONS),
        "arms": arms,
        "repeats": args.repeats,
        "timeout_sec": args.timeout_sec,
        "seed": args.seed,
        "task_order": args.task_order,
        "schedule_seed": args.schedule_seed,
        "coir_datasets": coir_datasets,
        "coir_decoys": args.coir_decoys,
        "caps": {
            "max_total_tokens": args.max_total_tokens,
            "max_cost_usd": args.max_cost_usd,
            "max_consecutive_errors": args.max_consecutive_errors,
            "continue_on_errors": args.continue_on_errors,
        },
        "prompt_templates": prompt_templates,
        "baseline_config": baseline_config,
        "treatment_config": treatment_config,
        "baseline_config_sha256": _sha256_json(baseline_config),
        "treatment_config_sha256": _sha256_json(treatment_config),
    }
    config_sha = _sha256_json(config_identity)
    manifest = {
        "manifest_version": 3,
        "suite_sha256": suite_sha,
        "config_sha256": config_sha,
        "experiment_id": _sha256_json({"suite": suite_sha, "config": config_sha}),
        "scoring": scoring_spec,
        "model": args.model,
        "model_identity": model_identity,
        "opencode": config_identity["opencode"],
        "mcp_bin": config_identity["mcp_bin"],
        "harness_script_sha256": config_identity["harness_script_sha256"],
        "skill_sha256": config_identity["skill_sha256"],
        "agent_instructions_sha256": config_identity["agent_instructions_sha256"],
        "arms": arms,
        "repeats": args.repeats,
        "timeout_sec": args.timeout_sec,
        "seed": args.seed,
        "task_order": args.task_order,
        "schedule_seed": args.schedule_seed,
        "coir_datasets": coir_datasets,
        "coir_decoys": args.coir_decoys,
        "caps": config_identity["caps"],
        "prompt_templates": prompt_templates,
        "baseline_config": baseline_config,
        "treatment_config": treatment_config,
        "baseline_config_sha256": config_identity["baseline_config_sha256"],
        "treatment_config_sha256": config_identity["treatment_config_sha256"],
        "tasks": task_entries,
    }
    return manifest, {entry["task_id"]: entry for entry in task_entries}


def build_prompt(task: AgentTask, arm: str) -> str:
    if task.dataset == "core_bench_l2":
        instruction = (
            f"Issue / change request:\n{task.query}\n\n"
            "Identify the file(s) that must be modified to implement this issue."
        )
    else:
        instruction = (
            f"Programming question:\n{task.query}\n\n"
            "Identify the file that contains code answering this question."
        )
    if arm == "ast_squeeze_guided":
        tool_hint = (
            "Load the ast-squeeze skill first and use its MCP code navigation tools "
            "(search_symbols, analyze_blast_radius, find_callers, find_callees, "
            "get_symbol_body) to locate the relevant code. Avoid repository-wide shell "
            "exploration and reading full files."
        )
    else:
        tool_hint = (
            "Use the available repository search and code navigation tools efficiently, "
            "including any relevant installed skill."
        )
    return (
        "You are in a repository checkout whose files are named doc_XXXX.py.\n\n"
        f"{instruction}\n\n"
        f"{tool_hint} Do not modify any files. Do not use the web.\n\n"
        "Return only a JSON object listing all relevant filenames, up to 5, ordered "
        "most relevant first. Do not stop after the first match when multiple files "
        'are involved, for example: {"files": ["doc_0001.py", "doc_0002.py"]}. '
        "The files must exist in the workspace.\n"
    )


def _clean_env(cwd: Path | None = None) -> dict[str, str]:
    env = os.environ.copy()
    for key in CLEAN_ENV_KEYS:
        env.pop(key, None)
    if cwd is not None:
        # OpenCode resolves its workspace Location from PWD rather than the
        # subprocess cwd, so keep PWD aligned when spawning from Python.
        env["PWD"] = str(cwd)
    return env


def _resolve_mcp_bin() -> Path:
    found = shutil.which("ast-squeeze-mcp")
    if found:
        return Path(found).resolve()
    candidate = Path(sys.executable).parent / "ast-squeeze-mcp"
    if candidate.exists():
        return candidate.resolve()
    raise RuntimeError(
        "ast-squeeze-mcp executable not found; activate the project venv or pass --mcp-bin"
    )


def _resolve_skill_text() -> str:
    skill_path = Path(__file__).resolve().parents[1] / "skills/ast-squeeze/SKILL.md"
    if not skill_path.exists():
        raise RuntimeError(f"Bundled skill not found: {skill_path}")
    return skill_path.read_text(encoding="utf-8")


def _write_workspace(
    root: Path,
    task: AgentTask,
    arm: str,
    *,
    run_label: str,
    model: str,
    mcp_bin: Path,
    skill_text: str,
) -> tuple[Path, Path | None, float]:
    task_root = root / task.task_id / run_label
    repo_dir = task_root / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    for filename, text in task.corpus_docs.items():
        (repo_dir / filename).write_text(text, encoding="utf-8")

    servers: dict[str, Any] = {
        name: {"type": "local", "command": ["true"], "disabled": True}
        for name in GLOBAL_MCP_SERVERS
    }
    db_path: Path | None = None
    if arm != "baseline":
        db_path = task_root / "index.db"
        servers["ast-squeeze"] = {
            "type": "local",
            "cwd": str(repo_dir),
            "command": [str(mcp_bin), "serve", "--db", str(db_path)],
            "codemode": False,
        }
        skill_dir = repo_dir / ".opencode/skills/ast-squeeze"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(skill_text, encoding="utf-8")
        (repo_dir / ".opencode/ast-squeeze.md").write_text(
            AGENT_INSTRUCTIONS, encoding="utf-8"
        )

    permissions = [
        {"action": "edit", "resource": "*", "effect": "deny"},
        {"action": "webfetch", "resource": "*", "effect": "deny"},
        {"action": "websearch", "resource": "*", "effect": "deny"},
    ]
    if arm != "baseline":
        permissions.append(
            {"action": "skill", "resource": "ast-squeeze", "effect": "deny"}
        )
    config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "model": model,
        "mcp": {"servers": servers},
        "permissions": permissions,
    }
    if arm != "baseline":
        config["instructions"] = [".opencode/ast-squeeze.md"]
    (repo_dir / "opencode.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )

    index_seconds = 0.0
    if db_path is not None:
        started = time.monotonic()
        proc = subprocess.run(
            [str(mcp_bin), "index", str(repo_dir), "--db", str(db_path), "--force"],
            capture_output=True,
            text=True,
            timeout=120,
            env=_clean_env(),
            check=False,
        )
        index_seconds = time.monotonic() - started
        if proc.returncode != 0:
            detail = proc.stderr[-500:] or proc.stdout[-500:]
            raise RuntimeError(f"Pre-index failed for {task.task_id}: {detail}")
    return repo_dir, db_path, index_seconds


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(os.getpgid(proc.pid), getattr(signal, "SIGKILL", signal.SIGTERM))
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    with contextlib.suppress(OSError):
        proc.kill()


def _run_subprocess(
    cmd: list[str], *, cwd: Path, timeout_sec: int
) -> tuple[int, str, str, bool, float]:
    started = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_clean_env(cwd),
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc)
        stdout, stderr = proc.communicate()
    elapsed = time.monotonic() - started
    code = int(proc.returncode if proc.returncode is not None else -1)
    return code, stdout, stderr, timed_out, elapsed


def parse_answer(answer: str) -> tuple[list[str], str]:
    candidates: list[str] = []
    data: Any = None
    raw = answer.strip()
    mode = "none"
    if not raw:
        return [], mode
    try:
        data = json.loads(raw)
        mode = "json"
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.S)
        if match:
            try:
                data = json.loads(match.group(0))
                mode = "json_embedded"
            except json.JSONDecodeError:
                data = None
    if isinstance(data, dict):
        value = data.get("files")
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    candidates.extend(DOC_RE.findall(item))
    if not candidates:
        candidates = DOC_RE.findall(answer)
        if candidates and mode == "none":
            mode = "regex"
    if not candidates:
        return [], "none"
    return list(dict.fromkeys(candidates)), mode


def parse_predicted_files(answer: str) -> list[str]:
    return parse_answer(answer)[0]


def score_prediction(predicted: list[str], gold_files: frozenset[str]) -> dict[str, float]:
    top = predicted[:5]
    gold = set(gold_files)
    first_rank = next(
        (index + 1 for index, filename in enumerate(top) if filename in gold), None
    )
    hits = len(set(top) & gold)
    return {
        "hit_at_1": 1.0 if top and top[0] in gold else 0.0,
        "hit_at_5": 1.0 if hits else 0.0,
        "recall_at_5": round(hits / len(gold), 4) if gold else 0.0,
        "mrr_at_5": round(1.0 / first_rank, 4) if first_rank else 0.0,
    }


def _tool_output_text(output: Any) -> str:
    if output is None:
        return ""
    if isinstance(output, str):
        return output
    try:
        return json.dumps(output, default=str)
    except TypeError:
        return str(output)


def _normalize_ast_tool_name(tool_name: str) -> str | None:
    for prefix in ("ast-squeeze_", "ast_squeeze_"):
        if tool_name.startswith(prefix):
            return tool_name[len(prefix) :]
    return None


def _tool_duration_ms(state: dict[str, Any]) -> float:
    raw_time = state.get("time")
    if isinstance(raw_time, dict):
        start = raw_time.get("start")
        end = raw_time.get("end")
        if isinstance(start, (int, float)) and isinstance(end, (int, float)) and end >= start:
            return float(end - start)
    for key in ("duration_ms", "duration"):
        value = state.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return 0.0


def parse_run_output(
    stdout: str,
    stderr: str,
    *,
    returncode: int,
    timed_out: bool,
    elapsed_sec: float,
    gold_files: frozenset[str],
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    parse_errors = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            parse_errors += 1
            continue
        if isinstance(event, dict):
            events.append(event)

    session_id: str | None = None
    session_ids: list[str] = []
    message_ids: list[str] = []
    part_ids: list[str] = []
    tool_call_ids: list[str] = []
    provider_ids: list[str] = []
    model_ids: list[str] = []
    model_variants: list[str] = []
    provider_request_ids: list[str] = []
    message_timings: dict[str, dict[str, Any]] = {}
    message_timestamps: list[float] = []
    input_tokens = 0
    output_tokens = 0
    reasoning_tokens = 0
    cache_read = 0
    cache_write = 0
    cost = 0.0
    steps = 0
    tool_calls = 0
    tool_counts: Counter[str] = Counter()
    tool_output_by_tool: Counter[str] = Counter()
    tool_output_chars_by_tool: Counter[str] = Counter()
    tool_errors_by_tool: Counter[str] = Counter()
    tool_duration_ms_by_tool: Counter[str] = Counter()
    tool_events: list[dict[str, Any]] = []
    ast_calls = 0
    ast_tool_counts: Counter[str] = Counter()
    skill_loaded = False
    text_by_message: dict[str, str] = {}
    last_text_message: str | None = None
    quota_error = False
    error_events: list[str] = []
    detailed_response_calls = 0

    def append_unique(target: list[str], value: Any) -> None:
        if isinstance(value, str) and value and value not in target:
            target.append(value)

    for event in events:
        event_timestamp = event.get("timestamp")
        timestamp_ms = (
            float(event_timestamp)
            if isinstance(event_timestamp, (int, float))
            else None
        )
        if timestamp_ms is not None:
            message_timestamps.append(timestamp_ms)
        if event.get("sessionID") and session_id is None:
            session_id = str(event["sessionID"])
        append_unique(session_ids, event.get("sessionID"))
        event_type = event.get("type")
        if event_type == "error":
            err = event.get("error") if isinstance(event.get("error"), dict) else {}
            assert isinstance(err, dict)
            message = str(err.get("message") or err.get("type") or "provider error")
            error_events.append(message)
            lowered = message.lower()
            status = err.get("status")
            if (
                str(err.get("type") or "") in {"provider.quota", "provider.ratelimit"}
                or status == 429
                or "usage limit" in lowered
                or "quota" in lowered
                or "rate limit" in lowered
            ):
                quota_error = True
            continue
        part = event.get("part") if isinstance(event.get("part"), dict) else {}
        assert isinstance(part, dict)

        part_message_id = part.get("messageID") or event.get("messageID")
        message_id = str(part_message_id) if part_message_id else ""
        if message_id:
            append_unique(message_ids, message_id)
            timing = message_timings.setdefault(
                message_id,
                {
                    "message_id": message_id,
                    "first_timestamp_ms": None,
                    "last_timestamp_ms": None,
                    "step_start_timestamp_ms": None,
                    "step_finish_timestamp_ms": None,
                    "finish_reason": None,
                },
            )
            if timestamp_ms is not None:
                if timing["first_timestamp_ms"] is None:
                    timing["first_timestamp_ms"] = timestamp_ms
                timing["last_timestamp_ms"] = timestamp_ms
        append_unique(part_ids, part.get("id"))
        append_unique(part_ids, part.get("partID"))
        if event_type == "tool_use":
            append_unique(tool_call_ids, part.get("id") or part.get("partID"))
        for source in (event, part):
            if not isinstance(source, dict):
                continue
            append_unique(
                provider_ids, source.get("providerID") or source.get("providerId")
            )
            append_unique(model_ids, source.get("modelID") or source.get("modelId"))
            append_unique(model_variants, source.get("variant"))
            for key in (
                "requestID",
                "requestId",
                "request_id",
                "responseID",
                "responseId",
                "response_id",
            ):
                append_unique(provider_request_ids, source.get(key))
            model_obj = source.get("model")
            if isinstance(model_obj, dict):
                append_unique(
                    provider_ids,
                    model_obj.get("providerID") or model_obj.get("providerId"),
                )
                append_unique(
                    model_ids, model_obj.get("id") or model_obj.get("modelID")
                )
                append_unique(model_variants, model_obj.get("variant"))

        if event_type == "step_start":
            if message_id and timestamp_ms is not None:
                message_timings[message_id]["step_start_timestamp_ms"] = timestamp_ms
        elif event_type == "step_finish":
            if message_id:
                if timestamp_ms is not None:
                    message_timings[message_id]["step_finish_timestamp_ms"] = timestamp_ms
                message_timings[message_id]["finish_reason"] = part.get("reason")
            steps += 1
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
            assert isinstance(tokens, dict)
            input_tokens += int(tokens.get("input") or 0)
            output_tokens += int(tokens.get("output") or 0)
            reasoning_tokens += int(tokens.get("reasoning") or 0)
            cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
            assert isinstance(cache, dict)
            cache_read += int(cache.get("read") or 0)
            cache_write += int(cache.get("write") or 0)
            cost += float(part.get("cost") or 0.0)
        elif event_type == "tool_use":
            tool_calls += 1
            tool_name = str(part.get("tool") or "")
            tool_counts[tool_name] += 1
            state = part.get("state") if isinstance(part.get("state"), dict) else {}
            assert isinstance(state, dict)
            tool_input = state.get("input") if isinstance(state.get("input"), dict) else {}
            assert isinstance(tool_input, dict)
            if tool_name == "skill" and tool_input.get("id") == "ast-squeeze":
                skill_loaded = True
            normalized_ast_tool = _normalize_ast_tool_name(tool_name)
            if normalized_ast_tool is not None:
                ast_calls += 1
                ast_tool_counts[normalized_ast_tool] += 1
            code = tool_input.get("code")
            if isinstance(code, str):
                for match in AST_TOOL_RE.finditer(code):
                    ast_calls += 1
                    ast_tool_counts[match.group(1)] += 1
            input_text = json.dumps(tool_input, default=str, sort_keys=True)
            detailed_response_calls += len(
                re.findall(
                    r'response_format["\']?\s*[:=]\s*["\']detailed["\']',
                    input_text,
                )
            )
            output_text = _tool_output_text(state.get("output"))
            output_toks = count_tokens(output_text) if output_text else 0
            output_chars = len(output_text)
            tool_output_by_tool[tool_name] += output_toks
            tool_output_chars_by_tool[tool_name] += output_chars
            duration_ms = _tool_duration_ms(state)
            tool_duration_ms_by_tool[tool_name] += duration_ms
            status = str(state.get("status") or "unknown")
            is_error = status not in {"completed", "success"} or bool(state.get("error"))
            if is_error:
                tool_errors_by_tool[tool_name] += 1
            preview = input_text[:140]
            tool_events.append(
                {
                    "tool": tool_name,
                    "status": status,
                    "is_error": is_error,
                    "output_tokens": output_toks,
                    "output_chars": output_chars,
                    "duration_ms": round(duration_ms, 2),
                    "input_preview": preview,
                }
            )
        elif event_type == "text":
            text = str(part.get("text") or "")
            if message_id:
                text_by_message[message_id] = text_by_message.get(message_id, "") + text
                last_text_message = message_id

    answer = text_by_message.get(last_text_message or "", "")
    if not answer:
        text_events = [event for event in events if event.get("type") == "text"]
        if text_events:
            last_part = text_events[-1].get("part") or {}
            if isinstance(last_part, dict):
                answer = str(last_part.get("text") or "")
    predicted, answer_parse_mode = parse_answer(answer)
    metrics = score_prediction(predicted, gold_files)
    error: str | None = None
    if error_events:
        error = error_events[-1][:1000]
    elif returncode != 0 or timed_out:
        error = stderr.strip()[-1000:] or f"opencode exited with code {returncode}"
    elif not events:
        error = stderr.strip()[-1000:] or "no JSON events emitted by opencode"
    elif not answer:
        error = "opencode run produced no assistant text"

    if timed_out:
        run_status = "timeout"
        error_type: str | None = "timeout"
    elif quota_error:
        run_status = "quota_error"
        error_type = "quota_error"
    elif error_events:
        run_status = "provider_error"
        error_type = "provider_error"
    elif returncode != 0:
        run_status = "nonzero_exit"
        error_type = "nonzero_exit"
    elif not events:
        run_status = "no_events"
        error_type = "no_events"
    elif not answer:
        run_status = "no_answer"
        error_type = "no_answer"
    else:
        run_status = "completed"
        error_type = None
    answer_parsed = bool(predicted)
    task_completed = (
        run_status == "completed"
        and answer_parse_mode in {"json", "json_embedded"}
        and bool(predicted)
    )

    tool_output_tokens = sum(tool_output_by_tool.values())
    tool_output_chars = sum(tool_output_chars_by_tool.values())
    return {
        "session_id": session_id,
        "session_ids": session_ids,
        "message_ids": message_ids,
        "part_ids": part_ids,
        "tool_call_ids": tool_call_ids,
        "message_timings": list(message_timings.values()),
        "first_event_timestamp_ms": (
            message_timestamps[0] if message_timestamps else None
        ),
        "last_event_timestamp_ms": (
            message_timestamps[-1] if message_timestamps else None
        ),
        "provider_ids": provider_ids,
        "model_ids": model_ids,
        "model_variants": model_variants,
        "provider_request_ids": provider_request_ids,
        "event_count": len(events),
        "returncode": returncode,
        "timed_out": timed_out,
        "status": run_status,
        "error_type": error_type,
        "error": error,
        "quota_error": quota_error,
        "parse_errors": parse_errors,
        "answer": answer[:4000],
        "answer_parse_mode": answer_parse_mode,
        "answer_parsed": answer_parsed,
        "task_completed": task_completed,
        "predicted_files": predicted[:20],
        "metrics": metrics,
        "elapsed_sec": round(elapsed_sec, 2),
        "attempt": 0,
        "retries": 0,
        "tokens": {
            "input": input_tokens,
            "cache_read": cache_read,
            "cache_write": cache_write,
            "output": output_tokens,
            "reasoning": reasoning_tokens,
            "total": (
                input_tokens
                + cache_read
                + cache_write
                + output_tokens
                + reasoning_tokens
            ),
            "steps": steps,
        },
        "cost": cost,
        "tool_calls": tool_calls,
        "tool_counts": dict(tool_counts),
        "tool_output_tokens": tool_output_tokens,
        "tool_output_by_tool": dict(tool_output_by_tool),
        "tool_output_chars": tool_output_chars,
        "tool_output_chars_by_tool": dict(tool_output_chars_by_tool),
        "tool_duration_ms_total": round(sum(tool_duration_ms_by_tool.values()), 2),
        "tool_duration_ms_by_tool": {
            key: round(value, 2) for key, value in tool_duration_ms_by_tool.items()
        },
        "tool_errors": sum(tool_errors_by_tool.values()),
        "tool_errors_by_tool": dict(tool_errors_by_tool),
        "tool_events": tool_events,
        "detailed_response_calls": detailed_response_calls,
        "ast_squeeze_calls": ast_calls,
        "ast_squeeze_tools": dict(ast_tool_counts),
        "skill_loaded": skill_loaded,
    }


def _write_trace_archive(
    stdout: str, stderr: str, trace_base: Path
) -> dict[str, Any]:
    trace_base.parent.mkdir(parents=True, exist_ok=True)
    stdout_bytes = stdout.encode("utf-8")
    stderr_bytes = stderr.encode("utf-8")
    stdout_gz = gzip.compress(stdout_bytes, compresslevel=9, mtime=0)
    stdout_path = Path(f"{trace_base}.jsonl.gz")
    stdout_path.write_bytes(stdout_gz)
    info: dict[str, Any] = {
        "trace_path": str(stdout_path),
        "trace_sha256": _sha256_bytes(stdout_bytes),
        "trace_archive_sha256": _sha256_bytes(stdout_gz),
        "trace_bytes": len(stdout_bytes),
        "trace_archive_bytes": len(stdout_gz),
        "stderr_bytes": len(stderr_bytes),
    }
    if stderr_bytes:
        stderr_gz = gzip.compress(stderr_bytes, compresslevel=9, mtime=0)
        stderr_path = Path(f"{trace_base}.stderr.gz")
        stderr_path.write_bytes(stderr_gz)
        info.update(
            {
                "stderr_path": str(stderr_path),
                "stderr_sha256": _sha256_bytes(stderr_bytes),
                "stderr_archive_sha256": _sha256_bytes(stderr_gz),
            }
        )
    return info


def run_agent_once(
    *,
    opencode_bin: Path,
    model: str,
    repo_dir: Path,
    task: AgentTask,
    arm: str,
    repeat: int,
    timeout_sec: int,
    trace_base: Path | None = None,
) -> dict[str, Any]:
    prompt = build_prompt(task, arm)
    workspace_before = _workspace_manifest(repo_dir)
    task_state_before = _task_state_manifest(repo_dir, task)
    title = f"agentic-bench-{task.task_id}-{arm}-r{repeat}"[:120]
    cmd = [
        str(opencode_bin),
        "run",
        "--standalone",
        "--format",
        "json",
        "--auto",
        "--model",
        model,
        "--title",
        title,
        prompt,
    ]
    returncode, stdout, stderr, timed_out, elapsed = _run_subprocess(
        cmd, cwd=repo_dir, timeout_sec=timeout_sec
    )
    workspace_after = _workspace_manifest(repo_dir)
    task_state_after = _task_state_manifest(repo_dir, task)
    result = parse_run_output(
        stdout,
        stderr,
        returncode=returncode,
        timed_out=timed_out,
        elapsed_sec=elapsed,
        gold_files=task.gold_files,
    )
    result.update(
        {
            "model": model,
            "prompt_sha256": _sha256_text(prompt),
            "workspace_before_sha256": workspace_before["sha256"],
            "workspace_before_files": workspace_before["file_count"],
            "workspace_before_bytes": workspace_before["bytes"],
            "workspace_after_sha256": workspace_after["sha256"],
            "workspace_after_files": workspace_after["file_count"],
            "workspace_after_bytes": workspace_after["bytes"],
            "workspace_changed": workspace_before["sha256"] != workspace_after["sha256"],
            "task_state_before_sha256": task_state_before["sha256"],
            "task_state_files": task_state_before["file_count"],
            "task_state_bytes": task_state_before["bytes"],
            "task_state_after_sha256": task_state_after["sha256"],
            "task_state_unchanged": task_state_before["sha256"]
            == task_state_after["sha256"],
        }
    )
    if trace_base is not None:
        result.update(_write_trace_archive(stdout, stderr, trace_base))
    return result


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _stdev(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    mean = _mean(values)
    return math.sqrt(sum((value - mean) ** 2 for value in values) / (len(values) - 1))


def _value_stats(values: list[float]) -> dict[str, float | int]:
    return {
        "mean": round(_mean(values), 4),
        "sd": round(_stdev(values), 4),
        "min": round(min(values), 4) if values else 0.0,
        "max": round(max(values), 4) if values else 0.0,
        "n": len(values),
    }


def _run_status(run: dict[str, Any]) -> str:
    status = run.get("status")
    if isinstance(status, str) and status:
        return status
    return "error" if run.get("error") else "completed"


def aggregate_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    count = max(1, len(runs))
    metrics = {
        key: round(_mean([float(run["metrics"][key]) for run in runs]), 4)
        for key in METRIC_KEYS
    }
    tokens_total = {
        key: sum(int(run["tokens"].get(key) or 0) for run in runs)
        for key in TOKEN_KEYS
    }
    tokens_avg = {key: round(tokens_total[key] / count, 1) for key in TOKEN_KEYS}
    tool_output_tokens = sum(int(run.get("tool_output_tokens") or 0) for run in runs)
    tool_output_by_tool: Counter[str] = Counter()
    for run in runs:
        tool_output_by_tool.update(run.get("tool_output_by_tool") or {})
    errors = [run["error"] for run in runs if run.get("error")]
    status_counts = Counter(_run_status(run) for run in runs)
    tool_calls_values = [float(run["tool_calls"]) for run in runs]
    elapsed_values = [float(run["elapsed_sec"]) for run in runs]
    completed_runs = status_counts.get("completed", 0)
    task_completed_runs = sum(
        1
        for run in runs
        if run.get("task_completed", _run_status(run) == "completed")
    )
    return {
        "runs": runs,
        "runs_count": len(runs),
        "metrics": metrics,
        "metrics_sd": {
            key: round(_stdev([float(run["metrics"][key]) for run in runs]), 4)
            for key in METRIC_KEYS
        },
        "metrics_stats": {
            key: _value_stats([float(run["metrics"][key]) for run in runs])
            for key in METRIC_KEYS
        },
        "pass_all_runs": {
            key: bool(runs) and all(run["metrics"][key] >= 1.0 for run in runs)
            for key in METRIC_KEYS
        },
        "tokens_total": tokens_total,
        "tokens_avg": tokens_avg,
        "tokens_stats": {
            key: _value_stats([float(run["tokens"].get(key) or 0) for run in runs])
            for key in TOKEN_KEYS
        },
        "cost_total": round(sum(float(run.get("cost") or 0.0) for run in runs), 6),
        "tool_calls_avg": round(_mean(tool_calls_values), 2),
        "tool_calls_stats": _value_stats(tool_calls_values),
        "ast_squeeze_calls_avg": round(
            _mean([run["ast_squeeze_calls"] for run in runs]), 2
        ),
        "ast_squeeze_used_rate": round(
            _mean([1.0 if run["ast_squeeze_calls"] > 0 else 0.0 for run in runs]),
            4,
        ),
        "tool_output_tokens_total": tool_output_tokens,
        "tool_output_tokens_avg": round(tool_output_tokens / count, 1),
        "tool_output_tokens_stats": _value_stats(
            [float(run.get("tool_output_tokens") or 0) for run in runs]
        ),
        "tool_output_chars_total": sum(
            int(run.get("tool_output_chars") or 0) for run in runs
        ),
        "tool_output_chars_avg": round(
            _mean([float(run.get("tool_output_chars") or 0) for run in runs]), 1
        ),
        "tool_output_by_tool": dict(tool_output_by_tool),
        "tool_errors_total": sum(int(run.get("tool_errors") or 0) for run in runs),
        "elapsed_sec_avg": round(_mean(elapsed_values), 2),
        "elapsed_sec_total": round(sum(elapsed_values), 2),
        "elapsed_sec_stats": _value_stats(elapsed_values),
        "skill_loaded_rate": round(
            _mean([1.0 if run.get("skill_loaded") else 0.0 for run in runs]), 4
        ),
        "status_counts": dict(status_counts),
        "completed_runs": completed_runs,
        "task_completed_runs": task_completed_runs,
        "failed_runs": len(errors),
        "errors": errors,
    }


def _bootstrap_mean_ci(
    values: list[float],
    *,
    seed: int,
    draws: int,
) -> list[float] | None:
    if not values:
        return None
    if len(set(values)) == 1:
        return [round(values[0], 4), round(values[0], 4)]
    rng = random.Random(seed)
    count = len(values)
    samples = sorted(
        sum(rng.choice(values) for _ in range(count)) / count for _ in range(draws)
    )
    lo = samples[int(0.025 * draws)]
    hi = samples[min(draws - 1, int(0.975 * draws))]
    return [round(lo, 4), round(hi, 4)]


def _cluster_bootstrap_ci(
    task_diffs: list[tuple[str, float]],
    *,
    seed: int,
    draws: int,
) -> list[float] | None:
    groups: dict[str, list[float]] = defaultdict(list)
    for source, diff in task_diffs:
        groups[source].append(diff)
    sources = sorted(groups)
    if len(sources) < 2:
        return None
    rng = random.Random(seed)
    samples = []
    for _ in range(draws):
        picked = [rng.choice(sources) for _ in sources]
        values = [value for source in picked for value in groups[source]]
        samples.append(sum(values) / len(values))
    samples.sort()
    lo = samples[int(0.025 * draws)]
    hi = samples[min(draws - 1, int(0.975 * draws))]
    return [round(lo, 4), round(hi, 4)]


def _runs_by_repeat(task_arm: dict[str, Any]) -> dict[int, dict[str, Any]]:
    mapping: dict[int, dict[str, Any]] = {}
    for index, run in enumerate(task_arm.get("runs", [])):
        repeat = run.get("repeat", index)
        try:
            key = int(repeat)
        except (TypeError, ValueError):
            key = index
        if key in mapping:
            raise RuntimeError(f"Duplicate repeat {key} in task arm runs")
        mapping[key] = run
    return mapping


def _paired_task_rows(
    task_rows: list[dict[str, Any]], arm: str, repeats: int
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Keep only matched baseline/treatment repeats; never impute missing runs."""
    paired_rows: list[dict[str, Any]] = []
    unpaired_task_ids: list[str] = []
    matched_repeat_pairs = 0
    for task in task_rows:
        baseline_runs = _runs_by_repeat(task["arms"]["baseline"])
        arm_runs = _runs_by_repeat(task["arms"][arm])
        common_repeats = sorted(set(baseline_runs) & set(arm_runs))
        if not common_repeats:
            unpaired_task_ids.append(str(task["task_id"]))
            continue
        matched_repeat_pairs += len(common_repeats)
        paired_rows.append(
            {
                **{key: value for key, value in task.items() if key != "arms"},
                "arms": {
                    "baseline": aggregate_runs(
                        [baseline_runs[repeat] for repeat in common_repeats]
                    ),
                    arm: aggregate_runs(
                        [arm_runs[repeat] for repeat in common_repeats]
                    ),
                },
            }
        )
    expected_repeat_pairs = len(task_rows) * repeats
    pairing = {
        "expected_tasks": len(task_rows),
        "paired_tasks": len(paired_rows),
        "unpaired_task_ids": unpaired_task_ids,
        "expected_repeats_per_task": repeats,
        "expected_repeat_pairs": expected_repeat_pairs,
        "matched_repeat_pairs": matched_repeat_pairs,
        "complete": (
            len(paired_rows) == len(task_rows)
            and matched_repeat_pairs == expected_repeat_pairs
        ),
    }
    return paired_rows, pairing


def _hierarchical_bootstrap_ci(
    task_rows: list[dict[str, Any]],
    arm: str,
    pair_value: Any,
    *,
    seed: int,
    draws: int,
) -> list[float] | None:
    """Bootstrap tasks, then paired repeats within each selected task."""
    groups: list[list[float]] = []
    for task in task_rows:
        baseline_runs = _runs_by_repeat(task["arms"]["baseline"])
        arm_runs = _runs_by_repeat(task["arms"][arm])
        values: list[float] = []
        for repeat in sorted(set(baseline_runs) | set(arm_runs)):
            baseline_run = baseline_runs.get(repeat)
            arm_run = arm_runs.get(repeat)
            if baseline_run is None or arm_run is None:
                continue
            value = pair_value(baseline_run, arm_run)
            if value is not None:
                values.append(float(value))
        if values:
            groups.append(values)
    if not groups:
        return None
    flat = [value for group in groups for value in group]
    if len(set(flat)) == 1:
        return [round(flat[0], 4), round(flat[0], 4)]
    rng = random.Random(seed)
    task_count = len(groups)
    samples: list[float] = []
    for _ in range(draws):
        total = 0.0
        for _ in range(task_count):
            group = rng.choice(groups)
            total += rng.choice(group)
        samples.append(total / task_count)
    samples.sort()
    low = samples[int(0.025 * draws)]
    high = samples[min(draws - 1, int(0.975 * draws))]
    return [round(low, 4), round(high, 4)]


def _repeated_measures_report(
    task_rows: list[dict[str, Any]], arms: list[str], repeats: int
) -> dict[str, Any]:
    tasks_report: list[dict[str, Any]] = []
    within: dict[str, dict[str, list[float]]] = {
        arm: {key: [] for key in (*METRIC_KEYS, "tokens_total", "tool_calls", "elapsed_sec")}
        for arm in arms
    }
    for task in task_rows:
        arm_report: dict[str, Any] = {}
        for arm in arms:
            runs = task["arms"][arm].get("runs", [])
            metric_stats = {
                key: _value_stats([float(run["metrics"][key]) for run in runs])
                for key in METRIC_KEYS
            }
            token_total = _value_stats(
                [float(run["tokens"].get("total") or 0) for run in runs]
            )
            tool_calls = _value_stats([float(run["tool_calls"]) for run in runs])
            elapsed = _value_stats([float(run["elapsed_sec"]) for run in runs])
            arm_report[arm] = {
                "runs": len(runs),
                "metrics": metric_stats,
                "tokens_total": token_total,
                "tool_calls": tool_calls,
                "elapsed_sec": elapsed,
                "status_counts": dict(Counter(_run_status(run) for run in runs)),
            }
            for key in METRIC_KEYS:
                within[arm][key].append(float(metric_stats[key]["sd"]))
            within[arm]["tokens_total"].append(float(token_total["sd"]))
            within[arm]["tool_calls"].append(float(tool_calls["sd"]))
            within[arm]["elapsed_sec"].append(float(elapsed["sd"]))
        tasks_report.append(
            {
                "task_id": task["task_id"],
                "dataset": task.get("dataset"),
                "source": task.get("source"),
                "arms": arm_report,
            }
        )
    paired_tasks = sum(
        1
        for task in task_rows
        if all(task["arms"][arm].get("runs") for arm in arms)
    )
    return {
        "n_tasks": len(task_rows),
        "paired_tasks": paired_tasks,
        "repeats_per_task_arm": repeats,
        "tasks": tasks_report,
        "within_task_sd_mean": {
            arm: {
                key: round(_mean(values), 4) for key, values in metrics.items()
            }
            for arm, metrics in within.items()
        },
    }


def _mcnemar_exact_p(baseline: list[float], arm: list[float]) -> float | None:
    if not baseline or len(baseline) != len(arm):
        return None
    baseline_bin = [value >= 1.0 for value in baseline]
    arm_bin = [value >= 1.0 for value in arm]
    b_only = sum(1 for b, a in zip(baseline_bin, arm_bin, strict=True) if b and not a)
    a_only = sum(1 for b, a in zip(baseline_bin, arm_bin, strict=True) if a and not b)
    discordant = b_only + a_only
    if discordant == 0:
        return 1.0
    tail = sum(
        math.comb(discordant, k) for k in range(0, min(b_only, a_only) + 1)
    ) / (2**discordant)
    return round(min(1.0, 2.0 * tail), 4)


def _slice_arm_summary(task_rows: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    task_arms = [task["arms"][arm] for task in task_rows]
    runs = [run for task_arm in task_arms for run in task_arm["runs"]]
    run_count = len(runs)
    task_count = len(task_rows)
    tokens_total = {
        key: sum(int(task_arm["tokens_total"].get(key) or 0) for task_arm in task_arms)
        for key in TOKEN_KEYS
    }
    metrics = {
        key: round(
            _mean([float(run["metrics"][key]) for run in runs]),
            4,
        )
        if runs
        else 0.0
        for key in METRIC_KEYS
    }
    successes = sum(1 for run in runs if run["metrics"]["hit_at_5"] >= 1.0)
    token_total = tokens_total["total"]
    cost_total = sum(float(run.get("cost") or 0.0) for run in runs)
    tool_output_by_tool: Counter[str] = Counter()
    for task_arm in task_arms:
        tool_output_by_tool.update(task_arm.get("tool_output_by_tool") or {})
    status_counts = Counter(_run_status(run) for run in runs)
    return {
        "tasks": task_count,
        "runs": run_count,
        "failed_runs": sum(1 for run in runs if run.get("error")),
        "successes_hit5": successes,
        **metrics,
        "tokens_total": tokens_total,
        "tokens_avg": {
            key: round(tokens_total[key] / max(1, run_count), 1) for key in TOKEN_KEYS
        },
        "cost_total": round(cost_total, 6),
        "tokens_per_success_hit5": round(token_total / successes, 1) if successes else None,
        "cost_per_success_hit5": round(cost_total / successes, 6) if successes else None,
        "tool_calls_avg": round(_mean([run["tool_calls"] for run in runs]), 2),
        "ast_squeeze_calls_avg": round(
            _mean([run["ast_squeeze_calls"] for run in runs]), 2
        ),
        "ast_squeeze_used_rate": round(
            _mean([1.0 if run["ast_squeeze_calls"] > 0 else 0.0 for run in runs]),
            4,
        ),
        "tool_output_tokens_total": sum(tool_output_by_tool.values()),
        "tool_output_tokens_avg": round(
            _mean([run.get("tool_output_tokens", 0) for run in runs]), 1
        ),
        "tool_output_chars_avg": round(
            _mean([run.get("tool_output_chars", 0) for run in runs]), 1
        ),
        "tool_output_by_tool": dict(tool_output_by_tool),
        "tool_errors_total": sum(int(run.get("tool_errors") or 0) for run in runs),
        "elapsed_sec_avg": round(_mean([run["elapsed_sec"] for run in runs]), 2),
        "skill_loaded_rate": round(
            _mean([1.0 if run.get("skill_loaded") else 0.0 for run in runs]), 4
        ),
        "tool_loaded_rate": round(
            _mean(
                [
                    1.0
                    if int(run.get("ast_squeeze_calls") or 0) > 0
                    else 0.0
                    for run in runs
                ]
            ),
            4,
        ),
        "status_counts": dict(status_counts),
        "task_completed_rate": round(
            _mean(
                [
                    1.0
                    if run.get("task_completed", _run_status(run) == "completed")
                    else 0.0
                    for run in runs
                ]
            ),
            4,
        ),
    }


def _slice_comparison(
    task_rows: list[dict[str, Any]],
    arm: str,
    *,
    seed: int,
    draws: int,
    repeats: int,
) -> dict[str, Any]:
    all_task_rows = task_rows
    task_rows, pairing = _paired_task_rows(all_task_rows, arm, repeats)
    metric_deltas: dict[str, Any] = {}
    for key in METRIC_KEYS:
        baseline_values = [
            float(task["arms"]["baseline"]["metrics"][key]) for task in task_rows
        ]
        arm_values = [float(task["arms"][arm]["metrics"][key]) for task in task_rows]
        diffs = [
            arm_value - baseline_value
            for baseline_value, arm_value in zip(baseline_values, arm_values, strict=True)
        ]
        cluster_diffs = [
            (task["source"], diff) for task, diff in zip(task_rows, diffs, strict=True)
        ]
        baseline_mean = _mean(baseline_values)
        delta = _mean(diffs)
        entry: dict[str, Any] = {
            "delta": round(delta, 4),
            "relative_delta_pct": (
                round(100.0 * delta / baseline_mean, 2) if baseline_mean else None
            ),
            "ci95": _bootstrap_mean_ci(diffs, seed=seed, draws=draws),
            "ci95_hierarchical": _hierarchical_bootstrap_ci(
                task_rows,
                arm,
                lambda baseline_run, arm_run, metric=key: (
                    float(arm_run["metrics"][metric])
                    - float(baseline_run["metrics"][metric])
                ),
                seed=seed,
                draws=draws,
            ),
            "ci95_cluster_source": _cluster_bootstrap_ci(
                cluster_diffs, seed=seed, draws=draws
            ),
            "raw_deltas": [round(diff, 4) for diff in diffs],
        }
        if repeats == 1 and key in BINARY_METRICS:
            entry["mcnemar_exact_p"] = _mcnemar_exact_p(baseline_values, arm_values)
        metric_deltas[key] = entry

    base_tokens = sum(
        int(task["arms"]["baseline"]["tokens_total"]["total"]) for task in task_rows
    )
    arm_tokens = sum(int(task["arms"][arm]["tokens_total"]["total"]) for task in task_rows)
    log_ratios = []
    for task in task_rows:
        base = max(1, int(task["arms"]["baseline"]["tokens_total"]["total"]))
        treated = max(1, int(task["arms"][arm]["tokens_total"]["total"]))
        log_ratios.append(math.log(treated / base))
    geo_ratio = math.exp(_mean(log_ratios)) if log_ratios else 0.0
    ratio_ci = _bootstrap_mean_ci(log_ratios, seed=seed, draws=draws)
    hierarchical_log_ratio_ci = _hierarchical_bootstrap_ci(
        task_rows,
        arm,
        lambda baseline_run, arm_run: math.log(
            max(1, int(arm_run["tokens"].get("total") or 0))
            / max(1, int(baseline_run["tokens"].get("total") or 0))
        ),
        seed=seed,
        draws=draws,
    )
    tool_call_hier = _hierarchical_bootstrap_ci(
        task_rows,
        arm,
        lambda baseline_run, arm_run: float(arm_run["tool_calls"])
        - float(baseline_run["tool_calls"]),
        seed=seed,
        draws=draws,
    )
    elapsed_hier = _hierarchical_bootstrap_ci(
        task_rows,
        arm,
        lambda baseline_run, arm_run: float(arm_run["elapsed_sec"])
        - float(baseline_run["elapsed_sec"]),
        seed=seed,
        draws=draws,
    )
    output_hier = _hierarchical_bootstrap_ci(
        task_rows,
        arm,
        lambda baseline_run, arm_run: float(arm_run.get("tool_output_tokens") or 0)
        - float(baseline_run.get("tool_output_tokens") or 0),
        seed=seed,
        draws=draws,
    )
    base_tool_calls = sum(
        float(task["arms"]["baseline"]["tool_calls_avg"]) for task in task_rows
    )
    arm_tool_calls = sum(float(task["arms"][arm]["tool_calls_avg"]) for task in task_rows)
    base_elapsed = sum(
        float(task["arms"]["baseline"]["elapsed_sec_avg"]) for task in task_rows
    )
    arm_elapsed = sum(float(task["arms"][arm]["elapsed_sec_avg"]) for task in task_rows)
    base_successes = sum(
        1
        for task in task_rows
        for run in task["arms"]["baseline"]["runs"]
        if run["metrics"]["hit_at_5"] >= 1.0
    )
    arm_successes = sum(
        1
        for task in task_rows
        for run in task["arms"][arm]["runs"]
        if run["metrics"]["hit_at_5"] >= 1.0
    )
    base_output = sum(
        int(task["arms"]["baseline"]["tool_output_tokens_total"]) for task in task_rows
    )
    arm_output = sum(
        int(task["arms"][arm]["tool_output_tokens_total"]) for task in task_rows
    )
    return {
        "vs": "baseline",
        "pairing": pairing,
        "metrics": metric_deltas,
        "tokens": {
            "baseline_total": base_tokens,
            "arm_total": arm_tokens,
            "token_reduction_pct": (
                round(100.0 * (base_tokens - arm_tokens) / base_tokens, 2)
                if base_tokens
                else 0.0
            ),
            "geomean_ratio_arm_over_baseline": round(geo_ratio, 3)
            if log_ratios
            else None,
            "geomean_ratio_ci95": (
                [round(math.exp(ratio_ci[0]), 3), round(math.exp(ratio_ci[1]), 3)]
                if ratio_ci
                else None
            ),
            "geomean_ratio_hierarchical_ci95": (
                [
                    round(math.exp(hierarchical_log_ratio_ci[0]), 3),
                    round(math.exp(hierarchical_log_ratio_ci[1]), 3),
                ]
                if hierarchical_log_ratio_ci
                else None
            ),
        },
        "tool_calls": {
            "baseline_avg": round(
                base_tool_calls / max(1, len(task_rows)), 2
            ),
            "arm_avg": round(arm_tool_calls / max(1, len(task_rows)), 2),
            "delta": round(
                (arm_tool_calls - base_tool_calls) / max(1, len(task_rows)), 2
            ),
            "relative_delta_pct": (
                round(
                    100.0
                    * (arm_tool_calls - base_tool_calls)
                    / base_tool_calls,
                    2,
                )
                if base_tool_calls
                else None
            ),
            "ci95_hierarchical": tool_call_hier,
            "reduction_pct": (
                round(100.0 * (base_tool_calls - arm_tool_calls) / base_tool_calls, 2)
                if base_tool_calls
                else 0.0
            ),
        },
        "elapsed": {
            "baseline_avg": round(base_elapsed / max(1, len(task_rows)), 2),
            "arm_avg": round(arm_elapsed / max(1, len(task_rows)), 2),
            "delta": round((arm_elapsed - base_elapsed) / max(1, len(task_rows)), 2),
            "relative_delta_pct": (
                round(100.0 * (arm_elapsed - base_elapsed) / base_elapsed, 2)
                if base_elapsed
                else None
            ),
            "ci95_hierarchical": elapsed_hier,
            "reduction_pct": (
                round(100.0 * (base_elapsed - arm_elapsed) / base_elapsed, 2)
                if base_elapsed
                else 0.0
            ),
        },
        "successes_hit5": {"baseline": base_successes, "arm": arm_successes},
        "tool_output_tokens": {
            "baseline_total": base_output,
            "arm_total": arm_output,
            "baseline_avg_per_run": round(
                base_output / max(1, len(task_rows) * repeats), 1
            ),
            "arm_avg_per_run": round(arm_output / max(1, len(task_rows) * repeats), 1),
            "delta_avg_per_run": round(
                (arm_output - base_output) / max(1, len(task_rows) * repeats), 1
            ),
            "relative_delta_pct": (
                round(100.0 * (arm_output - base_output) / base_output, 2)
                if base_output
                else None
            ),
            "ci95_hierarchical": output_hier,
            "reduction_pct": (
                round(100.0 * (base_output - arm_output) / base_output, 2)
                if base_output
                else 0.0
            ),
        },
    }


def summarize_tasks(
    task_results: list[dict[str, Any]],
    arms: list[str],
    *,
    repeats: int,
    seed: int,
    draws: int,
) -> dict[str, Any]:
    datasets = sorted({task["dataset"] for task in task_results})
    summary: dict[str, Any] = {
        "schema_version": 2,
        "primary_arm": "ast_squeeze_organic" if "ast_squeeze_organic" in arms else arms[-1],
        "arms": {},
    }
    for arm in arms:
        by_dataset = {}
        for dataset in datasets:
            rows = [task for task in task_results if task["dataset"] == dataset]
            if rows:
                by_dataset[dataset] = _slice_arm_summary(rows, arm)
        summary["arms"][arm] = {
            "overall": _slice_arm_summary(task_results, arm),
            "by_dataset": by_dataset,
        }
    comparisons: dict[str, Any] = {}
    for arm in arms:
        if arm == "baseline":
            continue
        primary = "ast_squeeze_organic" if "ast_squeeze_organic" in arms else arm
        by_dataset = {}
        for dataset in datasets:
            rows = [task for task in task_results if task["dataset"] == dataset]
            if rows:
                by_dataset[dataset] = _slice_comparison(
                    rows, arm, seed=seed, draws=draws, repeats=repeats
                )
        comparisons[arm] = {
            "is_primary": arm == primary,
            "overall": _slice_comparison(
                task_results, arm, seed=seed, draws=draws, repeats=repeats
            ),
            "by_dataset": by_dataset,
        }
    summary["comparisons"] = comparisons
    summary["repeated_measures"] = _repeated_measures_report(
        task_results, arms, repeats
    )
    return summary


def _opencode_version(opencode_bin: Path) -> str:
    try:
        proc = subprocess.run(
            [str(opencode_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    text = (proc.stdout or proc.stderr).strip()
    return text.splitlines()[0] if text else "unknown"


def _opencode_version_key(opencode_bin: Path) -> tuple[int, int, int]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", _opencode_version(opencode_bin))
    if not match:
        return (0, 0, 0)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _resolve_opencode_bin(explicit: str | None) -> Path:
    if explicit:
        found = shutil.which(explicit)
        raw_path = Path(explicit).expanduser()
        if found:
            return Path(found).resolve()
        if raw_path.exists():
            return raw_path.resolve()
        raise RuntimeError(f"opencode executable not found: {explicit}")

    candidates: list[Path] = []
    found = shutil.which("opencode")
    if found:
        candidates.append(Path(found).resolve())
    desktop_root = (
        Path.home() / "Library/Application Support/ai.opencode.desktop/cli"
    )
    if desktop_root.is_dir():
        for child in desktop_root.iterdir():
            candidate = child / "opencode-cli"
            if candidate.is_file():
                candidates.append(candidate)
    if not candidates:
        raise RuntimeError("opencode executable not found")
    unique = list(dict.fromkeys(candidates))
    return max(unique, key=lambda path: (_opencode_version_key(path), str(path)))


def _package_version() -> str:
    try:
        return __version__
    except Exception:  # noqa: BLE001 # pragma: no cover - cosmetic fallback
        return "unknown"


def _parse_arms(raw: str) -> list[str]:
    arms = [item.strip() for item in raw.split(",") if item.strip()]
    unknown = [arm for arm in arms if arm not in ALL_ARMS]
    if unknown:
        raise RuntimeError(f"Unknown arm(s): {unknown}; choose from {list(ALL_ARMS)}")
    if "baseline" not in arms:
        raise RuntimeError("arms must include baseline")
    if len(set(arms)) != len(arms):
        raise RuntimeError("arms must not contain duplicates")
    return arms


def _parse_coir_datasets(raw: str) -> list[str]:
    datasets = [item.strip() for item in raw.split(",") if item.strip()]
    unknown = [dataset for dataset in datasets if dataset not in COIR_DATASETS]
    if unknown:
        raise RuntimeError(
            f"Unknown CoIR dataset(s): {unknown}; choose from {list(COIR_DATASETS)}"
        )
    return list(dict.fromkeys(datasets))


def _build_schedule(
    tasks: list[AgentTask],
    arms: list[str],
    repeats: int,
    *,
    task_order: str,
    schedule_seed: int,
) -> tuple[list[AgentTask], list[dict[str, Any]]]:
    ordered_tasks = list(tasks)
    if task_order == "shuffled":
        random.Random(schedule_seed).shuffle(ordered_tasks)
    schedule: list[dict[str, Any]] = []
    for task_index, task in enumerate(ordered_tasks, start=1):
        for repeat in range(repeats):
            offset = (task_index - 1 + repeat) % len(arms)
            ordered_arms = arms[offset:] + arms[:offset]
            for arm_position, arm in enumerate(ordered_arms):
                schedule.append(
                    {
                        "sequence": len(schedule),
                        "job_key": f"{task.task_id}|{arm}|r{repeat}",
                        "task_id": task.task_id,
                        "repeat": repeat,
                        "arm": arm,
                        "arm_position": arm_position,
                    }
                )
    return ordered_tasks, schedule


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    temp_path.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(temp_path, path)


def _load_checkpoint(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read checkpoint {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"Checkpoint {path} must contain a JSON object")
    return payload


def _assemble_task_results(
    tasks: list[AgentTask],
    arms: list[str],
    completed_runs: dict[str, dict[str, Any]],
    task_entries: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    task_results: list[dict[str, Any]] = []
    for task in tasks:
        arm_runs: dict[str, list[dict[str, Any]]] = {arm: [] for arm in arms}
        for arm in arms:
            for result in completed_runs.values():
                if result.get("task_id") != task.task_id or result.get("arm") != arm:
                    continue
                arm_runs[arm].append(result)
            arm_runs[arm].sort(
                key=lambda run: (int(run.get("repeat", 0)), int(run.get("schedule_index", 0)))
            )
        if not any(arm_runs[arm] for arm in arms):
            continue
        entry = task_entries.get(task.task_id, {})
        index_seconds: dict[str, float] = {}
        for arm in arms:
            values = [
                float(run.get("setup_index_seconds") or 0.0)
                for run in arm_runs[arm]
                if arm != "baseline"
            ]
            index_seconds[arm] = round(_mean(values), 3) if values else 0.0
        task_results.append(
            {
                "task_id": task.task_id,
                "dataset": task.dataset,
                "source": task.source,
                "query_id": task.query_id,
                "query": task.query,
                "detail": task.detail,
                "corpus_files": len(task.corpus_docs),
                "corpus_sha256": entry.get("corpus_sha256"),
                "gold_files": sorted(task.gold_files),
                "ast_squeeze_index_seconds_avg": index_seconds,
                "arms": {
                    arm: aggregate_runs(arm_runs[arm]) for arm in arms
                },
            }
        )
    return task_results


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    check_available_ram(args.min_free_ram_mb)
    started = time.monotonic()
    ram_before = available_ram_mb()
    arms = _parse_arms(args.arms)
    coir_datasets = _parse_coir_datasets(args.coir_datasets)
    if args.repeats < 1:
        raise RuntimeError("--repeats must be >= 1")

    opencode_bin = _resolve_opencode_bin(args.opencode_bin)
    mcp_bin = Path(args.mcp_bin).expanduser().resolve() if args.mcp_bin else _resolve_mcp_bin()
    skill_text = _resolve_skill_text()
    opencode_version = _opencode_version(opencode_bin)

    tasks: list[AgentTask] = []
    if args.core_limit != 0:
        tasks.extend(load_core_tasks(args.core_limit))
    if args.coir_limit != 0:
        for coir_dataset in coir_datasets:
            tasks.extend(
                load_coir_tasks(
                    args.coir_limit,
                    decoys=args.coir_decoys,
                    seed=args.seed,
                    dataset=coir_dataset,
                )
            )
    if args.filter:
        needles = [item.strip().lower() for item in args.filter.split(",") if item.strip()]
        tasks = [
            task
            for task in tasks
            if any(
                needle in task.task_id.lower() or needle in task.query.lower()
                for needle in needles
            )
        ]
    if not tasks:
        raise RuntimeError("No benchmark tasks selected")
    if not args.model:
        raise RuntimeError("--model is required for OpenCode runs; pass --dry-run to inspect tasks")
    if "free" not in args.model.lower() and not args.allow_metered_model:
        raise RuntimeError(
            "benchmarks default to free models; pass --allow-metered-model explicitly "
            f"to use {args.model!r}"
        )

    manifest, task_entries = _build_experiment_manifest(
        args=args,
        tasks=tasks,
        arms=arms,
        coir_datasets=coir_datasets,
        opencode_bin=opencode_bin,
        mcp_bin=mcp_bin,
        skill_text=skill_text,
        opencode_version=opencode_version,
    )
    ordered_tasks, schedule = _build_schedule(
        tasks,
        arms,
        args.repeats,
        task_order=args.task_order,
        schedule_seed=args.schedule_seed,
    )
    schedule_manifest = [
        {
            "sequence": job["sequence"],
            "job_key": job["job_key"],
            "task_id": job["task_id"],
            "repeat": job["repeat"],
            "arm": job["arm"],
            "arm_position": job["arm_position"],
        }
        for job in schedule
    ]
    output = Path(args.output).expanduser().resolve()

    if args.dry_run:
        result = {
            "dry_run": True,
            "tasks": [
                {
                    "task_id": task.task_id,
                    "dataset": task.dataset,
                    "source": task.source,
                    "query_id": task.query_id,
                    "corpus_files": len(task.corpus_docs),
                    "gold_files": sorted(task.gold_files),
                    "corpus_sha256": task_entries[task.task_id]["corpus_sha256"],
                }
                for task in ordered_tasks
            ],
            "planned_runs": len(schedule),
            "arms": arms,
            "repeats": args.repeats,
            "task_order": args.task_order,
            "schedule_sha256": _sha256_json(schedule_manifest),
            "suite_sha256": manifest["suite_sha256"],
            "config_sha256": manifest["config_sha256"],
            "experiment_id": manifest["experiment_id"],
            "manifest": manifest,
            "schedule": schedule_manifest,
        }
        print(
            f"Dry run: {len(tasks)} tasks, arms={arms}, repeats={args.repeats}, "
            f"planned model runs={result['planned_runs']} (no OpenCode calls made)"
        )
        return result

    if args.no_traces:
        trace_dir: Path | None = None
    elif args.trace_dir:
        trace_dir = Path(args.trace_dir).expanduser().resolve()
    else:
        trace_dir = output.parent / f"{output.stem}_traces"
    checkpoint_path = (
        Path(args.checkpoint).expanduser().resolve()
        if args.checkpoint
        else output.with_name(output.name + ".checkpoint.json")
    )
    planned_keys = {job["job_key"] for job in schedule}
    completed_runs: dict[str, dict[str, Any]] = {}
    matching_checkpoint = False
    if not args.no_resume:
        checkpoint = _load_checkpoint(checkpoint_path)
        if checkpoint:
            if checkpoint.get("experiment_id") != manifest["experiment_id"]:
                raise RuntimeError(
                    "Checkpoint experiment id does not match this suite/config; "
                    "pass --no-resume or a different --checkpoint"
                )
            matching_checkpoint = True
            loaded = checkpoint.get("completed_runs")
            if isinstance(loaded, dict):
                completed_runs = {
                    str(key): value
                    for key, value in loaded.items()
                    if str(key) in planned_keys and isinstance(value, dict)
                }
    if not matching_checkpoint:
        if output.exists():
            raise RuntimeError(
                f"Refusing to overwrite existing output {output}; use a new unique "
                "path or resume with a checkpoint matching this experiment"
            )
        if (
            trace_dir is not None
            and trace_dir.exists()
            and (not trace_dir.is_dir() or any(trace_dir.iterdir()))
        ):
            raise RuntimeError(
                f"Refusing to overwrite existing trace directory {trace_dir}; use "
                "a new unique path or resume with a checkpoint matching this experiment"
            )
    resumed_runs = len(completed_runs)
    spent_tokens = sum(
        int(result.get("tokens", {}).get("total") or 0)
        for result in completed_runs.values()
    )
    spent_cost = sum(float(result.get("cost") or 0.0) for result in completed_runs.values())
    new_runs = 0
    consecutive_errors = 0
    aborted_reason: str | None = None
    work_root = Path(tempfile.mkdtemp(prefix="ast-squeeze-agentic-"))
    task_by_id = {task.task_id: task for task in ordered_tasks}
    try:
        for job in schedule:
            job_key = job["job_key"]
            if job_key in completed_runs:
                continue
            if aborted_reason:
                break
            if args.max_total_tokens > 0 and spent_tokens >= args.max_total_tokens:
                aborted_reason = (
                    f"token cap reached: {spent_tokens} >= {args.max_total_tokens}"
                )
                break
            if args.max_cost_usd > 0 and spent_cost >= args.max_cost_usd:
                aborted_reason = (
                    f"cost cap reached: ${spent_cost:.4f} >= ${args.max_cost_usd:.4f}"
                )
                break
            check_available_ram(args.min_free_ram_mb)
            task = task_by_id[job["task_id"]]
            arm = job["arm"]
            repeat = job["repeat"]
            run_label = f"{arm}_r{repeat}"
            repo_dir, _db_path, setup_seconds = _write_workspace(
                work_root,
                task,
                arm,
                run_label=run_label,
                model=args.model,
                mcp_bin=mcp_bin,
                skill_text=skill_text,
            )
            trace_base = (
                trace_dir / f"{task.task_id}__{arm}_r{repeat}"
                if trace_dir is not None
                else None
            )
            result = run_agent_once(
                opencode_bin=opencode_bin,
                model=args.model,
                repo_dir=repo_dir,
                task=task,
                arm=arm,
                repeat=repeat,
                timeout_sec=args.timeout_sec,
                trace_base=trace_base,
            )
            result.update(
                {
                    "task_id": task.task_id,
                    "arm": arm,
                    "repeat": repeat,
                    "run_key": job_key,
                    "schedule_index": job["sequence"],
                    "arm_position": job["arm_position"],
                    "setup_index_seconds": (
                        round(setup_seconds, 3) if arm != "baseline" else 0.0
                    ),
                    "suite_sha256": manifest["suite_sha256"],
                    "config_sha256": manifest["config_sha256"],
                    "experiment_id": manifest["experiment_id"],
                    "opencode_version": opencode_version,
                    "opencode_bin_sha256": manifest["opencode"]["sha256"],
                    "mcp_bin_sha256": manifest["mcp_bin"]["sha256"],
                    "model_identity": manifest["model_identity"],
                    "arm_config_sha256": manifest[
                        "baseline_config_sha256"
                        if arm == "baseline"
                        else "treatment_config_sha256"
                    ],
                    "task_manifest_sha256": _sha256_json(task_entries[task.task_id]),
                    "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
            completed_runs[job_key] = result
            new_runs += 1
            spent_tokens += int(result["tokens"]["total"] or 0)
            spent_cost += float(result.get("cost") or 0.0)
            _atomic_write_json(
                checkpoint_path,
                {
                    "schema_version": CHECKPOINT_SCHEMA_VERSION,
                    "experiment_id": manifest["experiment_id"],
                    "suite_sha256": manifest["suite_sha256"],
                    "config_sha256": manifest["config_sha256"],
                    "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "completed_runs": completed_runs,
                },
            )
            metrics = result["metrics"]
            print(
                f"  seq={job['sequence']} {task.task_id} {arm} r{repeat} "
                f"status={result.get('status')} hit@1={metrics['hit_at_1']:.0f} "
                f"recall@5={metrics['recall_at_5']:.2f} "
                f"tokens={result['tokens']['total']} "
                f"tool_out={result['tool_output_tokens']} tools={result['tool_calls']} "
                f"ast={result['ast_squeeze_calls']} "
                f"skill={'yes' if result['skill_loaded'] else 'no'} "
                f"time={result['elapsed_sec']}s spent={spent_tokens} ${spent_cost:.4f}"
                + (f" ERROR={result['error'][:120]}" if result.get("error") else ""),
                flush=True,
            )
            if result.get("quota_error") and not args.continue_on_quota:
                aborted_reason = (
                    "provider quota/rate-limit error: "
                    f"{str(result.get('error') or '')[:300]}"
                )
                break
            if result.get("error"):
                consecutive_errors += 1
                if (
                    not args.continue_on_errors
                    and consecutive_errors >= args.max_consecutive_errors
                ):
                    aborted_reason = (
                        f"{consecutive_errors} consecutive run errors; last: "
                        f"{str(result.get('error') or '')[:300]}"
                    )
                    break
            else:
                consecutive_errors = 0

        task_results = _assemble_task_results(
            tasks, arms, completed_runs, task_entries
        )
        if task_results:
            summary = summarize_tasks(
                task_results,
                arms,
                repeats=args.repeats,
                seed=args.seed,
                draws=args.bootstrap_draws,
            )
        else:
            summary = {
                "schema_version": 2,
                "primary_arm": "ast_squeeze_organic"
                if "ast_squeeze_organic" in arms
                else arms[-1],
                "arms": {},
                "comparisons": {},
                "repeated_measures": {
                    "n_tasks": 0,
                    "paired_tasks": 0,
                    "repeats_per_task_arm": args.repeats,
                    "tasks": [],
                    "within_task_sd_mean": {},
                },
            }
        used_datasets: dict[str, Any] = {}
        core_count = sum(1 for task in task_results if task["dataset"] == "core_bench_l2")
        if core_count:
            used_datasets["core_bench_l2"] = {
                "id": CORE_DATASET_ID,
                "split": "LEVEL-2 selected Python repositories",
                "tasks": core_count,
            }
        for dataset in coir_datasets:
            key = f"coir_{dataset}"
            count = sum(1 for task in task_results if task["dataset"] == key)
            if count:
                used_datasets[key] = {
                    "id": COIR_DATASETS[dataset],
                    "split": "test",
                    "decoys_per_task": args.coir_decoys,
                    "seed": args.seed,
                    "tasks": count,
                }
        complete = aborted_reason is None and len(completed_runs) == len(schedule)
        if aborted_reason is None and not complete:
            aborted_reason = "experiment schedule incomplete"
        results: dict[str, Any] = {
            "schema_version": 3,
            "complete": complete,
            "aborted": aborted_reason is not None,
            "abort_reason": aborted_reason,
            "manifest": manifest,
            "suite_sha256": manifest["suite_sha256"],
            "config_sha256": manifest["config_sha256"],
            "experiment_id": manifest["experiment_id"],
            "model_identity": manifest["model_identity"],
            "schedule": schedule_manifest,
            "checkpoint": {
                "path": str(checkpoint_path),
                "planned_runs": len(schedule),
                "completed_runs": len(completed_runs),
                "resumed_runs": resumed_runs,
                "new_runs": new_runs,
            },
            "usage_spent": {
                "tokens": spent_tokens,
                "cost_usd": round(spent_cost, 6),
                "caps": {
                    "max_total_tokens": args.max_total_tokens,
                    "max_cost_usd": args.max_cost_usd,
                    "max_consecutive_errors": args.max_consecutive_errors,
                    "continue_on_errors": args.continue_on_errors,
                },
            },
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "benchmark": "agentic-opencode-core-bench-l2-and-coir",
            "harness": {
                "agent": "opencode",
                "opencode_version": opencode_version,
                "opencode_bin": str(opencode_bin.resolve()),
                "opencode_bin_sha256": manifest["opencode"]["sha256"],
                "mcp_bin": str(mcp_bin.resolve()),
                "mcp_bin_sha256": manifest["mcp_bin"]["sha256"],
                "model": args.model,
                "model_identity": manifest["model_identity"],
                "baseline_config_sha256": manifest["baseline_config_sha256"],
                "treatment_config_sha256": manifest["treatment_config_sha256"],
                "standalone": True,
                "arms": arms,
                "primary_arm": summary["primary_arm"],
                "repeats_per_task_arm": args.repeats,
                "task_order": args.task_order,
                "schedule_seed": args.schedule_seed,
                "caps": manifest["caps"],
                "arm_order": "counterbalanced by task and repeat index",
                "baseline_arm": "OpenCode built-in tools only",
                "ast_squeeze_arm": (
                    "OpenCode + ast-squeeze MCP server exposed with codemode=false "
                    "+ compact project instructions"
                ),
                "skill_installation": (
                    "Treatment installs the skill under .opencode/skills, writes compact "
                    "routing instructions to .opencode/ast-squeeze.md, loads that file "
                    "through opencode.json instructions, exposes MCP tools directly with "
                    "codemode=false, and denies the ast-squeeze skill tool to avoid "
                    "duplicate full-skill loading"
                ),
                "prompt_templates": manifest["prompt_templates"],
                "prompt_parity": (
                    "baseline and ast_squeeze_organic use identical prompts; "
                    "ast_squeeze_guided is reported separately"
                ),
                "scoring": (
                    "Filename match against qrels; top 5 predictions; "
                    "recall_at_5 = retrieved gold files / total gold files"
                ),
                "token_accounting": (
                    "OpenCode step_finish tokens: input + cache read + cache write + "
                    "output + reasoning across all steps; tool_output_tokens counts "
                    "tool result text separately"
                ),
                "statistics": {
                    "bootstrap_draws": args.bootstrap_draws,
                    "seed": args.seed,
                    "paired_by_task": True,
                    "cluster_bootstrap_by_source": True,
                    "hierarchical_bootstrap_repeats": True,
                    "mcnemar_exact_when_single_repeat": True,
                },
            },
            "datasets": used_datasets,
            "summary": summary,
            "tasks": task_results,
            "memory": {
                "available_ram_mb_before": ram_before,
                "available_ram_mb_after": available_ram_mb(),
                "status": memory_status(args.min_free_ram_mb).as_dict(),
            },
            "environment": {
                "python": sys.version.split()[0],
                "platform": platform.platform(),
                "processor": platform.processor() or "unknown",
                "ast_squeeze_version": _package_version(),
            },
            "elapsed_sec": round(time.monotonic() - started, 2),
        }
        _atomic_write_json(output, results)
        results["_output"] = str(output)
        results["_work_root"] = str(work_root) if args.keep_workspaces else None
        results["_trace_dir"] = str(trace_dir) if trace_dir else None
        return results
    finally:
        if not args.keep_workspaces:
            shutil.rmtree(work_root, ignore_errors=True)

def _fmt_ci(ci: list[float] | None) -> str:
    if ci is None:
        return "n/a"
    return f"[{ci[0]:+.4f}, {ci[1]:+.4f}]"


def _print_summary(results: dict[str, Any]) -> None:
    if results.get("dry_run"):
        print(f"Dry run: {results['planned_runs']} model runs planned; none executed")
        return
    harness = results["harness"]
    summary = results["summary"]
    if results.get("aborted"):
        print()
        print(f"ABORTED: {results.get('abort_reason')}")
        print(
            f"Spent {results['usage_spent']['tokens']} tokens, "
            f"${results['usage_spent']['cost_usd']:.4f} before abort"
        )
    if not results.get("tasks") or not summary.get("arms"):
        print(f"  results: {results['_output']}")
        return
    primary = summary["primary_arm"]
    print()
    print("Agentic benchmark (OpenCode, local only)")
    print(f"  agent: {harness['agent']} {harness['opencode_version']}")
    print(f"  model: {harness['model']}")
    print(f"  tasks: {len(results['tasks'])}, arms: {', '.join(harness['arms'])}")
    print(
        f"  repeats per task/arm: {harness['repeats_per_task_arm']}, "
        f"primary arm: {primary}"
    )
    if results.get("_work_root"):
        print(f"  workspaces kept: {results['_work_root']}")
    if results.get("_trace_dir"):
        print(f"  traces: {results['_trace_dir']}")
    print()
    base = summary["arms"]["baseline"]["overall"]
    treated = summary["arms"][primary]["overall"]
    if primary not in summary["comparisons"]:
        print(f"  baseline-only run: {base['runs']} run(s), {base['tasks']} task(s)")
        print(
            f"  total tokens: {base['tokens_total']['total']}, "
            f"tool calls/run: {base['tool_calls_avg']}, "
            f"elapsed s/run: {base['elapsed_sec_avg']}"
        )
        print(f"  results: {results['_output']}")
        return
    comp = summary["comparisons"][primary]["overall"]
    print(f"  {'metric':<30}{'baseline':>12}{primary:>22}{'delta / CI95':>28}")
    for key in METRIC_KEYS:
        entry = comp["metrics"][key]
        print(
            f"  {key:<30}{base[key]:>12.4f}{treated[key]:>22.4f}"
            f"{entry['delta']:>+12.4f} {_fmt_ci(entry['ci95']):>18}"
        )
    print(
        f"  {'total tokens':<30}{base['tokens_total']['total']:>12}"
        f"{treated['tokens_total']['total']:>22}"
        f"{comp['tokens']['token_reduction_pct']:>+12.2f}% reduction"
    )
    print(
        f"  {'tokens / task':<30}{base['tokens_avg']['total']:>12.1f}"
        f"{treated['tokens_avg']['total']:>22.1f}"
    )
    print(
        f"  {'tool output tokens / task':<30}{base['tool_output_tokens_avg']:>12.1f}"
        f"{treated['tool_output_tokens_avg']:>22.1f}"
        f"{comp['tool_output_tokens']['reduction_pct']:>+12.2f}% reduction"
    )
    print(
        f"  {'tokens / hit5 success':<30}"
        f"{base['tokens_per_success_hit5'] or 0:>12.1f}"
        f"{treated['tokens_per_success_hit5'] or 0:>22.1f}"
    )
    print(
        f"  {'tool calls / run':<30}{base['tool_calls_avg']:>12.2f}"
        f"{treated['tool_calls_avg']:>22.2f}"
        f"{comp['tool_calls']['reduction_pct']:>+12.2f}% reduction"
    )
    print(
        f"  {'ast-squeeze calls / run':<30}{base['ast_squeeze_calls_avg']:>12.2f}"
        f"{treated['ast_squeeze_calls_avg']:>22.2f}"
    )
    print(
        f"  {'ast-squeeze used rate':<30}{base['ast_squeeze_used_rate']:>12.2f}"
        f"{treated['ast_squeeze_used_rate']:>22.2f}"
    )
    print(
        f"  {'skill tool loaded rate':<30}{base['skill_loaded_rate']:>12.2f}"
        f"{treated['skill_loaded_rate']:>22.2f}"
    )
    print(
        f"  {'elapsed sec / run':<30}{base['elapsed_sec_avg']:>12.2f}"
        f"{treated['elapsed_sec_avg']:>22.2f}"
        f"{comp['elapsed']['reduction_pct']:>+12.2f}% reduction"
    )
    if comp["tokens"].get("geomean_ratio_ci95"):
        ratio_ci = comp["tokens"]["geomean_ratio_ci95"]
        print(
            f"  token ratio geomean: {comp['tokens']['geomean_ratio_arm_over_baseline']} "
            f"95% CI [{ratio_ci[0]}, {ratio_ci[1]}]"
        )
    print(f"  results: {results['_output']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument(
        "--model",
        default=DEFAULT_FREE_MODEL,
        help=f"Model for runs (default: best available free model {DEFAULT_FREE_MODEL})",
    )
    parser.add_argument(
        "--allow-metered-model",
        action="store_true",
        help="Explicitly allow a non-free model; default refuses models without 'free' in the ID",
    )
    parser.add_argument("--arms", default=DEFAULT_ARMS)
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument(
        "--task-order",
        choices=("fixed", "shuffled"),
        default="fixed",
        help="Task execution order; use shuffled with --schedule-seed for a controlled run",
    )
    parser.add_argument(
        "--schedule-seed",
        type=int,
        default=DEFAULT_SEED,
        help="Seed for deterministic shuffled task order",
    )
    parser.add_argument(
        "--checkpoint",
        default=None,
        help="Checkpoint path (default: <output>.checkpoint.json)",
    )
    parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Ignore an existing matching checkpoint and start the schedule from scratch",
    )
    parser.add_argument(
        "--no-traces",
        action="store_true",
        help="Do not archive raw JSONL trajectories",
    )
    parser.add_argument(
        "--continue-on-errors",
        action="store_true",
        help="Record ordinary run errors and continue instead of aborting after consecutive errors",
    )
    parser.add_argument(
        "--max-total-tokens",
        type=int,
        default=2_000_000,
        help="Stop before the next run once processed tokens reach this cap; 0 disables",
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=1.0,
        help="Stop before the next run once reported cost reaches this cap; 0 disables",
    )
    parser.add_argument(
        "--max-consecutive-errors",
        type=int,
        default=2,
        help="Abort after this many consecutive failed runs",
    )
    parser.add_argument(
        "--continue-on-quota",
        action="store_true",
        help="Do not stop immediately on a provider quota or rate-limit error",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Load and list selected tasks and planned runs without calling OpenCode",
    )
    parser.add_argument("--core-limit", type=int, default=DEFAULT_CORE_LIMIT)
    parser.add_argument("--coir-limit", type=int, default=DEFAULT_COIR_LIMIT)
    parser.add_argument("--coir-datasets", default="cosqa")
    parser.add_argument("--coir-decoys", type=int, default=DEFAULT_COIR_DECOYS)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--bootstrap-draws", type=int, default=DEFAULT_BOOTSTRAP_DRAWS)
    parser.add_argument(
        "--filter",
        default=None,
        help="Comma-separated substrings matched against task id or query",
    )
    parser.add_argument("--timeout-sec", type=int, default=DEFAULT_RUN_TIMEOUT_SEC)
    parser.add_argument("--min-free-ram-mb", type=int, default=512)
    parser.add_argument("--opencode-bin", default=None)
    parser.add_argument("--mcp-bin", default=None)
    parser.add_argument("--trace-dir", default=None)
    parser.add_argument("--keep-workspaces", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.core_limit < 0 or args.coir_limit < 0:
        print("--core-limit and --coir-limit must be >= 0", file=sys.stderr)
        return 2
    results = run_benchmark(args)
    _print_summary(results)
    return 1 if results.get("aborted") else 0


if __name__ == "__main__":
    raise SystemExit(main())
