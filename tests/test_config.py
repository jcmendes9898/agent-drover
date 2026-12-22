#!/usr/bin/env python3
"""Offline tests for the configuration, the skill lists and the requirement check.

Run: python3 tests/test_config.py -v
"""

import io
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "agent-drover"
sys.path.insert(0, str(SKILL / "scripts"))
import config  # noqa: E402
import doctor  # noqa: E402
import orch  # noqa: E402

CLAUDE_ONLY, CODEX_ONLY = 'engines = ["claude"]\n', 'engines = ["codex"]\n'


def cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = orch.main([str(a) for a in args])
    return code, out.getvalue(), err.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.file = self.tmp / "conf" / "agents.toml"
        os.environ.pop("CODEX_THREAD_ID", None)  # these tests act as a Claude Code chat
        env = mock.patch.dict(os.environ, {"DROVER_CONFIG": str(self.file), "DROVER_HOME": str(self.tmp / "home")})
        env.start()
        self.addCleanup(env.stop)

    def own(self, text):
        self.file.parent.mkdir(exist_ok=True)
        self.file.write_text(text)

    def profiles(self, text=""):
        self.own(text)
        orch.load_config()
        return orch.PROFILES


class ConfigFileTests(Base):
    def rejects(self, text, *words):
        self.own(text)
        with self.assertRaises(config.ConfigError) as e:
            config.load()
        for w in words:
            self.assertIn(w, str(e.exception))

    def test_defaults_load_without_a_user_file(self):
        self.assertEqual(config.load()["engines"], ["claude", "codex"])

    def test_user_value_wins_and_the_rest_stays(self):
        self.own('[agents.builder]\nclaude = { effort = "high" }\n[rules]\nextra = ["No new tests."]\n')
        cfg = config.load()
        self.assertEqual(cfg["agents"]["builder"]["claude"], {"model": "claude-sonnet-5-6", "effort": "high"})
        self.assertEqual(cfg["agents"]["crafter"]["claude"]["effort"], "high")
        self.assertEqual(cfg["rules"]["extra"], ["No new tests."])

    def test_user_skill_list_replaces_the_default_list(self):
        self.own('[[agents.helper.skills]]\nname = "x"\ndescription = "d"\nload = "start"\n'
                 'claude = "x"\ncodex = "x"\nurl = "https://github.com/a/b"\n')
        cfg = config.load()
        self.assertEqual([s["name"] for s in cfg["agents"]["helper"]["skills"]], ["x"])
        self.assertGreater(len(cfg["agents"]["builder"]["skills"]), 1)

    def test_errors_name_the_key(self):
        self.rejects("engine = 1\n", "unknown key `engine`")
        self.rejects('[agents.biulder]\nengine = "claude"\n', "unknown key `agents.biulder`")
        self.rejects("[agents.builder]\nmodell = 1\n", "unknown key `agents.builder.modell`")
        self.rejects("engines = []\n", "`engines` needs at least one")
        self.rejects('engines = ["gemini"]\n', "gemini", "claude, codex")
        self.rejects('[agents.builder]\nclaude = { effort = "extreme" }\n', "agents.builder.claude.effort", "extreme")
        self.rejects('[agents.runner]\nmax = 0\n', "agents.runner.max")
        self.rejects('[agents.runner]\nmax = true\n', "agents.runner.max", "whole number")
        self.rejects('[agents.builder]\nengine = ""\n', "agents.builder.engine", "empty")
        self.rejects('[[agents.helper.skills]]\nname = "x"\n', "agents.helper.skills[0]", "url")
        self.rejects("engines = [\n", str(self.file))

    def test_broken_file_is_an_error_message_not_a_traceback(self):
        self.own("engines = 3\n")
        code, _, err = cli("status", self.tmp)
        self.assertEqual(code, 1)
        self.assertIn("error:", err)

    def test_init_copies_once_and_never_overwrites(self):
        self.assertEqual(cli("config", "init")[0], 0)
        self.assertEqual(self.file.read_text(), config.DEFAULTS.read_text())
        self.own(CLAUDE_ONLY)
        code, _, err = cli("config", "init")
        self.assertEqual(code, 1)
        self.assertIn("already exists", err)
        self.assertEqual(self.file.read_text(), CLAUDE_ONLY)

    def test_show_and_check(self):
        self.own(CODEX_ONLY)
        self.assertEqual(cli("config", "check")[0], 0)
        out = cli("config", "show")[1]
        self.assertIn("builder: codex gpt-6.1-terra medium", out)
        self.assertIn("superpowers:executing-plans [start]", out)


class EngineTests(Base):
    def test_both_engines(self):
        p = self.profiles()
        self.assertEqual({n: v["kind"] for n, v in p.items() if v["kind"] == "codex"},
                         {"plan-reviewer": "codex", "code-reviewer": "codex", "runner": "codex"})

    def test_single_engine_moves_every_agent(self):
        for text, kind, prefix in ((CLAUDE_ONLY, "claude", "claude-"), (CODEX_ONLY, "codex", "gpt-")):
            for name, p in self.profiles(text).items():
                self.assertEqual(p["kind"], kind, name)
                self.assertTrue(p["model"].startswith(prefix), name)

    def test_launch_flags_follow_the_engine(self):
        self.profiles(CLAUDE_ONLY)
        args = orch.launch_args("runner", "/r", "sid")
        self.assertIn("--session-id", args)
        self.assertNotIn("-s", args)
        self.assertEqual(orch.resume_args("code-reviewer", "sid", "/r")[0], "claude")
        self.profiles(CODEX_ONLY)
        args = orch.launch_args("builder", "/r", None)
        self.assertIn("model_reasoning_effort=medium", args)
        self.assertIn("sandbox_workspace_write.network_access=true", args)
        self.assertFalse(any("network_access" in a for a in orch.launch_args("code-reviewer", "/r", None)))
        self.assertIsNone(orch.resume_args("builder", None, "/r"))

    def test_idle_agent_with_outdated_model_is_not_reused(self):
        self.profiles()
        run = mock.Mock(state={"agents": {"builder-001": {
            "name": "builder-001", "profile": "builder", "state": "done",
            "kind": "claude", "model": "claude-sonnet-5-6", "effort": "medium"}}})
        self.assertIsNotNone(orch.find_reusable(run, "builder"))
        self.profiles('[agents.builder]\nclaude = { effort = "high" }\n')
        self.assertIsNone(orch.find_reusable(run, "builder"))

    def test_brief_lists_skills_for_the_engine_and_extra_rules(self):
        for text, ponytail in ((CLAUDE_ONLY, "- `ponytail`, load now."), (CODEX_ONLY, "- `ponytail:ponytail`, load now.")):
            self.own(text + '[rules]\nextra = ["No new tests here."]\n')
            ws = self.tmp / text[11:16]
            ws.mkdir()
            run_dir = cli("init", ws, "--no-git")[1].splitlines()[1]
            cli("task", "add", run_dir, "--id", "T1", "--title", "t", "--profile", "builder")
            brief = Path(cli("brief", run_dir, "T1")[1].strip()).read_text()
            self.assertIn(ponytail, brief)
            self.assertIn("load only when the task changes code", brief)
            self.assertIn("- No new tests here.\n- Work only", brief)
            self.assertNotIn("{{", brief)

    def test_runner_prompt_names_role_skills_and_rules(self):
        self.profiles('[rules]\nextra = ["Run Gradle with --no-daemon."]\n')
        msg = orch.runner_prompt("codex", "T1-1", "/q.md", "/l", "/s")
        for part in ("profiles/runner.md", "Skills: caveman.", "Read /q.md", "--no-daemon"):
            self.assertIn(part, msg)

    def test_runner_limit_comes_from_the_configuration(self):
        self.profiles("[agents.runner]\nmax = 1\n")
        busy = {"agents": {"r": {"profile": "runner", "label": "runner-001", "state": "running"}}}
        self.assertEqual(orch.pick_runner(busy), ("queue", None))


class CoordinatorTests(Base):
    def test_accepted_models(self):
        for m in ("claude-sonnet-5-6", "claude-opus-5-6", "claude-opus-5-6[1m]", "claude-sonnet-5-6-20261001"):
            self.assertEqual(cli("coordinator", m)[0], 0, m)
        self.assertEqual(cli("coordinator", "gpt-6.2-sol", "--engine", "codex")[0], 0)

    def test_other_models_ask_the_user(self):
        for m in ("claude-haiku-5-5", "unknown", "claude-opus"):
            code, out, _ = cli("coordinator", m)
            self.assertEqual(code, orch.EXIT_ASK_USER, m)
            self.assertIn("claude-sonnet-5-6", out)
            self.assertIn("/model", out)


class DoctorTests(Base):
    def setUp(self):
        super().setUp()
        self.claude, self.codex = self.tmp / "claude", self.tmp / "codex"
        env = mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.codex),
                                           "HERDR_ENV": "1", "HOME": str(self.tmp)})
        env.start()
        self.addCleanup(env.stop)

    def plugin(self, name, *skills):
        d = self.claude / "plugins" / "cache" / "market" / name / "1.0"
        for s in skills:
            (d / "skills" / "group" / s).mkdir(parents=True)
            (d / "skills" / "group" / s / "SKILL.md").write_text("x")
        (d / ".claude-plugin").mkdir()
        (d / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}))

    def check(self, which=lambda c: "/bin/" + c):
        with mock.patch.object(doctor.shutil, "which", side_effect=which):
            return doctor.check(config.load())

    def test_plugin_and_plain_skills_are_found_and_disabled_plugins_are_not(self):
        self.plugin("superpowers", "writing-plans")
        (self.claude / "skills" / "ponytail").mkdir(parents=True)
        (self.claude / "skills" / "ponytail" / "SKILL.md").write_text("x")
        self.assertEqual(doctor.installed_skills("claude"), {"superpowers:writing-plans", "ponytail"})
        self.assertTrue(doctor.has_skill("ponytail:ponytail", {"ponytail"}))
        self.assertFalse(doctor.has_skill("claude-mem:handoff", {"other:handoff"}))
        (self.claude / "settings.json").write_text('{"enabledPlugins": {"superpowers@market": false}}')
        self.assertEqual(doctor.installed_skills("claude"), {"ponytail"})

    def test_missing_skill_is_a_warning_with_an_install_command(self):
        rows = [m for level, m in self.check() if level == "warn"]
        hit = [m for m in rows if "`superpowers:executing-plans`" in m][0]
        self.assertIn("npx skills add https://github.com/obra/superpowers --skill executing-plans -g -a claude-code", hit)
        self.assertFalse(any("graphify" in m for m in rows))  # optional

    def test_missing_program_is_a_problem(self):
        rows = self.check(which=lambda c: None if c == "herdr" else "/bin/" + c)
        self.assertEqual([m[:5] for level, m in rows if level == "fail"], ["Herdr"])

    def test_unlisted_codex_model_is_a_warning(self):
        self.codex.mkdir()
        (self.codex / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "gpt-6-luna", "supported_reasoning_levels": [{"effort": "medium"}]}]}))
        text = "\n".join(m for level, m in self.check() if level == "warn")
        self.assertIn("plan-reviewer: Codex does not list gpt-6.2-sol", text)
        self.assertNotIn("runner: Codex", text)


class DocumentationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = tomllib.loads(config.DEFAULTS.read_text())

    def test_every_agent_is_written_out_in_full(self):
        for name in config.AGENTS:
            self.assertEqual(set(config.AGENT) - set(self.cfg["agents"][name]), set(), name)

    def test_every_skill_has_a_description_and_its_repository_is_in_the_readme(self):
        readme = (ROOT / "README.md").read_text()
        for name, a in self.cfg["agents"].items():
            for s in a["skills"]:
                self.assertTrue(s["description"] and s["url"].startswith("https://github.com/"), (name, s["name"]))
                self.assertRegex(readme, rf"\[{re.escape(s['name'])}\]\({re.escape(s['url'])}\)")

    def test_readme_shows_the_shipped_models(self):
        readme = (ROOT / "README.md").read_text()
        for name in config.AGENTS:
            a = self.cfg["agents"][name]
            tab = {"architect": "PLANNING", "plan-reviewer": "PLANNING", "runner": "RUNNERS"}.get(name, "IMPLEMENTATION")
            row = next(line for line in readme.splitlines() if f"| **{name}**<br>" in line)
            self.assertIn(f"| **{name}**<br>`{tab}` |", row)  # the Herdr tab the agent opens in
            for e in config.ENGINES:
                self.assertIn(f"`{a[e]['model']}` {a[e]['effort']}", row)


if __name__ == "__main__":
    unittest.main()
