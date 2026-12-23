from __future__ import annotations

import json
from pathlib import Path

from ast_squeeze_mcp import cli
from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.indexer import Indexer


def test_install_command_configures_opencode(tmp_path: Path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install"]) == 0
    skill = tmp_path / ".opencode" / "skills" / "ast-squeeze" / "SKILL.md"
    assert skill.is_file()
    config_path = tmp_path / "opencode.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["$schema"] == "https://opencode.ai/config.json"
    server = config["mcp"]["servers"]["ast-squeeze"]
    assert server["type"] == "local"
    assert server["command"][-1] == "serve"
    assert server["cwd"] == "."
    assert server["codemode"] is False
    instructions = tmp_path / ".opencode" / "ast-squeeze.md"
    assert instructions.is_file()
    assert ".opencode/ast-squeeze.md" in config["instructions"]
    assert "ast-squeeze MCP tools" in instructions.read_text(encoding="utf-8")
    assert {
        "action": "ast-squeeze_run_compact_cmd",
        "resource": "*",
        "effect": "ask",
    } in config["permissions"]
    assert {
        "action": "skill",
        "resource": "ast-squeeze",
        "effect": "deny",
    } in config["permissions"]
    assert "do not call the skill tool" in instructions.read_text(encoding="utf-8").lower()
    assert "do not call `search()`" in instructions.read_text(encoding="utf-8").lower()
    instruction_text = instructions.read_text(encoding="utf-8").lower()
    assert "do not call `index_repo` by default" in instruction_text
    assert "`search_files`" in instruction_text
    assert "`get_file_slice`" in instruction_text
    assert "`investigate_issue`" in instruction_text
    assert "top_uninspected" in instruction_text
    assert "strict=true" in instruction_text
    assert "there is no fixed query cap" in instruction_text
    assert "near-duplicate searches" in instruction_text
    assert "inspect plausible hits" in instruction_text
    assert "wrapper/handler in a separate file" in instruction_text
    assert "audit_candidates(selected_files=[...])" in instruction_text
    assert "audit candidates" in instruction_text
    assert "sibling handlers/variants" in instruction_text
    assert "callers/callees" in instruction_text
    assert "imports/reexports" in instruction_text
    assert "do not use shell, `run_compact_cmd`, `sed`, `cat`" in instruction_text
    assert "keep shell available when a command genuinely needs execution" in instruction_text
    skill_text = skill.read_text(encoding="utf-8").lower()
    assert "do not call `index_repo` by default" in skill_text
    assert "`search_files`" in skill_text
    assert "`get_file_slice`" in skill_text
    assert "investigate_issue" in skill_text
    assert "top_uninspected" in skill_text
    assert "strict=true" in skill_text
    assert "there is no fixed query cap" in skill_text
    assert "near-duplicate searches" in skill_text
    assert "inspect plausible hits" in skill_text
    assert "wrapper/handler in a separate file" in skill_text
    assert "audit_candidates(selected_files=[...])" in skill_text
    assert "stdout and stderr labeled" in skill_text
    output = capsys.readouterr().out
    assert "Installed skill:" in output
    assert "Updated config:" in output


def test_install_command_merges_jsonc_and_is_idempotent(tmp_path: Path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    original = """{
  // keep existing settings
  "model": "example/model",
  "instructions": ["docs/*.md"],
  "permissions": [{"action": "shell", "resource": "*", "effect": "allow"}],
  "mcp": {
    "servers": {
      "other": {"type": "local", "command": ["true"]},
    },
  },
}
"""
    config_path = tmp_path / "opencode.jsonc"
    config_path.write_text(original, encoding="utf-8")
    assert cli.main(["install"]) == 0
    backup = tmp_path / "opencode.jsonc.bak"
    assert backup.read_text(encoding="utf-8") == original
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config["model"] == "example/model"
    assert "other" in config["mcp"]["servers"]
    assert "ast-squeeze" in config["mcp"]["servers"]
    assert config["mcp"]["servers"]["ast-squeeze"]["codemode"] is False
    assert "docs/*.md" in config["instructions"]
    assert config["permissions"][0]["action"] == "shell"
    assert cli.main(["install"]) == 0
    again = json.loads(config_path.read_text(encoding="utf-8"))
    assert again["instructions"].count(".opencode/ast-squeeze.md") == 1
    assert sum(
        1
        for rule in again["permissions"]
        if rule.get("action") == "ast-squeeze_run_compact_cmd"
    ) == 1
    assert sum(
        1
        for rule in again["permissions"]
        if rule.get("action") == "skill" and rule.get("resource") == "ast-squeeze"
    ) == 1


def test_install_command_global_uses_absolute_skill_instruction(
    tmp_path: Path, monkeypatch, capsys
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install", "--global"]) == 0
    skill = home / ".config" / "opencode" / "skills" / "ast-squeeze" / "SKILL.md"
    assert skill.is_file()
    instructions = home / ".config" / "opencode" / "ast-squeeze.md"
    assert instructions.is_file()
    config_path = home / ".config" / "opencode" / "opencode.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert str(instructions) in config["instructions"]


def test_install_command_supports_no_shell_for_opencode(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install", "--client", "opencode", "--no-shell"]) == 0
    config = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    shell_rule = next(
        rule
        for rule in config["permissions"]
        if rule.get("action") == "ast-squeeze_run_compact_cmd"
    )
    assert shell_rule["effect"] == "deny"


def test_install_command_configures_claude_code(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install", "--client", "claude-code"]) == 0
    config = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    server = config["mcpServers"]["ast-squeeze"]
    assert server["args"] == ["serve"]
    assert (tmp_path / ".claude" / "skills" / "ast-squeeze" / "SKILL.md").is_file()
    instructions = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert "<!-- ast-squeeze:start -->" in instructions
    assert "audit_candidates(selected_files=[...])" in instructions
    assert cli.main(["install", "--client", "claude-code"]) == 0
    again = (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert again.count("<!-- ast-squeeze:start -->") == 1


def test_install_command_configures_cursor(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install", "--client", "cursor", "--no-shell"]) == 0
    config = json.loads((tmp_path / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    server = config["mcpServers"]["ast-squeeze"]
    assert server["env"]["AST_SQUEEZE_DISABLE_SHELL"] == "1"
    rule = (tmp_path / ".cursor" / "rules" / "ast-squeeze.mdc").read_text(
        encoding="utf-8"
    )
    assert "alwaysApply: true" in rule
    assert "audit_candidates(selected_files=[...])" in rule
    assert (tmp_path / ".cursor" / "skills" / "ast-squeeze" / "SKILL.md").is_file()


def test_install_command_configures_codex(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["install", "--client", "codex", "--no-shell"]) == 0
    config = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert "[mcp_servers.ast-squeeze]" in config
    assert 'args = ["serve"]' in config
    assert 'AST_SQUEEZE_DISABLE_SHELL = "1"' in config
    instructions = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "<!-- ast-squeeze:start -->" in instructions
    assert "audit_candidates(selected_files=[...])" in instructions
    assert (tmp_path / ".codex" / "skills" / "ast-squeeze" / "SKILL.md").is_file()
    assert cli.main(["install", "--client", "codex", "--no-shell"]) == 0
    again = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
    assert again.count("[mcp_servers.ast-squeeze]") == 1


def test_install_command_rejects_invalid_config(tmp_path: Path, monkeypatch, capsys):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    config_path = tmp_path / "opencode.json"
    config_path.write_text("{ not json", encoding="utf-8")
    assert cli.main(["install"]) == 2
    assert config_path.read_text(encoding="utf-8") == "{ not json"
    assert "Cannot parse" in capsys.readouterr().err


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
    assert "Schema:   5" in doctor

    assert cli.main(["unresolved", "--db", str(db_path), "--include-dynamic"]) == 0
    unresolved = capsys.readouterr().out
    assert "call_ghost -> ghost (UNRESOLVED)" in unresolved
    match = __import__("re").search(r"\[(\d+)\]", unresolved)
    assert match is not None

    assert cli.main(["explain-edge", "--db", str(db_path), match.group(1)]) == 0
    explanation = capsys.readouterr().out
    assert "Tier:     UNRESOLVED" in explanation
    assert "Source:" in explanation
