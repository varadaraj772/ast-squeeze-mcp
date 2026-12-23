"""Streaming, single-file Tree-sitter extraction.

Guarantees
----------
* At most one source file (bounded by ``max_file_bytes``) and one syntax tree
  are alive at a time.
* Extracted rows are plain dataclasses; ``tree`` and ``source`` go out of scope
  before the next file is read.
* Rows are committed in batches (default 200 files) and ``gc.collect()`` runs
  after each batch.

Only Python, TypeScript/TSX and JavaScript are parsed.  Other files are skipped.
"""

from __future__ import annotations

import builtins
import gc
import hashlib
import json
import os
import re
import subprocess
import sys
import textwrap
import time
from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Parser, Query, QueryCursor

from .db import (
    DYNAMIC_ATTRIBUTE,
    DYNAMIC_CALLBACK,
    EXACT_IMPORT,
    EXTERNAL_OR_BUILTIN,
    NAME_FALLBACK,
    SAME_CLASS_OR_FILE,
    UNRESOLVED,
    Database,
    EdgeRecord,
    FileIndex,
    ImportRecord,
    LocalBindingRecord,
    SymbolRecord,
    build_search_text,
    utc_now,
)
from .memory import (
    MemoryGuardError,
    ResourceLimits,
    available_ram_mb,
    check_available_ram,
)

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        "dist",
        "build",
        ".next",
        ".nuxt",
        ".ast-squeeze",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "coverage",
        "target",
        "vendor",
    }
)

LANGUAGE_BY_SUFFIX: dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".pyw": "python",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}

PYTHON_QUERY = """
(function_definition name: (identifier) @def.name) @def.func
(class_definition name: (identifier) @def.name) @def.class
(call function: (identifier) @call.name) @call
(call function: (attribute attribute: (identifier) @call.attr)) @call
"""

TYPESCRIPT_QUERY = """
(function_declaration name: (identifier) @def.name) @def.func
(class_declaration name: (type_identifier) @def.name) @def.class
(method_definition name: (property_identifier) @def.name) @def.method
(interface_declaration name: (type_identifier) @def.name) @def.interface
(type_alias_declaration name: (type_identifier) @def.name) @def.type
(enum_declaration name: (identifier) @def.name) @def.enum
(variable_declarator name: (identifier) @def.name value: (arrow_function)) @def.arrow
(variable_declarator name: (identifier) @def.name value: (function_expression)) @def.func_expr
(call_expression function: (identifier) @call.name) @call
(call_expression function: (member_expression property: (property_identifier) @call.prop)) @call
(new_expression constructor: (identifier) @call.name) @call
(new_expression constructor: (member_expression property: (property_identifier) @call.prop)) @call
"""

JAVASCRIPT_QUERY = """
(function_declaration name: (identifier) @def.name) @def.func
(class_declaration name: (identifier) @def.name) @def.class
(method_definition name: (property_identifier) @def.name) @def.method
(variable_declarator name: (identifier) @def.name value: (arrow_function)) @def.arrow
(variable_declarator name: (identifier) @def.name value: (function_expression)) @def.func_expr
(call_expression function: (identifier) @call.name) @call
(call_expression function: (member_expression property: (property_identifier) @call.prop)) @call
(new_expression constructor: (identifier) @call.name) @call
(new_expression constructor: (member_expression property: (property_identifier) @call.prop)) @call
"""

PYTHON_IMPORT_QUERY = """
(import_statement) @import.py
(import_from_statement) @import.py_from
"""

PYTHON_BINDING_QUERY = """
(assignment left: (identifier) @bind.alias right: (_) @bind.value) @bind
"""

SCRIPT_IMPORT_QUERY = """
(import_statement) @import.script
(export_statement) @export.script
"""

_DEF_CAPTURES: dict[str, str] = {
    "def.func": "function",
    "def.class": "class",
    "def.method": "method",
    "def.interface": "interface",
    "def.type": "type",
    "def.enum": "enum",
    "def.arrow": "function",
    "def.func_expr": "function",
}

_MAX_SIGNATURE_CHARS = 500
_MAX_DOCSTRING_CHARS = 1_000
_MAX_CALLEE_CHARS = 200
_READ_CHUNK = 256 * 1024

PYTHON_BUILTINS = frozenset(name for name in dir(builtins) if not name.startswith("_")) | frozenset(
    {"__import__"}
)
PYTHON_STDLIB = frozenset(sys.stdlib_module_names)
PYTEST_FIXTURES = frozenset(
    {
        "capfd",
        "caplog",
        "capsys",
        "monkeypatch",
        "pytestconfig",
        "recwarn",
        "request",
        "tmp_path",
        "tmp_path_factory",
    }
)
COMMON_EXTERNAL_METHODS = frozenset(
    {
        "add",
        "add_argument",
        "add_parser",
        "add_subparsers",
        "append",
        "as_posix",
        "as_uri",
        "basicConfig",
        "chdir",
        "child_by_field_name",
        "clear",
        "close",
        "commit",
        "connect",
        "copy",
        "count",
        "cursor",
        "decode",
        "digest",
        "dump",
        "dumps",
        "embed",
        "encode",
        "endswith",
        "execute",
        "executemany",
        "executescript",
        "exists",
        "extend",
        "factory",
        "fetchall",
        "fetchone",
        "find",
        "findall",
        "format",
        "format_map",
        "frombytes",
        "get",
        "getLogger",
        "glob",
        "group",
        "groups",
        "hexdigest",
        "info",
        "is_dir",
        "is_file",
        "items",
        "join",
        "keys",
        "kill",
        "list_tools",
        "loads",
        "lower",
        "lstrip",
        "match",
        "memory_info",
        "mkdir",
        "model_copy",
        "model_dump",
        "open",
        "parse",
        "parse_args",
        "pop",
        "read",
        "read_bytes",
        "read_text",
        "readline",
        "readlines",
        "readouterr",
        "relative_to",
        "remove",
        "replace",
        "resolve",
        "rglob",
        "rmdir",
        "rollback",
        "rsplit",
        "rstrip",
        "run",
        "search",
        "set_defaults",
        "setattr",
        "setdefault",
        "setenv",
        "sort",
        "split",
        "splitlines",
        "stat",
        "startswith",
        "strip",
        "sub",
        "title",
        "tobytes",
        "tolist",
        "tool",
        "unlink",
        "update",
        "upper",
        "values",
        "wait",
        "with_name",
        "with_suffix",
        "write",
        "write_bytes",
        "write_text",
        "writelines",
    }
)


def language_for_path(path: str | Path) -> str | None:
    return LANGUAGE_BY_SUFFIX.get(Path(path).suffix.lower())


@lru_cache(maxsize=8)
def _language(language: str) -> Language:
    if language == "python":
        return Language(tree_sitter_python.language())
    if language == "typescript":
        return Language(tree_sitter_typescript.language_typescript())
    if language == "tsx":
        return Language(tree_sitter_typescript.language_tsx())
    if language == "javascript":
        return Language(tree_sitter_javascript.language())
    raise ValueError(f"unsupported language: {language}")


@lru_cache(maxsize=8)
def _query(language: str) -> Query:
    source = {
        "python": PYTHON_QUERY,
        "typescript": TYPESCRIPT_QUERY,
        "tsx": TYPESCRIPT_QUERY,
        "javascript": JAVASCRIPT_QUERY,
    }[language]
    return Query(_language(language), source)


@lru_cache(maxsize=8)
def _parser(language: str) -> Parser:
    return Parser(_language(language))


@lru_cache(maxsize=8)
def _import_query(language: str) -> Query:
    source = PYTHON_IMPORT_QUERY if language == "python" else SCRIPT_IMPORT_QUERY
    return Query(_language(language), source)


@lru_cache(maxsize=1)
def _binding_query() -> Query:
    return Query(_language("python"), PYTHON_BINDING_QUERY)


def _text(source: bytes, node: Any) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8", "replace")


def _normalize(value: str, limit: int) -> str:
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit]


def _python_docstring(node: Any, source: bytes) -> str:
    body = node.child_by_field_name("body")
    if body is None or not body.named_children:
        return ""
    stmt = body.named_children[0]
    if stmt.type != "expression_statement" or not stmt.named_children:
        return ""
    string_node = stmt.named_children[0]
    if string_node.type != "string":
        return ""
    raw = _text(source, string_node).strip()
    raw = re.sub(r"^[rRbBuUfF]{1,2}(?=['\"])", "", raw)
    for quote in ('"""', "'''", '"', "'"):
        if raw.startswith(quote) and raw.endswith(quote) and len(raw) >= 2 * len(quote):
            raw = raw[len(quote) : -len(quote)]
            break
    cleaned = textwrap.dedent(raw).strip()
    return cleaned[:_MAX_DOCSTRING_CHARS]


def _leading_jsdoc(source: bytes, start_byte: int) -> str:
    window = source[max(0, start_byte - 4_096) : start_byte].decode("utf-8", "replace")
    match = re.search(r"/\*\*(.*?)\*/\s*$", window, re.DOTALL)
    if not match:
        return ""
    lines = []
    for line in match.group(1).splitlines():
        line = re.sub(r"^\s*\*\s?", "", line).rstrip()
        if line.strip():
            lines.append(line)
    return "\n".join(lines)[:_MAX_DOCSTRING_CHARS]


def _python_signature(node: Any, source: bytes, name: str) -> str:
    if node.type == "class_definition":
        bases = node.child_by_field_name("superclasses")
        return _normalize(
            f"class {name}{_text(source, bases) if bases else ''}", _MAX_SIGNATURE_CHARS
        )
    params = node.child_by_field_name("parameters")
    returns = node.child_by_field_name("return_type")
    params_text = _text(source, params) if params else "()"
    # Preserve `async def` / `def` exactly as written, without decorators.
    prefix = source[node.start_byte : (params.start_byte if params else node.end_byte)].decode(
        "utf-8", "replace"
    )
    prefix = _normalize(prefix, _MAX_SIGNATURE_CHARS)
    sig = f"{prefix}{params_text}" if prefix else f"def {name}{params_text}"
    if returns is not None:
        sig += f" -> {_text(source, returns)}"
    return _normalize(sig, _MAX_SIGNATURE_CHARS)


def _script_signature(node: Any, source: bytes, name: str) -> str:
    if node.type == "variable_declarator":
        value = node.child_by_field_name("value")
        declaration = node.parent or node
        if value is not None:
            params = value.child_by_field_name("parameters") or value.child_by_field_name(
                "parameter"
            )
            prefix = source[declaration.start_byte : value.start_byte].decode("utf-8", "replace")
            sig = prefix + (_text(source, params) if params else "()")
            returns = value.child_by_field_name("return_type")
            if returns is not None:
                sig += f": {_text(source, returns)}"
            return _normalize(sig, _MAX_SIGNATURE_CHARS)
        return _normalize(_text(source, node), _MAX_SIGNATURE_CHARS)

    if node.type in {"interface_declaration", "type_alias_declaration", "enum_declaration"}:
        text = _text(source, node)
        head = text.split("{", 1)[0] if "{" in text else text
        return _normalize(head or f"{node.type} {name}", _MAX_SIGNATURE_CHARS)

    body = node.child_by_field_name("body")
    if body is not None and body.start_byte >= node.start_byte:
        head = source[node.start_byte : body.start_byte].decode("utf-8", "replace")
        return _normalize(head, _MAX_SIGNATURE_CHARS)
    return _normalize(_text(source, node), _MAX_SIGNATURE_CHARS)


def _parse_python_imports(node: Any, source: bytes) -> list[ImportRecord]:
    line_number = node.start_point[0] + 1
    records: list[ImportRecord] = []
    if node.type == "import_statement":
        for child in node.named_children:
            if child.type == "dotted_name":
                module = _text(source, child)
                if module:
                    records.append(
                        ImportRecord(
                            module=module,
                            imported_name="",
                            alias=module.split(".", 1)[0],
                            import_type="python_import",
                            line_number=line_number,
                        )
                    )
            elif child.type == "aliased_import":
                module_node = child.child_by_field_name("name")
                alias_node = child.child_by_field_name("alias")
                if module_node is None or alias_node is None:
                    continue
                records.append(
                    ImportRecord(
                        module=_text(source, module_node),
                        imported_name="",
                        alias=_text(source, alias_node),
                        import_type="python_import",
                        line_number=line_number,
                    )
                )
        return records

    module_node = node.child_by_field_name("module_name")
    module = _text(source, module_node) if module_node is not None else ""
    for child in node.named_children:
        if module_node is not None and child.start_byte == module_node.start_byte:
            continue
        if child.type == "dotted_name":
            imported = _text(source, child)
            if imported:
                records.append(
                    ImportRecord(
                        module=module,
                        imported_name=imported,
                        alias=imported.rsplit(".", 1)[-1],
                        import_type="python_from",
                        line_number=line_number,
                    )
                )
        elif child.type == "aliased_import":
            imported_node = child.child_by_field_name("name")
            alias_node = child.child_by_field_name("alias")
            if imported_node is None or alias_node is None:
                continue
            records.append(
                ImportRecord(
                    module=module,
                    imported_name=_text(source, imported_node),
                    alias=_text(source, alias_node),
                    import_type="python_from",
                    line_number=line_number,
                )
            )
        elif child.type == "wildcard_import":
            records.append(
                ImportRecord(
                    module=module,
                    imported_name="*",
                    alias="*",
                    import_type="python_from",
                    line_number=line_number,
                )
            )
    return records


def _parse_script_imports(node: Any, source: bytes) -> list[ImportRecord]:
    source_node = node.child_by_field_name("source")
    if source_node is None:
        return []
    module = _text(source, source_node).strip().strip("'\"")
    if not module:
        return []
    line_number = node.start_point[0] + 1
    clause = next((c for c in node.named_children if c.type == "import_clause"), None)
    if clause is None:
        return []
    records: list[ImportRecord] = []
    for child in clause.named_children:
        if child.type == "identifier":
            records.append(
                ImportRecord(
                    module=module,
                    imported_name="default",
                    alias=_text(source, child),
                    import_type="ts_default",
                    line_number=line_number,
                )
            )
        elif child.type == "namespace_import":
            alias_node = next((c for c in child.named_children if c.type == "identifier"), None)
            if alias_node is not None:
                records.append(
                    ImportRecord(
                        module=module,
                        imported_name="*",
                        alias=_text(source, alias_node),
                        import_type="ts_namespace",
                        line_number=line_number,
                    )
                )
        elif child.type == "named_imports":
            for spec in child.named_children:
                if spec.type != "import_specifier":
                    continue
                name_node = spec.child_by_field_name("name")
                alias_node = spec.child_by_field_name("alias")
                if name_node is None:
                    continue
                imported = _text(source, name_node)
                records.append(
                    ImportRecord(
                        module=module,
                        imported_name=imported,
                        alias=_text(source, alias_node) if alias_node is not None else imported,
                        import_type="ts_named",
                        line_number=line_number,
                    )
                )
    return records


def _parse_script_exports(node: Any, source: bytes) -> list[ImportRecord]:
    source_node = node.child_by_field_name("source")
    if source_node is None:
        return []
    module = _text(source, source_node).strip().strip("'\"")
    if not module:
        return []
    line_number = node.start_point[0] + 1
    clause = next((c for c in node.named_children if c.type == "export_clause"), None)
    if clause is None:
        if "*" in _text(source, node):
            return [
                ImportRecord(
                    module=module,
                    imported_name="*",
                    alias="*",
                    import_type="ts_export_star",
                    line_number=line_number,
                )
            ]
        return []
    records: list[ImportRecord] = []
    for spec in clause.named_children:
        if spec.type != "export_specifier":
            continue
        name_node = spec.child_by_field_name("name")
        alias_node = spec.child_by_field_name("alias")
        if name_node is None:
            continue
        imported = _text(source, name_node)
        records.append(
            ImportRecord(
                module=module,
                imported_name=imported,
                alias=_text(source, alias_node) if alias_node is not None else imported,
                import_type="ts_export",
                line_number=line_number,
            )
        )
    return records


def _enclosing_scope(records: Sequence[SymbolRecord], node: Any) -> str:
    best: SymbolRecord | None = None
    for record in records:
        if (
            record.start_byte <= node.start_byte
            and record.end_byte >= node.end_byte
            and (
                best is None
                or (record.end_byte - record.start_byte) < (best.end_byte - best.start_byte)
            )
        ):
            best = record
    return best.qualified_name if best is not None else ""


@dataclass(slots=True)
class ExtractResult:
    symbols: list[SymbolRecord] = field(default_factory=list)
    edges: list[EdgeRecord] = field(default_factory=list)
    imports: list[ImportRecord] = field(default_factory=list)
    bindings: list[LocalBindingRecord] = field(default_factory=list)
    truncated: bool = False


_IDENTIFIER_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,63}")
_PY_COMMENT_RE = re.compile(r"#[^\n]*")
_SCRIPT_COMMENT_RE = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_STRING_LITERAL_RE = re.compile(
    r'"""(?:\\.|[^\\])*?"""|\'\'\'(?:\\.|[^\\])*?\'\'\'|'
    r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`',
    re.S,
)
MAX_CONTEXT_CHARS = 1_600


def _symbol_context(source: bytes, start_byte: int, end_byte: int, language: str) -> str:
    """Collect bounded comments and string text from a symbol body for FTS.

    Issue and feature requests often mention error text, labels, or notes that
    live in comments and literals rather than in the symbol name or docstring.
    Code identifiers are deliberately excluded so symbol search does not start
    matching every caller of a deleted or renamed symbol.
    """
    raw = source[start_byte:end_byte].decode("utf-8", "replace")
    comment_re = _PY_COMMENT_RE if language == "python" else _SCRIPT_COMMENT_RE
    prefix = source[max(0, start_byte - 512) : start_byte].decode("utf-8", "replace")
    leading: list[str] = []
    tail_start = len(prefix)
    for match in reversed(list(comment_re.finditer(prefix))):
        if prefix[match.end() : tail_start].strip():
            break
        leading.append(match.group(0))
        tail_start = match.start()
    leading.reverse()
    comments = leading + comment_re.findall(raw)
    strings = " ".join(_STRING_LITERAL_RE.findall(raw))
    candidates = comments + _IDENTIFIER_TOKEN_RE.findall(strings)
    seen: set[str] = set()
    parts: list[str] = []
    total = 0
    for candidate in candidates:
        cleaned = " ".join(candidate.split())
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        if total + len(cleaned) + 1 > MAX_CONTEXT_CHARS:
            break
        parts.append(cleaned)
        total += len(cleaned) + 1
    return " ".join(parts)


def extract_symbols(
    source: bytes,
    language: str,
    *,
    max_symbols: int = 5_000,
    max_edges: int = 20_000,
) -> ExtractResult:
    """Parse ``source`` and return plain records.  The tree is discarded here."""
    result = ExtractResult()
    parser = _parser(language)
    tree = parser.parse(source)
    matches: list[Any] = []
    try:
        matches = QueryCursor(_query(language)).matches(tree.root_node)
        definitions: list[tuple[Any, Any, str]] = []
        calls: list[tuple[Any, str]] = []

        for _pattern_index, captures in matches:
            definition_node = None
            definition_kind = None
            for capture_name, kind in _DEF_CAPTURES.items():
                nodes = captures.get(capture_name)
                if nodes:
                    definition_node = nodes[0]
                    definition_kind = kind
                    break
            if definition_node is not None and definition_kind is not None:
                names = captures.get("def.name")
                if names:
                    definitions.append((definition_node, names[0], definition_kind))
                continue

            call_nodes = captures.get("call")
            if call_nodes:
                call_node = call_nodes[0]
                if call_node.type == "new_expression":
                    callee = call_node.child_by_field_name("constructor")
                    edge_type = "constructor"
                else:
                    callee = call_node.child_by_field_name("function")
                    edge_type = "call"
                if callee is not None:
                    calls.append((call_node, edge_type))

        definitions.sort(key=lambda item: (item[0].start_byte, -item[0].end_byte))
        records: list[SymbolRecord] = []
        stack: list[tuple[SymbolRecord, Any]] = []

        for node, name_node, kind in definitions:
            if len(records) >= max_symbols:
                result.truncated = True
                break
            name = _text(source, name_node)
            if not name:
                continue

            span = node
            if node.type in {"function_definition", "class_definition"}:
                parent = node.parent
                if parent is not None and parent.type == "decorated_definition":
                    span = parent
            elif language != "python":
                parent = node.parent
                if node.type == "variable_declarator" and parent is not None:
                    span = parent
                    parent = parent.parent
                if parent is not None and parent.type == "export_statement":
                    span = parent

            while stack and span.start_byte >= stack[-1][1].end_byte:
                stack.pop()
            parent_record = stack[-1][0] if stack else None
            qualified = f"{parent_record.qualified_name}.{name}" if parent_record else name
            effective_kind = kind
            if (
                kind == "function"
                and parent_record
                and parent_record.kind in {"class", "interface"}
            ):
                effective_kind = "method"
            enclosing_class = next(
                (
                    record.qualified_name
                    for record, _span in reversed(stack)
                    if record.kind in {"class", "interface", "enum"}
                ),
                "",
            )

            if language == "python":
                signature = _python_signature(node, source, name)
                docstring = _python_docstring(node, source)
            else:
                signature = _script_signature(node, source, name)
                doc_start = span.start_byte
                docstring = _leading_jsdoc(source, doc_start)

            record = SymbolRecord(
                temp_id=len(records),
                name=name,
                qualified_name=qualified,
                kind=effective_kind,
                start_line=span.start_point[0] + 1,
                end_line=span.end_point[0] + 1,
                start_byte=span.start_byte,
                end_byte=span.end_byte,
                signature=signature,
                docstring=docstring,
                search_text=build_search_text(
                    name,
                    qualified,
                    signature,
                    docstring,
                    _symbol_context(source, span.start_byte, span.end_byte, language),
                ),
                enclosing_class=enclosing_class,
            )
            records.append(record)
            stack.append((record, span))

        # Attach calls to their innermost enclosing definition in one pass.
        definitions_sorted = sorted(records, key=lambda r: (r.start_byte, -r.end_byte))
        calls.sort(key=lambda item: item[0].start_byte)
        def_index = 0
        active: list[SymbolRecord] = []
        for call_node, edge_type in calls:
            if len(result.edges) >= max_edges:
                result.truncated = True
                break
            while def_index < len(definitions_sorted) and (
                definitions_sorted[def_index].start_byte <= call_node.start_byte
            ):
                candidate = definitions_sorted[def_index]
                while active and candidate.start_byte >= active[-1].end_byte:
                    active.pop()
                active.append(candidate)
                def_index += 1
            while active and call_node.start_byte >= active[-1].end_byte:
                active.pop()
            if not active:
                continue
            callee = (
                call_node.child_by_field_name("constructor")
                if edge_type == "constructor"
                else call_node.child_by_field_name("function")
            )
            if callee is None:
                continue
            callee_name = _normalize(_text(source, callee), _MAX_CALLEE_CHARS)
            if not callee_name:
                continue
            result.edges.append(
                EdgeRecord(
                    caller_temp_id=active[-1].temp_id,
                    callee_name=callee_name,
                    edge_type=edge_type,
                    line_number=call_node.start_point[0] + 1,
                    receiver_chain=callee_name,
                    enclosing_class=active[-1].enclosing_class,
                )
            )

        import_captures = QueryCursor(_import_query(language)).captures(tree.root_node)
        for capture_name, nodes in import_captures.items():
            for import_node in nodes:
                if language == "python":
                    if capture_name.startswith("import."):
                        result.imports.extend(_parse_python_imports(import_node, source))
                elif capture_name.startswith("import."):
                    result.imports.extend(_parse_script_imports(import_node, source))
                elif capture_name.startswith("export."):
                    result.imports.extend(_parse_script_exports(import_node, source))

        result.symbols = records
        if language == "python":
            for _pattern, captures in QueryCursor(_binding_query()).matches(tree.root_node):
                alias_nodes = captures.get("bind.alias")
                value_nodes = captures.get("bind.value")
                bind_nodes = captures.get("bind")
                if not alias_nodes or not value_nodes or not bind_nodes:
                    continue
                alias = _text(source, alias_nodes[0])
                expression = _text(source, value_nodes[0])
                if not alias or not expression:
                    continue
                bind_node = bind_nodes[0]
                result.bindings.append(
                    LocalBindingRecord(
                        alias=alias,
                        expression=expression,
                        scope=_enclosing_scope(records, bind_node),
                        line_number=bind_node.start_point[0] + 1,
                    )
                )
                if len(result.bindings) >= 2_000:
                    break
        return result
    finally:
        # Drop tree/node references before the caller reads the next file.
        tree = None
        del matches
        gc.collect(0)


MAX_FILE_SEARCH_CHARS = 16_000


def _file_search_content(source: bytes) -> tuple[str, int, bool]:
    """Return a bounded, UTF-8 source excerpt for file-level FTS search."""
    text = source.decode("utf-8", "replace").replace("\x00", "")
    total_chars = len(text)
    return (
        text[:MAX_FILE_SEARCH_CHARS],
        total_chars,
        total_chars > MAX_FILE_SEARCH_CHARS,
    )


def _hash_file(path: Path, max_bytes: int) -> tuple[str | None, int, float, str | None]:
    """Stream-hash a file, detect binary data, and enforce the size cap.

    Returns ``(sha256, size, mtime, skip_reason)``.  Raw bytes are not retained.
    """
    try:
        stat = path.stat()
    except OSError as exc:
        return None, 0, 0.0, f"stat error: {exc}"
    if stat.st_size > max_bytes:
        return None, stat.st_size, stat.st_mtime, "too_large"
    if stat.st_size == 0:
        return hashlib.sha256(b"").hexdigest(), 0, stat.st_mtime, None

    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(_READ_CHUNK)
                if not chunk:
                    break
                if b"\x00" in chunk:
                    return None, stat.st_size, stat.st_mtime, "binary"
                digest.update(chunk)
    except OSError as exc:
        return None, stat.st_size, stat.st_mtime, f"read error: {exc}"
    return digest.hexdigest(), stat.st_size, stat.st_mtime, None


def iter_source_files(repo_root: Path) -> Iterator[Path]:
    """Deterministically walk a repository, pruning ignored directories."""
    for dirpath, dirnames, filenames in os.walk(repo_root, topdown=True, followlinks=False):
        dirnames[:] = sorted(
            name
            for name in dirnames
            if name not in IGNORED_DIRS and not name.startswith(".ast-squeeze")
        )
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            path = Path(dirpath) / filename
            if language_for_path(path) is None:
                continue
            yield path


@dataclass(frozen=True, slots=True)
class _Sym:
    id: int
    name: str
    qualified_name: str
    kind: str
    file_path: str
    enclosing_class: str
    signature: str = ""


@dataclass(frozen=True, slots=True)
class _ImportTarget:
    import_id: int
    alias: str
    imported_name: str
    import_type: str
    module: str
    target_path: str | None
    submodule_path: str | None
    missing_internal: bool = False


@dataclass(slots=True)
class LinkStats:
    same_class_or_file: int = 0
    exact_import: int = 0
    name_fallback: int = 0
    dynamic_callback: int = 0
    dynamic_attribute: int = 0
    external_or_builtin: int = 0
    unresolved: int = 0

    @property
    def total(self) -> int:
        return (
            self.same_class_or_file
            + self.exact_import
            + self.name_fallback
            + self.dynamic_callback
            + self.dynamic_attribute
            + self.external_or_builtin
            + self.unresolved
        )

    def as_dict(self) -> dict[str, int]:
        return {
            SAME_CLASS_OR_FILE: self.same_class_or_file,
            EXACT_IMPORT: self.exact_import,
            NAME_FALLBACK: self.name_fallback,
            DYNAMIC_CALLBACK: self.dynamic_callback,
            DYNAMIC_ATTRIBUTE: self.dynamic_attribute,
            EXTERNAL_OR_BUILTIN: self.external_or_builtin,
            UNRESOLVED: self.unresolved,
        }


@dataclass(slots=True)
class DirtyScan:
    root: str
    new: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    scanned: int = 0
    elapsed_ms: float = 0.0

    @property
    def changed(self) -> list[str]:
        return [*self.new, *self.modified]

    @property
    def is_dirty(self) -> bool:
        return bool(self.new or self.modified or self.deleted)


def _python_module_name(root: Path, path: str | Path) -> str:
    try:
        relative = Path(path).resolve().relative_to(root)
    except ValueError:
        return ""
    parts = list(relative.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _absolute_python_module(root: Path, file_path: str, module: str) -> str:
    if not module.startswith("."):
        return module
    dots = len(module) - len(module.lstrip("."))
    tail = module[dots:]
    current = _python_module_name(root, file_path)
    parts = current.split(".") if current else []
    if not Path(file_path).name.startswith("__init__."):
        parts = parts[:-1]
    up = max(0, dots - 1)
    if up:
        parts = parts[: max(0, len(parts) - up)]
    if tail:
        parts.extend(tail.split("."))
    return ".".join(part for part in parts if part)


def _resolve_script_target(file_path: str, module: str, file_set: set[str]) -> str | None:
    if not module.startswith((".", "/")):
        return None
    base = (Path(file_path).parent / module).resolve()
    candidates: list[Path] = []
    if base.suffix:
        candidates.append(base)
    else:
        for extension in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            candidates.append(base.with_suffix(extension))
        for extension in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"):
            candidates.append(base / f"index{extension}")
    for candidate in candidates:
        candidate_str = str(candidate)
        if candidate_str in file_set:
            return candidate_str
    return None


def _chain_parts(chain: str) -> list[str]:
    normalized = chain.replace("?.", ".")
    kept: list[str] = []
    depth = 0
    for char in normalized:
        if char == "(":
            depth += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            continue
        if depth == 0:
            kept.append(char)
    normalized = "".join(kept).strip().strip(".")
    return [part for part in normalized.split(".") if part]


def _choose_symbol(candidates: Sequence[_Sym], receiver_parts: Sequence[str]) -> _Sym:
    narrowed = list(candidates)
    if len(receiver_parts) >= 2:
        class_hint = receiver_parts[-2]
        class_matches = [
            candidate
            for candidate in narrowed
            if candidate.enclosing_class
            and (
                candidate.enclosing_class == class_hint
                or candidate.enclosing_class.rsplit(".", 1)[-1] == class_hint
            )
        ]
        if class_matches:
            narrowed = class_matches
    top_level = [candidate for candidate in narrowed if not candidate.enclosing_class]
    if top_level:
        narrowed = top_level
    return min(narrowed, key=lambda c: (len(c.qualified_name), c.qualified_name, c.id))


def _resolve_same_scope(
    caller: _Sym,
    parts: Sequence[str],
    symbols_by_file: dict[str, list[_Sym]],
    by_file_name: dict[str, dict[str, list[_Sym]]],
) -> _Sym | None:
    if not parts:
        return None
    name = parts[-1]
    file_symbols = symbols_by_file.get(caller.file_path, [])
    candidates = by_file_name.get(caller.file_path, {}).get(name, [])
    if not candidates:
        return None

    receiver = parts[0]
    if receiver in {"self", "this", "cls", "super"} and len(parts) <= 2:
        if caller.enclosing_class:
            in_class = [
                candidate
                for candidate in candidates
                if candidate.enclosing_class == caller.enclosing_class
            ]
            if in_class:
                return _choose_symbol(in_class, parts)
        return None

    if len(parts) == 1:
        top_level = [candidate for candidate in candidates if not candidate.enclosing_class]
        if top_level:
            return _choose_symbol(top_level, parts)
        if caller.enclosing_class:
            in_class = [
                candidate
                for candidate in candidates
                if candidate.enclosing_class == caller.enclosing_class
            ]
            if in_class:
                return _choose_symbol(in_class, parts)
        return _choose_symbol(candidates, parts)

    class_symbols = [
        symbol
        for symbol in file_symbols
        if symbol.name == receiver and symbol.kind in {"class", "interface", "enum"}
    ]
    for class_symbol in class_symbols:
        in_class = [
            candidate
            for candidate in candidates
            if candidate.enclosing_class == class_symbol.qualified_name
        ]
        if in_class:
            return _choose_symbol(in_class, parts)
    if caller.enclosing_class and receiver == caller.enclosing_class.rsplit(".", 1)[-1]:
        in_class = [
            candidate
            for candidate in candidates
            if candidate.enclosing_class == caller.enclosing_class
        ]
        if in_class:
            return _choose_symbol(in_class, parts)
    return None


def _lookup_exported_symbol(
    target: str,
    wanted: str,
    parts: Sequence[str],
    by_file_name: dict[str, dict[str, list[_Sym]]],
    symbols_by_file: dict[str, list[_Sym]],
    resolved_imports_by_file: dict[str, list[_ImportTarget]],
    seen: frozenset[tuple[str, str]] = frozenset(),
    depth: int = 0,
) -> _Sym | None:
    """Follow Python and TS barrel re-exports to a concrete symbol."""
    key = (target, wanted)
    if depth > 8 or key in seen:
        return None
    candidates = by_file_name.get(target, {}).get(wanted, [])
    if candidates:
        return _choose_symbol(candidates, parts)

    for imp in resolved_imports_by_file.get(target, []):
        if imp.import_type not in {"python_from", "ts_export", "ts_export_star"}:
            continue
        if imp.imported_name == "*":
            export_name = wanted
        elif imp.alias == wanted:
            export_name = imp.imported_name
        else:
            continue
        if export_name in {"", "*", "default"}:
            export_name = wanted
        targets: list[str] = []
        if imp.submodule_path:
            targets.append(imp.submodule_path)
        if imp.target_path:
            targets.append(imp.target_path)
        for next_target in dict.fromkeys(targets):
            found = _lookup_exported_symbol(
                next_target,
                export_name,
                parts,
                by_file_name,
                symbols_by_file,
                resolved_imports_by_file,
                seen | {key},
                depth + 1,
            )
            if found is not None:
                return found
    return None


def _resolve_exact_import(
    caller: _Sym,
    parts: Sequence[str],
    imports: Sequence[_ImportTarget],
    by_file_name: dict[str, dict[str, list[_Sym]]],
    symbols_by_file: dict[str, list[_Sym]],
    resolved_imports_by_file: dict[str, list[_ImportTarget]],
) -> tuple[_Sym | None, bool]:
    """Return (symbol, import_was_known). Known imports never fall back by name."""
    if not parts:
        return None, False
    alias = parts[0]
    matching = [
        imp
        for imp in imports
        if imp.alias == alias and imp.import_type not in {"ts_export", "ts_export_star"}
    ]
    if matching:
        imp = max(matching, key=lambda item: item.import_id)
        targets: list[str] = []
        if imp.import_type == "python_from" and imp.submodule_path and len(parts) > 1:
            targets.append(imp.submodule_path)
        if imp.target_path:
            targets.append(imp.target_path)
        if not targets and imp.submodule_path:
            targets.append(imp.submodule_path)
        if not targets:
            return None, True

        if len(parts) == 1 and imp.imported_name not in {"", "*", "default"}:
            wanted = imp.imported_name
        else:
            wanted = parts[-1]
        for target in dict.fromkeys(targets):
            candidates = by_file_name.get(target, {}).get(wanted, [])
            if candidates:
                return _choose_symbol(candidates, parts), True
            exported = _lookup_exported_symbol(
                target,
                wanted,
                parts,
                by_file_name,
                symbols_by_file,
                resolved_imports_by_file,
            )
            if exported is not None:
                return exported, True
        if len(parts) == 1 and imp.imported_name == "default":
            for target in dict.fromkeys(targets):
                top = [
                    symbol
                    for symbol in symbols_by_file.get(target, [])
                    if not symbol.enclosing_class
                    and symbol.kind in {"class", "function", "interface", "enum"}
                ]
                if len(top) == 1:
                    return top[0], True
        return None, True

    wildcard = [
        imp
        for imp in imports
        if imp.imported_name == "*"
        and imp.import_type not in {"ts_export_star"}
        and (imp.target_path or imp.submodule_path)
    ]
    wildcard_hits: list[_Sym] = []
    for imp in wildcard:
        for target in dict.fromkeys(path for path in (imp.submodule_path, imp.target_path) if path):
            direct = by_file_name.get(target, {}).get(parts[-1], [])
            wildcard_hits.extend(direct)
            if not direct:
                exported = _lookup_exported_symbol(
                    target,
                    parts[-1],
                    parts,
                    by_file_name,
                    symbols_by_file,
                    resolved_imports_by_file,
                )
                if exported is not None:
                    wildcard_hits.append(exported)
    if len(wildcard_hits) == 1:
        return wildcard_hits[0], True
    return None, False


def _classify_external_or_builtin(
    parts: Sequence[str], imports: Sequence[_ImportTarget], raw_chain: str = ""
) -> bool:
    if not parts:
        return False
    alias = parts[0]
    matching = [
        imp
        for imp in imports
        if imp.alias == alias and imp.import_type not in {"ts_export", "ts_export_star"}
    ]
    if matching:
        imp = max(matching, key=lambda item: item.import_id)
        if imp.missing_internal:
            return False
        if imp.target_path is not None or imp.submodule_path is not None:
            return False
        return not imp.module.startswith(".")

    first = parts[0]
    if first in PYTEST_FIXTURES:
        return True
    if first not in {"self", "this", "cls", "super"}:
        if first in PYTHON_BUILTINS or first in PYTHON_STDLIB:
            return True
        if first in {"logger", "console"} or "logger" in parts[:-1] or "console" in parts[:-1]:
            return True
    if len(parts) > 1 and parts[-1] in COMMON_EXTERNAL_METHODS:
        return True
    return (
        len(parts) == 1
        and parts[-1] in COMMON_EXTERNAL_METHODS
        and ("." in raw_chain or "(" in raw_chain)
    )


def _scope_chain(qualified_name: str) -> list[str]:
    parts = qualified_name.split(".") if qualified_name else []
    scopes = [".".join(parts[:index]) for index in range(len(parts), 0, -1)]
    scopes.append("")
    return scopes


def _signature_param_names(signature: str) -> frozenset[str]:
    start = signature.find("(")
    if start < 0:
        return frozenset()
    depth = 0
    end = -1
    for index in range(start, len(signature)):
        char = signature[index]
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                end = index
                break
    if end < 0:
        return frozenset()
    body = signature[start + 1 : end]
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    for char in body:
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    names: set[str] = set()
    for part in parts:
        candidate = part.strip().lstrip("*")
        if not candidate:
            continue
        name = re.split(r"[:=]", candidate, maxsplit=1)[0].strip()
        if re.fullmatch(r"[A-Za-z_]\w*", name):
            names.add(name)
    return frozenset(names)


DYNAMIC_RECEIVERS = frozenset(
    {"args", "cls", "config", "context", "ctx", "kwargs", "options", "params", "this"}
)


def _resolve_local_alias(
    caller: _Sym,
    parts: Sequence[str],
    bindings: dict[str, dict[str, dict[str, str]]],
    imports: Sequence[_ImportTarget],
    by_file_name: dict[str, dict[str, list[_Sym]]],
    symbols_by_file: dict[str, list[_Sym]],
    resolved_imports_by_file: dict[str, list[_ImportTarget]],
) -> tuple[_Sym | None, str]:
    """Resolve simple local aliases. Status is resolved, external, dynamic_*, unresolved, none."""
    if len(parts) != 1:
        return None, "none"
    file_bindings = bindings.get(caller.file_path, {})
    expression: str | None = None
    for scope in _scope_chain(caller.qualified_name):
        expression = file_bindings.get(scope, {}).get(parts[0])
        if expression is not None:
            break
    if expression is None:
        return None, "none"
    if "(" in expression:
        return None, "dynamic_attribute" if "getattr(" in expression else "dynamic_callback"
    expression_parts = _chain_parts(expression)
    if not expression_parts:
        return None, "dynamic_callback"
    target, import_known = _resolve_exact_import(
        caller,
        expression_parts,
        imports,
        by_file_name,
        symbols_by_file,
        resolved_imports_by_file,
    )
    if target is not None:
        return target, "resolved"
    if _classify_external_or_builtin(expression_parts, imports, expression):
        return None, "external"
    if import_known:
        return None, "unresolved"
    return None, "dynamic_callback"


def _resolve_name_fallback(parts: Sequence[str], by_name: dict[str, list[_Sym]]) -> _Sym | None:
    if not parts:
        return None
    candidates = by_name.get(parts[-1], [])
    if not candidates:
        return None
    if len(parts) > 1:
        receiver = parts[0]
        class_matches = [
            candidate
            for candidate in candidates
            if candidate.enclosing_class
            and candidate.enclosing_class.rsplit(".", 1)[-1] == receiver
        ]
        if class_matches:
            candidates = class_matches
    return _choose_symbol(candidates, parts)


def link_edges(
    database: Database, root: str | Path, *, focus_paths: set[str] | None = None
) -> LinkStats:
    """Resolve edges under ``root``. ``focus_paths`` limits updates for incremental sync."""
    root_path = Path(root).expanduser().resolve()
    files = database.files_for_root(str(root_path))
    symbols = [
        _Sym(
            id=int(row["id"]),
            name=str(row["name"]),
            qualified_name=str(row["qualified_name"]),
            kind=str(row["kind"]),
            file_path=str(row["file_path"]),
            enclosing_class=str(row["enclosing_class"] or ""),
            signature=str(row["signature"] or ""),
        )
        for row in database.symbols_for_root(str(root_path))
    ]
    imports = database.imports_for_root(str(root_path))

    by_id = {symbol.id: symbol for symbol in symbols}
    params_by_id = {symbol.id: _signature_param_names(symbol.signature) for symbol in symbols}
    by_name: dict[str, list[_Sym]] = defaultdict(list)
    symbols_by_file: dict[str, list[_Sym]] = defaultdict(list)
    by_file_name: dict[str, dict[str, list[_Sym]]] = defaultdict(lambda: defaultdict(list))
    module_to_path: dict[str, str] = {}
    file_set: set[str] = set()

    for symbol in symbols:
        by_name[symbol.name].append(symbol)
        symbols_by_file[symbol.file_path].append(symbol)
        by_file_name[symbol.file_path][symbol.name].append(symbol)

    for row in files:
        path = str(row["path"])
        file_set.add(path)
        if row["language"] == "python":
            module = _python_module_name(root_path, path)
            names = [module]
            parts = module.split(".") if module else []
            if len(parts) > 1 and parts[0] in {"src", "lib"}:
                names.append(".".join(parts[1:]))
            for name in names:
                if not name:
                    continue
                if name not in module_to_path or path.endswith("__init__.py"):
                    module_to_path[name] = path

    imports_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in imports:
        imports_by_file[str(row["file_path"])].append(row)

    bindings_by_file: dict[str, dict[str, dict[str, str]]] = defaultdict(lambda: defaultdict(dict))
    for row in database.bindings_for_root(str(root_path)):
        bindings_by_file[str(row["file_path"])][str(row["scope"])][str(row["alias"])] = str(
            row["expression"]
        )

    stats = LinkStats()
    edge_updates: list[tuple[int, int | None, str]] = []
    import_updates: list[tuple[str | None, int, int]] = []
    resolved_imports_by_file: dict[str, list[_ImportTarget]] = {}
    root_prefix = str(root_path) + os.sep
    for file_row in files:
        file_path = str(file_row["path"])
        resolved_imports: list[_ImportTarget] = []
        for row in imports_by_file.get(file_path, []):
            module = str(row["module"])
            imported = str(row["imported_name"])
            import_type = str(row["import_type"])
            previous_target = str(row["target_path"]) if row["target_path"] else ""
            was_missing = bool(row["missing_internal"])
            target_path: str | None = None
            submodule_path: str | None = None
            if file_row["language"] == "python":
                absolute = _absolute_python_module(root_path, file_path, module)
                if import_type == "python_from":
                    target_path = module_to_path.get(absolute)
                    if imported not in {"", "*"}:
                        submodule_path = module_to_path.get(
                            f"{absolute}.{imported}" if absolute else imported
                        )
                else:
                    target_path = module_to_path.get(absolute)
            else:
                target_path = _resolve_script_target(file_path, module, file_set)

            internal_missing = False
            if (
                target_path is None
                and submodule_path is None
                and (
                    was_missing
                    or (
                        previous_target
                        and previous_target.startswith(root_prefix)
                        and previous_target not in file_set
                    )
                    or module.startswith(".")
                    or module.startswith("/")
                )
            ):
                internal_missing = True

            resolved_imports.append(
                _ImportTarget(
                    import_id=int(row["id"]),
                    alias=str(row["alias"]),
                    imported_name=imported,
                    import_type=import_type,
                    module=module,
                    target_path=target_path,
                    submodule_path=submodule_path,
                    missing_internal=internal_missing,
                )
            )
            stored_target = target_path or submodule_path
            if stored_target is None and internal_missing:
                stored_target = previous_target or None
            import_updates.append((stored_target, 1 if internal_missing else 0, int(row["id"])))
        resolved_imports_by_file[file_path] = resolved_imports

    for file_row in files:
        file_path = str(file_row["path"])
        resolved_imports = resolved_imports_by_file.get(file_path, [])
        if focus_paths is not None and file_path not in focus_paths:
            continue
        for edge in database.edges_for_file(file_path):
            caller = by_id.get(int(edge["caller_id"]))
            if caller is None:
                continue
            parts = _chain_parts(str(edge["receiver_chain"] or edge["callee_name"]))
            same_scope = _resolve_same_scope(caller, parts, symbols_by_file, by_file_name)
            if same_scope is not None:
                edge_updates.append((int(edge["id"]), same_scope.id, SAME_CLASS_OR_FILE))
                stats.same_class_or_file += 1
                continue
            exact, import_known = _resolve_exact_import(
                caller,
                parts,
                resolved_imports,
                by_file_name,
                symbols_by_file,
                resolved_imports_by_file,
            )
            if exact is not None:
                edge_updates.append((int(edge["id"]), exact.id, EXACT_IMPORT))
                stats.exact_import += 1
                continue
            if len(parts) == 1 and parts[0] in params_by_id.get(caller.id, frozenset()):
                edge_updates.append((int(edge["id"]), None, DYNAMIC_CALLBACK))
                stats.dynamic_callback += 1
                continue
            alias_target, alias_status = _resolve_local_alias(
                caller,
                parts,
                bindings_by_file,
                resolved_imports,
                by_file_name,
                symbols_by_file,
                resolved_imports_by_file,
            )
            if alias_target is not None:
                edge_updates.append((int(edge["id"]), alias_target.id, EXACT_IMPORT))
                stats.exact_import += 1
                continue
            if alias_status == "external":
                edge_updates.append((int(edge["id"]), None, EXTERNAL_OR_BUILTIN))
                stats.external_or_builtin += 1
                continue
            if alias_status == "dynamic_attribute":
                edge_updates.append((int(edge["id"]), None, DYNAMIC_ATTRIBUTE))
                stats.dynamic_attribute += 1
                continue
            if alias_status == "dynamic_callback":
                edge_updates.append((int(edge["id"]), None, DYNAMIC_CALLBACK))
                stats.dynamic_callback += 1
                continue
            if alias_status == "unresolved":
                edge_updates.append((int(edge["id"]), None, UNRESOLVED))
                stats.unresolved += 1
                continue
            if _classify_external_or_builtin(
                parts, resolved_imports, str(edge["receiver_chain"] or edge["callee_name"])
            ):
                edge_updates.append((int(edge["id"]), None, EXTERNAL_OR_BUILTIN))
                stats.external_or_builtin += 1
                continue
            if import_known:
                edge_updates.append((int(edge["id"]), None, UNRESOLVED))
                stats.unresolved += 1
                continue
            if len(parts) > 1 and parts[0] in DYNAMIC_RECEIVERS:
                edge_updates.append((int(edge["id"]), None, DYNAMIC_ATTRIBUTE))
                stats.dynamic_attribute += 1
                continue
            fallback = _resolve_name_fallback(parts, by_name)
            if fallback is not None:
                edge_updates.append((int(edge["id"]), fallback.id, NAME_FALLBACK))
                stats.name_fallback += 1
            else:
                edge_updates.append((int(edge["id"]), None, UNRESOLVED))
                stats.unresolved += 1

        if len(edge_updates) >= 2_000:
            database.update_link_results(edge_updates)
            edge_updates.clear()

    if edge_updates:
        database.update_link_results(edge_updates)
    if import_updates:
        database.update_import_targets(import_updates)
    return stats


def git_head_for(root: str | Path) -> str | None:
    """Read the current short HEAD. Never initializes or mutates a repository."""
    try:
        completed = subprocess.run(
            ["git", "-C", str(Path(root).resolve()), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    value = completed.stdout.strip()
    return value or None


@dataclass(slots=True)
class IndexResult:
    repo_root: str
    files_scanned: int = 0
    files_indexed: int = 0
    files_unchanged: int = 0
    files_deleted: int = 0
    files_skipped_large: int = 0
    files_skipped_binary: int = 0
    files_skipped_empty: int = 0
    files_failed: int = 0
    symbols_indexed: int = 0
    edges_indexed: int = 0
    batches_committed: int = 0
    elapsed_sec: float = 0.0
    available_ram_mb: int = 0
    reused: bool = False
    aborted: bool = False
    abort_reason: str | None = None
    git_head: str | None = None
    resolution_counts: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        data = {
            "repo_root": self.repo_root,
            "files_scanned": self.files_scanned,
            "files_indexed": self.files_indexed,
            "files_unchanged": self.files_unchanged,
            "files_deleted": self.files_deleted,
            "files_skipped_large": self.files_skipped_large,
            "files_skipped_binary": self.files_skipped_binary,
            "files_skipped_empty": self.files_skipped_empty,
            "files_failed": self.files_failed,
            "symbols_indexed": self.symbols_indexed,
            "edges_indexed": self.edges_indexed,
            "batches_committed": self.batches_committed,
            "elapsed_sec": round(self.elapsed_sec, 3),
            "available_ram_mb": self.available_ram_mb,
            "reused": self.reused,
            "aborted": self.aborted,
            "abort_reason": self.abort_reason,
            "git_head": self.git_head,
            "resolution_counts": self.resolution_counts,
            "errors": self.errors[:20],
        }
        return data


class Indexer:
    """Incremental indexer.  One instance may be reused; state lives in SQLite."""

    def __init__(
        self,
        database: Database | None = None,
        limits: ResourceLimits | None = None,
    ) -> None:
        self.db = database or Database()
        self.limits = limits or ResourceLimits()

    def index_repo(
        self,
        repo_path: str | Path = ".",
        *,
        force: bool = False,
        selected_paths: Sequence[str | Path] | None = None,
        deleted_paths: Sequence[str] | None = None,
    ) -> IndexResult:
        root = Path(repo_path).expanduser().resolve()
        if not root.is_dir():
            raise NotADirectoryError(f"Not a directory: {root}")

        # Pre-flight; raises MemoryGuardError if the machine is already under floor.
        check_available_ram(self.limits.min_free_ram_mb)

        # Fast no-op for an already-complete index whose workspace manifest matches.
        # Missing/incomplete status metadata always falls through to a real scan.
        status_key = f"index_status:{root}"
        if (
            not force
            and selected_paths is None
            and deleted_paths is None
            and self.db.get_metadata(status_key) == "complete"
        ):
            started = time.monotonic()
            scan = self.fast_changes(root)
            if not scan.is_dirty:
                manifest = self.db.file_manifest(str(root))
                result = IndexResult(
                    repo_root=str(root),
                    files_scanned=scan.scanned,
                    files_unchanged=len(manifest),
                    elapsed_sec=time.monotonic() - started,
                    available_ram_mb=available_ram_mb(),
                    reused=True,
                    git_head=git_head_for(root),
                    resolution_counts=self.db.resolution_counts(str(root)),
                )
                self.db.register_root(
                    str(root),
                    git_head=result.git_head,
                    indexed_at=self.db.get_metadata(f"indexed_at:{root}") or utc_now(),
                )
                return result

        result = IndexResult(repo_root=str(root), available_ram_mb=available_ram_mb())
        started = time.monotonic()
        batch: list[FileIndex] = []
        pending_symbols = 0
        pending_edges = 0
        completed = False
        explicit_scope = selected_paths is not None
        skipped_manifest = self._skipped_manifest(str(root)) if explicit_scope else {}
        candidates: Iterator[Path] | list[Path]
        if selected_paths is None:
            candidates = iter_source_files(root)
        else:
            candidates = [Path(path) for path in selected_paths]

        with self.db.connect(write=True) as conn:
            self.db.create_seen_table(conn)
            try:
                for path in candidates:
                    result.files_scanned += 1
                    key = str(path.resolve())

                    if result.files_scanned % 64 == 0:
                        try:
                            check_available_ram(self.limits.min_free_ram_mb)
                        except MemoryGuardError as exc:
                            self._flush(conn, batch, result)
                            result.aborted = True
                            result.abort_reason = str(exc)
                            break

                    language = language_for_path(path)
                    if language is None:
                        continue

                    sha, size, mtime, skip_reason = _hash_file(path, self.limits.max_file_bytes)
                    if skip_reason == "too_large":
                        result.files_skipped_large += 1
                        self.db.forget_file(conn, key)
                        skipped_manifest[key] = (mtime, size)
                        continue
                    if skip_reason == "binary":
                        result.files_skipped_binary += 1
                        self.db.forget_file(conn, key)
                        skipped_manifest[key] = (mtime, size)
                        continue
                    if skip_reason is not None or sha is None:
                        result.files_failed += 1
                        self._add_error(result, f"{path}: {skip_reason}")
                        continue
                    skipped_manifest.pop(key, None)
                    if size == 0:
                        result.files_skipped_empty += 1

                    previous = self.db.file_meta(conn, key)
                    if (
                        not force
                        and previous is not None
                        and previous[0] == sha
                        and previous[2] == size
                    ):
                        result.files_unchanged += 1
                        self.db.mark_seen(conn, key)
                        if abs(previous[1] - mtime) > 1e-6:
                            self.db.touch_file(conn, key, mtime)
                        continue

                    source = b""
                    extracted = None
                    search_content = ""
                    content_chars = 0
                    content_truncated = False
                    try:
                        with open(path, "rb") as handle:
                            source = handle.read(self.limits.max_file_bytes + 1)
                        if len(source) > self.limits.max_file_bytes:
                            result.files_skipped_large += 1
                            continue
                        # Guard against a file being replaced between hash and read.
                        if len(source) != size:
                            result.files_failed += 1
                            self._add_error(result, f"{path}: changed while reading")
                            continue
                        if hashlib.sha256(source).hexdigest() != sha:
                            result.files_failed += 1
                            self._add_error(result, f"{path}: content changed after hashing")
                            continue
                        search_content, content_chars, content_truncated = (
                            _file_search_content(source)
                        )
                        extracted = extract_symbols(
                            source,
                            language,
                            max_symbols=self.limits.max_symbols_per_file,
                            max_edges=self.limits.max_edges_per_file,
                        )
                    except MemoryError:
                        self._flush(conn, batch, result)
                        result.aborted = True
                        result.abort_reason = f"Python MemoryError while reading {path}"
                        break
                    except Exception as exc:  # noqa: BLE001 - isolate per-file parser failures
                        result.files_failed += 1
                        self._add_error(result, f"{path}: {type(exc).__name__}: {exc}")
                        self.db.mark_seen(conn, key)
                        continue

                    item = FileIndex(
                        path=key,
                        sha256=sha,
                        mtime=mtime,
                        size_bytes=size,
                        language=language,
                        symbols=extracted.symbols,
                        edges=extracted.edges,
                        imports=extracted.imports,
                        bindings=extracted.bindings,
                        search_content=search_content,
                        content_chars=content_chars,
                        content_truncated=content_truncated,
                    )
                    del source, extracted
                    batch.append(item)
                    pending_symbols += len(item.symbols)
                    pending_edges += len(item.edges)
                    self.db.mark_seen(conn, key)

                    if (
                        len(batch) >= self.limits.batch_size
                        or pending_symbols >= self.limits.max_batch_symbols
                        or pending_edges >= self.limits.max_batch_edges
                    ):
                        self._flush(conn, batch, result)
                        pending_symbols = 0
                        pending_edges = 0
                        try:
                            check_available_ram(self.limits.min_free_ram_mb)
                        except MemoryGuardError as exc:
                            result.aborted = True
                            result.abort_reason = str(exc)
                            break
                else:
                    completed = True

                if batch:
                    self._flush(conn, batch, result)

                if completed:
                    if explicit_scope:
                        if deleted_paths:
                            result.files_deleted = self.db.delete_files(conn, deleted_paths)
                            for deleted_path in deleted_paths:
                                skipped_manifest.pop(str(Path(deleted_path).resolve()), None)
                    else:
                        result.files_deleted = self.db.sync_deletions(conn, root=str(root))
            finally:
                batch.clear()
                del batch
                gc.collect()

        if completed and not result.aborted:
            try:
                check_available_ram(self.limits.min_free_ram_mb)
                focus_paths: set[str] | None = None
                if explicit_scope:
                    focus_paths = {str(Path(path).resolve()) for path in (selected_paths or [])}
                    focus_paths.update(str(Path(path).resolve()) for path in (deleted_paths or []))
                    focus_paths.update(self.db.importer_files(sorted(focus_paths)))
                result.resolution_counts = link_edges(
                    self.db, root, focus_paths=focus_paths
                ).as_dict()
            except MemoryGuardError as exc:
                result.aborted = True
                result.abort_reason = str(exc)
            except Exception as exc:  # noqa: BLE001 - indexing remains usable without tiers
                result.aborted = True
                result.abort_reason = f"linker failed: {type(exc).__name__}: {exc}"
                self._add_error(result, f"linker: {type(exc).__name__}: {exc}")

        if result.files_failed and not result.aborted:
            result.aborted = True
            result.abort_reason = (
                f"{result.files_failed} file(s) failed to index; "
                "the index is incomplete, rerun after fixing unreadable files"
            )

        complete = (
            completed
            and not result.aborted
            and result.files_failed == 0
            and not result.errors
        )
        self.db.set_metadata(status_key, "complete" if complete else "incomplete")
        if complete:
            self.db.set_metadata(
                f"skipped_files:{root}",
                json.dumps(
                    {
                        path: [round(float(mtime), 6), int(size)]
                        for path, (mtime, size) in sorted(skipped_manifest.items())
                    },
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )
        result.git_head = git_head_for(root)
        self.db.register_root(str(root), git_head=result.git_head, indexed_at=utc_now())
        result.elapsed_sec = time.monotonic() - started
        result.available_ram_mb = available_ram_mb()
        return result

    def index_paths(
        self,
        repo_path: str | Path,
        changed_paths: Sequence[str | Path],
        deleted_paths: Sequence[str] = (),
    ) -> IndexResult:
        """Re-index only the given changed/new/deleted files (auto-sync path)."""
        return self.index_repo(
            repo_path,
            selected_paths=changed_paths,
            deleted_paths=deleted_paths,
        )

    def _skipped_manifest(self, root: str) -> dict[str, tuple[float, int]]:
        raw = self.db.get_metadata(f"skipped_files:{root}", "")
        if not raw:
            return {}
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        if not isinstance(payload, dict):
            return {}
        parsed: dict[str, tuple[float, int]] = {}
        for path, value in payload.items():
            if (
                isinstance(path, str)
                and isinstance(value, list)
                and len(value) == 2
                and isinstance(value[0], (int, float))
                and isinstance(value[1], int)
            ):
                parsed[path] = (float(value[0]), int(value[1]))
        return parsed

    def fast_changes(self, repo_path: str | Path) -> DirtyScan:
        """mtime/size scan with ``os.scandir``; no file contents are read."""
        root = Path(repo_path).expanduser().resolve()
        started = time.perf_counter()
        manifest = self.db.file_manifest(str(root))
        skipped = self._skipped_manifest(str(root))
        scan = DirtyScan(root=str(root))
        if not root.is_dir():
            scan.deleted = sorted(manifest)
            scan.elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            return scan

        seen: set[str] = set()
        stack: list[Path] = [root]
        while stack:
            directory = stack.pop()
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name not in IGNORED_DIRS and not entry.name.startswith(
                                    ".ast-squeeze"
                                ):
                                    stack.append(Path(entry.path))
                                continue
                            if not entry.is_file():
                                continue
                            if entry.name.startswith(".") or language_for_path(entry.name) is None:
                                continue
                            path = str(Path(entry.path).resolve())
                            stat = entry.stat()
                        except OSError:
                            continue
                        scan.scanned += 1
                        seen.add(path)
                        previous = manifest.get(path)
                        if previous is None:
                            known_skip = skipped.get(path)
                            if (
                                known_skip is not None
                                and abs(known_skip[0] - stat.st_mtime) <= 1e-6
                                and known_skip[1] == stat.st_size
                            ):
                                continue
                            scan.new.append(path)
                        elif abs(previous[0] - stat.st_mtime) > 1e-6 or previous[1] != stat.st_size:
                            scan.modified.append(path)
            except OSError:
                continue
        scan.new.sort()
        scan.modified.sort()
        scan.deleted = sorted(path for path in manifest if path not in seen)
        scan.elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        return scan

    def _flush(self, conn: Any, batch: list[FileIndex], result: IndexResult) -> None:
        if not batch:
            return
        files, symbols, edges = self.db.apply_batch(conn, batch)
        result.files_indexed += files
        result.symbols_indexed += symbols
        result.edges_indexed += edges
        result.batches_committed += 1
        batch.clear()
        gc.collect()

    @staticmethod
    def _add_error(result: IndexResult, message: str) -> None:
        if len(result.errors) < 20:
            result.errors.append(message)


def index_repository(
    repo_path: str | Path = ".",
    *,
    db_path: str | Path | None = None,
    force: bool = False,
    limits: ResourceLimits | None = None,
) -> IndexResult:
    """Convenience wrapper that owns its Database for one run."""
    database = Database(db_path) if db_path is not None else Database()
    return Indexer(database, limits).index_repo(repo_path, force=force)


def format_index_result(result: IndexResult) -> str:
    status = "ABORTED" if result.aborted else "OK"
    lines = [
        f"Index {status}: {result.repo_root}",
        (
            f"  scanned={result.files_scanned} indexed={result.files_indexed} "
            f"unchanged={result.files_unchanged} deleted={result.files_deleted}"
        ),
        (
            f"  symbols={result.symbols_indexed} edges={result.edges_indexed} "
            f"batches={result.batches_committed}"
        ),
        (
            f"  skipped: large={result.files_skipped_large} binary={result.files_skipped_binary} "
            f"empty={result.files_skipped_empty} failed={result.files_failed}"
        ),
        f"  elapsed={result.elapsed_sec:.2f}s available_ram={result.available_ram_mb} MiB",
    ]
    if result.git_head:
        lines.append(f"  git_head={result.git_head}")
    if result.resolution_counts:
        tiers = ", ".join(
            f"{tier}={count}" for tier, count in sorted(result.resolution_counts.items())
        )
        lines.append(f"  tiers: {tiers}")
    if result.abort_reason:
        lines.append(f"  reason: {result.abort_reason}")
    for error in result.errors:
        lines.append(f"  error: {error}")
    return "\n".join(lines)
