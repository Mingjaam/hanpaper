"""Antigravity (agy) provider without calling agy: the tool-blocking hook, hooks.json merging and event parsing.
Run: python -m unittest discover -s tests"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hanpaper")
sys.path.insert(0, HERE)
import agyguard  # noqa: E402
import llm  # noqa: E402


def read(f):
    with open(f, encoding="utf-8") as fh:
        return fh.read()


def write(f, text):
    with open(f, "w", encoding="utf-8") as fh:
        fh.write(text)


def call(name):
    return json.dumps({"toolCall": {"name": name, "args": {}}, "lastUserInput": '"name":"search_web"'})


class GuardTest(unittest.TestCase):
    def test_inactive_outside_hanpaper(self):
        self.assertIsNone(agyguard.decide(call("run_command"), {}))
        self.assertIsNone(agyguard.decide(call("run_command"), {"HANPAPER_AGY": "0"}))

    def test_denies_every_tool_in_hanpaper_runs(self):
        for name in ("run_command", "write_file", "view_file", "search_web", "anything_new"):
            d = agyguard.decide(call(name), {"HANPAPER_AGY": "1"})
            self.assertEqual(d["decision"], "deny", name)

    def test_web_tools_only_when_web_is_on(self):
        env = {"HANPAPER_AGY": "1", "HANPAPER_AGY_WEB": "1"}
        self.assertIsNone(agyguard.decide(call("search_web"), env))
        self.assertIsNone(agyguard.decide(call("read_url_content"), env))
        self.assertEqual(agyguard.decide(call("run_command"), env)["decision"], "deny")

    def test_unreadable_payload_is_denied(self):
        for bad in ("", "not json", "[]", '{"toolCall": null}'):
            self.assertEqual(agyguard.decide(bad, {"HANPAPER_AGY": "1"})["decision"], "deny")

    def test_script_as_agy_runs_it(self):
        env = dict(os.environ, HANPAPER_AGY="1")
        r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "agyguard.py")], input=call("run_command").encode(),
                           capture_output=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["decision"], "deny")
        env.pop("HANPAPER_AGY")
        r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "agyguard.py")], input=call("run_command").encode(),
                           capture_output=True, env=env, timeout=30)
        self.assertEqual((r.returncode, r.stdout), (0, b""))


class HooksFileTest(unittest.TestCase):
    def test_keeps_other_hooks_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, "config", "hooks.json")
            os.makedirs(os.path.dirname(f))
            mine = {"my-hook": {"Stop": [{"matcher": ".*", "hooks": [{"type": "command", "command": "echo hi"}]}]}}
            write(f, json.dumps(mine))
            with mock.patch.object(llm, "HOOKS_FILE", f):
                self.assertTrue(llm.install_guard())
                self.assertFalse(llm.install_guard())
            d = json.loads(read(f))
            self.assertEqual(d["my-hook"], mine["my-hook"])
            act = d[llm.GUARD_NAME]["PreToolUse"][0]
            self.assertEqual(act["matcher"], ".*")
            self.assertEqual(act["hooks"][0]["command"], llm._guard_cmd())

    def test_refuses_to_overwrite_a_broken_file(self):
        with tempfile.TemporaryDirectory() as td:
            f = os.path.join(td, "hooks.json")
            write(f, "{ not json")
            with mock.patch.object(llm, "HOOKS_FILE", f):
                with self.assertRaises(llm.LLMError):
                    llm.install_guard()
            self.assertEqual(read(f), "{ not json")


def lines(*events):
    return [(json.dumps(e) + "\n").encode() for e in events]


def step(i, kind, state="ACTIVE", **kw):
    return {"event": "step_update", "step_update": dict(step_index=i, state=state, step_type=kind, **kw)}


def result(response="", status="SUCCESS", **kw):
    return {"event": "result", "result": dict(status=status, response=response, **kw)}


class FakePopen:
    def __init__(self, out):
        self.stdin, self.stdout, self.stderr = io.BytesIO(), iter(out), io.BytesIO(b"")
        self.returncode = 0

    def wait(self):
        return 0

    def poll(self):
        return 0

    def kill(self):
        self.killed = True


class EventsTest(unittest.TestCase):
    def run_agy(self, out, fn, *a):
        with mock.patch.object(llm, "_ensure_guard"), mock.patch.object(llm, "_agy_exe", return_value="agy"), \
             mock.patch.object(llm.subprocess, "Popen", side_effect=lambda *x, **k: FakePopen(out)) as pop:
            return fn(*a), pop

    def test_complete_returns_the_final_response(self):
        out = lines(step(1, "agent_response", text_delta="안녕"), step(1, "agent_response", "DONE", text_delta="하세요\n"),
                    result("안녕하세요\n"))
        text, pop = self.run_agy(out, llm._agy_complete, "sys", "user", "gemini-4-neon-low", "low", 60)
        self.assertEqual(text, "안녕하세요")
        cmd, kw = pop.call_args[0][0], pop.call_args[1]
        self.assertEqual(kw["env"]["HANPAPER_AGY"], "1")
        self.assertEqual(kw["env"]["HANPAPER_AGY_WEB"], "0")
        self.assertIn("--sandbox", cmd)
        self.assertNotIn("--effort", cmd)              # the model id carries its level
        self.assertEqual(cmd[-1], "-p=")

    def test_stream_shows_web_search_and_separates_steps(self):
        out = lines(step(1, "agent_response", "DONE"),
                    step(2, "tool", tool_name="search_web", tool_info={"name": "search_web", "parameters": {"query": "rust version"}}),
                    step(2, "tool", "DONE", tool_name="search_web"),
                    step(3, "agent_response", text_delta="답"), result("답"))
        msgs = [{"role": "user", "content": "q"}]
        got, pop = self.run_agy(out, lambda: list(llm._agy_stream("sys", msgs, "m", None, True, None)))
        self.assertEqual(got, [{"tool": "WebSearch", "arg": "rust version"}, "답"])
        self.assertEqual(pop.call_args[1]["env"]["HANPAPER_AGY_WEB"], "1")

    def test_a_tool_that_ran_stops_the_run(self):
        out = lines(step(2, "tool", "DONE", tool_name="run_command"), result("x"))
        with self.assertRaises(llm.LLMError):
            self.run_agy(out, llm._agy_complete, "s", "u", "m", None, 60)

    def test_web_search_without_web_stops_the_run(self):
        out = lines(step(2, "tool", "DONE", tool_name="search_web"), result("x"))
        with self.assertRaises(llm.LLMError):
            self.run_agy(out, llm._agy_complete, "s", "u", "m", None, 60)

    def test_denied_tool_is_fine(self):
        out = lines(step(2, "tool", "ERROR", tool_name="run_command"), step(3, "agent_response", text_delta="ok"), result("ok"))
        text, _ = self.run_agy(out, llm._agy_complete, "s", "u", "m", None, 60)
        self.assertEqual(text, "ok")

    def test_error_result_is_reported(self):
        out = lines(result(status="ERROR", error="RESOURCE_EXHAUSTED: quota"))
        with self.assertRaises(llm.LLMError) as cm:
            self.run_agy(out, llm._agy_complete, "s", "u", "m", None, 60)
        self.assertIn("한도", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
