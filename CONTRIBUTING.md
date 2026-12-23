# Contributing

Thanks for helping improve `ast-squeeze-mcp`.

## Development setup

```bash
git clone https://github.com/varadaraj772/ast-squeeze-mcp.git
cd ast-squeeze-mcp
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
ruff check src benchmarks tests
pytest -q
```

## Guidelines

- Keep the local-first, zero-service design: no hidden network calls, no telemetry, no required external index or API key.
- Preserve bounded outputs and repo-relative paths; add tests for new tool contracts and error paths.
- Keep the agent instructions/skill aligned with actual tool behavior (`src/ast_squeeze_mcp/cli.py`, `src/ast_squeeze_mcp/server.py`, `skills/ast-squeeze/SKILL.md`).
- Be honest in docs/benchmarks: state language limits and report alias-specific or exploratory results without overclaiming significance.
- For large changes, open a focused issue/PR describing the user workflow (team/agent use case), current behavior, and validation.

## Release checks

- `ruff check src benchmarks tests`
- `pip check`
- `pytest -q`
- Build wheel/sdist and run the installed-wheel smoke test from `.github/workflows/ci.yml`.
