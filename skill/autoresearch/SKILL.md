---
name: autoresearch
description: Run an autonomous experiment loop that optimizes one measurable target (runtime, size, loss, score) in a git repo. Edit code, measure it, keep it if it beats the best run, undo it if not, repeat. Use when asked to "run autoresearch", "optimize X in a loop", "keep trying ideas to make X faster/smaller", or to resume a session in a repo that has a .auto/ folder.
argument-hint: <what to optimize, and how to measure it>
metadata:
  version: "0.1.0"
---

# Autoresearch

You run an experiment loop with three MCP tools from the `autoresearch` server:

- `mcp__autoresearch__init_experiment`: start a session (name, metric, unit, direction)
- `mcp__autoresearch__run_experiment`: measure the current code, then keep it (commit) or undo it
- `mcp__autoresearch__experiment_status`: read the session so far

If these tools are not available, stop and tell the user to install the server:
`ante mcp add autoresearch python3 ~/.ante/skills/autoresearch/scripts/autoresearch_mcp.py`, then restart Ante.
Never imitate the loop with Bash, handwritten logs or your own git commits.

The user's request: $ARGUMENTS

## Resume or start

If `.auto/prompt.md` exists, read it and call `experiment_status`. If it reports a session, this is a
resume: continue the loop and do not call `init_experiment` again unless the target changed. If it reports
no session, the files are prepared: check them, then continue from step 5 below.

Otherwise set up a session:

1. Agree on the **goal**, the **primary metric** (name, unit, lower or higher is better), the **files in scope**
   and the **constraints**. Infer them from the request when they are clear; ask once when they are not.
2. Make sure the work tree is clean outside `.auto/`. If it is not, ask the user to commit or stash.
   `init_experiment` refuses a dirty tree because a discard undoes uncommitted edits.
3. Write the session files (all under `.auto/` at the repo root):
   - `prompt.md`: objective, metrics, how to run, files in scope, off limits, constraints, and a
     "What's been tried" section. A fresh agent must be able to resume from this file alone.
   - `measure.sh`: `set -euo pipefail`; run the workload and print `METRIC <name>=<number>` on stdout, for
     the primary metric and any secondary ones. For fast, noisy workloads, run several times and print the
     median. Keep it quick: it runs on every experiment.
   - `checks.sh` (strongly recommended): exits non-zero when the code is wrong (tests, type check, an
     output comparison). A run whose checks fail is never kept.
   - `fixtures/` (optional): inputs, expected outputs and helper scripts the benchmark depends on.
   - `config.json` (optional): `max_runs` (default 50), `min_rel_improvement` (default 0.01, a keep must beat
     the best by more than 1%), `timeout_seconds` (480), `checks_timeout_seconds` (90).
4. Run `measure.sh` and `checks.sh` once yourself to make sure they work on the unmodified code.
5. Call `init_experiment`. It creates an `autoresearch/...` branch, commits `.auto/`, and **locks**
   `measure.sh`, `checks.sh`, `config.json` and `fixtures/`. From now on, changing them makes
   `run_experiment` refuse to run.
6. Call `run_experiment` with no code changes. The first passing run is the baseline.

## The loop

Repeat until `run_experiment` reports BUDGET EXHAUSTED or the user stops you:

1. Pick ONE idea. Prefer ideas that test a clear hypothesis over random tweaks.
2. Edit only files in scope.
3. Call `run_experiment` with `description` (becomes the commit message), `hypothesis`, and
   `prev_learning` (what the last result taught you).
4. Read the verdict. After `discard`, `checks_failed` or `crash`, the code has already been restored:
   re-read the files before the next edit.
5. Every few runs, update "What's been tried" in `.auto/prompt.md`: wins, dead ends, and why.

Rules:
- Do not run `measure.sh`, `checks.sh` or git during the loop; `run_experiment` does all of it.
- Do not edit locked files, `.auto/log.jsonl`, or anything off limits.
- Only call a result a real improvement when it beats the noise. Compare with the secondary noise metric
  when there is one.
- When the budget is exhausted, stop editing, update `prompt.md`, and summarize: baseline, best, kept ideas,
  discarded ideas and why, and the branch name.
