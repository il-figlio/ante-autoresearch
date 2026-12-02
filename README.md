# ante-autoresearch

An autonomous experiment loop for [Ante](https://docs.antigma.ai): the agent edits code, a tool measures
it, and a fixed rule decides whether the change stays. Keep what beats the best run, undo the rest,
repeat. Works with cloud models and with Ante's offline (local llama.cpp) models.

```
/autoresearch make the test suite faster, keep it green
```

It ships as an Ante **skill** (the instructions) plus a small **MCP server** (the tools). The server is one
Python file with no dependencies.

## Requirements

- Ante with MCP support (tested on 0.4.0)
- git, and Python 3.9 or newer on `PATH`
- macOS or Linux

## Install

```bash
git clone https://github.com/il-figlio/ante-autoresearch
cd ante-autoresearch
./install.sh
```

This copies the skill to `~/.ante/skills/autoresearch/` and registers the server with
`ante mcp add autoresearch ...`. Set `ANTE_HOME` to install into another Ante home. Restart Ante afterwards.
`./uninstall.sh` removes both. Your repos' `.auto/` folders and `autoresearch/*` branches are left alone.

## Try it on the demo

```bash
python3 ~/.ante/skills/autoresearch/scripts/autoresearch_mcp.py demo /tmp/ar-demo
cd /tmp/ar-demo && ante
> /autoresearch make top_words faster
```

The demo is a correct but slow word counter with a benchmark and output checks already in `.auto/`.
With a local Qwen3.8-27B (Q4) under Ante 0.4.0, one 20-minute session went from 430 ms to 3.0 ms in four
runs, and the checks caught and undid one fast but wrong version.

## How it works

Session files live in `.auto/` at the repo root:

| File | Purpose |
|---|---|
| `prompt.md` | Objective, metrics, files in scope, constraints, what's been tried. A new agent resumes from it. |
| `measure.sh` | Runs the workload and prints `METRIC <name>=<number>` lines. |
| `checks.sh` | Optional, strongly recommended. Exits non-zero when the code is wrong. |
| `fixtures/` | Optional inputs, expected outputs and helpers the benchmark uses. |
| `config.json` | Optional settings (below). |
| `log.jsonl` | Every run, written by the server. |

Tools:

- `init_experiment`: refuses a dirty work tree, switches to a new `autoresearch/<name>-<date>` branch,
  **locks** `measure.sh`, `checks.sh`, `config.json` and `fixtures/` by hash, and commits `.auto/`.
- `run_experiment`: runs `measure.sh`, then `checks.sh`. Outcome:
  - `keep`: checks pass and the metric beats the best by more than `min_rel_improvement`. The code is committed.
  - `discard`: checks pass but it's not better. The code is undone; the log is committed.
  - `checks_failed` or `crash`: the code is undone; the log is committed.

  It refuses to run if a locked file or the log was edited, so the agent can't win by changing the grader.
- `experiment_status`: read-only summary for resuming.

### config.json

| Key | Default | Meaning |
|---|---|---|
| `max_runs` | 50 | Runs per session; then the tool tells the agent to stop and summarize |
| `min_rel_improvement` | 0.01 | A keep must beat the best by more than this fraction (noise guard) |
| `timeout_seconds` | 480 | Kill `measure.sh` (and its child processes) after this |
| `checks_timeout_seconds` | 90 | Kill `checks.sh` after this |
| `mcp_timeout_seconds` | 600 | Ante's per-call MCP deadline (10 min default); raise it together with the server's `timeout` |
| `git_hooks` | false | Run your git hooks on experiment commits |
| `sign_commits` | false | Sign experiment commits (only if signing works without a prompt) |

Unknown keys are rejected, and `config.json` is locked once a session starts.

## Safety

The agent can edit files and, if you allow it, run shell commands. `measure.sh` and `checks.sh` run as you.

- Run sessions in a clone or container you don't mind losing.
- A discard undoes tracked changes and **deletes untracked, non-ignored files** outside `.auto/`. That's why
  `init_experiment` requires a clean tree. Don't edit the repo yourself while a session runs.
- The lock and log checks stop accidental or casual tampering, not a determined agent with shell access.
  To harden this, deny `Bash` (`--exclude-tools Bash`) or add permission rules such as
  `"deny": ["Write(.auto/measure.sh)", "Edit(.auto/**)"]`; the agent only needs Read/Write/Edit and the MCP tools.
- Commits skip git hooks and signing by default because they run unattended (see `config.json`).

## Limitations

- One session per repo at a time; two Ante sessions in the same repo will collide.
- If Ante cancels a call (timeout), the benchmark keeps running until it finishes or hits `timeout_seconds`.
- Keep/discard compares single measurements against a threshold. Make `measure.sh` stable (warm up, repeat,
  report a median) for noisy workloads.
- Windows is not supported.

## Development

```bash
python3 -m unittest discover -s tests -v
```

## Credits

The experiment contract (`init_experiment` / `run_experiment`, `.auto/`, `METRIC` lines, fixed keep rule)
follows [pi-autoresearch](https://github.com/davebcn87/pi-autoresearch) 2.0 by Tobi Lütke and David Cortés (MIT), itself
inspired by [karpathy/autoresearch](https://github.com/karpathy/autoresearch). This is an independent
implementation for Ante; no pi code is included.

MIT license, see `LICENSE`.
