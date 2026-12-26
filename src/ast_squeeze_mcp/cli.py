"""Command line entrypoints: serve, index, stats, bench."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
from pathlib import Path
from typing import Any

from .db import DEFAULT_DB_PATH, Database, db_path_from_env
from .indexer import Indexer, format_index_result
from .memory import DEFAULT_MAX_FILE_BYTES, ResourceLimits, available_ram_mb, format_mb


def _add_db_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        default=None,
        help=f"SQLite index path (default: $AST_SQUEEZE_DB or {DEFAULT_DB_PATH})",
    )


def _resolve_db(path: str | None) -> Path:
    if path:
        return Path(path).expanduser().resolve()
    return db_path_from_env()


def _cmd_serve(args: argparse.Namespace) -> int:
    db = _resolve_db(args.db)
    os.environ["AST_SQUEEZE_DB"] = str(db)
    if getattr(args, "no_shell", False):
        os.environ["AST_SQUEEZE_DISABLE_SHELL"] = "1"
    if ensure_gitignore(Path.cwd()):
        print("Added .ast-squeeze/ to .gitignore", file=sys.stderr)
    from .server import create_server  # imported after env is set

    server = create_server(db_path=db)
    server.run("stdio")
    return 0


def ensure_gitignore(repo: Path) -> bool:
    """Append .ast-squeeze/ to an existing .gitignore unless already covered."""
    path = repo / ".gitignore"
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    covered = {
        ".ast-squeeze",
        ".ast-squeeze/",
        "/.ast-squeeze",
        "/.ast-squeeze/",
        ".ast-squeeze/*",
        ".ast-squeeze/**",
    }
    if any(line.strip() in covered for line in text.splitlines()):
        return False
    if text and not text.endswith("\n"):
        text += "\n"
    try:
        path.write_text(text + ".ast-squeeze/\n", encoding="utf-8")
    except OSError:
        return False
    return True


def _skill_source() -> Path | None:
    candidates = [
        Path(__file__).resolve().parents[2] / "skills" / "ast-squeeze" / "SKILL.md",
        Path(sysconfig.get_path("data"))
        / "share"
        / "ast-squeeze-mcp"
        / "skills"
        / "ast-squeeze"
        / "SKILL.md",
        Path.cwd() / "skills" / "ast-squeeze" / "SKILL.md",
    ]
    return next((path for path in candidates if path.is_file()), None)


def _cmd_install_skill(args: argparse.Namespace) -> int:
    source = _skill_source()
    if source is None:
        print("skills/ast-squeeze/SKILL.md not found in this checkout.", file=sys.stderr)
        return 1
    base = (
        Path.home() / ".config" / "opencode" / "skills"
        if args.global_
        else Path.cwd() / ".opencode" / "skills"
    )
    destination = base / "ast-squeeze" / "SKILL.md"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, destination)
    command = shutil.which("ast-squeeze-mcp") or "ast-squeeze-mcp"
    snippet = {
        "$schema": "https://opencode.ai/config.json",
        "instructions": [".opencode/skills/ast-squeeze/SKILL.md"],
        "mcp": {
            "servers": {
                "ast-squeeze": {
                    "type": "local",
                    "command": [command, "serve"],
                    "cwd": ".",
                    "codemode": False,
                }
            }
        },
    }
    print(f"Installed skill: {destination}")
    print("Add this to your opencode.json or opencode.jsonc:")
    print(json.dumps(snippet, indent=2))
    return 0


def _strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas outside strings."""
    without_comments: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            without_comments.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            without_comments.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text):
            next_char = text[index + 1]
            if next_char == "/":
                index += 2
                while index < len(text) and text[index] not in "\r\n":
                    index += 1
                continue
            if next_char == "*":
                index += 2
                while index + 1 < len(text) and not (
                    text[index] == "*" and text[index + 1] == "/"
                ):
                    index += 1
                index += 2
                continue
        without_comments.append(char)
        index += 1

    cleaned = "".join(without_comments)
    result: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(cleaned):
        char = cleaned[index]
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            result.append(char)
            index += 1
            continue
        if char == ",":
            probe = index + 1
            while probe < len(cleaned) and cleaned[probe].isspace():
                probe += 1
            if probe < len(cleaned) and cleaned[probe] in "}]":
                index += 1
                continue
        result.append(char)
        index += 1
    return "".join(result)


AGENT_INSTRUCTIONS = (
    "# ast-squeeze code navigation\n\n"
    "When a task involves issue-to-edit localization, bug tracing, feature requests, "
    "symbol definitions,\n"
    "callers or callees, import-aware navigation, or blast radius:\n\n"
    "- Use the installed ast-squeeze MCP tools first. Do not stop at grep/read unless "
    "the task is a single short\n"
    "  literal lookup (under about eight words, with no identifier, file path, or "
    "cross-file relation).\n"
    "- These routing instructions are already loaded. Do not call the skill tool or "
    "reload SKILL.md.\n"
    "- Call the ast-squeeze tools directly by tool name (`index_repo`, `search_symbols`, "
    "`search_files`,\n"
    "  `investigate_issue`, `get_symbol_body`, `get_file_slice`, `find_callers`, "
    "`find_callees`, `analyze_blast_radius`). Do not call `search()` or any tool-discovery "
    "function to look for them.\n"
    "- Query tools auto-index the workspace when `auto_sync=true` (the default), so do "
    "not call `index_repo` by default. Call it only for an explicit pre-index, retry "
    "after an indexing error, or when a query reports the index is unindexed/stale; "
    "an already-complete index is reused.\n"
    "- Always use the concise response format; do not request detailed search results "
    "for routine work.\n"
    "- For issue-to-edit localization, start with `investigate_issue(query=...)`: it "
    "ranks candidates from symbol/file search, expands caller/callee files, and returns "
    "bounded source excerpts for the top candidates plus compact `other_candidates` "
    "pointers. Treat non-empty excerpts as already inspected: do not re-read those same "
    "files with `read`, `sed`, or another slice unless the excerpt is missing/truncated "
    "or you need a different range. Review `other_candidates` for additional supported "
    "files, but do not spend calls exhaustively reading low-signal surfaced paths. Prefer "
    "AST/file tools over built-in grep/read/glob and keep total exploration bounded. "
    "Inspect the primary candidates plus at most 3 strong `other_candidates` (or about 12 "
    "distinct files total); do not scan files sequentially or keep exploring unrelated "
    "chunks. When multiple files may be involved, include all supported candidates up to "
    "five—do not stop at the first or primary match. After `audit_candidates` returns "
    "`final_files`, finalize with those files and do not keep calling tools. If any tool "
    "response includes `session_hint` saying the exploration budget is reached, stop "
    "exploring and finalize with audited candidates.\n"
    "- `search_symbols` searches indexed symbol names, qualified names, signatures, "
    "docstrings, and bounded symbol context; it does not search arbitrary file text. "
    "Use targeted symbol queries rather than repeated speculative reformulations. There "
    "is no fixed query cap: run additional targeted queries when each has a clear "
    "purpose, but do not issue more than two near-duplicate searches for the same "
    "concept. Once the same concept keeps being searched, inspect the strongest "
    "candidates already returned or switch to `search_files` or graph tools.\n"
    "- `search_files` searches indexed file names, imports, and bounded source text, "
    "including files with no symbols (import-only files, setup/config chunks, glue). "
    "Use it when symbol search is unproductive or the issue mentions imports/reexports, "
    "setup/config text, error strings, or file content not found as a symbol. Results "
    "include bounded snippets: treat every top result whose snippet matches the issue "
    "as a candidate, not only rank 1. Inspect plausible hits (especially version "
    "conditionals, imports, setup/config, and wrapper/helper code) with "
    "`get_file_slice`/`get_symbol_body` before issuing another search; never keep "
    "issuing near-duplicate searches while a plausible hit is still uninspected.\n"
    "- After finding a relevant symbol, read definitions with `get_symbol_body` and trace "
    "relationships with `find_callers`, `find_callees`, or `analyze_blast_radius`. Use "
    "`get_file_slice` for a bounded line range or symbol-less file/chunk. Do not use "
    "shell, `run_compact_cmd`, `sed`, `cat`, or full-file reads to re-fetch source those "
    "tools cover. For bugs in a shared helper called by multiple wrappers, decorators, "
    "or handlers, follow callers and include every wrapper/handler in a separate file "
    "that calls the helper with the same problematic pattern; do not stop at only the "
    "deepest helper or the first wrapper.\n"
    "- Before the final answer for any multi-file task, audit candidates: enumerate "
    "every distinct file whose symbols/contents were retrieved or inspected and every "
    "file returned by caller/callee queries; inspect plausible uninspected candidates "
    "first; verify each independently supports the issue; follow callers/callees, "
    "sibling handlers/variants, and direct imports/reexports for strong candidates; "
    "include every supported relevant file up to five. Call "
    "`audit_candidates(selected_files=[...])` once near the end and resolve its warnings: "
    "review `top_uninspected`/plausible candidates and include inspected files on the "
    "failing path that support the issue; drop unsupported selections instead of reading "
    "every low-signal surfaced path. Use `strict=true` only for an exhaustive final "
    "verification after resolving warnings. Use the audit's `final_files` as your final "
    "JSON files list (plus any supported `review_omitted` files); do not silently drop "
    "audited selections. An inspected file on the failing path must be "
    "included unless it is clearly unrelated or a false positive. Do not "
    "omit a relevant file merely because another appears to be the primary "
    "implementation, and do not blindly include uninspected or unsupported files.\n"
    "- Use built-in grep, glob, or read for simple literal/regex lookups or when AST "
    "and file-search results are not useful.\n"
    "- Reserve `run_compact_cmd` and shell for executable commands, tests, builds, and "
    "long log output; do not use them for file listing, source reading, or code search. "
    "Keep shell available when a command genuinely needs execution or AST/file tools "
    "cannot answer.\n"
)


def _load_opencode_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    if not text.strip():
        return {}
    try:
        data = json.loads(_strip_jsonc(text))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Cannot parse {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return data


def _opencode_config_path(cwd: Path, *, global_: bool, explicit: str | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    if global_:
        return Path.home() / ".config" / "opencode" / "opencode.json"
    candidates = (
        cwd / ".opencode" / "opencode.json",
        cwd / ".opencode" / "opencode.jsonc",
        cwd / "opencode.json",
        cwd / "opencode.jsonc",
    )
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return cwd / "opencode.json"


def _merge_opencode_config(
    config: dict[str, Any], *, command: str, skill_instruction: str, no_shell: bool = False
) -> None:
    config.setdefault("$schema", "https://opencode.ai/config.json")
    mcp = config.setdefault("mcp", {})
    if not isinstance(mcp, dict):
        raise ValueError('"mcp" in opencode config must be an object')
    servers = mcp.setdefault("servers", {})
    if not isinstance(servers, dict):
        raise ValueError('"mcp.servers" in opencode config must be an object')
    server = servers.get("ast-squeeze")
    if server is None:
        servers["ast-squeeze"] = {
            "type": "local",
            "command": [command, "serve"],
            "cwd": ".",
            "codemode": False,
        }
    elif isinstance(server, dict):
        server.setdefault("type", "local")
        server.setdefault("command", [command, "serve"])
        server.setdefault("cwd", ".")
        server.setdefault("codemode", False)
    else:
        raise ValueError('"mcp.servers.ast-squeeze" must be an object')

    instructions = config.setdefault("instructions", [])
    if isinstance(instructions, str):
        instructions = [instructions]
        config["instructions"] = instructions
    if not isinstance(instructions, list):
        raise ValueError('"instructions" in opencode config must be an array')
    if skill_instruction not in instructions:
        instructions.append(skill_instruction)

    permissions = config.setdefault("permissions", [])
    if not isinstance(permissions, list):
        raise ValueError('"permissions" in opencode config must be an array')
    shell_rule = next(
        (
            rule
            for rule in permissions
            if isinstance(rule, dict)
            and rule.get("action") == "ast-squeeze_run_compact_cmd"
            and rule.get("resource") == "*"
        ),
        None,
    )
    if shell_rule is None:
        permissions.append(
            {
                "action": "ast-squeeze_run_compact_cmd",
                "resource": "*",
                "effect": "deny" if no_shell else "ask",
            }
        )
    elif no_shell:
        shell_rule["effect"] = "deny"
    if not any(
        isinstance(rule, dict)
        and rule.get("action") == "skill"
        and rule.get("resource") == "ast-squeeze"
        for rule in permissions
    ):
        permissions.append(
            {
                "action": "skill",
                "resource": "ast-squeeze",
                "effect": "deny",
            }
        )


def _resolve_server_command() -> str:
    command = shutil.which("ast-squeeze-mcp")
    if command:
        return command
    argv0 = Path(sys.argv[0])
    return (
        str(argv0.resolve())
        if argv0.name.startswith("ast-squeeze-mcp")
        else "ast-squeeze-mcp"
    )


def _write_with_backup(
    path: Path, text: str, *, no_backup: bool
) -> tuple[Path | None, str | None]:
    backup_path: Path | None = None
    if path.exists() and not no_backup:
        backup_path = path.with_name(path.name + ".bak")
        try:
            shutil.copy2(path, backup_path)
        except OSError as exc:
            return None, f"Cannot back up {path}: {exc}"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        return None, f"Cannot write {path}: {exc}"
    return backup_path, None


def _merge_generic_mcp_config(
    config: dict[str, Any], *, command: str, no_shell: bool = False
) -> None:
    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError('"mcpServers" in config must be an object')
    server = servers.get("ast-squeeze")
    if server is None:
        server = {"command": command, "args": ["serve"]}
        servers["ast-squeeze"] = server
    elif isinstance(server, dict):
        server.setdefault("command", command)
        server.setdefault("args", ["serve"])
    else:
        raise ValueError('"mcpServers.ast-squeeze" must be an object')
    if no_shell:
        env = server.setdefault("env", {})
        if not isinstance(env, dict):
            raise ValueError('"mcpServers.ast-squeeze.env" must be an object')
        env["AST_SQUEEZE_DISABLE_SHELL"] = "1"


def _upsert_marked_block(
    path: Path, content: str, *, no_backup: bool
) -> tuple[Path | None, str | None]:
    start = "<!-- ast-squeeze:start -->"
    end = "<!-- ast-squeeze:end -->"
    block = f"{start}\n{content.strip()}\n{end}\n"
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if start in existing and end in existing:
        prefix, _, remainder = existing.partition(start)
        _, _, suffix = remainder.partition(end)
        suffix = suffix.lstrip("\n")
        updated = prefix + block + (("\n" + suffix) if suffix else "")
    else:
        updated = existing + ("\n" if existing and not existing.endswith("\n") else "")
        updated += (("\n" if existing.strip() else "") + block)
    return _write_with_backup(path, updated, no_backup=no_backup)


def _install_opencode(
    args: argparse.Namespace,
    cwd: Path,
    source: Path,
    command: str,
) -> int:
    if args.global_:
        config_dir = Path.home() / ".config" / "opencode"
        skill_destination = config_dir / "skills" / "ast-squeeze" / "SKILL.md"
        instructions_destination = config_dir / "ast-squeeze.md"
        instructions_path = str(instructions_destination)
    else:
        config_dir = cwd / ".opencode"
        skill_destination = config_dir / "skills" / "ast-squeeze" / "SKILL.md"
        instructions_destination = config_dir / "ast-squeeze.md"
        instructions_path = ".opencode/ast-squeeze.md"
    skill_destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, skill_destination)
    instructions_destination.parent.mkdir(parents=True, exist_ok=True)
    instructions_destination.write_text(AGENT_INSTRUCTIONS, encoding="utf-8")
    config_path = _opencode_config_path(
        cwd, global_=args.global_, explicit=args.config
    )
    try:
        config = _load_opencode_config(config_path)
        _merge_opencode_config(
            config,
            command=command,
            skill_instruction=instructions_path,
            no_shell=args.no_shell,
        )
    except ValueError as exc:
        print(f"Cannot update {config_path}: {exc}", file=sys.stderr)
        return 2
    backup_path, error = _write_with_backup(
        config_path, json.dumps(config, indent=2) + "\n", no_backup=args.no_backup
    )
    if error:
        print(error, file=sys.stderr)
        return 2
    if not args.global_:
        ensure_gitignore(cwd)
    print(f"Installed skill: {skill_destination}")
    print(f"Installed instructions: {instructions_destination}")
    print(f"Updated config:  {config_path}")
    if backup_path is not None:
        print(f"Backup:          {backup_path}")
    print("Next: start OpenCode in this workspace; the first query auto-indexes it.")
    return 0


def _install_json_client(
    args: argparse.Namespace,
    cwd: Path,
    source: Path,
    command: str,
    client: str,
) -> int:
    home = Path.home()
    if client == "claude-code":
        base = home / ".claude" if args.global_ else cwd / ".claude"
        skill_destination = base / "skills" / "ast-squeeze" / "SKILL.md"
        instruction_path = home / ".claude" / "CLAUDE.md" if args.global_ else cwd / "CLAUDE.md"
        config_path = Path(args.config).expanduser().resolve() if args.config else (
            home / ".claude.json" if args.global_ else cwd / ".mcp.json"
        )
    elif client == "cursor":
        base = home / ".cursor" if args.global_ else cwd / ".cursor"
        skill_destination = base / "skills" / "ast-squeeze" / "SKILL.md"
        instruction_path = base / "rules" / "ast-squeeze.mdc"
        config_path = Path(args.config).expanduser().resolve() if args.config else (
            base / "mcp.json"
        )
    else:  # pragma: no cover - guarded by CLI choices
        print(f"Unsupported client: {client}", file=sys.stderr)
        return 2
    skill_destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, skill_destination)
    try:
        config = _load_opencode_config(config_path)
        _merge_generic_mcp_config(config, command=command, no_shell=args.no_shell)
    except ValueError as exc:
        print(f"Cannot update {config_path}: {exc}", file=sys.stderr)
        return 2
    backup_path, error = _write_with_backup(
        config_path, json.dumps(config, indent=2) + "\n", no_backup=args.no_backup
    )
    if error:
        print(error, file=sys.stderr)
        return 2
    instruction_text = AGENT_INSTRUCTIONS
    if client == "cursor":
        instruction_text = (
            "---\ndescription: ast-squeeze code navigation instructions\nalwaysApply: true\n---\n\n"
            + AGENT_INSTRUCTIONS
        )
    instruction_backup, error = _upsert_marked_block(
        instruction_path, instruction_text, no_backup=args.no_backup
    )
    if error:
        print(error, file=sys.stderr)
        return 2
    if not args.global_:
        ensure_gitignore(cwd)
    print(f"Installed skill: {skill_destination}")
    print(f"Updated instructions: {instruction_path}")
    print(f"Updated config:  {config_path}")
    if backup_path is not None:
        print(f"Backup:          {backup_path}")
    if instruction_backup is not None:
        print(f"Instructions backup: {instruction_backup}")
    print(f"Next: restart {client}; the first query auto-indexes the workspace.")
    return 0


def _install_codex(
    args: argparse.Namespace,
    cwd: Path,
    source: Path,
    command: str,
) -> int:
    home = Path.home()
    config_path = (
        Path(args.config).expanduser().resolve()
        if args.config
        else home / ".codex" / "config.toml"
    )
    instructions_path = home / ".codex" / "AGENTS.md" if args.global_ else cwd / "AGENTS.md"
    skill_destination = (
        home / ".codex" / "skills" / "ast-squeeze" / "SKILL.md"
        if args.global_
        else cwd / ".codex" / "skills" / "ast-squeeze" / "SKILL.md"
    )
    skill_destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, skill_destination)
    existing = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    header = "[mcp_servers.ast-squeeze]"
    block = (
        f"{header}\n"
        f"command = {json.dumps(command)}\n"
        "args = [\"serve\"]\n"
    )
    if args.no_shell:
        block += 'env = { AST_SQUEEZE_DISABLE_SHELL = "1" }\n'
    if header not in existing:
        updated = existing
        if updated and not updated.endswith("\n"):
            updated += "\n"
        if updated.strip():
            updated += "\n"
        updated += block
        backup_path, error = _write_with_backup(
            config_path, updated, no_backup=args.no_backup
        )
        if error:
            print(error, file=sys.stderr)
            return 2
    else:
        backup_path = None
    instruction_backup, error = _upsert_marked_block(
        instructions_path, AGENT_INSTRUCTIONS, no_backup=args.no_backup
    )
    if error:
        print(error, file=sys.stderr)
        return 2
    if not args.global_:
        ensure_gitignore(cwd)
    print(f"Installed skill: {skill_destination}")
    print(f"Updated instructions: {instructions_path}")
    print(f"Updated config:  {config_path}")
    if backup_path is not None:
        print(f"Backup:          {backup_path}")
    if instruction_backup is not None:
        print(f"Instructions backup: {instruction_backup}")
    print("Next: restart Codex; the first query auto-indexes the workspace.")
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    source = _skill_source()
    if source is None:
        print("skills/ast-squeeze/SKILL.md not found in this checkout.", file=sys.stderr)
        return 1
    cwd = Path.cwd().resolve()
    command = _resolve_server_command()
    if args.client == "opencode":
        return _install_opencode(args, cwd, source, command)
    if args.client in {"claude-code", "cursor"}:
        return _install_json_client(args, cwd, source, command, args.client)
    if args.client == "codex":
        return _install_codex(args, cwd, source, command)
    print(f"Unsupported client: {args.client}", file=sys.stderr)
    return 2


def _cmd_index(args: argparse.Namespace) -> int:
    limits = ResourceLimits(
        min_free_ram_mb=max(0, args.min_free_ram_mb),
        max_file_bytes=max(1, int(args.max_file_mb * 1024 * 1024)),
        batch_size=max(1, args.batch_size),
    )
    database = Database(_resolve_db(args.db))
    result = Indexer(database, limits).index_repo(args.path, force=args.force)
    if args.json:
        print(json.dumps(result.as_dict(), indent=2, sort_keys=True))
    else:
        print(format_index_result(result))
    if not result.aborted:
        stats = database.stats()
        print(
            f"Indexed corpus: {stats['files']} files, {stats['symbols']} symbols, "
            f"{stats['edges']} edges, {format_mb(stats['db_size_bytes'] / (1024 * 1024))} on disk."
        )
    return 2 if result.aborted else 0


def _readonly_connect(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _source_line(path: str, line_number: int) -> str:
    try:
        lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "<source unavailable>"
    if 1 <= line_number <= len(lines):
        return lines[line_number - 1].strip()
    return "<line out of range>"


def _relative(path: str) -> str:
    candidate = Path(path)
    try:
        return str(candidate.relative_to(Path.cwd()))
    except ValueError:
        return str(candidate)


def _cmd_doctor(args: argparse.Namespace) -> int:
    db_path = _resolve_db(args.db)
    print(f"Database: {db_path}")
    print(f"Exists:   {db_path.is_file()}")
    print(f"RAM:      {available_ram_mb()} MiB available")
    print(f"Fastembed: {importlib.util.find_spec('fastembed') is not None}")
    skill = _skill_source()
    print(f"Skill:    {skill if skill is not None else 'not found'}")
    conn = _readonly_connect(db_path)
    if conn is None:
        print("Status:   no index database")
        return 1
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        options = [str(row[0]) for row in conn.execute("PRAGMA compile_options")]
        fts5 = any("ENABLE_FTS5" in option for option in options)
        print(f"Schema:   {version}")
        print(f"FTS5:     {fts5}")
        tables = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        print(f"Tables:   {', '.join(tables)}")
        for table in ("files", "symbols", "edges", "imports", "local_bindings"):
            if table in tables:
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                print(f"{table:16} {count}")
        head = conn.execute("SELECT value FROM metadata WHERE key = 'git_head'").fetchone()
        print(f"Git HEAD: {head[0] if head else 'not recorded'}")
    finally:
        conn.close()
    return 0 if version >= 4 and fts5 else 1


def _cmd_unresolved(args: argparse.Namespace) -> int:
    db_path = _resolve_db(args.db)
    conn = _readonly_connect(db_path)
    if conn is None:
        print(f"Index database not found: {db_path}", file=sys.stderr)
        return 1
    tiers = ["UNRESOLVED", "DYNAMIC_CALLBACK", "DYNAMIC_ATTRIBUTE"]
    if not args.include_dynamic:
        tiers = ["UNRESOLVED"]
    placeholders = ",".join("?" for _ in tiers)
    try:
        rows = conn.execute(
            "SELECT e.id AS edge_id, e.callee_name, e.receiver_chain, e.line_number, "
            "e.resolution_tier, s.qualified_name AS caller, s.file_path "
            "FROM edges e JOIN symbols s ON s.id = e.caller_id "
            f"WHERE e.resolution_tier IN ({placeholders}) "
            "ORDER BY s.file_path, e.line_number, e.id LIMIT ?",
            [*tiers, max(1, args.limit)],
        ).fetchall()
    finally:
        conn.close()
    output = []
    for row in rows:
        item = {
            "edge_id": int(row["edge_id"]),
            "tier": str(row["resolution_tier"]),
            "file": _relative(str(row["file_path"])),
            "line": int(row["line_number"]),
            "caller": str(row["caller"]),
            "callee": str(row["callee_name"]),
            "receiver": str(row["receiver_chain"]),
            "source": _source_line(str(row["file_path"]), int(row["line_number"])),
        }
        output.append(item)
    if args.json:
        print(json.dumps(output, indent=2, sort_keys=True))
        return 0
    print(f"{len(output)} edge(s)")
    for item in output:
        print(
            f"[{item['edge_id']}] {item['file']}:{item['line']} "
            f"{item['caller']} -> {item['callee']} ({item['tier']})"
        )
        print(f"  source: {item['source']}")
    return 0


def _cmd_explain_edge(args: argparse.Namespace) -> int:
    db_path = _resolve_db(args.db)
    conn = _readonly_connect(db_path)
    if conn is None:
        print(f"Index database not found: {db_path}", file=sys.stderr)
        return 1
    try:
        row = conn.execute(
            "SELECT e.*, s.qualified_name AS caller, s.file_path, "
            "s.enclosing_class AS caller_class, "
            "t.qualified_name AS target, t.file_path AS target_file "
            "FROM edges e JOIN symbols s ON s.id = e.caller_id "
            "LEFT JOIN symbols t ON t.id = e.callee_symbol_id WHERE e.id = ?",
            (args.edge_id,),
        ).fetchone()
        if row is None:
            print(f"Edge {args.edge_id} not found", file=sys.stderr)
            return 1
        first = re.split(r"[.(]", str(row["receiver_chain"]))[0]
        imports = conn.execute(
            "SELECT alias, module, imported_name, import_type, target_path "
            "FROM imports WHERE file_path = ? AND alias = ?",
            (row["file_path"], first),
        ).fetchall()
        bindings = conn.execute(
            "SELECT alias, expression, scope FROM local_bindings WHERE file_path = ? AND alias = ?",
            (row["file_path"], first),
        ).fetchall()
    finally:
        conn.close()
    print(f"Edge:     {row['id']}")
    print(f"Tier:     {row['resolution_tier']}")
    print(f"Caller:   {row['caller']} ({row['file_path']}:{row['line_number']})")
    print(f"Callee:   {row['callee_name']}")
    print(f"Receiver: {row['receiver_chain']}")
    print(f"Class:    {row['enclosing_class'] or row['caller_class'] or '<module>'}")
    if row["target"]:
        print(f"Target:   {row['target']} ({row['target_file']})")
    else:
        print("Target:   none")
    print(f"Source:   {_source_line(str(row['file_path']), int(row['line_number']))}")
    for import_row in imports:
        print(
            "Import:   "
            f"{import_row['alias']} <- {import_row['module']} "
            f"{import_row['imported_name']} ({import_row['import_type']})"
        )
    for binding in bindings:
        print(
            f"Binding:  {binding['alias']} = {binding['expression']} "
            f"(scope={binding['scope'] or '<module>'})"
        )
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    database = Database(_resolve_db(args.db))
    stats = database.stats()
    if args.json:
        print(json.dumps(stats, indent=2, sort_keys=True))
        return 0

    print(f"Database: {stats['db_path']}")
    print(f"Size:     {format_mb(stats['db_size_bytes'] / (1024 * 1024))}")
    print(f"Files:    {stats['files']}")
    print(f"Symbols:  {stats['symbols']} (FTS rows: {stats['fts_rows']})")
    print(f"Edges:    {stats['edges']}")
    print(f"Imports:  {stats['imports']}")
    if stats["resolution_tiers"]:
        tiers = ", ".join(
            f"{row['resolution_tier']}={row['count']}" for row in stats["resolution_tiers"]
        )
        print(f"Tiers:    {tiers}")
    if stats["symbols_by_kind"]:
        kinds = ", ".join(f"{row['kind']}={row['count']}" for row in stats["symbols_by_kind"])
        print(f"Kinds:    {kinds}")
    if stats["languages"]:
        langs = ", ".join(f"{row['language']}={row['files']}" for row in stats["languages"])
        print(f"Languages:{' ' if langs else ''}{langs}")
    compression = stats["compression"]
    print(
        f"Compress: {compression['runs']} runs, {compression['raw_tokens']} -> "
        f"{compression['compressed_tokens']} tokens "
        f"({compression['saved_pct']}% saved)"
    )
    return 0


def _bench_script(multihop: bool = False) -> Path | None:
    filename = "run_multihop_bench.py" if multihop else "run_bench.py"
    candidates = [
        Path(__file__).resolve().parents[2] / "benchmarks" / filename,
        Path.cwd() / "benchmarks" / filename,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _cmd_bench(args: argparse.Namespace) -> int:
    script = _bench_script(args.multihop)
    if script is None:
        print(
            "benchmark script not found. Run from a source checkout.",
            file=sys.stderr,
        )
        return 1
    cmd = [sys.executable, str(script)]
    if args.multihop:
        if args.output:
            cmd.extend(["--output", args.output])
        if args.keep_temp:
            cmd.append("--keep-temp")
    else:
        cmd.extend(["--items", str(args.items)])
        if args.output:
            cmd.extend(["--output", args.output])
        if args.offline:
            cmd.append("--offline")
        if args.keep_temp:
            cmd.append("--keep-temp")
    if args.db and not args.multihop:
        cmd.extend(["--db", str(_resolve_db(args.db))])
    cmd.extend(["--min-free-ram-mb", str(args.min_free_ram_mb)])
    cmd.extend(["--max-file-mb", str(args.max_file_mb)])
    return subprocess.call(cmd, env=os.environ.copy())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ast-squeeze-mcp",
        description="Incremental AST indexer + deterministic context compressor (MCP).",
    )
    parser.add_argument("--version", action="version", version="%(prog)s 0.2.3")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the MCP stdio server")
    _add_db_option(serve)
    serve.add_argument(
        "--no-shell",
        action="store_true",
        help="Disable run_compact_cmd shell execution for this server process",
    )
    serve.set_defaults(func=_cmd_serve)

    install = sub.add_parser(
        "install",
        help="One-command agent client setup: MCP server, instructions/skill, and safe permissions",
    )
    install.add_argument(
        "--client",
        choices=("opencode", "claude-code", "codex", "cursor"),
        default="opencode",
        help="Agent client to configure (default: opencode)",
    )
    install.add_argument(
        "--global",
        dest="global_",
        action="store_true",
        help="Install into the client's global config location where supported",
    )
    install.add_argument(
        "--config",
        default=None,
        help="Explicit client config path to update",
    )
    install.add_argument(
        "--no-shell",
        action="store_true",
        help="Configure the client to disable run_compact_cmd shell execution",
    )
    install.add_argument(
        "--no-backup",
        action="store_true",
        help="Do not write a .bak copy before updating an existing config",
    )
    install.set_defaults(func=_cmd_install)

    install_skill = sub.add_parser(
        "install-skill", help="Install the bundled ast-squeeze agent skill"
    )
    install_skill.add_argument(
        "--global",
        dest="global_",
        action="store_true",
        help="Install under ~/.config/opencode/skills instead of ./.opencode/skills",
    )
    install_skill.set_defaults(func=_cmd_install_skill)

    index = sub.add_parser("index", help="Incrementally index a repository")
    index.add_argument("path", nargs="?", default=".", help="Repository root (default: .)")
    _add_db_option(index)
    index.add_argument("--force", action="store_true", help="Reindex unchanged files")
    index.add_argument("--min-free-ram-mb", type=int, default=512)
    index.add_argument(
        "--max-file-mb",
        type=float,
        default=DEFAULT_MAX_FILE_BYTES / (1024 * 1024),
        help="Per-file size cap in MiB (default: 2)",
    )
    index.add_argument("--batch-size", type=int, default=200)
    index.add_argument("--json", action="store_true")
    index.set_defaults(func=_cmd_index)

    stats = sub.add_parser("stats", help="Show index and compression statistics")
    _add_db_option(stats)
    stats.add_argument("--json", action="store_true")
    stats.set_defaults(func=_cmd_stats)

    doctor = sub.add_parser("doctor", help="Check database, FTS5, RAM, and optional features")
    _add_db_option(doctor)
    doctor.set_defaults(func=_cmd_doctor)

    unresolved = sub.add_parser("unresolved", help="List unresolved and dynamic call edges")
    _add_db_option(unresolved)
    unresolved.add_argument("--include-dynamic", action="store_true")
    unresolved.add_argument("--limit", type=int, default=200)
    unresolved.add_argument("--json", action="store_true")
    unresolved.set_defaults(func=_cmd_unresolved)

    explain = sub.add_parser("explain-edge", help="Explain one call edge")
    _add_db_option(explain)
    explain.add_argument("edge_id", type=int)
    explain.set_defaults(func=_cmd_explain_edge)

    bench = sub.add_parser("bench", help="Run the local CodeSearchNetRetrieval benchmark")
    _add_db_option(bench)
    bench.add_argument("--items", type=int, default=500)
    bench.add_argument("--output", default=None, help="Results JSON path")
    bench.add_argument("--offline", action="store_true", help="Use the synthetic fallback")
    bench.add_argument("--multihop", action="store_true", help="Run the multi-hop trace benchmark")
    bench.add_argument("--keep-temp", action="store_true")
    bench.add_argument("--min-free-ram-mb", type=int, default=512)
    bench.add_argument("--max-file-mb", type=float, default=2.0)
    bench.set_defaults(func=_cmd_bench)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
