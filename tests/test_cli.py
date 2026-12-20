from __future__ import annotations

from pathlib import Path

from ast_squeeze_mcp import cli
from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.indexer import Indexer


def test_install_skill_into_project(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install-skill"]) == 0
    installed = tmp_path / ".opencode" / "skills" / "ast-squeeze" / "SKILL.md"
    assert installed.is_file()
    assert "name: ast-squeeze" in installed.read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert "mcp" in output
    assert "ast-squeeze" in output
    assert "instructions" in output
    assert ".opencode/skills/ast-squeeze/SKILL.md" in output
    assert "install-skill" not in output


def test_default_db_is_relative_to_repo(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AST_SQUEEZE_DB", raising=False)
    assert cli._resolve_db(None) == (tmp_path / ".ast-squeeze" / "index.db").resolve()


def test_install_skill_global_uses_xdg_config(tmp_path: Path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install-skill", "--global"]) == 0
    installed = home / ".config" / "opencode" / "skills" / "ast-squeeze" / "SKILL.md"
    assert installed.is_file()
    assert "opencode.json" in capsys.readouterr().out


def test_ensure_gitignore_adds_once(tmp_path: Path):
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text("node_modules/\ndist/\n", encoding="utf-8")
    assert cli.ensure_gitignore(tmp_path) is True
    text = gitignore.read_text(encoding="utf-8")
    assert ".ast-squeeze/" in text
    assert cli.ensure_gitignore(tmp_path) is False
    assert text == gitignore.read_text(encoding="utf-8")


def test_ensure_gitignore_respects_existing_pattern(tmp_path: Path):
    gitignore = tmp_path / ".gitignore"
    gitignore.write_text("/.ast-squeeze/\n", encoding="utf-8")
    assert cli.ensure_gitignore(tmp_path) is False
    assert gitignore.read_text(encoding="utf-8") == "/.ast-squeeze/\n"


def test_ensure_gitignore_skips_missing_file(tmp_path: Path):
    assert cli.ensure_gitignore(tmp_path) is False
    assert not (tmp_path / ".gitignore").exists()


def test_doctor_unresolved_and_explain_edge(tmp_path: Path, capsys):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "pkg" / "broken.py").write_text(
        "from .missing import ghost\n\n\ndef call_ghost():\n    return ghost()\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "index.db"
    Indexer(Database(db_path)).index_repo(repo)
    capsys.readouterr()

    assert cli.main(["doctor", "--db", str(db_path)]) == 0
    doctor = capsys.readouterr().out
    assert "FTS5:     True" in doctor
    assert "Schema:   4" in doctor

    assert cli.main(["unresolved", "--db", str(db_path), "--include-dynamic"]) == 0
    unresolved = capsys.readouterr().out
    assert "call_ghost -> ghost (UNRESOLVED)" in unresolved
    match = __import__("re").search(r"\[(\d+)\]", unresolved)
    assert match is not None

    assert cli.main(["explain-edge", "--db", str(db_path), match.group(1)]) == 0
    explanation = capsys.readouterr().out
    assert "Tier:     UNRESOLVED" in explanation
    assert "Source:" in explanation
