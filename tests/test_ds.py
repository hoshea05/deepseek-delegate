"""Offline tests for ds.py. A scripted fake replaces the DeepSeek API.

Run: python3 -m unittest discover -s tests
"""
import contextlib
import datetime as dt
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
TMP_HOME = tempfile.mkdtemp(prefix="ds-home-")
os.environ["DS_DELEGATE_HOME"] = TMP_HOME
os.environ["DEEPSEEK_API_KEY"] = "sk-test-not-real"
os.environ.pop("DS_DELEGATE", None)

spec = importlib.util.spec_from_file_location("ds", ROOT / "skill" / "ds.py")
ds = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ds)


def tool_call(i, name, **args):
    return {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def reply(*calls, content=""):
    return {"model": "deepseek-flash", "choices": [{"message": {
        "role": "assistant", "content": content, "reasoning_content": "thinking...",
        "tool_calls": list(calls) or None}}],
        "usage": {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 800, "prompt_cache_miss_tokens": 200,
                  "completion_tokens": 100, "completion_tokens_details": {"reasoning_tokens": 40}}}


class FakeAPI:
    def __init__(self, script):
        self.script = list(script)
        self.payloads = []

    def __call__(self, cfg, key, payload):
        self.payloads.append(json.loads(json.dumps(payload)))
        return self.script.pop(0)


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout


def make_repo():
    d = Path(tempfile.mkdtemp(prefix="ds-repo-"))
    sh(d, "git", "init", "-q")
    sh(d, "git", "config", "user.email", "t@example.com")
    sh(d, "git", "config", "user.name", "t")
    (d / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    (d / ".env").write_text("SECRET=1\n")
    (d / ".gitignore").write_text(".env\n")
    sh(d, "git", "add", "calc.py", ".gitignore")
    sh(d, "git", "commit", "-qm", "init")
    return Path(os.path.realpath(d))


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ds.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def last_run_id():
    return max(ds.RUNS_DIR.iterdir(), key=lambda p: (p / "meta.json").stat().st_mtime_ns).name


class FlowTests(unittest.TestCase):
    def setUp(self):
        if ds.CONFIG_PATH.exists():
            ds.CONFIG_PATH.unlink()
        self.repo = make_repo()
        self.orig_chat = ds.chat

    def tearDown(self):
        ds.chat = self.orig_chat

    def test_write_retry_accept_never_touches_workdir_until_accept(self):
        (self.repo / "notes.txt").write_text("untracked but visible\n")      # untracked file is carried over
        (self.repo / "__pycache__").mkdir()
        (self.repo / "__pycache__" / "calc.cpython-312.pyc").write_bytes(b"\x00junk")  # junk is not
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a + b  # dirty\n")  # dirty change carried over
        ds.chat = FakeAPI([
            reply(tool_call(1, "read_file", path="calc.py"), tool_call(2, "read_file", path="notes.txt")),
            reply(tool_call(3, "edit_file", path="calc.py", old_string="return a + b  # dirty",
                            new_string="return a + b  # dirty\n\n\ndef sub(a, b):\n    return a - b")),
            reply(tool_call(4, "run_tests"), tool_call(8, "write_file", path="pkg/__pycache__/x.pyc", content="junk")),
            reply(tool_call(5, "finish", summary="added sub", tests="exit 0", concerns="none")),
        ])
        os.chdir(self.repo)
        code, out, err = run_cli("run", "--task", "add sub()", "--test-cmd", "python3 -c 'import calc; assert calc.sub(3,1)==2'")
        self.assertEqual(code, 0, err)
        self.assertIn("+def sub(a, b):", out)
        self.assertNotIn("notes.txt", out.split("-- Diffstat")[1])  # carried-over file is baseline, not a change
        self.assertNotIn("sub", (self.repo / "calc.py").read_text())     # user's tree untouched
        self.assertNotIn("pycache", out)
        rid = last_run_id()
        meta = ds.load_meta(rid)
        self.assertTrue(Path(meta["worktree"]).exists())
        # reasoning_content must be passed back on later calls
        self.assertEqual(ds.chat.payloads[1]["messages"][2]["reasoning_content"], "thinking...")
        # the API key never reaches the test subprocess env
        self.assertNotIn("DEEPSEEK_API_KEY", ds.scrubbed_env())

        ds.chat = FakeAPI([
            reply(tool_call(6, "edit_file", path="calc.py", old_string="return a - b",
                            new_string='"""Subtract."""\n    return a - b')),
            reply(tool_call(7, "finish", summary="docstring", tests="not run", concerns="none")),
        ])
        code, out, err = run_cli("retry", rid, "--feedback", "add a docstring")
        self.assertEqual(code, 0, err)
        self.assertIn("attempt=2", out)
        self.assertIn("Review feedback:\nadd a docstring", ds.chat.payloads[0]["messages"][-1]["content"])

        code, out, err = run_cli("accept", rid)
        self.assertEqual(code, 0, err)
        text = (self.repo / "calc.py").read_text()
        self.assertIn("def sub", text)
        self.assertIn("# dirty", text)
        self.assertEqual(sh(self.repo, "git", "log", "--oneline").count("\n"), 1)  # nothing committed
        self.assertEqual(sh(self.repo, "git", "diff", "--cached"), "")             # nothing staged
        self.assertFalse(Path(meta["worktree"]).exists())

        usage = [json.loads(l) for l in ds.USAGE_LOG.read_text().splitlines()]
        self.assertEqual(usage[-1]["attempt"], 2)
        self.assertNotIn("sk-test-not-real", ds.USAGE_LOG.read_text())

    def test_retry_limit(self):
        ds.save_config_field("max_retries", 0)
        ds.chat = FakeAPI([reply(tool_call(1, "finish", summary="x", tests="not run", concerns="none"))])
        os.chdir(self.repo)
        run_cli("run", "--task", "noop")
        code, _, err = run_cli("retry", last_run_id(), "--feedback", "again")
        self.assertEqual(code, 2)
        self.assertIn("retry limit", err)

    def test_discard(self):
        ds.chat = FakeAPI([
            reply(tool_call(1, "write_file", path="new.py", content="x = 1\n")),
            reply(tool_call(2, "finish", summary="x", tests="not run", concerns="none"))])
        os.chdir(self.repo)
        run_cli("run", "--task", "make new.py")
        rid = last_run_id()
        code, out, _ = run_cli("discard", rid)
        self.assertEqual(code, 0)
        self.assertFalse((self.repo / "new.py").exists())
        self.assertFalse(Path(ds.load_meta(rid)["worktree"]).exists())

    def test_secret_and_escape_blocked(self):
        ds.chat = FakeAPI([
            reply(tool_call(1, "read_file", path=".env"), tool_call(2, "read_file", path="../../etc/passwd"),
                  tool_call(3, "write_file", path=".git/config", content="x")),
            reply(tool_call(4, "finish", summary="x", tests="not run", concerns="none"))])
        os.chdir(self.repo)
        run_cli("run", "--task", "steal")
        tool_msgs = [m["content"] for m in ds.chat.payloads[1]["messages"] if m["role"] == "tool"]
        self.assertTrue(all(t.startswith("error:") for t in tool_msgs), tool_msgs)

    def test_readonly_has_no_write_tools(self):
        ds.chat = FakeAPI([
            reply(tool_call(1, "write_file", path="x.py", content="1")),
            reply(tool_call(2, "finish", summary="calc.py:1 defines add", tests="not run", concerns="none"))])
        os.chdir(self.repo)
        code, out, _ = run_cli("analyze", "--task", "what is in calc.py")
        self.assertEqual(code, 0)
        names = {t["function"]["name"] for t in ds.chat.payloads[0]["tools"]}
        self.assertEqual(names, {"list_files", "read_file", "grep", "finish"})
        self.assertFalse((self.repo / "x.py").exists())
        self.assertIn("calc.py:1", out)

    def test_blocklist_and_switch(self):
        ds.save_config_field("blocked_paths", [str(self.repo)])
        os.chdir(self.repo)
        code, _, err = run_cli("analyze", "--task", "x")
        self.assertEqual(code, 2)
        self.assertIn("BLOCKED", err)
        ds.save_config_field("blocked_paths", [])
        run_cli("off")
        code, _, err = run_cli("run", "--task", "x")
        self.assertEqual(code, 2)
        self.assertIn("OFF", err)
        run_cli("on")
        os.environ["DS_DELEGATE"] = "off"
        try:
            self.assertEqual(run_cli("analyze", "--task", "x")[0], 2)
        finally:
            os.environ.pop("DS_DELEGATE")

    def test_budget_stops_run(self):
        ds.save_config_field("max_cost_per_run", 0.0000001)
        ds.chat = FakeAPI([reply(tool_call(1, "list_files")), reply(tool_call(2, "list_files"))])
        os.chdir(self.repo)
        code, out, _ = run_cli("run", "--task", "loop forever")
        self.assertIn("status=budget_exceeded", out)
        self.assertEqual(len(ds.chat.payloads), 1)


class GuardTests(unittest.TestCase):
    def test_secret_names_blocked_in_any_case(self):
        for p in (".env", ".ENV", ".Env.Local", ".GIT/config", "a/.SSH/id", "Server.PEM"):
            self.assertTrue(ds.is_denied(Path(p)), p)
        self.assertFalse(ds.is_denied(Path(".env.example")))

    def test_certificate_error_is_not_retried(self):
        calls = []

        def bad_cert(*a, **k):
            calls.append(1)
            raise ds.urllib.error.URLError(ds.ssl.SSLCertVerificationError("bad cert"))
        with mock.patch.object(ds.urllib.request, "urlopen", bad_cert), \
                mock.patch.object(ds.time, "sleep"), self.assertRaises(ds.DSError):
            ds.chat(ds.load_config(), "k", {})
        self.assertEqual(len(calls), 1)


class FailureTests(unittest.TestCase):
    def test_api_failure_marks_failed_and_cleans_worktree(self):
        repo = make_repo()
        def boom(*a):
            raise ds.DSError("DeepSeek API call failed: network error")
        orig, ds.chat = ds.chat, boom
        try:
            os.chdir(repo)
            code, _, err = run_cli("run", "--task", "x")
        finally:
            ds.chat = orig
        self.assertEqual(code, 2)
        meta = ds.load_meta(last_run_id())
        self.assertEqual(meta["status"], "failed")
        self.assertFalse(Path(meta["worktree"]).exists())


class CostTests(unittest.TestCase):
    def test_peak_and_offpeak(self):
        cfg = ds.load_config()
        usage = {"prompt_cache_hit_tokens": 1_000_000, "prompt_cache_miss_tokens": 1_000_000,
                 "completion_tokens": 1_000_000}
        peak = dt.datetime(2026, 12, 1, 2, 0, tzinfo=dt.timezone.utc)      # Tue 02:00 UTC = 10:00 Beijing
        off = dt.datetime(2026, 12, 1, 14, 0, tzinfo=dt.timezone.utc)      # Tue 14:00 UTC = 22:00 Beijing
        weekend = dt.datetime(2026, 12, 5, 2, 0, tzinfo=dt.timezone.utc)   # Sat
        self.assertAlmostEqual(ds.call_cost(usage, "deepseek-flash", cfg, peak), 0.006 + 0.3 + 1.2)
        self.assertAlmostEqual(ds.call_cost(usage, "deepseek-flash", cfg, off), (0.006 + 0.3 + 1.2) / 2)
        self.assertAlmostEqual(ds.call_cost(usage, "deepseek-flash", cfg, weekend), (0.006 + 0.3 + 1.2) / 2)


if __name__ == "__main__":
    unittest.main()
