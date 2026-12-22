"""Read-only check of everything a run needs. Installs nothing."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import config

NAMES = {"claude": "Claude Code", "codex": "Codex"}
URLS = {"claude": "https://code.claude.com/docs", "codex": "https://github.com/openai/codex", "herdr": "https://herdr.dev"}


def home(engine):
    env, default = {"claude": ("CLAUDE_CONFIG_DIR", "~/.claude"), "codex": ("CODEX_HOME", "~/.codex")}[engine]
    return Path(os.environ.get(env) or default).expanduser()


def read_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def disabled_plugins():
    """Claude plugins the user switched off."""
    on = read_json(home("claude") / "settings.json").get("enabledPlugins") or {}
    return {k.split("@")[0] for k, v in on.items() if v is False}


def installed_skills(engine):
    """Names of the installed skills: `skill`, and `plugin:skill` for the ones in plugins."""
    root, found = home(engine), set()
    folders = [root / "skills"] + ([Path("~/.agents/skills").expanduser()] if engine == "codex" else [])
    for folder in folders:
        found |= {f.parent.name for f in folder.glob("*/SKILL.md")}
    off = disabled_plugins() if engine == "claude" else set()
    plugins = [*root.glob("plugins/cache/*/*/*"), *root.glob("plugins/synced/*/*")]
    for plugin in plugins:
        meta = read_json(plugin / f".{engine}-plugin" / "plugin.json") or read_json(plugin / ".claude-plugin" / "plugin.json")
        name = meta.get("name")
        if name and name not in off:
            found |= {f"{name}:{f.parent.name}" for f in (plugin / "skills").glob("**/SKILL.md")}
    return found


def has_skill(name, found):
    """`plugin:skill` is also satisfied by the same skill installed on its own, without the plugin."""
    return name in found or name.split(":")[-1] in found


def codex_models():
    """{model: efforts} that this Codex account listed last, or {} when unknown."""
    models = read_json(home("codex") / "models_cache.json").get("models") or []
    return {m["slug"]: [r.get("effort") for r in m.get("supported_reasoning_levels", [])] for m in models if "slug" in m}


def codex_session_model():
    """Model of the Codex chat that runs this command, from its session file; None when unknown."""
    thread, model = os.environ.get("CODEX_THREAD_ID"), None
    for f in (home("codex") / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl") if thread else ():
        for line in f.read_text(errors="replace").splitlines():
            if '"turn_context"' in line:
                try:
                    model = json.loads(line)["payload"]["model"]
                except (ValueError, KeyError, TypeError):
                    pass
    return model


def herdr_answers():
    try:
        return subprocess.run(["herdr", "agent", "list"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def check(cfg, chat="claude"):
    """List of (level, message): `ok`, `warn` (a run still works) or `fail` (it does not)."""
    out = [("ok", f"Python {sys.version.split()[0]}")]
    out.append(("ok", "Herdr is installed") if shutil.which("herdr")
               else ("fail", f"Herdr is not installed: {URLS['herdr']}"))
    out.append(("ok", "this chat runs inside Herdr") if os.environ.get("HERDR_ENV") == "1"
               else ("fail", "this chat is not inside a Herdr pane: open Herdr and start the chat there"))
    for e in dict.fromkeys([chat, *cfg["engines"]]):  # `chat`: the engine of the coordinator
        out.append(("ok", f"{NAMES[e]} is installed") if shutil.which(e)
                   else ("fail", f"{NAMES[e]} is not installed ({URLS[e]})"))
    if chat == "codex" and shutil.which("herdr"):
        out.append(("ok", "Herdr answers this chat") if herdr_answers()
                   else ("fail", "Herdr does not answer. The Codex sandbox blocks it: request approval to run "
                                 "this script outside the sandbox"))
    if cfg["panel"]["mode"] == "cards":
        out.append(("ok", "panel: cards. Needs Ghostty, Kitty or WezTerm; with another terminal set "
                          "`mode = \"text\"` in [panel] (the terminal cannot be detected from inside Herdr)"))
    known, wanted = codex_models(), {}
    for name in config.AGENTS:
        p = config.launch_profile(cfg, name)
        if p["kind"] == "codex" and known and p["effort"] not in known.get(p["model"], []):
            out.append(("warn", f"{name}: Codex does not list {p['model']} with effort {p['effort']}"))
        for s in cfg["agents"][name]["skills"]:
            wanted.setdefault((p["kind"], s[p["kind"]]), (s, []))[1].append(name)
    for s in cfg["agents"]["coordinator"]["skills"]:
        wanted.setdefault((chat, s[chat]), (s, []))[1].append("coordinator")
    found = {e: installed_skills(e) for e in {k[0] for k in wanted}}
    missing = 0
    for (engine, name), (s, users) in sorted(wanted.items()):
        if has_skill(name, found[engine]) or s.get("optional"):
            continue
        missing += 1
        out.append(("warn", f"{NAMES[engine]} skill `{name}` is missing (used by {', '.join(users)}).\n"
                            f"       Install: {install_command(engine, name, s['url'])}"))
    if not missing:
        out.append(("ok", f"all {len(wanted)} skills are installed"))
    return out


def install_command(engine, name, url):
    agent = {"claude": "claude-code", "codex": "codex"}[engine]
    return f"npx skills add {url} --skill {name.split(':')[-1]} -g -a {agent}"


def report(cfg, chat="claude"):
    rows = check(cfg, chat)
    for level, msg in rows:
        print(f"{level:4}  {msg}")
    failed = sum(level == "fail" for level, _ in rows)
    warned = sum(level == "warn" for level, _ in rows)
    print(f"\n{failed} problem(s), {warned} warning(s)." + (" Fix the problems before starting." if failed else ""))
    return 1 if failed else 0
