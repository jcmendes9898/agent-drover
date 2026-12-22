#!/usr/bin/env python3
"""Offline tests for the Codex coordinator: notices, model detection, resume. No Herdr calls."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "agent-drover" / "scripts"))
os.environ["DROVER_CONFIG"] = os.devnull + "/none"
os.environ.pop("CODEX_THREAD_ID", None)  # the tests act as a Claude Code chat unless they say otherwise
import doctor  # noqa: E402
import orch  # noqa: E402

orch.load_config()

STYLE = "\x1b[0m\x1b[38;2;214;219;229m\x1b[48;2;47;47;47m "
MARK = "\x1b[0m\x1b[1m\x1b[38;2;214;219;229m\x1b[48;2;47;47;47m›" + STYLE
HINT = "\x1b[0m\x1b[2m\x1b[38;2;214;219;229m\x1b[48;2;47;47;47mAsk Codex to do anything" + STYLE
EMPTY = f"some output\n{MARK}{HINT}   \n  GPT-6.1 Terra high\n"


def screen(typed):
    return f"some output\n{MARK}{typed}   \n  GPT-6.1 Terra high\n"


def cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = orch.main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


class Composer(unittest.TestCase):
    def test_only_the_dimmed_hint_counts_as_empty(self):
        self.assertTrue(orch.composer_empty(EMPTY))
        for typed in ("x", "Ask Codex to do anything", "$agent", ""):
            self.assertFalse(orch.composer_empty(screen(typed)), typed)

    def test_unknown_screens_are_never_empty(self):
        self.assertFalse(orch.composer_empty("no composer here"))
        self.assertFalse(orch.composer_empty("› 1. Trust and continue\n  2. Back"))


class FakeHerdr:
    """A coordinator chat: `states` and `screens` are consumed one per read, the last one repeats."""

    def __init__(self, states=("idle",), screens=(EMPTY,), prompt_errors=()):
        self.states, self.screens, self.errors, self.prompts = list(states), list(screens), list(prompt_errors), []

    def __call__(self, *a, **k):
        if a[:2] == ("agent", "get"):
            s = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            if s == "gone":
                raise orch.HerdrError("no such pane", "agent_not_found")
            return {"result": {"agent": {"agent_status": s}}}
        if a[:2] == ("agent", "read"):
            return {"text": self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]}
        if a[:2] == ("agent", "prompt"):
            if self.errors:
                raise orch.HerdrError("rejected", self.errors.pop(0))
            self.prompts.append((a[2], a[3]))
        return {}


class Notices(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env({"DROVER_HOME": self.tmp.name + "/home", "CODEX_THREAD_ID": "th-1", "HERDR_PANE_ID": "w1:p1"})
        ws = Path(self.tmp.name, "ws")
        ws.mkdir()
        _, out, _ = cli("init", ws, "--run-id", "r", "--no-git")
        self.run_dir = Path(out.splitlines()[1])
        sleep = mock.patch.object(orch.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def env(self, values):
        p = mock.patch.dict(os.environ, values)
        p.start()
        self.addCleanup(p.stop)

    def state(self):
        return json.loads((self.run_dir / "state.json").read_text())

    def deliver(self, fake):
        with mock.patch.object(orch, "herdr", side_effect=fake):
            orch.deliver_notices(self.run_dir)
        return fake.prompts

    def test_init_records_engine_and_pane(self):
        self.assertEqual(self.state()["coordinator"], {"engine": "codex"})
        self.assertEqual(self.state()["herdr"]["coordinator_pane"], "w1:p1")

    def test_notice_is_sent_once_and_mentions_the_skill(self):
        orch.add_notice(self.run_dir, "T3", "done")
        (pane, text), = self.deliver(FakeHerdr())
        self.assertEqual(pane, "w1:p1")
        self.assertTrue(text.startswith("$agent-drover "), text)
        self.assertIn(str(self.run_dir), text)
        self.assertIn("T3: done", text)
        self.assertEqual(self.deliver(FakeHerdr()), [])

    def test_pending_notices_travel_in_one_message(self):
        orch.add_notice(self.run_dir, "T1", "done")
        orch.add_notice(self.run_dir, "T2", "needs-input")
        (_, text), = self.deliver(FakeHerdr())
        self.assertIn("T1: done", text)
        self.assertIn("T2: needs-input", text)

    def test_waits_while_the_chat_is_busy_blocked_or_has_a_draft(self):
        orch.add_notice(self.run_dir, "T1", "done")
        fake = FakeHerdr(states=["working", "blocked", "idle"], screens=[screen("half a sentence"), EMPTY])
        self.assertEqual(len(self.deliver(fake)), 1)
        self.assertEqual((len(fake.states), len(fake.screens)), (1, 1))  # every obstacle was seen first

    def test_a_draft_that_starts_between_two_looks_holds_the_notice(self):
        orch.add_notice(self.run_dir, "T1", "done")
        fake = FakeHerdr(screens=[EMPTY, screen("h"), EMPTY])
        self.assertEqual(len(self.deliver(fake)), 1)
        self.assertEqual(len(fake.screens), 1)

    def test_rejected_notice_is_tried_again(self):
        orch.add_notice(self.run_dir, "T1", "done")
        self.assertEqual(len(self.deliver(FakeHerdr(prompt_errors=["agent_blocked"]))), 1)

    def test_closed_chat_keeps_the_notice_for_resume(self):
        orch.add_notice(self.run_dir, "T1", "done")
        self.assertEqual(self.deliver(FakeHerdr(states=["gone"])), [])
        self.env({"HERDR_PANE_ID": "w1:p7"})
        with mock.patch.object(orch, "herdr", return_value={"result": {"agents": []}}):
            _, out, _ = cli("resume", self.run_dir)
        self.assertIn("undelivered: T1: done", out)
        self.assertEqual(self.state()["herdr"]["coordinator_pane"], "w1:p7")
        self.assertEqual(self.deliver(FakeHerdr()), [])  # resume showed it, so it is not sent again

    def test_notice_interrupted_while_sending_is_shown_by_resume(self):
        orch.add_notice(self.run_dir, "T1", "done")
        orch.set_notices(self.run_dir, "pending", "sending")
        with mock.patch.object(orch, "herdr", return_value={"result": {"agents": []}}):
            self.assertIn("undelivered: T1: done", cli("resume", self.run_dir)[1])

    def test_offline_resume_changes_nothing(self):
        orch.add_notice(self.run_dir, "T1", "done")
        before = self.state()
        cli("resume", self.run_dir, "--offline")
        self.assertEqual(self.state(), before)

    def test_resume_from_the_other_engine_switches_how_to_wait(self):
        orch.add_notice(self.run_dir, "T1", "done")
        os.environ.pop("CODEX_THREAD_ID")
        with mock.patch.object(orch, "herdr", return_value={"result": {"agents": []}}):
            cli("resume", self.run_dir)
        self.assertEqual(self.state()["coordinator"], {"engine": "claude"})
        self.assertNotEqual(cli("watch", self.run_dir, "T1", "--notify")[0], 0)

    def task_with_agent(self):
        cli("task", "add", self.run_dir, "--id", "T1", "--title", "One", "--profile", "builder", "--files", "a")
        run = orch.Run(self.run_dir)
        with run.locked():
            run.state["agents"]["builder-001"] = {"profile": "builder", "state": "working", "pane": "w1:p2",
                                                  "label": "builder-001", "task": "T1"}
            run.state["tasks"]["T1"].update(agent="builder-001", phase="dispatched", attempt=1)

    def test_watch_notify_returns_at_once_and_starts_one_watcher(self):
        self.task_with_agent()
        with mock.patch.object(orch, "herdr", side_effect=FakeHerdr()), \
                mock.patch.object(orch.subprocess, "Popen", return_value=mock.Mock(pid=os.getpid())) as popen:
            self.assertEqual(cli("watch", self.run_dir, "T1", "--notify")[0], 0)
            self.assertIn("already", cli("watch", self.run_dir, "T1", "--notify")[1])
        self.assertEqual(popen.call_count, 1)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])

    def test_watcher_reports_the_outcome_and_its_own_failure(self):
        self.task_with_agent()
        fake = FakeHerdr()
        with mock.patch.object(orch, "herdr", side_effect=fake), \
                mock.patch.object(orch, "watch_once", return_value=("done", 0, "line")):
            cli("watch", self.run_dir, "T1", "--notify-child")
        self.assertIn("T1: done", fake.prompts[0][1])
        fake = FakeHerdr()
        with mock.patch.object(orch, "herdr", side_effect=fake), \
                mock.patch.object(orch, "watch_once", side_effect=orch.OrchError("lost the agent")):
            cli("watch", self.run_dir, "T1", "--notify-child")
        self.assertIn("lost the agent", fake.prompts[0][1])
        self.assertNotIn("T1", self.state()["watchers"])

    def test_sandboxed_herdr_gets_a_clear_message(self):
        self.task_with_agent()
        self.env({"CODEX_SANDBOX": "seatbelt"})
        denied = mock.Mock(returncode=1, stdout="", stderr='Error: Os { message: "Operation not permitted" }')
        with mock.patch.object(orch.subprocess, "run", return_value=denied):
            code, _, text = cli("watch", self.run_dir, "T1", "--notify")
        self.assertEqual(code, 1)
        self.assertIn("outside the sandbox", text)


class CodexChat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.dict(os.environ, {"CODEX_HOME": self.tmp.name, "CODEX_THREAD_ID": "abc"})
        p.start()
        self.addCleanup(p.stop)

    def session(self, *models):
        d = Path(self.tmp.name, "sessions", "2026", "01", "02")
        d.mkdir(parents=True, exist_ok=True)
        rows = [{"type": "turn_context", "payload": {"model": m, "effort": "high"}} for m in models]
        (d / "rollout-2026-01-02T00-00-00-abc.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n{cut")

    def test_model_comes_from_the_last_turn(self):
        self.session("gpt-6-luna", "gpt-6.1-terra")
        self.assertEqual(cli("coordinator")[0], 0)
        self.session("gpt-6.1-terra", "gpt-6-luna")
        code, out, _ = cli("coordinator")
        self.assertEqual(code, 7)
        self.assertIn("gpt-6-luna", out)
        self.assertIn("gpt-6.1-terra", out)

    def test_unknown_session_asks_the_user(self):
        code, out, _ = cli("coordinator")
        self.assertEqual((code, "unknown" in out), (7, True))

    def test_doctor_checks_the_engine_of_this_chat(self):
        cfg = json.loads(json.dumps(orch.CONFIG))
        cfg["engines"] = ["codex"]
        seen = []
        with mock.patch.object(doctor.shutil, "which", side_effect=lambda x: seen.append(x) or "/bin/" + x), \
                mock.patch.object(doctor, "herdr_answers", return_value=False), \
                mock.patch.object(doctor, "installed_skills", return_value=set()):
            rows = doctor.check(cfg, "codex")
        self.assertNotIn("claude", seen)
        self.assertTrue(any(level == "fail" and "sandbox" in m for level, m in rows))
        self.assertTrue(any("handoff" in m and m.startswith("Codex skill") for _, m in rows))


if __name__ == "__main__":
    unittest.main()
