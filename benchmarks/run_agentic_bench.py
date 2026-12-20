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
from dataclasses import dataclass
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


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("text", "code", "content"):
            if isinstance(value.get(key), str):
                return value[key]
    return ""


def _download_jsonl(dataset_id: str, path: str) -> list[dict[str, Any]]:
    from huggingface_hub import hf_hub_download

    local = hf_hub_download(dataset_id, path, repo_type="dataset")
    with open(local, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _download_parquet(dataset_id: str, path: str) -> list[dict[str, Any]]:
    import pyarrow.parquet as pq
    from huggingface_hub import hf_hub_download

    local = hf_hub_download(dataset_id, path, repo_type="dataset")
    return list(pq.read_table(local).to_pylist())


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
        corpus = _download_jsonl(CORE_DATASET_ID, base + "corpus.jsonl")
        queries = _download_jsonl(CORE_DATASET_ID, base + "queries.jsonl")
        qrels = _download_jsonl(CORE_DATASET_ID, base + "qrels.jsonl")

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
    queries = _download_parquet(dataset_id, "queries/queries-00000-of-00001.parquet")
    corpus = _download_parquet(dataset_id, "corpus/corpus-00000-of-00001.parquet")
    test = _download_parquet(dataset_id, "data/test-00000-of-00001.parquet")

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
            )
        )
    return tasks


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
        }
        skill_dir = repo_dir / ".opencode/skills/ast-squeeze"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(skill_text, encoding="utf-8")
        (repo_dir / ".opencode/ast-squeeze.md").write_text(
            AGENT_INSTRUCTIONS, encoding="utf-8"
        )

    config: dict[str, Any] = {
        "$schema": "https://opencode.ai/config.json",
        "model": model,
        "mcp": {"servers": servers},
        "permissions": [
            {"action": "edit", "resource": "*", "effect": "deny"},
            {"action": "webfetch", "resource": "*", "effect": "deny"},
            {"action": "websearch", "resource": "*", "effect": "deny"},
        ],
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


def parse_predicted_files(answer: str) -> list[str]:
    candidates: list[str] = []
    data: Any = None
    raw = answer.strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw, re.S)
        if match:
            try:
                data = json.loads(match.group(0))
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
    return list(dict.fromkeys(candidates))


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
    tool_errors_by_tool: Counter[str] = Counter()
    tool_events: list[dict[str, Any]] = []
    ast_calls = 0
    ast_tool_counts: Counter[str] = Counter()
    skill_loaded = False
    text_by_message: dict[str, str] = {}
    last_text_message: str | None = None
    quota_error = False
    error_events: list[str] = []

    for event in events:
        if event.get("sessionID") and session_id is None:
            session_id = str(event["sessionID"])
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
        if event_type == "step_finish":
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
            if tool_name.startswith(("ast-squeeze_", "ast_squeeze_")):
                ast_calls += 1
                ast_tool_counts[tool_name] += 1
            code = tool_input.get("code")
            if isinstance(code, str):
                for match in AST_TOOL_RE.finditer(code):
                    ast_calls += 1
                    ast_tool_counts[match.group(1)] += 1
            output_text = _tool_output_text(state.get("output"))
            output_toks = count_tokens(output_text) if output_text else 0
            tool_output_by_tool[tool_name] += output_toks
            status = str(state.get("status") or "unknown")
            is_error = status not in {"completed", "success"} or bool(state.get("error"))
            if is_error:
                tool_errors_by_tool[tool_name] += 1
            preview = json.dumps(tool_input, default=str, sort_keys=True)[:140]
            tool_events.append(
                {
                    "tool": tool_name,
                    "status": status,
                    "is_error": is_error,
                    "output_tokens": output_toks,
                    "input_preview": preview,
                }
            )
        elif event_type == "text":
            text = str(part.get("text") or "")
            message_id = str(part.get("messageID") or "")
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
    predicted = parse_predicted_files(answer)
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

    tool_output_tokens = sum(tool_output_by_tool.values())
    return {
        "session_id": session_id,
        "returncode": returncode,
        "timed_out": timed_out,
        "elapsed_sec": round(elapsed_sec, 2),
        "error": error,
        "quota_error": quota_error,
        "parse_errors": parse_errors,
        "answer": answer[:4000],
        "predicted_files": predicted[:20],
        "metrics": metrics,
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
        "tool_errors": sum(tool_errors_by_tool.values()),
        "tool_errors_by_tool": dict(tool_errors_by_tool),
        "tool_events": tool_events,
        "ast_squeeze_calls": ast_calls,
        "ast_squeeze_tools": dict(ast_tool_counts),
        "skill_loaded": skill_loaded,
    }


def run_agent_once(
    *,
    opencode_bin: Path,
    model: str,
    repo_dir: Path,
    task: AgentTask,
    arm: str,
    repeat: int,
    timeout_sec: int,
    trace_path: Path | None = None,
) -> dict[str, Any]:
    prompt = build_prompt(task, arm)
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
    if trace_path is not None:
        trace_path.parent.mkdir(parents=True, exist_ok=True)
        trace_path.write_text(stdout, encoding="utf-8")
    result = parse_run_output(
        stdout,
        stderr,
        returncode=returncode,
        timed_out=timed_out,
        elapsed_sec=elapsed,
        gold_files=task.gold_files,
    )
    if trace_path is not None:
        result["trace_path"] = str(trace_path)
    return result


def _mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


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
    return {
        "runs": runs,
        "runs_count": len(runs),
        "metrics": metrics,
        "pass_all_runs": {
            key: all(run["metrics"][key] >= 1.0 for run in runs)
            for key in METRIC_KEYS
        },
        "tokens_total": tokens_total,
        "tokens_avg": tokens_avg,
        "cost_total": round(sum(float(run.get("cost") or 0.0) for run in runs), 6),
        "tool_calls_avg": round(_mean([run["tool_calls"] for run in runs]), 2),
        "ast_squeeze_calls_avg": round(
            _mean([run["ast_squeeze_calls"] for run in runs]), 2
        ),
        "ast_squeeze_used_rate": round(
            _mean([1.0 if run["ast_squeeze_calls"] > 0 else 0.0 for run in runs]),
            4,
        ),
        "tool_output_tokens_total": tool_output_tokens,
        "tool_output_tokens_avg": round(tool_output_tokens / count, 1),
        "tool_output_by_tool": dict(tool_output_by_tool),
        "tool_errors_total": sum(int(run.get("tool_errors") or 0) for run in runs),
        "elapsed_sec_avg": round(_mean([run["elapsed_sec"] for run in runs]), 2),
        "elapsed_sec_total": round(sum(run["elapsed_sec"] for run in runs), 2),
        "skill_loaded_rate": round(
            _mean([1.0 if run.get("skill_loaded") else 0.0 for run in runs]), 4
        ),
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


def _mcnemar_exact_p(baseline: list[float], arm: list[float]) -> float | None:
    if len(baseline) != len(arm):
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
        "tool_output_by_tool": dict(tool_output_by_tool),
        "tool_errors_total": sum(int(run.get("tool_errors") or 0) for run in runs),
        "elapsed_sec_avg": round(_mean([run["elapsed_sec"] for run in runs]), 2),
        "skill_loaded_rate": round(
            _mean([1.0 if run.get("skill_loaded") else 0.0 for run in runs]), 4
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
    metric_deltas: dict[str, Any] = {}
    for key in METRIC_KEYS:
        diffs = [
            float(task["arms"][arm]["metrics"][key])
            - float(task["arms"]["baseline"]["metrics"][key])
            for task in task_rows
        ]
        cluster_diffs = [
            (task["source"], diff) for task, diff in zip(task_rows, diffs, strict=True)
        ]
        entry: dict[str, Any] = {
            "delta": round(_mean(diffs), 4),
            "ci95": _bootstrap_mean_ci(diffs, seed=seed, draws=draws),
            "ci95_cluster_source": _cluster_bootstrap_ci(
                cluster_diffs, seed=seed, draws=draws
            ),
            "raw_deltas": [round(diff, 4) for diff in diffs],
        }
        if repeats == 1 and key in BINARY_METRICS:
            entry["mcnemar_exact_p"] = _mcnemar_exact_p(
                [float(task["arms"]["baseline"]["metrics"][key]) for task in task_rows],
                [float(task["arms"][arm]["metrics"][key]) for task in task_rows],
            )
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
        },
        "tool_calls": {
            "baseline_avg": round(
                base_tool_calls / max(1, len(task_rows)), 2
            ),
            "arm_avg": round(arm_tool_calls / max(1, len(task_rows)), 2),
            "reduction_pct": (
                round(100.0 * (base_tool_calls - arm_tool_calls) / base_tool_calls, 2)
                if base_tool_calls
                else 0.0
            ),
        },
        "elapsed": {
            "baseline_avg": round(base_elapsed / max(1, len(task_rows)), 2),
            "arm_avg": round(arm_elapsed / max(1, len(task_rows)), 2),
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
                }
                for task in tasks
            ],
            "planned_runs": len(tasks) * len(arms) * args.repeats,
            "arms": arms,
            "repeats": args.repeats,
        }
        print(
            f"Dry run: {len(tasks)} tasks, arms={arms}, repeats={args.repeats}, "
            f"planned model runs={result['planned_runs']} (no OpenCode calls made)"
        )
        return result

    if not args.model:
        raise RuntimeError("--model is required for OpenCode runs; pass --dry-run to inspect tasks")
    if "free" not in args.model.lower() and not args.allow_metered_model:
        raise RuntimeError(
            "benchmarks default to free models; pass --allow-metered-model explicitly "
            f"to use {args.model!r}"
        )

    work_root = Path(tempfile.mkdtemp(prefix="ast-squeeze-agentic-"))
    trace_dir = Path(args.trace_dir).expanduser().resolve() if args.trace_dir else None
    task_results: list[dict[str, Any]] = []
    spent_tokens = 0
    spent_cost = 0.0
    consecutive_errors = 0
    aborted_reason: str | None = None
    try:
        for task_index, task in enumerate(tasks, start=1):
            if aborted_reason:
                break
            print(
                f"[{task_index}/{len(tasks)}] {task.task_id} "
                f"({len(task.corpus_docs)} files, {len(task.gold_files)} gold, "
                f"{args.repeats} repeat(s))",
                flush=True,
            )
            runs_by_arm: dict[str, list[dict[str, Any]]] = {arm: [] for arm in arms}
            index_seconds: dict[str, list[float]] = {arm: [] for arm in arms}
            for repeat_index in range(args.repeats):
                if aborted_reason:
                    break
                offset = (task_index - 1 + repeat_index) % len(arms)
                ordered_arms = arms[offset:] + arms[:offset]
                for arm in ordered_arms:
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
                    run_label = f"{arm}_r{repeat_index}"
                    repo_dir, _db_path, setup_seconds = _write_workspace(
                        work_root,
                        task,
                        arm,
                        run_label=run_label,
                        model=args.model,
                        mcp_bin=mcp_bin,
                        skill_text=skill_text,
                    )
                    if arm != "baseline":
                        index_seconds[arm].append(round(setup_seconds, 3))
                    trace_path = (
                        trace_dir / f"{task.task_id}__{run_label}.jsonl"
                        if trace_dir is not None
                        else None
                    )
                    result = run_agent_once(
                        opencode_bin=opencode_bin,
                        model=args.model,
                        repo_dir=repo_dir,
                        task=task,
                        arm=arm,
                        repeat=repeat_index,
                        timeout_sec=args.timeout_sec,
                        trace_path=trace_path,
                    )
                    result["repeat"] = repeat_index
                    runs_by_arm[arm].append(result)
                    spent_tokens += int(result["tokens"]["total"] or 0)
                    spent_cost += float(result.get("cost") or 0.0)
                    if result.get("error"):
                        consecutive_errors += 1
                    else:
                        consecutive_errors = 0
                    metrics = result["metrics"]
                    print(
                        f"  r{repeat_index} {arm:<21} hit@1={metrics['hit_at_1']:.0f} "
                        f"recall@5={metrics['recall_at_5']:.2f} "
                        f"tokens={result['tokens']['total']} "
                        f"tool_out={result['tool_output_tokens']} "
                        f"tools={result['tool_calls']} ast={result['ast_squeeze_calls']} "
                        f"skill={'yes' if result['skill_loaded'] else 'no'} "
                        f"time={result['elapsed_sec']}s"
                        f" spent={spent_tokens} ${spent_cost:.4f}"
                        + (f" ERROR={result['error'][:120]}" if result.get("error") else ""),
                        flush=True,
                    )
                    if result.get("quota_error") and not args.continue_on_quota:
                        aborted_reason = (
                            "provider quota/rate-limit error: "
                            f"{str(result.get('error') or '')[:300]}"
                        )
                        break
                    if result.get("error") and consecutive_errors >= args.max_consecutive_errors:
                        aborted_reason = (
                            f"{consecutive_errors} consecutive run errors; last: "
                            f"{str(result.get('error') or '')[:300]}"
                        )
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
            if any(len(runs_by_arm[arm]) < args.repeats for arm in arms):
                break
            task_results.append(
                {
                    "task_id": task.task_id,
                    "dataset": task.dataset,
                    "source": task.source,
                    "query_id": task.query_id,
                    "query": task.query,
                    "detail": task.detail,
                    "corpus_files": len(task.corpus_docs),
                    "gold_files": sorted(task.gold_files),
                    "ast_squeeze_index_seconds_avg": {
                        arm: round(_mean(values), 3) if values else 0.0
                        for arm, values in index_seconds.items()
                    },
                    "arms": {
                        arm: aggregate_runs(runs_by_arm[arm]) for arm in arms
                    },
                }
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
        results: dict[str, Any] = {
            "schema_version": 2,
            "complete": aborted_reason is None,
            "aborted": aborted_reason is not None,
            "abort_reason": aborted_reason,
            "usage_spent": {
                "tokens": spent_tokens,
                "cost_usd": round(spent_cost, 6),
                "caps": {
                    "max_total_tokens": args.max_total_tokens,
                    "max_cost_usd": args.max_cost_usd,
                    "max_consecutive_errors": args.max_consecutive_errors,
                },
            },
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "benchmark": "agentic-opencode-core-bench-l2-and-coir",
            "harness": {
                "agent": "opencode",
                "opencode_version": _opencode_version(opencode_bin),
                "model": args.model,
                "standalone": True,
                "arms": arms,
                "primary_arm": summary["primary_arm"],
                "repeats_per_task_arm": args.repeats,
                "caps": {
                    "max_total_tokens": args.max_total_tokens,
                    "max_cost_usd": args.max_cost_usd,
                    "max_consecutive_errors": args.max_consecutive_errors,
                },
                "arm_order": "counterbalanced by task and repeat index",
                "baseline_arm": "OpenCode built-in tools only",
                "ast_squeeze_arm": (
                    "OpenCode + ast-squeeze MCP server + installed skill loaded via "
                    "project instructions"
                ),
                "skill_installation": (
                    "Treatment installs the skill under .opencode/skills, writes compact "
                    "routing instructions to .opencode/ast-squeeze.md, and loads that file "
                    "through opencode.json instructions; guided arm additionally names the "
                    "skill in the prompt"
                ),
                "organic_prompt": build_prompt(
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
                    "ast_squeeze_organic",
                ),
                "guided_prompt": build_prompt(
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
                    "ast_squeeze_guided",
                ),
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
        output = Path(args.output).expanduser().resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(results, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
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
