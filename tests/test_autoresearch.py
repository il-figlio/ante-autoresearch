"""Tests for the autoresearch MCP server. Standard library only:  python3 -m unittest discover -s tests"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "skill", "autoresearch", "scripts", "autoresearch_mcp.py")
sys.path.insert(0, os.path.dirname(SCRIPT))
import autoresearch_mcp as ar  # noqa: E402

FAST = '''from collections import Counter


def top_words(text, k=10):
    c = Counter()
    for raw in text.split():
        w = "".join(ch for ch in raw.lower() if ch.isalpha())
        if w:
            c[w] += 1
    return sorted(c.items(), key=lambda x: (-x[1], x[0]))[:k]
'''


def git(repo, *args):
    return subprocess.run(["git"] + list(args), cwd=repo, capture_output=True, text=True, check=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = ar.demo(os.path.join(self.tmp.name, "repo"))
        self.server = ar.Server(self.repo)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, tool, **args):
        reply = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                    "params": {"name": tool, "arguments": args}})
        res = reply["result"]
        return res["isError"], res["content"][0]["text"]

    def start(self):
        err, text = self.call("init_experiment", name="demo", metric_name="total_ms", metric_unit="ms")
        self.assertFalse(err, text)
        return text

    def write(self, rel, body):
        with open(os.path.join(self.repo, rel), "w") as f:
            f.write(body)


class LoopTests(Base):
    def use_fixed_cost(self):
        # Deterministic metric: measure.sh reports the number in cost.txt (in scope), so verdict tests don't
        # depend on wall-clock noise. checks.sh still verifies wordfreq.py.
        self.write("cost.txt", "100\n")
        self.write(".auto/measure.sh", '#!/bin/bash\nset -euo pipefail\necho "METRIC total_ms=$(cat cost.txt)"\n')
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "fixed-cost measure")

    def test_full_cycle(self):
        self.use_fixed_cost()
        self.assertIn("autoresearch/demo-", self.start())
        self.assertIn("#1 KEEP", self.call("run_experiment", description="baseline")[1])
        self.write("wordfreq.py", FAST)
        self.write("cost.txt", "50\n")
        self.assertIn("#2 KEEP", self.call("run_experiment", description="counter")[1])
        self.assertIn("#3 DISCARD", self.call("run_experiment", description="no change")[1])
        self.write("cost.txt", "49.9\n")  # 0.2% better: inside the 2% noise threshold
        self.assertIn("#4 DISCARD", self.call("run_experiment", description="tiny")[1])
        self.assertEqual(open(os.path.join(self.repo, "cost.txt")).read(), "50\n")
        self.write("wordfreq.py", FAST.replace("[:k]", "[:k - 1]"))
        self.write("cost.txt", "10\n")
        self.write("scratch.txt", "agent leftover")
        self.assertIn("CHECKS_FAILED", self.call("run_experiment", description="broken")[1])
        self.assertEqual(open(os.path.join(self.repo, "wordfreq.py")).read(), FAST)
        self.assertFalse(os.path.exists(os.path.join(self.repo, "scratch.txt")))
        self.write("cost.txt", "not a number\n")
        self.assertIn("FORMAT ERROR", self.call("run_experiment", description="bad metric")[1])
        # A format error logs nothing and leaves the edit in place for the agent to fix.
        self.assertEqual(git(self.repo, "status", "--porcelain"), " M cost.txt\n")
        self.write("cost.txt", "50\n")
        self.assertIn("#6 KEEP", self.call("run_experiment", description="tie", keep_on_tie=True)[1])
        log = git(self.repo, "log", "--format=%s")
        self.assertIn("autoresearch #2 keep: counter", log)
        self.assertIn("autoresearch #5 checks_failed: broken", log)

    def test_real_benchmark_smoke(self):
        # The demo's timing benchmark end to end; only the big, noise-proof speedup is asserted.
        self.start()
        self.assertIn("#1 KEEP", self.call("run_experiment", description="baseline")[1])
        self.write("wordfreq.py", FAST)
        self.assertIn("#2 KEEP", self.call("run_experiment", description="counter")[1])
        self.write("wordfreq.py", "def top_words(:\n")
        self.assertIn("#3 CRASH", self.call("run_experiment", description="syntax error")[1])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_locked_files_refuse(self):
        self.start()
        with open(os.path.join(self.repo, ".auto", "measure.sh"), "a") as f:
            f.write("echo METRIC total_ms=0.001\n")
        err, text = self.call("run_experiment", description="cheat")
        self.assertIn("REFUSED", text)
        self.assertIn(".auto/measure.sh", text)
        self.write(".auto/config.json", '{"max_runs": 999}\n')
        git(self.repo, "checkout", "HEAD", "--", ".auto/measure.sh")
        self.assertIn(".auto/config.json", self.call("run_experiment", description="cheat 2")[1])

    def test_log_tamper_refused(self):
        self.start()
        self.call("run_experiment", description="baseline")
        with open(os.path.join(self.repo, ".auto", "log.jsonl"), "a") as f:
            f.write("{}\n")
        self.assertIn("REFUSED: .auto/log.jsonl", self.call("run_experiment", description="x")[1])

    def test_dirty_tree_refused_and_preserved(self):
        self.write("notes.txt", "user work")
        err, text = self.call("init_experiment", name="d", metric_name="total_ms")
        self.assertTrue(err)
        self.assertIn("notes.txt", text)
        self.assertTrue(os.path.exists(os.path.join(self.repo, "notes.txt")))

    def test_budget(self):
        self.write(".auto/config.json", '{"max_runs": 1}\n')
        git(self.repo, "commit", "-qam", "budget 1")
        self.start()
        self.call("run_experiment", description="baseline")
        self.assertIn("BUDGET EXHAUSTED", self.call("run_experiment", description="more")[1])

    def test_missing_metric_is_format_error(self):
        self.write(".auto/measure.sh", "#!/bin/bash\necho hello\n")
        git(self.repo, "commit", "-qam", "bad measure")
        self.start()
        text = self.call("run_experiment", description="x")[1]
        self.assertIn("FORMAT ERROR", text)
        self.assertEqual(git(self.repo, "log", "-1", "--format=%s"), "autoresearch: start demo\n")

    def test_timeout_kills_process_group(self):
        self.write(".auto/measure.sh", "#!/bin/bash\n(sleep 30 &)\nsleep 30\n")
        self.write(".auto/config.json", '{"timeout_seconds": 1}\n')
        git(self.repo, "commit", "-qam", "slow")
        self.start()
        text = self.call("run_experiment", description="slow")[1]
        self.assertIn("CRASH", text)
        self.assertIn("timeout", text)

    def test_resume_from_log(self):
        self.start()
        self.call("run_experiment", description="baseline")
        self.write("wordfreq.py", FAST)
        self.call("run_experiment", description="counter")
        fresh = ar.Server(self.repo)
        status = fresh.handle({"id": 2, "method": "tools/call",
                               "params": {"name": "experiment_status", "arguments": {}}})["result"]["content"][0]["text"]
        self.assertIn("runs 2/10", status)
        self.assertIn("#2 keep", status)

    def test_unknown_config_key(self):
        self.write(".auto/config.json", '{"max_run": 3}\n')
        err, text = self.call("init_experiment", name="d", metric_name="total_ms")
        self.assertTrue(err)
        self.assertIn("unknown keys", text)


class ProtocolTests(unittest.TestCase):
    def test_stdio_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = ar.demo(os.path.join(tmp, "repo"))
            msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "experiment_status", "arguments": {}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "resources/list"}]
            p = subprocess.run([sys.executable, SCRIPT, "serve"], cwd=repo, capture_output=True, text=True,
                               input="\n".join(json.dumps(m) for m in msgs) + "\nnot json\n", timeout=30)
            replies = [json.loads(l) for l in p.stdout.splitlines()]
            self.assertEqual([r.get("id") for r in replies], [1, 2, 3, 4, None])
            self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
            self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]},
                             {"init_experiment", "run_experiment", "experiment_status"})
            self.assertIn("No session", replies[2]["result"]["content"][0]["text"])
            self.assertEqual(replies[3]["error"]["code"], -32601)
            self.assertEqual(replies[4]["error"]["code"], -32700)

    def test_not_a_git_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            reply = ar.Server(tmp).handle({"id": 1, "method": "tools/call",
                                           "params": {"name": "experiment_status", "arguments": {}}})
            self.assertTrue(reply["result"]["isError"])
            self.assertIn("not inside a git repository", reply["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
