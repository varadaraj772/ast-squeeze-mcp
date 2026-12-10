from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from ast_squeeze_mcp.db import Database
from ast_squeeze_mcp.indexer import Indexer
from ast_squeeze_mcp.memory import ResourceLimits
from ast_squeeze_mcp.server import create_server


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "web").mkdir()
    (root / "node_modules").mkdir()
    (root / ".git").mkdir()
    (root / "__pycache__").mkdir()

    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "core.py").write_text(
        '''"""Core module."""


def parse_config(path):
    """Parse a config file."""
    return load_file(path)


def load_file(path):
    return open(path).read()


class Engine:
    """Runs the pipeline."""

    def __init__(self, target):
        self.target = target

    def run(self):
        return parse_config(self.target)

    def helper(self):
        return self.run()


def unused():
    return 42
''',
        encoding="utf-8",
    )
    (root / "pkg" / "util.py").write_text(
        '''"""Utilities."""


def unique_util_marker(value):
    """Only exists for deletion tests."""
    return value + 1
''',
        encoding="utf-8",
    )
    (root / "web" / "app.ts").write_text(
        """/** Math helpers. */
export function multiply(a: number, b: number): number {
  return a * b;
}

export class Calculator {
  /** Add two numbers. */
  add(x: number, y: number): number {
    return multiply(x, y);
  }
}

export const double = (n: number) => multiply(n, 2);

export interface Shape {
  area(): number;
}
""",
        encoding="utf-8",
    )
    (root / "web" / "legacy.js").write_text(
        """/** Greeter. */
function greet(name) {
  return format(name);
}

const shout = (name) => greet(name);
""",
        encoding="utf-8",
    )
    (root / "node_modules" / "hidden.py").write_text(
        "def should_not_exist():\n    return 1\n", encoding="utf-8"
    )
    (root / ".git" / "hidden_git.py").write_text(
        "def git_only_symbol():\n    return 1\n", encoding="utf-8"
    )
    (root / "__pycache__" / "cached.py").write_text(
        "def cached_only_symbol():\n    return 1\n", encoding="utf-8"
    )
    (root / "binary.py").write_bytes(b"def binary_only_symbol():\n    return 1\x00\n")
    return root


@pytest.fixture
def link_repo(tmp_path: Path) -> Path:
    root = tmp_path / "link_repo"
    (root / "pkg").mkdir(parents=True)
    (root / "web").mkdir()
    (root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (root / "pkg" / "auth.py").write_text(
        """def validate(value):
    return value


def auth_helper():
    return validate(1)


class AuthService:
    def validate(self):
        return 1

    def check(self):
        return self.validate()
""",
        encoding="utf-8",
    )
    (root / "pkg" / "billing.py").write_text(
        """def validate(value):
    return value + 10


def helper():
    return 1


def ghost():
    return 2


class BillingService:
    def validate(self):
        return 3
""",
        encoding="utf-8",
    )
    (root / "pkg" / "consumer.py").write_text(
        """from pkg.auth import validate as v
import pkg.auth as auth
from .auth import validate as rv


def use_auth(value):
    return v(value) + auth.validate(value) + rv(value)
""",
        encoding="utf-8",
    )
    (root / "pkg" / "billing_consumer.py").write_text(
        """from pkg.billing import validate as bv


def use_billing(value):
    return bv(value)
""",
        encoding="utf-8",
    )
    (root / "pkg" / "orphan.py").write_text(
        "def orphan_marker():\n    return 9\n", encoding="utf-8"
    )
    (root / "pkg" / "barrel").mkdir()
    (root / "pkg" / "barrel" / "__init__.py").write_text(
        "from .impl import reexported\n", encoding="utf-8"
    )
    (root / "pkg" / "barrel" / "impl.py").write_text(
        "def reexported(value):\n    return value\n", encoding="utf-8"
    )
    (root / "pkg" / "barrel_consumer.py").write_text(
        "from pkg.barrel import reexported as rr\n\n\n"
        "def use_barrel(value):\n"
        "    return rr(value)\n",
        encoding="utf-8",
    )
    (root / "pkg" / "aliases.py").write_text(
        """import pkg.auth as auth
from pkg.auth import validate as imported_validate


module_alias = auth.validate
symbol_alias = imported_validate


def call_module_alias(value):
    return module_alias(value)


def call_symbol_alias(value):
    return symbol_alias(value)


def outer_alias():
    local_check = auth.validate

    def inner(value):
        return local_check(value)

    return inner
""",
        encoding="utf-8",
    )
    (root / "pkg" / "pytest_fixtures.py").write_text(
        """def use_fixtures(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("X", raising=False)
    monkeypatch.setenv("X", "1")
    monkeypatch.setattr("obj", "a", 1)
    monkeypatch.delattr("obj", "a")
    monkeypatch.undo()
    capsys.readouterr()
    return tmp_path.exists()
""",
        encoding="utf-8",
    )
    (root / "pkg" / "external.py").write_text(
        """import json
import logging
from pathlib import Path

import psutil


logger = logging.getLogger(__name__)


def use_external(value):
    logger.info("value")
    return len(value) + json.loads(value) + psutil.cpu_count() + Path(value).exists()
""",
        encoding="utf-8",
    )
    (root / "pkg" / "loose.py").write_text(
        "def loose():\n    return orphan_marker()\n", encoding="utf-8"
    )
    (root / "pkg" / "missing.py").write_text(
        """from pkg.auth import ghost as g


def call_missing():
    return g()
""",
        encoding="utf-8",
    )
    (root / "pkg" / "precedence.py").write_text(
        """from pkg.billing import helper


def helper():
    return 2


def call_local():
    return helper()
""",
        encoding="utf-8",
    )
    (root / "web" / "math.ts").write_text(
        "export function multiply(a: number, b: number) { return a * b; }\n",
        encoding="utf-8",
    )
    (root / "web" / "other.ts").write_text(
        "export function multiply(a: number, b: number) { return a + b; }\n",
        encoding="utf-8",
    )
    (root / "web" / "use.ts").write_text(
        "import { multiply as mul } from './math';\n"
        "export function use_math(n: number) { return mul(n, 2); }\n",
        encoding="utf-8",
    )
    (root / "web" / "namespace.ts").write_text(
        "import * as math from './math';\n"
        "export function use_namespace(n: number) { return math.multiply(n, 3); }\n",
        encoding="utf-8",
    )
    (root / "web" / "barrel").mkdir()
    (root / "web" / "barrel" / "index.ts").write_text(
        "export { multiply as exportedMultiply } from '../math';\n", encoding="utf-8"
    )
    (root / "web" / "ts_barrel_user.ts").write_text(
        "import { exportedMultiply } from './barrel';\n"
        "export function use_ts_barrel(n: number) { return exportedMultiply(n, 2); }\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "index.db")


@pytest.fixture
def limits() -> ResourceLimits:
    return ResourceLimits(batch_size=2)


@pytest.fixture
def indexer(db: Database, limits: ResourceLimits) -> Indexer:
    return Indexer(db, limits)


@pytest.fixture
def indexed(indexer: Indexer, repo: Path):
    return indexer.index_repo(repo)


@pytest.fixture
def server(db: Database, limits: ResourceLimits):
    return create_server(database=db, limits=limits)


def call_tool(server: Any, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Invoke an MCP tool synchronously and return its structured payload."""
    result = asyncio.run(server.call_tool(name, arguments))
    assert result.is_error is False, result.content
    return result.structured_content


def call_tool_error(server: Any, name: str, arguments: dict[str, Any]) -> str:
    from mcp.server.mcpserver.exceptions import ToolError

    try:
        result = asyncio.run(server.call_tool(name, arguments))
    except ToolError as exc:
        return str(exc)
    assert result.is_error is True, result.content
    parts = []
    for item in result.content:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts)
