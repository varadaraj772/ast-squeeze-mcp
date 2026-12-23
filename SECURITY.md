# Security

`ast-squeeze-mcp` runs locally and does not send source code or telemetry to any hosted service. The optional `run_compact_cmd` tool executes shell commands in the local workspace and is intentionally shell-capable; disable it with `AST_SQUEEZE_DISABLE_SHELL=1` or client permissions if you do not need executable test/build/log commands.

Please report suspected vulnerabilities privately via GitHub Security Advisories for `varadaraj772/ast-squeeze-mcp` rather than opening a public issue. Include affected version/commit, reproduction steps, and impact. Do not include secrets or private source in reports.
