#!/usr/bin/env python3
"""autoresearch MCP server for Ante: try an idea, measure it, keep what works, undo what doesn't.

Ante starts this over stdio (see install.sh). It serves three tools:

  init_experiment    start a session: metric, direction; locks the benchmark files
  run_experiment     measure the current code, decide keep/discard by a fixed rule, commit or undo
  experiment_status  read-only summary for resuming

Session files live in <repo>/.auto/ (prompt.md, measure.sh, checks.sh, config.json, fixtures/,
log.jsonl). measure.sh prints `METRIC <name>=<number>` lines. Other entry points:

  python3 autoresearch_mcp.py demo DIR     create a small demo repo to try the loop on
  python3 autoresearch_mcp.py version

The experiment contract follows pi-autoresearch 2.0 (MIT, github.com/davebcn87/pi-autoresearch);
this is an independent implementation. Standard library only, Python 3.9+, macOS and Linux.
"""
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
import time

VERSION = "0.1.0"
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
METRIC_RE = re.compile(r"^METRIC\s+([A-Za-z0-9_.\u00b5]+)=(\S+)\s*$")
NAME_RE = re.compile(r"^[A-Za-z0-9_.\u00b5]+$")
BRANCH_PREFIX = "autoresearch/"
TAIL_LINES, TAIL_BYTES = 60, 8000
DEFAULTS = {
    # Ante's MCP tool calls time out after 10 minutes unless the server entry sets `timeout`;
    # keep benchmark + checks under that, or raise both together.
    "timeout_seconds": 480,
    "checks_timeout_seconds": 90,
    "mcp_timeout_seconds": 600,
    "max_runs": 50,
    "min_rel_improvement": 0.01,
    "git_hooks": False,
    "sign_commits": False,
}


class UserError(Exception):
    """A problem the agent can fix; returned as a tool error, the server keeps running."""


# --------------------------------------------------------------------------- helpers

def _git(root, *args, check=True, cfg=None):
    cfg = cfg or {}
    pre = ["git"]
    if not cfg.get("sign_commits"):
        pre += ["-c", "commit.gpgsign=false"]
    if not cfg.get("git_hooks"):
        pre += ["-c", "core.hooksPath=/dev/null"]
    p = subprocess.run(pre + list(args), cwd=root, capture_output=True, text=True)
    if check and p.returncode:
        raise UserError("git %s failed: %s" % (" ".join(args[:2]), (p.stderr or p.stdout).strip()[:500]))
    return p


def _run(cmd, cwd, timeout):
    """Run cmd in its own process group; on timeout kill the whole group. Returns (rc, output, seconds)."""
    t0 = time.time()
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate()
        rc = 124
        out = (out or b"") + (b"\n[killed after %ds timeout]" % timeout)
    return rc, (out or b"").decode("utf-8", errors="replace"), round(time.time() - t0, 2)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _script(path):
    return [path] if os.access(path, os.X_OK) else ["/bin/bash", path]


def _tail(text):
    lines = text.rstrip().splitlines()[-TAIL_LINES:]
    out = "\n".join(lines)
    return out[-TAIL_BYTES:]


def _utc():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (s or "session")[:40]


# --------------------------------------------------------------------------- session

class Session:
    def __init__(self, root):
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True)
        if top.returncode:
            raise UserError("%s is not inside a git repository. Run `git init` and commit first." % root)
        self.root = top.stdout.strip()
        self.auto = os.path.join(self.root, ".auto")
        self.log_path = os.path.join(self.auto, "log.jsonl")
        self.config, self.best, self.runs, self.history = None, None, 0, []
        self.cfg = self._read_cfg()
        self._load()

    # -- state

    def _read_cfg(self):
        cfg = dict(DEFAULTS)
        p = os.path.join(self.auto, "config.json")
        if os.path.isfile(p):
            try:
                with open(p) as f:
                    user = json.load(f)
            except ValueError as exc:
                raise UserError(".auto/config.json is not valid JSON: %s" % exc)
            unknown = set(user) - set(DEFAULTS)
            if unknown:
                raise UserError(".auto/config.json has unknown keys: %s" % ", ".join(sorted(unknown)))
            cfg.update(user)
        return cfg

    def _load(self):
        if not os.path.isfile(self.log_path):
            return
        with open(self.log_path) as f:
            lines = f.read().splitlines()
        for line in lines:
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("type") == "config":
                self.config, self.best, self.runs, self.history = rec, None, 0, []
            elif rec.get("type") == "run":
                self.runs += 1
                self.history.append(rec)
                if rec["status"] == "keep":
                    self.best = rec["metric"]

    def _append(self, rec):
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec, sort_keys=True, ensure_ascii=False) + "\n")

    def _locked(self):
        rels = [r for r in (".auto/measure.sh", ".auto/checks.sh", ".auto/config.json")
                if os.path.isfile(os.path.join(self.root, r))]
        fx = os.path.join(self.auto, "fixtures")
        for d, _, names in os.walk(fx):
            rels += [os.path.relpath(os.path.join(d, n), self.root) for n in names]
        return {r: _sha256(os.path.join(self.root, r)) for r in sorted(rels)}

    def _dirty_outside_auto(self):
        st = _git(self.root, "status", "--porcelain", "--untracked-files=all", "--", ".", ":(exclude).auto")
        return [l[3:] for l in st.stdout.splitlines() if l.strip()]

    def _commit(self, message, paths):
        _git(self.root, "add", "-A", "-f", "--", *paths, cfg=self.cfg)
        ident = []
        if not _git(self.root, "config", "user.email", check=False).stdout.strip():
            ident = ["-c", "user.name=autoresearch", "-c", "user.email=autoresearch@localhost"]
        _git(self.root, *ident, "commit", "-q", "--allow-empty", "-m", message, cfg=self.cfg)

    def _undo_code(self):
        # Restore tracked files and remove untracked, non-ignored files outside .auto/. init_experiment
        # required a clean tree and every run ends committed, so these are the agent's own edits.
        _git(self.root, "checkout", "HEAD", "--", ".", ":(exclude).auto")
        _git(self.root, "clean", "-fdq", "--", ".", ":(exclude).auto")

    def _better(self, m, keep_on_tie):
        if self.best is None:
            return True
        if m == self.best:
            return bool(keep_on_tie)
        gain = (self.best - m) if self.config["direction"] == "lower" else (m - self.best)
        return gain > abs(self.best) * float(self.cfg["min_rel_improvement"])

    # -- tools

    def init_experiment(self, name, metric_name, metric_unit="", direction="lower"):
        if direction not in ("lower", "higher"):
            raise UserError("direction must be 'lower' or 'higher'")
        if not NAME_RE.match(metric_name):
            raise UserError("metric_name may use letters, digits, '_', '.' and 'µ' only")
        if not os.path.isfile(os.path.join(self.auto, "measure.sh")):
            raise UserError("Write .auto/measure.sh first; it must print `METRIC %s=<number>`." % metric_name)
        dirty = self._dirty_outside_auto()
        if dirty:
            raise UserError("Uncommitted changes outside .auto/ would be lost on the first discard: %s. Commit "
                            "or stash them, then call init_experiment again." % ", ".join(dirty[:10]))
        budget = self.cfg["timeout_seconds"] + self.cfg["checks_timeout_seconds"]
        warn = ""
        if budget >= self.cfg["mcp_timeout_seconds"]:
            warn = (" WARNING: timeout_seconds + checks_timeout_seconds (%ds) reaches the MCP call deadline "
                    "(%ds); set `timeout` on the Ante server entry and mcp_timeout_seconds together."
                    % (budget, self.cfg["mcp_timeout_seconds"]))
        branch = _git(self.root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if not branch.startswith(BRANCH_PREFIX):
            base = BRANCH_PREFIX + "%s-%s" % (_slug(name), time.strftime("%Y%m%d"))
            new, i = base, 2
            while _git(self.root, "rev-parse", "--verify", "--quiet", new, check=False).returncode == 0:
                new, i = "%s-%d" % (base, i), i + 1
            _git(self.root, "switch", "-q", "-c", new)
            branch = new
        self.config = {"type": "config", "name": name, "metric_name": metric_name, "metric_unit": metric_unit,
                       "direction": direction, "locked": self._locked(), "settings": self.cfg,
                       "branch": branch, "utc": _utc(), "server_version": VERSION}
        self.best, self.runs, self.history = None, 0, []
        self._append(self.config)
        self._commit("autoresearch: start %s" % name, [".auto"])
        return ("Started '%s' on branch %s: %s (%s), %s is better. Locked: %s. Keep rule: beat the best by more "
                "than %g%%. Budget: %d runs. Next: call run_experiment with no code changes to set the baseline.%s"
                % (name, branch, metric_name, metric_unit or "unitless", direction,
                   ", ".join(self.config["locked"]), float(self.cfg["min_rel_improvement"]) * 100,
                   self.cfg["max_runs"], warn))

    def run_experiment(self, description, hypothesis=None, prev_learning=None, keep_on_tie=False):
        if self.config is None:
            raise UserError("No session. Call init_experiment first.")
        if self.runs >= int(self.cfg["max_runs"]):
            return ("BUDGET EXHAUSTED (%d runs). Stop: do not edit code. Reply with a summary of what was kept, "
                    "what was discarded and why, and update the What's Been Tried section of .auto/prompt.md."
                    % self.runs)
        if self._locked() != self.config["locked"]:
            changed = sorted(set(self._locked().items()) ^ set(self.config["locked"].items()))
            return ("REFUSED: locked benchmark files changed (%s). Restore them with `git checkout HEAD -- .auto` "
                    "and change only code in scope. Nothing was run or logged."
                    % ", ".join(sorted({c[0] for c in changed})))
        if _git(self.root, "diff", "--quiet", "HEAD", "--", ".auto/log.jsonl", check=False).returncode:
            return "REFUSED: .auto/log.jsonl was edited outside run_experiment. Restore it with " \
                   "`git checkout HEAD -- .auto/log.jsonl`. Nothing was run."
        n = self.runs + 1
        t0 = time.time()
        rc, out, bench_s = _run(_script(os.path.join(self.auto, "measure.sh")), self.root,
                                self.cfg["timeout_seconds"])
        metrics = {}
        for line in out.splitlines():
            m = METRIC_RE.match(line.strip())
            if m:
                try:
                    v = float(m.group(2))
                except ValueError:
                    continue
                if math.isfinite(v):
                    metrics[m.group(1)] = v
        primary = self.config["metric_name"]
        if rc == 0 and primary not in metrics:
            return ("FORMAT ERROR: measure.sh exited 0 but printed no `METRIC %s=<number>`. Nothing was logged "
                    "and the code is unchanged.\n--- output (tail)\n%s" % (primary, _tail(out)))
        metric, checks_out, checks_s = None, "", 0.0
        if rc != 0:
            verdict = "crash"
        else:
            metric = metrics[primary]
            verdict = None
            checks = os.path.join(self.auto, "checks.sh")
            if os.path.isfile(checks):
                crc, checks_out, checks_s = _run(_script(checks), self.root, self.cfg["checks_timeout_seconds"])
                if crc != 0:
                    verdict = "checks_failed"
            if verdict is None:
                verdict = "keep" if self._better(metric, keep_on_tie) else "discard"
        before = self.best
        rec = {"type": "run", "run": n, "status": verdict, "metric": metric, "metrics": metrics,
               "best_before": before, "description": description, "hypothesis": hypothesis,
               "prev_learning": prev_learning, "exit_code": rc, "bench_s": bench_s, "checks_s": checks_s,
               "total_s": round(time.time() - t0, 2), "utc": _utc()}
        if verdict != "keep":
            self._undo_code()
        else:
            self.best = metric
        self._append(rec)
        self.history.append(rec)
        self.runs = n
        if verdict == "keep":
            self._commit("autoresearch #%d keep: %s" % (n, description), ["."])
        else:
            self._commit("autoresearch #%d %s: %s" % (n, verdict, description), [".auto"])
        unit = self.config["metric_unit"]
        shown = "-" if metric is None else "%g%s" % (metric, unit)
        note = {"keep": "Committed; this is the new best.",
                "discard": "Not better by more than %g%%; code undone." % (float(self.cfg["min_rel_improvement"]) * 100),
                "checks_failed": "Checks failed; code undone. Fix correctness before speed.",
                "crash": "measure.sh failed or timed out (exit %d); code undone." % rc}[verdict]
        body = "run #%d %s: %s=%s (best before: %s). %s %d runs left. measure %.1fs, checks %.1fs." % (
            n, verdict.upper(), primary, shown, "-" if before is None else "%g%s" % (before, unit), note,
            int(self.cfg["max_runs"]) - n, bench_s, checks_s)
        if verdict in ("crash", "keep", "discard"):
            body += "\n--- measure output (tail)\n" + _tail(out)
        if verdict == "checks_failed":
            body += "\n--- checks output (tail)\n" + _tail(checks_out)
        return body

    def experiment_status(self, last=15):
        if self.config is None:
            return "No session in %s. Write .auto/ files, then call init_experiment." % self.root
        kept = [r for r in self.history if r["status"] == "keep"]
        lines = ["Session '%s' on %s: %s (%s is better), runs %d/%d, baseline %s, best %s." % (
            self.config["name"], self.config.get("branch"), self.config["metric_name"], self.config["direction"],
            self.runs, int(self.cfg["max_runs"]), kept[0]["metric"] if kept else "-", self.best)]
        for r in self.history[-int(last):]:
            lines.append("#%d %-13s %-10s %s" % (r["run"], r["status"], "-" if r["metric"] is None else "%g" % r["metric"],
                                                 r["description"][:90]))
        return "\n".join(lines)


# --------------------------------------------------------------------------- MCP stdio

TOOLS = [
    {"name": "init_experiment",
     "description": "Start an autoresearch session in this git repo. Requires .auto/measure.sh and a clean tree "
                    "outside .auto/. Creates an autoresearch/ branch, locks measure.sh, checks.sh, config.json "
                    "and .auto/fixtures/, and commits .auto/. Call once per optimization target.",
     "inputSchema": {"type": "object", "required": ["name", "metric_name"], "additionalProperties": False,
                     "properties": {
                         "name": {"type": "string", "description": "Session name, e.g. 'faster test suite'"},
                         "metric_name": {"type": "string", "description": "Primary metric printed by measure.sh"},
                         "metric_unit": {"type": "string", "description": "e.g. ms, s, kb; empty for none"},
                         "direction": {"type": "string", "enum": ["lower", "higher"]}}}},
    {"name": "run_experiment",
     "description": "Measure the current code: runs .auto/measure.sh, then .auto/checks.sh if present, and decides "
                    "keep (commit) or discard / checks_failed / crash (code undone) by a fixed rule. Edit code "
                    "first, then call this once per idea. Never run the benchmark or git yourself.",
     "inputSchema": {"type": "object", "required": ["description"], "additionalProperties": False,
                     "properties": {
                         "description": {"type": "string", "description": "What this change does (commit message)"},
                         "hypothesis": {"type": "string", "description": "Why it should improve the metric"},
                         "prev_learning": {"type": "string", "description": "What the previous result taught you"},
                         "keep_on_tie": {"type": "boolean", "description": "Keep a pure simplification on an exact tie"}}}},
    {"name": "experiment_status",
     "description": "Read-only: the session's metric, best result and recent runs. Use it when resuming.",
     "inputSchema": {"type": "object", "additionalProperties": False,
                     "properties": {"last": {"type": "integer", "minimum": 1, "maximum": 200}}}},
]


class Server:
    def __init__(self, root=None):
        self.root = root or os.environ.get("AUTORESEARCH_ROOT") or os.getcwd()
        self.session = None

    def call(self, name, args):
        if name not in {t["name"] for t in TOOLS}:
            raise UserError("unknown tool %s" % name)
        if self.session is None:
            self.session = Session(self.root)
        else:  # pick up edits to config.json before a session starts
            if self.session.config is None:
                self.session.cfg = self.session._read_cfg()
        return getattr(self.session, name)(**args)

    def handle(self, msg):
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:
            return None  # notifications (initialized, cancelled) need no reply
        if method == "initialize":
            req = params.get("protocolVersion")
            result = {"protocolVersion": req if req in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "autoresearch", "version": VERSION}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            try:
                text = self.call(params.get("name"), params.get("arguments") or {})
                result = {"content": [{"type": "text", "text": text}], "isError": False}
            except (UserError, TypeError) as exc:
                result = {"content": [{"type": "text", "text": "ERROR: %s" % exc}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found: %s" % method}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def serve(self, stdin=sys.stdin, stdout=sys.stdout):
        for line in stdin:
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                stdout.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                         "error": {"code": -32700, "message": "parse error"}}) + "\n")
                stdout.flush()
                continue
            try:
                reply = self.handle(msg)
            except Exception as exc:  # never let one bad call kill the session
                print("autoresearch: internal error: %r" % exc, file=sys.stderr)
                reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                         "error": {"code": -32603, "message": "internal error: %s" % exc}}
            if reply is not None:
                stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                stdout.flush()


# --------------------------------------------------------------------------- demo repo

DEMO_CODE = '''"""Word frequency for a text corpus. Correct but slow: optimize top_words()."""


def top_words(text, k=10):
    words = []
    for raw in text.split():
        w = "".join(c for c in raw.lower() if c.isalpha())
        if w:
            words.append(w)
    uniq = []
    for w in words:
        if w not in uniq:
            uniq.append(w)
    counts = [(w, words.count(w)) for w in uniq]
    counts.sort(key=lambda x: (-x[1], x[0]))
    return counts[:k]
'''

DEMO_BENCH = '''import random, statistics, sys, time
sys.path.insert(0, ".")
from wordfreq import top_words
random.seed(7)
syll = ["ka", "lo", "mi", "ra", "ten", "zu", "pe", "dor", "an", "is", "vel", "qu"]
vocab = ["".join(random.choice(syll) for _ in range(random.randint(1, 4))) for _ in range(3000)]
text = " ".join(random.choice(vocab) + random.choice(["", "", ",", ".", "!"]) for _ in range(40000))
times = []
for _ in range(5):
    t = time.perf_counter(); top_words(text, 25); times.append((time.perf_counter() - t) * 1000)
print("METRIC total_ms=%.3f" % statistics.median(times))
print("METRIC spread_ms=%.3f" % (max(times) - min(times)))
'''

DEMO_CHECK = '''import json, sys
sys.path.insert(0, ".")
from wordfreq import top_words
assert top_words("The the THE cat. Cat, dog!", 2) == [("the", 3), ("cat", 2)], "basic"
assert top_words("b a b a c", 3) == [("a", 2), ("b", 2), ("c", 1)], "ties sort alphabetically"
assert top_words("123 !!! ...", 5) == [], "no letters"
assert top_words("don't stop", 5) == [("dont", 1), ("stop", 1)], "apostrophes dropped"
for case in json.load(open(".auto/fixtures/expected.json")):
    got = [list(p) for p in top_words(case["text"], case["k"])]
    assert got == case["want"], "fixture %s" % case["id"]
print("checks ok")
'''

DEMO_PROMPT = """# Autoresearch: make top_words() fast

## Objective
Lower the runtime of `top_words()` in `wordfreq.py` on a 40,000-word corpus without changing its output.

## Metrics
- **Primary**: total_ms (ms, lower is better), the median of 5 timed calls.
- **Secondary**: spread_ms (timing noise).

## How to run
Call `run_experiment`. It runs `.auto/measure.sh` and `.auto/checks.sh`.

## Files in scope
- `wordfreq.py`, the only file you may edit.

## Off limits
- Everything in `.auto/` except this file's "What's been tried" section.
- New dependencies: standard library only.

## Constraints
- Same output: lowercase each whitespace-separated token, keep only alphabetic characters, drop empty tokens,
  sort by count descending then word ascending, return the first k (word, count) tuples.

## What's been tried
(nothing yet)
"""


def demo(dest):
    if os.path.exists(dest):
        raise SystemExit("%s already exists" % dest)
    fx = os.path.join(dest, ".auto", "fixtures")
    os.makedirs(fx)
    files = {"wordfreq.py": DEMO_CODE, ".auto/fixtures/bench.py": DEMO_BENCH, ".auto/fixtures/check.py": DEMO_CHECK,
             ".auto/prompt.md": DEMO_PROMPT,
             ".auto/measure.sh": "#!/bin/bash\nset -euo pipefail\npython3 -B .auto/fixtures/bench.py\n",
             ".auto/checks.sh": "#!/bin/bash\nset -euo pipefail\npython3 -B .auto/fixtures/check.py\n",
             ".auto/config.json": json.dumps({"max_runs": 10, "min_rel_improvement": 0.02}, indent=2) + "\n"}
    for rel, body in files.items():
        with open(os.path.join(dest, rel), "w") as f:
            f.write(body)
        if rel.endswith(".sh"):
            os.chmod(os.path.join(dest, rel), 0o755)
    # Expected answers come from the original, correct implementation on held-out texts.
    ns = {}
    exec(DEMO_CODE, ns)
    import random
    rng = random.Random(11)
    vocab = ["alpha", "Beta", "gamma,", "delta.", "eps!", "zeta", "Eta", "theta?", "x2y", "o'k"]
    cases = []
    for i in range(12):
        text = " ".join(rng.choice(vocab) for _ in range(rng.randint(0, 400)))
        k = rng.randint(1, 12)
        cases.append({"id": i, "text": text, "k": k, "want": [list(p) for p in ns["top_words"](text, k)]})
    with open(os.path.join(fx, "expected.json"), "w") as f:
        json.dump(cases, f)
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=autoresearch-demo",
                                                  "-c", "user.email=demo@localhost", "-c", "commit.gpgsign=false",
                                                  "commit", "-q", "-m", "demo baseline"]):
        subprocess.run(["git"] + args, cwd=dest, check=True, capture_output=True)
    return dest


def main(argv):
    if argv[:1] == ["demo"] and len(argv) == 2:
        print(demo(os.path.abspath(argv[1])))
    elif argv[:1] == ["version"]:
        print(VERSION)
    elif not argv or argv[:1] == ["serve"]:
        Server().serve()
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
