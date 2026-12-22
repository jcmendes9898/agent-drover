"""Configuration: the shipped agents.toml merged with the user's own copy.

The user's file wins key by key; lists are replaced whole. Unknown keys, wrong
types and unknown engines are errors that name the key.
"""

import os
import shutil
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:
    sys.exit(f"error: agent-drover needs Python 3.11 or newer; this is {sys.version.split()[0]} ({sys.executable})")

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULTS = SKILL_DIR / "agents.toml"
ENGINES = ("claude", "codex")
EFFORTS = {"claude": ("low", "medium", "high", "xhigh", "max"),
           "codex": ("low", "medium", "high", "xhigh", "max", "ultra", "persistent")}
WORKERS = ("helper", "builder", "crafter", "engineer", "specialist")
AGENTS = ("architect", *WORKERS, "plan-reviewer", "code-reviewer", "runner")

LAUNCH = {"model": str, "effort": str}
SKILL = {"name": str, "description": str, "load": str, "claude": str, "codex": str, "url": str, "optional": bool}
AGENT = {"character": str, "description": str, "engine": str, "claude": LAUNCH, "codex": LAUNCH,
         "network": bool, "skills": [SKILL]}
SCHEMA = {
    "engines": [str], "panel": {"mode": str}, "rules": {"extra": [str]},
    "agents": {
        "coordinator": {"description": str, "claude_recommended": LAUNCH, "claude_accepted": [str],
                        "codex_recommended": LAUNCH, "codex_accepted": [str], "skills": [SKILL]},
        **{a: AGENT for a in AGENTS},
        "runner": {**AGENT, "max": int, "writable_dirs": [str]},
    },
}


class ConfigError(Exception):
    """The configuration cannot be used; the message names the key."""


def user_path():
    env = os.environ.get("DROVER_CONFIG")
    if env:
        return Path(env).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "agent-drover" / "agents.toml"


def read(path):
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}")
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read {path}: {e}")


def check_shape(value, schema, key, path):
    """Reject unknown keys and wrong types; missing keys are fine (defaults fill them)."""
    where = f"{path}: `{key}`" if key else str(path)
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            raise ConfigError(f"{where} must be a table")
        for k, v in value.items():
            name = f"{key}.{k}" if key else k
            if k not in schema:
                raise ConfigError(f"{path}: unknown key `{name}`; known here: {', '.join(schema)}")
            check_shape(v, schema[k], name, path)
    elif isinstance(schema, list):
        if not isinstance(value, list):
            raise ConfigError(f"{where} must be a list")
        for i, v in enumerate(value):
            check_shape(v, schema[0], f"{key}[{i}]", path)
    elif type(value) is not schema:
        kind = {str: "text", bool: "true or false", int: "a whole number"}[schema]
        raise ConfigError(f"{where} must be {kind}")
    elif schema is str and not value.strip():
        raise ConfigError(f"{where} is empty")


def merge(base, over):
    out = dict(base)
    for k, v in over.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def check_values(cfg, path):
    def one_of(key, value, options):
        if value not in options:
            raise ConfigError(f"{path}: `{key}` is \"{value}\"; use one of: {', '.join(options)}")

    if not cfg["engines"]:
        raise ConfigError(f"{path}: `engines` needs at least one of: {', '.join(ENGINES)}")
    for e in cfg["engines"]:
        one_of("engines", e, ENGINES)
    one_of("panel.mode", cfg["panel"]["mode"], ("cards", "text"))
    for name, a in cfg["agents"].items():
        for i, s in enumerate(a["skills"]):
            missing = [k for k in SKILL if k not in s and k != "optional"]
            if missing:
                raise ConfigError(f"{path}: `agents.{name}.skills[{i}]` needs {', '.join(missing)}")
        if name == "coordinator":
            continue
        one_of(f"agents.{name}.engine", a["engine"], ENGINES)
        for e in ENGINES:
            one_of(f"agents.{name}.{e}.effort", a[e]["effort"], EFFORTS[e])
    if cfg["agents"]["runner"]["max"] < 1:
        raise ConfigError(f"{path}: `agents.runner.max` must be 1 or more")


def load():
    """The merged and validated configuration."""
    cfg, path = read(DEFAULTS), DEFAULTS
    check_shape(cfg, SCHEMA, "", path)
    if user_path().exists():
        path = user_path()
        own = read(path)
        check_shape(own, SCHEMA, "", path)
        cfg = merge(cfg, own)
    check_values(cfg, path)
    return cfg


def launch_profile(cfg, name):
    """Engine, model and effort of an agent: its preferred engine if enabled, else the other one."""
    a = cfg["agents"][name]
    kind = a["engine"] if a["engine"] in cfg["engines"] else cfg["engines"][0]
    return {"kind": kind, "model": a[kind]["model"], "effort": a[kind]["effort"], "character": a["character"],
            "network": a["network"], "description": a["description"]}


def init():
    """Copy the shipped file to the user's path. Never overwrites."""
    dest = user_path()
    if dest.exists():
        raise ConfigError(f"{dest} already exists; edit it, or move it away first")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(DEFAULTS, dest)
    return dest


def model_accepted(model, accepted):
    """Match a model ID, ignoring a `[1m]` suffix and a trailing date (`-20260101`)."""
    m = model.strip().lower().split("[")[0]
    head, _, tail = m.rpartition("-")
    if tail.isdigit() and len(tail) == 8:
        m = head
    return m in accepted
