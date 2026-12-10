from __future__ import annotations

from pathlib import Path

from ast_squeeze_mcp import cli


def test_install_skill_into_project(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install-skill"]) == 0
    installed = tmp_path / ".opencode" / "skills" / "ast-squeeze" / "SKILL.md"
    assert installed.is_file()
    assert "name: ast-squeeze" in installed.read_text(encoding="utf-8")
    output = capsys.readouterr().out
    assert "mcp" in output
    assert "ast-squeeze" in output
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
