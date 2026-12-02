# Changelog

## 0.1.0 (unreleased)

- First version: `autoresearch` skill plus a stdlib MCP server with `init_experiment`, `run_experiment`
  and `experiment_status`.
- Hash-locked benchmark, checks, config and fixtures; refuses runs after edits to them or to the log.
- Dedicated `autoresearch/` branch, clean-tree requirement, process-group timeouts sized to Ante's
  10-minute MCP call deadline.
- `install.sh` / `uninstall.sh` (respect `ANTE_HOME`), demo repo, unit and protocol tests.
