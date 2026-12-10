"""Command line entrypoints: serve, index, stats, bench."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .db import DEFAULT_DB_PATH, Database, db_path_from_env
from .indexer import Indexer, format_index_result
from .memory import DEFAULT_MAX_FILE_BYTES, ResourceLimits, format_mb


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
        "mcp": {
            "servers": {
                "ast-squeeze": {
                    "type": "local",
                    "command": [command, "serve"],
                    "cwd": ".",
                }
            }
        },
    }
    print(f"Installed skill: {destination}")
    print("Add this to your opencode.json or opencode.jsonc:")
    print(json.dumps(snippet, indent=2))
    return 0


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
    parser.add_argument("--version", action="version", version="%(prog)s 0.1.0")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the MCP stdio server")
    _add_db_option(serve)
    serve.set_defaults(func=_cmd_serve)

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
