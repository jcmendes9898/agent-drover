#!/usr/bin/env python3
"""Offline tests for orch.py and panel.py. No Herdr calls, no Git writes.

Run: python3 tests/test_orch.py -v
Set ORCH_TEST_REPO=<git repo> to also exercise the read-only baseline.
"""

import io
import json
import re
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills" / "agent-drover" / "scripts"))
os.environ["DROVER_CONFIG"] = os.devnull + "/none"  # never read the developer's own configuration
os.environ.pop("CODEX_THREAD_ID", None)  # the tests act as a Claude Code chat unless they say otherwise
import orch  # noqa: E402
import panel  # noqa: E402

orch.load_config()


def orch_ts(ts):
    return panel.parse_ts(ts)


def run_cli(*args):
    """Call orch.main in-process; return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = orch.main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


def write_result(run, tid, attempt, status, steps=(True, False), header_attempt=None, changed=()):
    boxes = "\n".join(f"- [{'x' if s else ' '}] {i + 1}. step" for i, s in enumerate(steps))
    files = "\n".join(f"- {c}" for c in changed) or "- none"
    Path(run, "results", f"{tid}-a{attempt}.md").write_text(
        f"---\ntask-id: {tid}\nattempt: {header_attempt or attempt}\nstatus: {status}\n---\n"
        f"# Result\n\n## Steps\n\n{boxes}\n\n## Changed files\n\n{files}\n\n## Notes\n")


class OrchOffline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name, "home")
        patcher = mock.patch.dict(os.environ, {"DROVER_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ws = Path(self.tmp.name, "ws")
        self.ws.mkdir()
        code, out, _ = run_cli("init", self.ws, "--run-id", "test-run", "--no-git")
        self.assertEqual(code, 0)
        self.run_dir = Path(out.splitlines()[1])
        run_cli("task", "add", self.run_dir, "--id", "T1", "--title", "First", "--profile", "builder",
                "--files", "a.ts")
        run_cli("task", "add", self.run_dir, "--id", "T2", "--title", "Second", "--profile", "helper",
                "--files", "b.ts", "--depends-on", "T1")
        run_cli("task", "add", self.run_dir, "--id", "T3", "--title", "Third", "--profile", "engineer",
                "--files", "c.ts", "--depends-on", "T1,T2")

    def tearDown(self):
        self.tmp.cleanup()

    def state(self):
        return json.loads((self.run_dir / "state.json").read_text())

    def finish(self, tid, status="done"):
        run_cli("brief", self.run_dir, tid)
        n = self.state()["tasks"][tid]["attempt"]
        write_result(self.run_dir, tid, n, status, changed=[f"{tid}.ts"])
        return run_cli("collect", self.run_dir, tid)

    def ready(self):
        return run_cli("task", "ready", self.run_dir)[1].split()

    def test_init_tree(self):
        for d in ("baseline", "briefs", "results", "requests", "runner-logs"):
            self.assertTrue((self.run_dir / d).is_dir(), d)
        self.assertTrue((self.run_dir / "handoff.md").exists())
        self.assertEqual(self.state()["run_id"], "test-run")

    def test_ready_order_follows_dependencies(self):
        self.assertEqual(self.ready(), ["T1"])
        self.assertEqual(self.finish("T1")[0], 0)
        self.assertEqual(self.ready(), ["T2"])
        self.assertEqual(self.state()["tasks"]["T3"]["phase"], "waiting")
        self.finish("T2")
        self.assertEqual(self.ready(), ["T3"])

    def test_cycle_rejected(self):
        code, _, err = run_cli("task", "set", self.run_dir, "T1", "--depends-on", "T3")
        self.assertEqual(code, orch.EXIT_GRAPH)
        self.assertIn("cycle", err)
        self.assertEqual(self.state()["tasks"]["T1"]["depends_on"], [])

    def test_unknown_dependency_rejected(self):
        code, _, err = run_cli("task", "add", self.run_dir, "--id", "T9", "--title", "x", "--depends-on", "T42")
        self.assertEqual(code, orch.EXIT_GRAPH)
        self.assertNotIn("T9", self.state()["tasks"])

    def test_stale_attempt_result_ignored(self):
        run_cli("brief", self.run_dir, "T1")
        run_cli("brief", self.run_dir, "T1")  # attempt 2 supersedes attempt 1
        self.assertEqual(self.state()["tasks"]["T1"]["attempt"], 2)
        write_result(self.run_dir, "T1", 2, "done", header_attempt=1)  # agent wrote the old attempt
        _, out, _ = run_cli("collect", self.run_dir, "T1")
        self.assertIn("ignored", out)
        self.assertEqual(self.state()["tasks"]["T1"]["phase"], "pending")
        events = [json.loads(l) for l in (self.run_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1]["type"], "result-ignored")
        write_result(self.run_dir, "T1", 2, "done")
        run_cli("collect", self.run_dir, "T1")
        self.assertEqual(self.state()["tasks"]["T1"]["phase"], "done")
        _, out, _ = run_cli("collect", self.run_dir, "T1")  # duplicate
        self.assertIn("duplicate", out)

    def test_failed_dependency_holds_dependents(self):
        self.finish("T1", "failed")
        self.assertEqual(self.ready(), [])
        t2 = self.state()["tasks"]["T2"]
        self.assertEqual(t2["phase"], "waiting")
        self.assertIn("T1", t2["reason"])
        code, _, _ = run_cli("brief", self.run_dir, "T2")
        self.assertEqual(code, orch.EXIT_GRAPH)

    def test_needs_input_keeps_task_open(self):
        run_cli("brief", self.run_dir, "T1")
        write_result(self.run_dir, "T1", 1, "needs-input")
        Path(self.run_dir, "requests", "T1-1.md").write_text("---\ntask-id: T1\n---\n")
        run_cli("collect", self.run_dir, "T1")
        t = self.state()["tasks"]["T1"]
        self.assertEqual(t["phase"], "in_progress")
        self.assertTrue(t["requests"][0].endswith("T1-1.md"))

    def test_steps_and_changed_files_from_result(self):
        self.finish("T1")
        t = self.state()["tasks"]["T1"]
        self.assertEqual((t["steps_done"], t["steps_total"]), (1, 2))
        self.assertEqual(t["changed_files"], ["T1.ts"])

    def test_status_line_matches_state(self):
        self.finish("T1")
        _, out, _ = run_cli("status", self.run_dir)
        self.assertEqual(out.strip(), "Iteration 1: 1/3 tasks done; T3 waits for T2")
        st = self.state()
        self.assertEqual(sum(t["phase"] == "done" for t in st["tasks"].values()), 1)

    def panel_text(self, width=100):
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            panel.main([str(self.run_dir), "--once", "--width", str(width)])
        return out.getvalue()

    def link_agent(self, tid, name, astate, phase=None):
        self.add_agent(name, state=astate)
        st = self.state()
        st["tasks"][tid]["agent"] = name
        st["agents"][name]["task"] = tid
        if phase:
            st["tasks"][tid]["phase"] = phase
        (self.run_dir / "state.json").write_text(json.dumps(st))

    def cards(self):
        a = panel.Analysis(self.state(), [], 1.8e9, None)
        return a, panel.grid_items(a)

    def test_panel_done_task_and_its_done_agent_is_one_card(self):
        self.finish("T1")
        self.link_agent("T1", "plan-architect", "done")
        a, items = self.cards()
        self.assertEqual([i["sec"] for i in items if i["id"] in ("T1", "plan-architect")], ["done"])
        self.assertEqual(a.finished, [])
        self.assertNotIn("finished", self.panel_text())

    def test_panel_waiting_task_and_its_idle_agent_adds_no_card(self):
        self.link_agent("T2", "helper-1", "waiting")
        a, items = self.cards()
        self.assertEqual(a.idle, [])
        self.assertNotIn("helper-1", [i["id"] for i in items])
        self.assertNotIn("idle", self.panel_text())

    def test_panel_done_task_with_blocked_agent_still_needs_you(self):
        self.finish("T1")
        self.link_agent("T1", "stuck", "blocked")
        a, items = self.cards()
        self.assertEqual([x["name"] for x in a.blocked_agents], ["stuck"])
        self.assertEqual(a.needs_n, 1)
        self.assertIn("stuck", [i["id"] for i in items if i["sec"] == "needs"])

    def test_panel_verify_node_is_runner_with_verify(self):
        run_cli("task", "add", self.run_dir, "--id", "V1", "--title", "Verify build", "--kind", "verify")
        st = self.state()
        st["tasks"]["V1"].update(phase="in_progress", profile=None, agent=None)
        (self.run_dir / "state.json").write_text(json.dumps(st))
        a = panel.Analysis(self.state(), [], 1.8e9, None)
        item = next(i for i in panel.grid_items(a) if i["id"] == "V1")
        self.assertEqual(item["char"], "Runner")
        self.assertIn("verify", item["l2"])
        line = next(l for l in self.panel_text().splitlines() if "V1" in l)
        self.assertIn("Runner", line)
        self.assertIn("verify", line)

    def test_panel_render_matches_state(self):
        self.finish("T1")
        self.add_agent("old-worker", state="done")  # terminated: hidden, only counted
        self.add_agent("spare-worker", state="waiting")  # live, no task: counted as idle
        text = self.panel_text()
        lines = text.splitlines()
        self.assertTrue(lines[0].startswith("Team-Watch · test-run · iteration 1 · intake"))
        self.assertIn("███░░░░░░░ 1/3 tasks · 0 needs you · 0 running · 2 waiting", text)
        self.assertNotIn("\x1b[", text)  # NO_COLOR and not a TTY
        self.assertTrue(all(len(l) <= 100 for l in lines), [l for l in lines if len(l) > 100])
        self.assertIn("COMPLETED  ✓ T1   +2 idle", text)
        waiting = [l for l in lines if l.startswith(" ◌")]
        self.assertEqual([l.split()[1] for l in waiting], ["T2", "T3"])  # dependency order
        self.assertIn("(Helper)", waiting[0])
        self.assertIn("ready", waiting[0])
        self.assertIn("waits for T2", waiting[1])
        self.assertNotIn("RUNNERS", text)  # no runners, no requests
        self.assertIn("LAST", text)
        self.assertEqual(lines[-1], "resume: /agent-drover resume test-run")

    def test_panel_needs_you_running_and_colour_width(self):
        st = self.state()
        st["agents"]["w1"] = {"name": "w1", "label": "w1", "profile": "builder", "character": "Builder",
                              "state": "working", "task": "T1", "pane": "w5:pA"}
        st["agents"]["w2"] = {"name": "w2", "label": "w2", "profile": "helper", "character": "Helper",
                              "state": "blocked", "task": None, "pane": "w5:pB", "blocked_reason": "trust"}
        st["tasks"]["T1"].update(phase="in_progress", agent="w1", attempt=1, steps_done=3, steps_total=5,
                                 title="A very long title " * 10)
        events = [{"seq": 1, "ts": "2026-11-12T10:00:00Z", "type": "dispatched", "task": "T1", "attempt": 1}]
        now = orch_ts("2026-11-12T10:06:40Z")
        rows = panel.render(st, events, width=80, color=True, now=now)
        lines = [l for _, l in rows]
        self.assertTrue(all(panel.visible_len(l) <= 80 for l in lines))
        joined = "\n".join(panel.ANSI_RE.sub("", l) for l in lines)
        self.assertIn("NEEDS YOU", joined)
        self.assertIn("w2", joined)
        self.assertIn("trust", joined)
        run_line = next(l for l in joined.splitlines() if l.startswith(" ●"))
        self.assertIn("███░░ 3/5", run_line)
        self.assertIn("6m40s ", run_line)
        self.assertNotIn("quiet", run_line)
        later = panel.render(st, events, width=80, now=now + 300)  # 11m40s without activity
        self.assertIn("11m40s quiet", "\n".join(l for _, l in later))
        self.assertTrue(run_line.endswith("w5:pA"))
        self.assertIn("\x1b[36m●\x1b[0m", "\n".join(lines))  # glyph coloured, text not

    def test_panel_needs_input_task(self):
        st = self.state()
        st["agents"]["w1"] = {"name": "w1", "label": "w1", "profile": "builder", "character": "Builder",
                              "state": "waiting", "task": "T1", "pane": "w5:pA"}
        st["tasks"]["T1"].update(phase="in_progress", agent="w1", result_status="needs-input",
                                 requests=["/x/requests/T1-1.md"])
        text = "\n".join(l for _, l in panel.render(st, [], width=100))
        self.assertIn("1 needs you", text)
        self.assertIn("needs-input  requests/T1-1.md", text)

    def test_plan_import_and_conflict_warning(self):
        plan = Path(self.tmp.name, "plan.md")
        plan.write_text((orch.TEMPLATES / "plan.md").read_text()
                        .replace("### T1:", "### A1:").replace("### T2:", "### A2:")
                        .replace("depends-on: T1", "depends-on: none")
                        .replace("path/c.json", "path/a.ts"))
        code, out, err = run_cli("task", "import", self.run_dir, plan)
        self.assertEqual(code, 0, err)
        st = self.state()
        self.assertEqual(st["tasks"]["A1"]["steps_total"], 2)
        self.assertEqual(st["tasks"]["A1"]["docs"], "AGENTS.md, .agents/skills/<skill>")
        self.assertIn("A1 and A2 are independent but share path/a.ts", err)

    def test_plan_import_cycle_rejected(self):
        plan = Path(self.tmp.name, "plan.md")
        plan.write_text("## Tasks\n\n### B1: x\n- depends-on: B2\n\n### B2: y\n- depends-on: B1\n")
        code, _, err = run_cli("task", "import", self.run_dir, plan)
        self.assertEqual(code, orch.EXIT_GRAPH)
        self.assertNotIn("B1", self.state()["tasks"])

    def test_brief_fills_header_and_send_refuses_placeholders(self):
        _, out, _ = run_cli("brief", self.run_dir, "T1")
        brief = Path(out.strip())
        text = brief.read_text()
        self.assertIn("task-id: T1\nattempt: 1", text)
        self.assertIn("profiles/worker.md", text)
        self.assertNotIn("{{", text)
        st = self.state()  # register a fake agent without Herdr
        st["agents"]["worker-x"] = {"name": "worker-x", "profile": "builder", "state": "waiting"}
        (self.run_dir / "state.json").write_text(json.dumps(st))
        code, _, err = run_cli("send", self.run_dir, "T1", "--agent", "worker-x")
        self.assertEqual(code, 1)
        self.assertIn("<fill:", err)

    def test_done_task_never_rebriefed(self):
        self.finish("T1")
        code, _, err = run_cli("brief", self.run_dir, "T1")
        self.assertEqual(code, 1)
        self.assertIn("never re-sent", err)

    def test_runner_pool_picks_free_then_spawns_then_queues(self):
        st = {"agents": {}}
        self.assertEqual(orch.pick_runner(st), ("spawn", 1))
        for i in range(1, 7):
            st["agents"][f"runner-{i}"] = {"profile": "runner", "label": f"runner-{i}", "state": "running"}
        self.assertEqual(orch.pick_runner(st), ("queue", None))
        st["agents"]["runner-4"]["state"] = "free"
        self.assertEqual(orch.pick_runner(st), ("free", "runner-4"))
        del st["agents"]["runner-2"]
        st["agents"]["runner-4"]["state"] = "blocked"
        self.assertEqual(orch.pick_runner(st), ("spawn", 2))

    def test_runner_pool_ignores_closed_and_blocked_runners(self):
        def pool(state):
            return {"agents": {f"runner-{i:03d}": {"profile": "runner", "label": f"runner-{i:03d}", "state": state}
                               for i in range(1, 7)}}
        self.assertEqual(orch.pick_runner(pool("closed")), ("spawn", 7))
        self.assertEqual(orch.pick_runner(pool("blocked")), ("spawn", 7))
        self.assertEqual(orch.pick_runner(pool("done")), ("free", "runner-001"))  # pool closed, pane still open

    def test_open_panel_quotes_paths_with_spaces(self):
        with mock.patch.object(orch, "SKILL_DIR", Path("/a b/it's")):
            cmd = self.open_panel_cmd()
        self.assertEqual(shlex.split(cmd)[:3], ["python3", "/a b/it's/scripts/panel.py", str(self.run_dir.resolve())])

    def test_init_without_git_needs_an_explicit_flag(self):
        ws = Path(self.tmp.name, "plain")
        ws.mkdir()
        code, _, err = run_cli("init", ws)
        self.assertEqual(code, orch.EXIT_NOT_REPO)
        self.assertIn("--no-git", err)
        self.finish("T1")  # without Git, `changed` falls back to what the agents reported
        code, out, err = run_cli("changed", self.run_dir)
        self.assertEqual((code, out), (0, "T1.ts\n"), err)
        self.assertIn("no Git", err)

    def test_plan_import_needs_approval_of_the_same_text(self):
        plan = self.run_dir / "plan.md"
        plan.write_text("### A1: x\n- profile: builder\n")
        code, _, err = run_cli("task", "import", self.run_dir, plan)
        self.assertEqual(code, 1)
        self.assertIn("not approved", err)
        run_cli("run", self.run_dir, "--approve-plan")
        plan.write_text("### A1: changed\n- profile: builder\n")
        self.assertIn("changed after", run_cli("task", "import", self.run_dir, plan)[2])
        run_cli("run", self.run_dir, "--approve-plan")
        self.assertEqual(run_cli("task", "import", self.run_dir, plan)[0], 0)

    def test_new_dependency_moves_pending_task_back_to_waiting(self):
        run_cli("task", "add", self.run_dir, "--id", "T4", "--title", "x", "--profile", "helper")
        self.assertIn("T4", self.ready())
        run_cli("task", "set", self.run_dir, "T4", "--depends-on", "T1")
        self.assertNotIn("T4", self.ready())
        self.assertEqual(self.state()["tasks"]["T4"]["phase"], "waiting")

    def test_agent_tabs_open_in_the_coordinator_workspace(self):
        with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "w7"}):
            _, calls = self.spawn_cli("builder")
        create = [c for c in calls if c[:2] == ("tab", "create")][0]
        self.assertEqual(create[create.index("--workspace") + 1], "w7")

    def test_blocked_pane_is_read_from_the_visible_screen(self):
        def fake(*a, **k):
            if "visible" in a:
                return {"text": "Trust this folder? Your trust decision will be saved."}
            raise orch.HerdrError("cannot read 60 lines while x is blocked", "agent_not_idle")
        with mock.patch.object(orch, "herdr", side_effect=fake):
            self.assertEqual(orch.classify_blocker(orch.read_agent("x")), "trust")

    def test_claude_agents_get_file_rules_instead_of_extra_directories(self):
        for args in (orch.launch_args("builder", self.run_dir, "sid"), orch.resume_args("builder", "sid", self.run_dir)):
            self.assertNotIn("--add-dir", args)  # asks for confirmation in every new run directory
            allow = json.loads(args[args.index("--settings") + 1])["permissions"]["allow"]
            real = self.run_dir.resolve()
            self.assertIn(f"Read(/{real}/**)", allow)
            self.assertIn(f"Edit(/{real}/**)", allow)
            self.assertIn(f"Read(/{orch.SKILL_DIR}/**)", allow)
            self.assertNotIn(f"Edit(/{orch.SKILL_DIR}/**)", allow)

    def test_panel_card_of_a_runner_follows_its_exit_code(self):
        st = self.state()
        for rid, code in (("ok", "0"), ("bad", "1"), ("late", "timeout")):  # as written by collect_runner
            st["runner_requests"][rid] = {"id": rid, "state": "done", "exit_code": code, "runner": None, "cmd": "x"}
        keys = {i["id"]: i["key"] for i in panel.grid_items(panel.Analysis(st, [], 1.8e9, None))}
        self.assertEqual((keys["ok"], keys["bad"], keys["late"]), ("done", "failed", "failed"))

    def test_review_node_depends_on_iteration(self):
        code, _, _ = run_cli("task", "add", self.run_dir, "--id", "R1", "--title", "Review", "--kind", "review",
                             "--profile", "code-reviewer", "--depends-on", "@iteration")
        self.assertEqual(code, 0)
        self.assertEqual(self.state()["tasks"]["R1"]["depends_on"], ["T1", "T2", "T3"])

    def test_events_are_write_ahead_and_ordered(self):
        events = [json.loads(l) for l in (self.run_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["seq"] for e in events], list(range(1, len(events) + 1)))
        self.assertEqual(self.state()["seq"], events[-1]["seq"])

    def test_resume_offline_lists_open_tasks(self):
        self.finish("T1")
        code, out, _ = run_cli("resume", self.run_dir, "--offline")
        self.assertEqual(code, 0)
        self.assertNotIn("T1 [", out)
        self.assertIn("T2 [pending]", out)
        self.assertIn("T3 [waiting]", out)

    def test_changed_since_baseline(self):
        base = {"entries": {"old.txt": {"code": " M", "hash": "a"}, "gone.txt": {"code": " M", "hash": "b"}}}
        cur = {"entries": {"old.txt": {"code": " M", "hash": "a"}, "new.txt": {"code": "??", "hash": "c"}}}
        self.assertEqual(orch.changed_since(base, cur), ["gone.txt", "new.txt"])

    def open_panel_cmd(self, *args, env=None):
        calls = []
        res = {"result": {"pane": {"pane_id": "w1:p2"}}}
        with mock.patch.object(orch, "herdr", side_effect=lambda *a, **k: calls.append(a) or res), \
                mock.patch.dict(os.environ, {"DROVER_PANEL": "", **(env or {})}):
            code, _, err = run_cli("open-panel", self.run_dir, "--pane", "w1:p1", *args)
        self.assertEqual(code, 0, err)
        return [c for c in calls if c[:2] == ("pane", "run")][0][3]

    def test_open_panel_mode(self):
        self.assertIn("panel.py", self.open_panel_cmd())
        self.assertIn(" --kitty", self.open_panel_cmd())  # default: cards
        self.assertNotIn("--kitty", self.open_panel_cmd("--text"))
        self.assertEqual(self.state()["herdr"]["panel_mode"], "text")
        self.assertNotIn("--kitty", self.open_panel_cmd())  # recorded mode is reused
        self.assertNotIn("--kitty", self.open_panel_cmd(env={"DROVER_PANEL": "text"}))
        self.assertIn("--kitty", self.open_panel_cmd("--kitty"))  # explicit override
        self.assertIn("--kitty", self.open_panel_cmd())
        events = (self.run_dir / "events.jsonl").read_text()
        self.assertIn('"mode": "text"', events)

    # ------------------------------------------------ spawn refusal, phase, watch (Herdr mocked)

    def add_agent(self, name, state="waiting", pane="w5:p9"):
        st = self.state()
        st["agents"][name] = {"name": name, "label": name, "profile": "builder", "character": "Builder",
                              "kind": "claude", "state": state, "task": None, "pane": pane}
        (self.run_dir / "state.json").write_text(json.dumps(st))

    def spawn_cli(self, profile, *flags):
        """Run `spawn` with Herdr mocked; returns (name, calls)."""
        calls = []

        def fake(*a, **k):
            calls.append(a)
            pid = f"w5:p{len(self.state()['agents']) + 20 + len(calls)}"
            return {"result": {"pane": {"pane_id": pid}, "tab": {"tab_id": "t1"}, "root_pane": {"pane_id": pid}}}
        with mock.patch.object(orch, "herdr", side_effect=fake):
            code, out, err = run_cli("spawn", self.run_dir, profile, "--tab", "IMPLEMENTATION", *flags)
        self.assertEqual(code, 0, err)
        return out.strip(), calls

    def test_spawn_names_use_three_digit_counter_per_profile(self):
        self.assertEqual(self.spawn_cli("builder", "--fresh")[0], "builder-001")
        self.assertEqual(self.spawn_cli("builder", "--fresh")[0], "builder-002")
        self.assertEqual(self.spawn_cli("engineer")[0], "engineer-001")
        self.assertEqual(self.state()["counters"], {"builder": 2, "engineer": 1})
        self.assertEqual(self.state()["agents"]["builder-001"]["label"], "builder-001")

    def test_spawn_reuses_idle_agent_and_starts_new_when_busy(self):
        self.add_agent("builder-001", state="done")
        name, calls = self.spawn_cli("builder")
        self.assertEqual(name, "builder-001")
        self.assertEqual(calls, [])  # no pane, no agent start
        self.assertIn('"agent-reused"', (self.run_dir / "events.jsonl").read_text())
        st = self.state()
        st["agents"]["builder-001"]["state"] = "working"
        st["counters"] = {"builder": 1}
        (self.run_dir / "state.json").write_text(json.dumps(st))
        self.assertEqual(self.spawn_cli("builder")[0], "builder-002")

    def test_spawn_skips_blocked_and_failed_agents(self):
        for n, s in (("builder-001", "blocked"), ("builder-002", "failed")):
            self.add_agent(n, state=s)
        st = self.state()
        st["counters"] = {"builder": 2}
        (self.run_dir / "state.json").write_text(json.dumps(st))
        self.assertEqual(self.spawn_cli("builder")[0], "builder-003")

    def test_spawn_reviewer_is_always_fresh_and_closes_old(self):
        first, _ = self.spawn_cli("code-reviewer")
        second, calls = self.spawn_cli("code-reviewer")
        self.assertEqual((first, second), ("code-reviewer-001", "code-reviewer-002"))
        self.assertIn(("pane", "close", self.state()["agents"][first]["pane"]), calls)
        ag = self.state()["agents"]
        self.assertEqual((ag[first]["state"], ag[second]["state"]), ("closed", "waiting"))
        self.assertNotIn(ag[first]["pane"], self.state()["herdr"]["tab_panes"]["IMPLEMENTATION"])

    def test_close_refuses_working_agent(self):
        self.add_agent("builder-001", state="working")
        with mock.patch.object(orch, "herdr", return_value={}):
            code, _, err = run_cli("close", self.run_dir, "builder-001")
        self.assertEqual(code, orch.EXIT_EXISTS)
        self.assertIn("is working", err)

    def test_open_panel_reset_closes_old_pane_and_names_team_watch(self):
        self.open_panel_cmd()
        calls = []
        res = {"result": {"pane": {"pane_id": "w1:p3"}}}
        with mock.patch.object(orch, "herdr", side_effect=lambda *a, **k: calls.append(a) or res):
            code, _, err = run_cli("open-panel", self.run_dir, "--pane", "w1:p1", "--reset")
        self.assertEqual(code, 0, err)
        self.assertIn(("pane", "close", "w1:p2"), calls)
        self.assertIn(("pane", "rename", "w1:p3", "Team-Watch"), calls)
        self.assertEqual(self.state()["herdr"]["panel_pane"], "w1:p3")

    def test_panel_hides_closed_agents(self):
        st = self.state()
        st["agents"]["old"] = {"name": "old", "label": "old", "profile": "builder", "character": "Builder",
                               "kind": "claude", "state": "closed", "task": None, "pane": "w5:p1"}
        a = panel.Analysis(st, [], 1.8e9, None)
        self.assertNotIn("old", [i["id"] for i in panel.grid_items(a)])

    def send_ready_brief(self, tid, kind=None):
        if kind:
            st = self.state()
            st["tasks"][tid]["kind"] = kind
            (self.run_dir / "state.json").write_text(json.dumps(st))
        _, out, _ = run_cli("brief", self.run_dir, tid)
        brief = Path(out.strip())
        brief.write_text(re.sub(r"<fill:[^>]*>", "x", brief.read_text()))
        self.add_agent("w1")
        with mock.patch.object(orch, "herdr", return_value={}):
            return run_cli("send", self.run_dir, tid, "--agent", "w1")

    def test_send_moves_run_phase_by_kind(self):
        self.assertEqual(self.send_ready_brief("T1")[0], 0)
        self.assertEqual(self.state()["phase"], "executing")
        run_cli("task", "add", self.run_dir, "--id", "R1", "--title", "Review", "--kind", "review",
                "--profile", "code-reviewer")
        self.send_ready_brief("R1")
        self.assertEqual(self.state()["phase"], "review")

    def test_agent_status_reads_real_herdr_json(self):
        res = {"id": "cli:agent:wait", "result": {"agent": {"agent": "claude", "agent_status": "idle",
               "agent_session": {"kind": "id"}, "pane_id": "w5:p2"}, "type": "agent_info"}}
        self.assertEqual(orch.agent_status(res), "idle")
        self.assertEqual(orch.agent_status({}), "unknown")

    def fake_wait(self, status):
        def herdr(*a, **k):
            if a[:2] == ("agent", "wait"):
                return {"result": {"agent": {"agent_status": status}, "type": "agent_info"}}
            return {"result": {"text": ""}}
        return herdr

    def test_watch_closes_task_from_valid_result_only(self):
        self.send_ready_brief("T1")
        write_result(self.run_dir, "T1", 1, "done")
        with mock.patch.object(orch, "herdr", side_effect=self.fake_wait("idle")):
            code, out, _ = run_cli("watch", self.run_dir, "T1", "--timeout", "1000")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["tasks"]["T1"]["phase"], "done")
        events = [json.loads(l) for l in (self.run_dir / "events.jsonl").read_text().splitlines()]
        wake = [e for e in events if e["type"] == "watch-wake"][-1]
        self.assertEqual(wake["herdr_state"], "idle")

    def test_watch_idle_without_result_blocks_agent(self):
        self.send_ready_brief("T1")  # result skeleton stays `in_progress`
        with mock.patch.object(orch, "herdr", side_effect=self.fake_wait("done")), \
                mock.patch.object(orch, "RESULT_RETRY_SECONDS", 0):
            code, out, _ = run_cli("watch", self.run_dir, "T1", "--timeout", "1000")
        self.assertEqual(code, orch.EXIT_BLOCKED)
        self.assertIn("idle without result", out)
        st = self.state()
        self.assertNotEqual(st["tasks"]["T1"]["phase"], "done")
        self.assertEqual(st["agents"]["w1"]["state"], "blocked")

    def test_runner_retry_needs_confirmation(self):
        req = self.run_dir / "requests" / "T1-1.md"
        req.write_text("---\ntask-id: T1\nkind: runner\ncmd: make deploy\nidempotent: no\n---\n")
        st = self.state()
        st["runner_requests"]["T1-1"] = {"id": "T1-1", "path": str(req), "task": "T1", "cmd": "make deploy",
                                         "idempotent": "no", "state": "done", "runner": None}
        (self.run_dir / "state.json").write_text(json.dumps(st))
        code, _, err = run_cli("runner", self.run_dir, str(req), "--retry")
        self.assertEqual(code, 1)
        self.assertEqual(self.state()["runner_requests"]["T1-1"]["state"], "confirm")
        text = self.panel_text()
        self.assertIn("make deploy (not idempotent)", text)
        self.assertNotIn("RUNNERS", text)

    @unittest.skipUnless(os.environ.get("ORCH_TEST_REPO"), "set ORCH_TEST_REPO for the read-only Git test")
    def test_baseline_read_only(self):
        repo = os.environ["ORCH_TEST_REPO"]
        before = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True,
                                env=orch.GIT_ENV).stdout
        code, out, err = run_cli("init", self.ws, "--run-id", "git-run", "--repo", repo)
        rd = Path(out.splitlines()[1])
        self.assertEqual(run_cli("baseline", rd)[0], 0)
        self.assertTrue((rd / "baseline" / "1.txt").exists())
        code, out, _ = run_cli("changed", rd)
        self.assertEqual((code, out), (0, ""))
        after = subprocess.run(["git", "-C", repo, "status", "--porcelain"], capture_output=True, text=True,
                               env=orch.GIT_ENV).stdout
        self.assertEqual(before, after)


class RunLocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name, "home")
        p = mock.patch.dict(os.environ, {"DROVER_HOME": str(self.home)})
        p.start()
        self.addCleanup(p.stop)

    def ws(self, *parts):
        d = Path(self.tmp.name, *parts)
        d.mkdir(parents=True)
        return d

    def test_init_path_under_home_slug(self):
        ws = self.ws("a", "proj")
        code, out, _ = run_cli("init", ws, "--run-id", "r1", "--no-git")
        self.assertEqual(code, 0)
        run_dir = Path(out.splitlines()[1])
        self.assertEqual(run_dir, orch.runs_root(ws) / "r1")
        self.assertEqual(run_dir.parent.parent.parent, self.home)
        self.assertTrue(run_dir.parent.parent.name.startswith("proj-"))
        self.assertEqual(run_dir.stat().st_mode & 0o777, 0o700)

    def test_nothing_created_in_workspace(self):
        ws = self.ws("proj")
        run_cli("init", ws, "--run-id", "r1", "--no-git")
        self.assertEqual(list(ws.iterdir()), [])

    def test_resolve_run_by_id_from_workspace_cwd(self):
        ws = self.ws("proj")
        run_cli("init", ws, "--run-id", "r1", "--no-git")
        old = os.getcwd()
        os.chdir(ws)
        try:
            with mock.patch.dict(os.environ):
                os.environ.pop("ORCH_WORKSPACE", None)
                self.assertEqual(orch.resolve_run("r1"), (orch.runs_root(ws) / "r1").resolve())
        finally:
            os.chdir(old)
        self.assertEqual(orch.resolve_run(str(orch.runs_root(ws) / "r1")), (orch.runs_root(ws) / "r1").resolve())

    def test_slug_differs_for_same_basename(self):
        a, b = self.ws("a", "proj"), self.ws("b", "proj")
        self.assertNotEqual(orch.runs_root(a), orch.runs_root(b))

    def test_codex_writable_roots_outside_tmp(self):
        with mock.patch.dict(os.environ, {"DROVER_HOME": "/Users/x/orch"}):
            args = orch.launch_args("code-reviewer", "/r", None)
        self.assertTrue(any("writable_roots" in a for a in args))
        with mock.patch.dict(os.environ, {"DROVER_HOME": "/tmp/x"}):
            self.assertFalse(any("writable_roots" in a for a in orch.launch_args("code-reviewer", "/r", None)))

    def test_runner_args_network_and_roots(self):
        home = str(Path("~").expanduser())
        with mock.patch.dict(os.environ, {"DROVER_HOME": "/Users/x/orch"}):
            args = orch.launch_args("runner", "/r", None)
            rev = orch.launch_args("code-reviewer", "/r", None)
        self.assertIn("sandbox_workspace_write.network_access=true", args)
        roots = [a for a in args if a.startswith("sandbox_workspace_write.writable_roots=")]
        self.assertEqual(len(roots), 1)
        self.assertEqual(json.loads(roots[0].split("=", 1)[1]),
                         [f"{home}/.gradle", f"{home}/.m2", f"{home}/.npm", "/Users/x/orch"])
        self.assertFalse(any("network_access" in a for a in rev))
        self.assertEqual([a for a in rev if "writable_roots" in a],
                         ['sandbox_workspace_write.writable_roots=["/Users/x/orch"]'])
        with mock.patch.dict(os.environ, {"DROVER_HOME": "/tmp/x"}):
            self.assertFalse(any("writable_roots" in a for a in orch.launch_args("plan-reviewer", "/r", None)))
            roots = [a for a in orch.launch_args("runner", "/r", None) if "writable_roots" in a]
            self.assertNotIn("/tmp/x", roots[0])


class PanelRightColumnTests(unittest.TestCase):
    def test_clock_and_pane_ids_survive_any_width(self):
        import json as _json, tempfile as _tf
        with _tf.TemporaryDirectory() as d:
            st = {"run_id": "R", "iteration": 1, "phase": "executing",
                  "agents": {"a": {"name": "a", "profile": "builder", "character": "Builder",
                                   "state": "working", "pane": "w9:p11"},
                             "b": {"name": "b", "profile": "runner", "character": "Runner", "label": "R1",
                                   "state": "blocked", "pane": "w9:q2", "blocked_reason": "x" * 150}},
                  "tasks": {"T1": {"id": "T1", "iteration": 1, "phase": "in_progress", "agent": "a",
                                   "profile": "builder", "title": "t" * 150, "attempt": 1, "steps_done": 1,
                                   "steps_total": 2, "requests": [], "deps": []},
                            "T2": {"id": "T2", "iteration": 1, "phase": "blocked", "agent": "b",
                                   "profile": "builder", "title": "u", "attempt": 1, "steps_done": 0,
                                   "steps_total": 0, "requests": [], "deps": [], "reason": "y" * 150}},
                  "runner_requests": {}}
            Path(d, "state.json").write_text(_json.dumps(st))
            clock = "12:20"
            now = panel.parse_ts("2026-01-01T12:20:00Z")
            for width in (80, 200):
                rows = panel.render(st, [], width=width - 1, now=now, run_dir=None)
                lines = [l for _, l in rows]
                self.assertTrue(all(len(l) <= width - 1 for l in lines))
                self.assertTrue(lines[0].endswith(datetime.fromtimestamp(now).strftime("%H:%M")))
                self.assertEqual(sum(l.endswith("w9:p11") for l in lines), 1)
                self.assertEqual(sum(l.endswith("w9:q2") for l in lines), 1)
                out = panel.frame_rows(d, width)
                self.assertTrue(all(len(l) <= width - 1 for l in out))


class PanelKittyAndRedrawTests(unittest.TestCase):
    def sim_state(self):
        return {"run_id": "R", "iteration": 1, "phase": "executing",
                "agents": {"a": {"name": "b1", "profile": "builder", "character": "Builder",
                                 "state": "working", "pane": "w9:p11"}},
                "tasks": {"T1": {"id": "T1", "iteration": 1, "phase": "in_progress", "agent": "a",
                                 "profile": "builder", "title": "Add endpoint", "attempt": 1,
                                 "steps_done": 1, "steps_total": 2, "requests": [], "deps": []},
                          "T2": {"id": "T2", "iteration": 1, "phase": "pending", "agent": None,
                                 "profile": "code-reviewer", "title": "Review", "attempt": 0,
                                 "steps_done": 0, "steps_total": 0, "requests": [], "deps": ["T1"]}},
                "runner_requests": {}}

    def tier_state(self):
        st = self.sim_state()
        st["tasks"]["T2"].update(phase="pending")
        st["agents"]["a"]["name"] = "sim-b1"
        for i, ph in ((3, "failed"), (4, "blocked"), (5, "failed"), (6, "in_progress"), (7, "pending"),
                      (8, "in_progress"), (9, "done")):
            st["tasks"][f"T{i}"] = dict(st["tasks"]["T1"], id=f"T{i}", title=f"Task {i}", phase=ph,
                                        reason="why")
        st["agents"]["idle1"] = {"name": "idle1", "profile": "helper", "character": "Helper", "state": "idle"}
        return st

    def frames(self, st, width, height, kitty=True):
        import json as _json, tempfile as _tf
        with _tf.TemporaryDirectory() as d:
            Path(d, "state.json").write_text(_json.dumps(st))
            return panel.frame_rows(d, width, kitty, height)

    def test_grid_200x31(self):
        lines, cards = self.frames(self.tier_state(), 200, 31)
        self.assertLessEqual(len(lines), 31)
        self.assertTrue(lines[0].startswith("Team-Watch ·"))
        self.assertGreaterEqual(len(cards), 8)
        self.assertTrue(all(len(l) <= 199 for l in lines))
        self.assertLessEqual(sum(l.count("COMPLETED") for l in lines), 1)
        self.assertTrue(all(l.count("COMPLETED") <= 1 for l in lines))
        # several cards per row: some line index repeats with different columns
        cols = {}
        for i, _, c in cards:
            cols.setdefault(i, []).append(c)
        self.assertTrue(any(len(v) >= 2 for v in cols.values()))
        # each card is 4 text lines under a heading; sprite col matches the text column
        for i, _, c in cards:
            self.assertTrue(lines[i][c + panel.SPRITE_PAD:].strip(), lines[i])

    def test_grid_80_one_card_per_row(self):
        lines, cards = self.frames(self.tier_state(), 80, 200)
        self.assertEqual({c for _, _, c in cards}, {0})
        self.assertEqual(len({i for i, _, _ in cards}), len(cards))
        self.assertEqual(panel.grid_geometry(79)[1], 1)
        self.assertEqual(panel.grid_geometry(199)[1], 4)

    def test_grid_drops_lowest_priority_first_with_more_line(self):
        lines, cards = self.frames(self.tier_state(), 80, 20)
        self.assertLessEqual(len(lines), 20)
        text = "\n".join(lines)
        self.assertIn("NEEDS YOU", text)
        self.assertRegex(text, r"\+\d+ more: .*T")
        self.assertNotIn("COMPLETED", text.split("+")[0])

    def runner_state(self):
        st = self.tier_state()
        st["agents"]["rr1"] = {"name": "rr1", "profile": "runner", "character": "Runner", "label": "rr1",
                               "state": "running", "pane": "w9:q1", "task": "R1"}
        st["agents"]["rr2"] = {"name": "rr2", "profile": "runner", "character": "Runner", "label": "rr2",
                               "state": "free", "pane": "w9:q2", "task": None}
        st["runner_requests"] = {
            "R1": {"id": "R1", "cmd": "make build", "state": "running", "runner": "rr1",
                   "started": "2026-01-01T12:00:00Z"},
            "R2": {"id": "R2", "cmd": "make deploy", "state": "confirm", "runner": None},
            "R3": {"id": "R3", "cmd": "make lint", "state": "queued", "runner": None},
            "R4": {"id": "R4", "cmd": "make test", "state": "done", "runner": "rr2", "exit_code": 0,
                   "started": "2026-01-01T12:00:00Z", "finished": "2026-01-01T12:03:00Z"}}
        return st

    def test_sections_by_state_no_runners_section(self):
        st = self.runner_state()
        for kitty, width in ((False, 120), (True, 200)):
            lines, cards = self.frames(st, width, 100, kitty=kitty)
            text = "\n".join(lines)
            self.assertNotIn("RUNNERS", text)
            self.assertNotIn("\nDONE", text)
            heads = [i for i, l in enumerate(lines) if re.match(r"(NEEDS YOU|RUNNING|WAITING|COMPLETED)\b", l)]
            names = [lines[i].split()[0] for i in heads]
            self.assertEqual(names, ["NEEDS", "RUNNING", "WAITING", "COMPLETED"])
            sec = {}
            for k, i in enumerate(heads):
                end = heads[k + 1] if k + 1 < len(heads) else len(lines)
                sec[names[k]] = "\n".join(lines[i:end])
            self.assertRegex(sec["RUNNING"], r"\bR1\b")
            self.assertRegex(sec["NEEDS"], r"\bR2\b")
            self.assertRegex(sec["WAITING"], r"\bR3\b")
            self.assertRegex(sec["COMPLETED"], r"\bR4\b")
            self.assertEqual("free runner" in lines[-1], not kitty)  # text footer only; cards in card mode
        _, cards = self.frames(st, 200, 100)
        self.assertIn("runner:done", [n for _, n, _ in cards])

    def test_done_card_uses_done_sheet_and_single_done_heading(self):
        lines, cards = self.frames(self.tier_state(), 200, 100)
        self.assertIn("builder:done", [n for _, n, _ in cards])
        heads = [l for l in lines if l.startswith("COMPLETED")]
        self.assertEqual(len(heads), 1)
        self.assertEqual(heads[0].strip(), "COMPLETED 1")  # no agent counts on the heading
        sp = panel.Sprites()
        for k in ("builder", "builder:done", "runner", "runner:idle", "runner:done"):
            self.assertIn(k, sp.sheets)
        self.assertEqual(len({s["id"] for s in sp.sheets.values()}), len(sp.sheets))

    def test_text_mode_has_single_done_line_and_narrow_kitty_is_text(self):
        text, cards = self.frames(self.tier_state(), 100, None, kitty=False)
        self.assertEqual(cards, [])
        self.assertEqual(sum(l.startswith("COMPLETED") for l in text), 1)
        narrow, ncards = self.frames(self.tier_state(), 59, None, kitty=True)
        self.assertEqual(ncards, [])

    def test_sprite_escape_uses_place_with_stable_ids(self):
        sp = panel.Sprites()
        self.assertIn("builder", sp.sheets)
        first = sp.transmit("builder")
        self.assertIn("a=t,f=100,t=f,i=", first)
        self.assertEqual(sp.transmit("builder"), "")  # sheet sent once
        i = sp.sheets["builder"]["id"]
        for now in (0.0, 10.0):
            e = sp.place_cmd("builder", 1, now)
            self.assertIn(f"a=p,i={i},p=1,", e)
            self.assertIn("c=8,r=4,C=1,q=2", e)
        out = io.StringIO()
        sp.paint([(0, "builder", 0)], 0.0, (100, 30), out)
        self.assertTrue(out.getvalue().startswith(panel.DELETE_PLACEMENTS))
        out2 = io.StringIO()
        sp.paint([(0, "builder", 0)], 0.3, (100, 30), out2)  # same layout: only re-place
        self.assertNotIn("a=d", out2.getvalue())
        self.assertIn("a=p", out2.getvalue())
        out3 = io.StringIO()
        sp.paint([(0, "builder", 46)], 0.3, (100, 30), out3)  # moved column: delete then place
        self.assertIn("a=d,d=a", out3.getvalue())
        self.assertIn("\x1b[1;47H", out3.getvalue())

    def test_height_fit_kitty_and_text(self):
        import json as _json, tempfile as _tf
        st = self.sim_state()
        for i in range(3, 9):  # more tasks so full cards cannot fit
            st["tasks"][f"T{i}"] = dict(st["tasks"]["T1"], id=f"T{i}", title=f"Task {i}")
        st["tasks"]["T4"].update(phase="failed", reason="boom")
        with _tf.TemporaryDirectory() as d:
            Path(d, "state.json").write_text(_json.dumps(st))
            lines, cards = panel.frame_rows(d, 120, True, 31)
            self.assertLessEqual(len(lines), 31)
            self.assertTrue(lines[0].startswith("Team-Watch ·"))
            lines, cards = panel.frame_rows(d, 120, True, 12)
            self.assertLessEqual(len(lines), 12)
            self.assertTrue(lines[0].startswith("Team-Watch ·"))
            self.assertIn("NEEDS YOU", "\n".join(lines))
            self.assertTrue(lines[-1].startswith("resume:"))
            for h in (5, 20):
                self.assertLessEqual(len(panel.frame_rows(d, 100, True, h)[0]), h)
            # once-mode CLI honours --height
            out = io.StringIO()
            with redirect_stdout(out):
                panel.main([d, "--once", "--kitty", "--width", "120", "--height", "31"])
            plain = re.sub(r"\x1b_G[^\x1b]*\x1b\\", "", out.getvalue())
            self.assertLessEqual(len(plain.rstrip("\n").split("\n")), 31)
            self.assertTrue(plain.startswith("Team-Watch ·"))

    def agents_state(self):
        st = self.runner_state()
        st["agents"]["fin1"] = {"name": "fin1", "profile": "architect", "character": "Architect",
                                "label": "fin1", "state": "done", "pane": "w9:p20"}
        st["agents"]["fail1"] = {"name": "fail1", "profile": "helper", "character": "Helper",
                                 "label": "fail1", "state": "failed", "pane": "w9:p21"}
        return st

    def items_by_id(self, st):
        a = panel.Analysis(st, [], 1.8e9, None)
        return {i["id"]: i for i in panel.grid_items(a)}

    def test_sheet_per_state_and_cards_for_every_agent(self):
        it = self.items_by_id(self.agents_state())
        self.assertEqual(it["R1"]["sheet"], "runner")            # running
        self.assertEqual(it["T3"]["sheet"], "builder")           # needs you
        self.assertEqual(it["R3"]["sheet"], "runner:idle")       # queued request
        self.assertEqual(it["rr2"]["sheet"], "runner:idle")      # free runner
        self.assertEqual(it["rr2"]["sec"], "waiting")
        self.assertEqual((it["rr2"]["l2"], it["rr2"]["l3"]), ("idle · rr2", "free"))
        self.assertEqual(it["T7"]["sheet"], "builder:done" if it["T7"]["char"] == "Builder"
                         else it["T7"]["char"].lower() + ":done")  # other waiting cards
        self.assertTrue(it["T7"]["sheet"].endswith(":done"))
        self.assertEqual(it["idle1"]["sec"], "waiting")
        self.assertEqual(it["idle1"]["sheet"], "helper:done")
        self.assertEqual((it["idle1"]["l2"], it["idle1"]["l3"]), ("idle · idle1", "free"))
        self.assertEqual((it["fin1"]["sec"], it["fin1"]["sheet"], it["fin1"]["l2"]),
                         ("waiting", "architect:done", "idle · fin1"))  # done agent is reusable, so idle
        self.assertEqual(it["fail1"]["l2"], "failed · fail1")
        self.assertEqual(it["fail1"]["key"], "failed")
        self.assertEqual(it["R4"]["sheet"], "runner:done")
        sp = panel.Sprites()
        for i in it.values():
            self.assertIn(i["sheet"], sp.sheets)
        lines, cards = self.frames(self.agents_state(), 200, 200)
        text = "\n".join(lines)
        for ident in ("idle1", "rr2", "fin1", "fail1"):
            self.assertIn(ident, text)
        self.assertNotIn("free runner", text)

    def test_scroll_pins_needs_and_shows_hint_only_on_overflow(self):
        import json as _json, tempfile as _tf
        st = self.agents_state()
        with _tf.TemporaryDirectory() as d:
            Path(d, "state.json").write_text(_json.dumps(st))
            full, _, info = panel.frame_scroll(d, 200, True, 200)
            self.assertFalse(info["overflow"])
            self.assertNotIn("scroll", full[0])
            frames = {}
            for off in (0, 1, 2, 99):
                lines, cards, info = panel.frame_scroll(d, 200, True, 31, off)
                frames[off] = (lines, info)
                self.assertLessEqual(len(lines), 31)
                self.assertTrue(info["overflow"])
                self.assertIn("↑↓ scroll", lines[0])
                self.assertRegex(lines[0], r"↑ \d+ above · ↓ \d+ below")
                self.assertTrue(len(lines[0]) <= 199)
                self.assertTrue(any(l.startswith("NEEDS YOU") for l in lines))   # pinned
                self.assertTrue(lines[-1].startswith("resume:"))                 # footer fixed
                for i, _, c in cards:
                    self.assertTrue(lines[i].strip(), lines[i])
            self.assertIn("↑ 0 above", frames[0][0][0])
            self.assertEqual(frames[99][1]["offset"], frames[99][1]["maxoff"])  # clamped
            self.assertNotEqual(frames[0][0], frames[1][0])
            self.assertTrue(any(l.startswith("COMPLETED") for l in frames[99][0]))
            self.assertFalse(any(l.startswith("RUNNING") for l in frames[99][0]))  # scrolled past
            tl, tc, tinfo = panel.frame_scroll(d, 140, False, 12, 0)  # text mode scrolls too
            self.assertEqual(tc, [])
            self.assertTrue(tinfo["overflow"])
            self.assertLessEqual(len(tl), 12)
            self.assertIn("↑↓ scroll", tl[0])

    def test_key_parser_maps_sequences_to_offsets(self):
        info = {"page": 3, "maxoff": 10}
        ap = panel.apply_keys
        self.assertEqual(ap("j", 0, info), (1, False, False))
        self.assertEqual(ap("\x1b[B", 2, info), (3, False, False))
        self.assertEqual(ap("k", 0, info), (0, False, False))      # clamped
        self.assertEqual(ap("\x1b[A", 5, info), (4, False, False))
        self.assertEqual(ap("\x1b[6~", 1, info), (4, False, False))
        self.assertEqual(ap("\x1b[5~", 5, info), (2, False, False))
        self.assertEqual(ap("G", 0, info), (10, False, False))
        self.assertEqual(ap("g", 7, info), (0, False, False))
        self.assertEqual(ap("jjj", 0, info), (3, False, False))
        self.assertEqual(ap("\x1b[6~\x1b[6~\x1b[6~\x1b[6~", 0, info), (10, False, False))
        self.assertEqual(ap("q", 4, info)[1], True)
        self.assertEqual(ap("r", 4, info), (4, False, True))  # r asks for a refresh
        self.assertEqual(ap("x", 4, info), (4, False, False))      # unknown keys ignored

    def test_refresh_resends_sheets_and_placements(self):
        sp = panel.Sprites()
        cards = [(2, "builder", 0), (2, "runner:idle", 46)]
        out = io.StringIO()
        sp.paint(cards, 0.0, (100, 30), out)
        self.assertEqual(out.getvalue().count("a=t,"), 2)
        out2 = io.StringIO()
        sp.paint(cards, 0.3, (100, 30), out2)  # ordinary tick: no transmit, no delete
        self.assertNotIn("a=t", out2.getvalue())
        self.assertNotIn("a=d", out2.getvalue())
        sp.refresh()
        out3 = io.StringIO()
        sp.paint(cards, 0.6, (100, 30), out3)
        self.assertEqual(out3.getvalue().count("a=t,"), 2)
        self.assertTrue(out3.getvalue().startswith(panel.DELETE_PLACEMENTS))
        self.assertEqual(out3.getvalue().count("a=p,"), 2)
        scr = panel.Screen(io.StringIO())
        scr.paint(["a"], (100, 30))
        self.assertFalse(scr.paint(["a"], (100, 30)))
        scr.reset()
        self.assertTrue(scr.paint(["a"], (100, 30)))
        self.assertIn("\x1b[2J", scr.out.getvalue())  # reset() clears by default
        scr.reset(clear=False)
        scr.out.truncate(0), scr.out.seek(0)
        scr.paint(["a"], (100, 30))
        self.assertNotIn("\x1b[2J", scr.out.getvalue())

    def test_refresh_policy_triggers(self):
        pol = panel.RefreshPolicy(100.0)
        size = (177, 31)
        self.assertIsNone(pol.check(100.3, 0.3, size))           # first tick, ordinary
        self.assertIsNone(pol.check(100.6, 0.3, size))           # ordinary tick
        self.assertEqual(pol.check(130.0, 0.3, size), "clear")   # time gap: process was suspended
        self.assertIsNone(pol.check(130.3, 0.3, size))
        self.assertEqual(pol.check(130.6, 0.3, (120, 31)), "clear")  # size change
        t = 130.6
        seen = []
        for _ in range(80):                                      # periodic safety net
            t += 0.3
            seen.append(pol.check(t, 0.3, (120, 31)))
        self.assertEqual([x for x in seen if x], ["soft"])  # 24 s of ticks: one refresh, at 20 s
        self.assertIsNone(pol.check(t + 0.3, 0.3, (120, 31)))
        self.assertEqual(pol.check(t + 0.6, 0.3, (120, 31), manual=True), "clear")  # r key

    def test_loop_sends_sheets_only_on_refresh(self):
        import json as _json, tempfile as _tf
        with _tf.TemporaryDirectory() as d:
            Path(d, "state.json").write_text(_json.dumps(self.sim_state()))
            clock = {"t": 1000.0, "n": 0}

            def fake_sleep(_):
                clock["n"] += 1
                clock["t"] += 0.3 if clock["n"] != 10 else 60.0  # tick 10: the Mac slept for a minute
                if clock["n"] >= 14:
                    raise KeyboardInterrupt

            out = io.StringIO()
            with mock.patch.object(panel.time, "sleep", fake_sleep), \
                    mock.patch.object(panel.time, "time", lambda: clock["t"]), \
                    mock.patch.object(panel.sys, "stdin", io.StringIO()), redirect_stdout(out):
                panel.main([d, "--kitty", "--width", "100", "--height", "60"])
            text = out.getvalue()
            sends = [m.start() for m in re.finditer(r"a=t,", text)]
            n_sheets = len({m for m in re.findall(r"a=t,f=100,t=f,i=(\d+)", text)})
            self.assertEqual(len(sends), 2 * n_sheets)  # once at start, once after the gap
            self.assertEqual(text.count("a=d,d=a"), 2)

    def test_sprite_tick_moves_frames_when_text_unchanged(self):
        import json as _json, tempfile as _tf, itertools
        with _tf.TemporaryDirectory() as d:
            Path(d, "state.json").write_text(_json.dumps(self.sim_state()))
            tick = itertools.count()
            now = {"t": 100.0}
            seen = []

            def fake_sleep(_):
                now["t"] += 0.3
                if next(tick) >= 2:
                    raise KeyboardInterrupt

            out = io.StringIO()
            with mock.patch.object(panel.time, "sleep", fake_sleep), \
                    mock.patch.object(panel.time, "time", lambda: now["t"]), \
                    mock.patch.object(panel.sys, "stdin", io.StringIO()), redirect_stdout(out):
                panel.main([d, "--kitty", "--width", "100", "--height", "60"])
            places = re.findall(r"a=p,i=(\d+),p=(\d+),x=(\d+),y=(\d+)", out.getvalue())
            byp = {}
            for i, p_, x, y in places:
                byp.setdefault((i, p_), []).append((x, y))
            self.assertTrue(byp)
            moving = [v for v in byp.values() if len(v) >= 2 and len(set(v)) >= 2]
            self.assertTrue(moving, byp)

    def test_unchanged_rows_write_nothing(self):
        out = io.StringIO()
        s = panel.Screen(out)
        self.assertTrue(s.paint(["a", "b"], 80))
        first = out.getvalue()
        self.assertTrue(first.startswith("\x1b[H") and "\x1b[2J" not in first)
        self.assertEqual(first, "\x1b[Ha\x1b[K\nb\x1b[K\x1b[J")
        self.assertFalse(s.paint(["a", "b"], 80))
        self.assertEqual(out.getvalue(), first)
        self.assertTrue(s.paint(["a", "c"], 80))
        self.assertGreater(len(out.getvalue()), len(first))


if __name__ == "__main__":
    unittest.main()
