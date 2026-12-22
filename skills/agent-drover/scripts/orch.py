#!/usr/bin/env python3
"""Orchestrator run CLI: journal, task graph, baselines and Herdr dispatch.

The coordinator talks to Herdr only through this script. Every mutating
command appends to events.jsonl first (write-ahead) and then replaces
state.json atomically, under an exclusive lock on the run directory.

Run `orch.py <command> --help` for the options of each command.
"""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import config  # noqa: E402

SKILL_DIR = Path(__file__).resolve().parent.parent
TEMPLATES = SKILL_DIR / "templates"

# Exit codes (documented in --help epilog).
EXIT_ERROR, EXIT_EXISTS, EXIT_GRAPH, EXIT_BLOCKED, EXIT_TIMEOUT = 1, 2, 3, 4, 5
EXIT_NOT_REPO, EXIT_ASK_USER = 6, 7

TASK_PHASES = ["waiting", "pending", "dispatched", "in_progress", "done", "failed", "blocked"]
TERMINAL_PHASES = {"done", "failed", "blocked"}
# Run phase moved by `send` according to the kind of task dispatched.
KIND_PHASE = {"plan": "planning", "impl": "executing", "review": "review", "verify": "verify"}
RESULT_RETRIES, RESULT_RETRY_SECONDS = 3, 2
AGENT_STATES = ["working", "waiting", "blocked", "done", "failed", "closed"]
RUNNER_STATES = ["free", "running", "blocked", "done"]
RESULT_STATUSES = {"done", "failed", "blocked", "needs-input"}
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

# Filled by load_config() from agents.toml: the merged configuration, and per agent its engine
# (`kind`), model, effort and character.
CONFIG, PROFILES = {}, {}
WORKER_PROFILES = config.WORKERS
# Idle agents of these profiles are reused; reviewers are always fresh (closed, then respawned); runners are a pool.
REUSE_PROFILES = {"architect", *WORKER_PROFILES}
REVIEWER_PROFILES = {"plan-reviewer", "code-reviewer"}
# Which profile file under profiles/ each launch profile reads.
PROFILE_DOC = {p: "worker" for p in WORKER_PROFILES}
PROFILE_DOC.update({p: p for p in ("architect", "plan-reviewer", "code-reviewer", "runner")})


class OrchError(Exception):
    """User-facing error with an exit code."""

    def __init__(self, msg, code=EXIT_ERROR):
        super().__init__(msg)
        self.code = code


class HerdrError(OrchError):
    """A herdr command failed; `herdr_code` holds the API error code if any."""

    def __init__(self, msg, herdr_code=None):
        super().__init__(msg)
        self.herdr_code = herdr_code


def load_config():
    """(Re)load agents.toml into CONFIG and PROFILES, in place: panel.py shares these objects."""
    cfg = config.load()
    CONFIG.clear()
    CONFIG.update(cfg)
    PROFILES.clear()
    PROFILES.update({name: config.launch_profile(cfg, name) for name in config.AGENTS})


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- run journal

class Run:
    """A run directory: state.json + events.jsonl, guarded by a flock."""

    def __init__(self, path):
        self.path = Path(path)
        self.state_file = self.path / "state.json"
        self.events_file = self.path / "events.jsonl"
        self.state = None

    @contextmanager
    def locked(self):
        """Hold the run lock, load state, and save it on clean exit."""
        with open(self.path / ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                self.state = load_state(self.path)
                yield self
                self.save()
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def event(self, etype, **data):
        """Append one event and fsync it before any state change is saved."""
        self.state["seq"] = self.state.get("seq", 0) + 1
        rec = {"seq": self.state["seq"], "ts": now(), "type": etype}
        rec.update({k: v for k, v in data.items() if v is not None})
        with open(self.events_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return rec

    def save(self):
        """Atomic write: temp file in the same directory, then os.replace."""
        self.state["updated"] = now()
        fd, tmp = tempfile.mkstemp(dir=self.path, prefix=".state.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)

    @property
    def workspace(self):
        return Path(self.state["workspace"])

    def task(self, tid):
        t = self.state["tasks"].get(tid)
        if t is None:
            raise OrchError(f"unknown task {tid}")
        return t


def load_state(run_path):
    f = Path(run_path) / "state.json"
    if not f.exists():
        raise OrchError(f"no state.json in {run_path}")
    with open(f, encoding="utf-8") as fh:
        return json.load(fh)


def orch_root():
    """Root of all run files: $DROVER_HOME, else the shared Claude tmp dir (fixed path, not TMPDIR)."""
    env = os.environ.get("DROVER_HOME")
    return Path(env).expanduser() if env else Path(f"/tmp/claude-{os.getuid()}/agent-drover")


def runs_root(workspace):
    """<root>/<slug>/runs, slug = workspace basename + first 8 hex of sha1(resolved path)."""
    ws = Path(workspace).expanduser().resolve()
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", ws.name).strip("-.") or "ws"
    return orch_root() / f"{name}-{hashlib.sha1(str(ws).encode()).hexdigest()[:8]}" / "runs"


def mkdir_private(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    root = orch_root()
    for q in (path, *path.parents):
        if q == root or root not in q.parents:
            break
        os.chmod(q, 0o700)
    if path != root and root in path.parents:
        os.chmod(root, 0o700)


def resolve_run(arg):
    """Accept a run directory, or a run-id under the runs of $ORCH_WORKSPACE or the cwd."""
    p = Path(arg).expanduser()
    if (p / "state.json").exists():
        return p.resolve()
    base = Path(os.environ.get("ORCH_WORKSPACE", os.getcwd()))
    cand = runs_root(base) / arg
    if (cand / "state.json").exists():
        return cand.resolve()
    raise OrchError(f"run not found: {arg} (pass the run dir or set ORCH_WORKSPACE)")


def rel(run, *parts):
    return run.path.joinpath(*parts)


# ---------------------------------------------------------------- herdr

def herdr(*args, timeout=None):
    """Run a herdr command and return its parsed JSON (or raw text)."""
    try:
        p = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise HerdrError("herdr not found in PATH", "not_installed")
    except subprocess.TimeoutExpired:
        raise HerdrError(f"herdr {' '.join(args[:2])} timed out", "timeout")
    if p.returncode != 0:
        code, msg = None, (p.stderr or p.stdout).strip()
        if "Operation not permitted" in msg and os.environ.get("CODEX_SANDBOX"):
            msg += " (the Codex sandbox blocks Herdr: request approval to run orch outside the sandbox)"
        try:
            err = json.loads(p.stderr.strip() or p.stdout)
            e = err.get("error", err) if isinstance(err, dict) else {}
            code = e.get("code") if isinstance(e, dict) else None
            msg = (e.get("message") if isinstance(e, dict) else None) or msg
        except (json.JSONDecodeError, AttributeError):
            pass
        raise HerdrError(f"herdr {' '.join(args[:2])}: {msg}", code)
    try:
        return json.loads(p.stdout) if p.stdout.strip() else {}
    except json.JSONDecodeError:
        return {"text": p.stdout}


def find_key(obj, names):
    """Depth-first search for the first key in `names` inside nested JSON."""
    if isinstance(obj, dict):
        for n in names:
            if n in obj and not isinstance(obj[n], (dict, list)):
                return obj[n]
        for v in obj.values():
            r = find_key(v, names)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = find_key(v, names)
            if r is not None:
                return r
    return None


def agent_status(res):
    """Herdr agent status from `agent get|wait|list` JSON: `.result.agent.agent_status` first."""
    agent = (res.get("result") or {}).get("agent") if isinstance(res, dict) else None
    if isinstance(agent, dict) and agent.get("agent_status"):
        return str(agent["agent_status"])
    return str(find_key(res, ["agent_status", "status", "state"]) or "unknown")


def classify_blocker(text):
    """Classify a startup/turn blocker from pane text."""
    t = text.lower()
    rules = [
        ("update", ["update available", "new version", "upgrade", "update now", "skip until next version"]),
        ("trust", ["trust this", "do you trust", "trusted folder", "trust the files", "trust the"]),
        ("login", ["log in", "login", "sign in", "authenticate", "api key"]),
        ("permission", ["permission", "allow", "approve", "approval", "do you want to", "yes, and"]),
    ]
    for reason, keys in rules:
        if any(k in t for k in keys):
            return reason
    return "unknown"


def read_agent(target, lines=60):
    try:
        out = herdr("agent", "read", target, "--source", "recent-unwrapped", "--lines", str(lines))
    except HerdrError:  # a blocked full-screen agent only allows the visible part
        try:
            out = herdr("agent", "read", target, "--source", "visible")
        except HerdrError as e:
            return f"(could not read pane: {e})"
    return find_key(out, ["text", "content", "output"]) or json.dumps(out)


# ---------------------------------------------------------------- task graph

def find_cycle(tasks):
    """Return a list of task IDs forming a cycle, or None."""
    color, stack = {}, []

    def visit(tid):
        color[tid] = 1
        stack.append(tid)
        for dep in tasks[tid].get("depends_on", []):
            if dep not in tasks:
                continue
            if color.get(dep) == 1:
                return stack[stack.index(dep):] + [dep]
            if color.get(dep) is None:
                r = visit(dep)
                if r:
                    return r
        stack.pop()
        color[tid] = 2
        return None

    for tid in tasks:
        if color.get(tid) is None:
            r = visit(tid)
            if r:
                return r
    return None


def ancestors(tasks, tid, seen=None):
    seen = set() if seen is None else seen
    for d in tasks[tid].get("depends_on", []):
        if d in tasks and d not in seen:
            seen.add(d)
            ancestors(tasks, d, seen)
    return seen


def file_conflicts(tasks):
    """Pairs of independent tasks (no path between them) that share files."""
    ids = list(tasks)
    anc = {t: ancestors(tasks, t) for t in ids}
    out = []
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            if b in anc[a] or a in anc[b]:
                continue
            shared = set(tasks[a].get("files", [])) & set(tasks[b].get("files", []))
            if shared:
                out.append((a, b, sorted(shared)))
    return out


def topo_order(state):
    """Task IDs in dependency order, stable on insertion order."""
    tasks, order, done = state["tasks"], [], set()
    pending = list(state.get("task_order", list(tasks)))
    while pending:
        progressed = False
        for tid in list(pending):
            if all(d in done or d not in tasks for d in tasks[tid].get("depends_on", [])):
                order.append(tid)
                done.add(tid)
                pending.remove(tid)
                progressed = True
        if not progressed:  # cycle: append the rest as-is
            order.extend(pending)
            break
    return order


def deps_state(state, tid):
    tasks = state["tasks"]
    deps = tasks[tid].get("depends_on", [])
    open_ = [d for d in deps if tasks.get(d, {}).get("phase") != "done"]
    bad = [d for d in deps if tasks.get(d, {}).get("phase") in ("failed", "blocked")]
    return open_, bad


def promote_ready(run):
    """waiting -> pending when every dependency is done. Returns promoted IDs."""
    promoted = []
    for tid in topo_order(run.state):
        t = run.state["tasks"][tid]
        if t["phase"] == "pending" and deps_state(run.state, tid)[0]:
            t["phase"] = "waiting"  # a dependency was added after it became ready
        if t["phase"] == "waiting" and not deps_state(run.state, tid)[0]:
            t["phase"] = "pending"
            t["reason"] = None
            promoted.append(tid)
        elif t["phase"] == "waiting":
            open_, bad = deps_state(run.state, tid)
            t["reason"] = (f"dependency {', '.join(bad)} not successful" if bad
                           else f"waits for {', '.join(open_)}")
    if promoted:
        run.event("tasks-ready", tasks=promoted)
    return promoted


def check_graph(tasks):
    cyc = find_cycle(tasks)
    if cyc:
        raise OrchError("dependency cycle: " + " -> ".join(cyc), EXIT_GRAPH)
    missing = sorted({d for t in tasks.values() for d in t.get("depends_on", []) if d not in tasks})
    if missing:
        raise OrchError("unknown dependencies: " + ", ".join(missing), EXIT_GRAPH)


def new_task(state, tid, title, profile, files, depends_on, kind="impl", steps_total=0):
    if tid in state["tasks"]:
        raise OrchError(f"task {tid} already exists")
    if profile and profile not in PROFILES:
        raise OrchError(f"unknown profile {profile}; known: {', '.join(PROFILES)}")
    return {
        "id": tid, "title": title, "kind": kind, "profile": profile,
        "model": PROFILES.get(profile, {}).get("model"),
        "effort": PROFILES.get(profile, {}).get("effort"),
        "profile_reason": None, "files": files, "depends_on": depends_on,
        "phase": "waiting", "reason": None, "agent": None, "attempt": 0,
        "iteration": state["iteration"], "steps_done": 0, "steps_total": steps_total,
        "changed_files": [], "requests": [], "docs": "",
    }


def split_list(v):
    if not v or v.strip().lower() in ("none", "-", "[]"):
        return []
    return [x.strip() for x in v.split(",") if x.strip()]


def expand_deps(state, deps):
    """`@iteration` = every implementation task of the current iteration."""
    out = []
    for d in deps:
        if d == "@iteration":
            out += [t["id"] for t in state["tasks"].values()
                    if t["iteration"] == state["iteration"] and t["kind"] == "impl"]
        else:
            out.append(d)
    return list(dict.fromkeys(out))


def parse_plan_tasks(text):
    """Parse `### T1: Title` blocks with `- key: value` lines and step checkboxes."""
    tasks, cur, in_steps = [], None, False
    for line in text.splitlines():
        m = re.match(r"^###\s+([A-Za-z][\w-]*)\s*[:\-–]\s*(.+?)\s*$", line)
        if m:
            cur = {"id": m.group(1), "title": m.group(2), "profile": None, "files": [],
                   "depends_on": [], "kind": "impl", "steps_total": 0, "docs": ""}
            tasks.append(cur)
            in_steps = False
            continue
        if cur is None:
            continue
        if re.match(r"^#{1,3}\s", line):
            cur, in_steps = None, False
            continue
        m = re.match(r"^\s*[-*]\s+\[[ xX]\]", line)
        if m and in_steps:
            cur["steps_total"] += 1
            continue
        m = re.match(r"^[-*]\s+([a-z-]+):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip().strip("`")
            in_steps = key == "steps"
            if key == "profile":
                cur["profile"] = val
            elif key == "files":
                cur["files"] = [x.strip().strip("`") for x in split_list(val)]
            elif key in ("depends-on", "depends_on"):
                cur["depends_on"] = split_list(val)
            elif key == "kind":
                cur["kind"] = val
            elif key == "docs":
                cur["docs"] = val
    return tasks


# ---------------------------------------------------------------- result files

def parse_header(text):
    """Parse the leading `---` key: value block. Returns {} if absent."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return out
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip()
    return {}


def section(text, name):
    """Lines under `## <name>` until the next `## ` heading."""
    out, inside = [], False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line[3:].strip().lower().startswith(name.lower())
            continue
        if inside:
            out.append(line)
    return out


def count_steps(text):
    boxes = [l for l in section(text, "Steps") if re.match(r"^\s*[-*]\s+\[[ xX]\]", l)]
    done = [l for l in boxes if re.match(r"^\s*[-*]\s+\[[xX]\]", l)]
    return len(done), len(boxes)


def bullet_items(lines):
    items = []
    for l in lines:
        m = re.match(r"^\s*[-*]\s+(?!\[)(.+)$", l)
        if m and m.group(1).strip().lower() not in ("none", "(none)", "-"):
            items.append(m.group(1).strip().strip("`"))
    return items


# ---------------------------------------------------------------- baseline

# Read-only Git: no optional locks, so `git status` never rewrites the index.
GIT_ENV = dict(os.environ, GIT_OPTIONAL_LOCKS="0")


def git(repo, *args, binary=False):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=not binary, env=GIT_ENV)
    if p.returncode != 0:
        raise OrchError(f"git {' '.join(args)} in {repo}: {(p.stderr or '').strip()}")
    return p.stdout


def is_git_repo(path):
    p = subprocess.run(["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
                       capture_output=True, text=True, env=GIT_ENV)
    return p.returncode == 0 and p.stdout.strip() == "true"


def discover_repos(workspace):
    ws = Path(workspace)
    if is_git_repo(ws):
        return [str(ws)]
    return [str(d) for d in sorted(ws.iterdir()) if d.is_dir() and (d / ".git").exists()]


def snapshot_repo(repo):
    """Read-only snapshot: porcelain entries with per-file content hash, diff hash."""
    raw = git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries, parts, i = {}, raw.split("\0"), 0
    while i < len(parts):
        e = parts[i]
        i += 1
        if len(e) < 4:
            continue
        code, path = e[:2], e[3:]
        if code[0] in "RC":  # rename/copy: next field is the source path
            i += 1
        f = Path(repo) / path
        h = "deleted"
        if f.is_file():
            h = hashlib.sha256(f.read_bytes()).hexdigest()[:16]
        elif f.is_dir():
            h = "dir"
        entries[path] = {"code": code, "hash": h}
    try:
        diff = git(repo, "diff", "HEAD", "--binary", binary=True)
    except OrchError:
        diff = git(repo, "diff", "--binary", binary=True)
    return {"entries": entries, "diff_sha256": hashlib.sha256(diff).hexdigest()}


def changed_since(base, cur):
    """Files whose porcelain status or content differs from the baseline."""
    out = []
    for path, e in cur["entries"].items():
        b = base["entries"].get(path)
        if b is None or b != e:
            out.append(path)
    for path in base["entries"]:
        if path not in cur["entries"]:
            out.append(path)  # dirty at baseline, now clean: touched in this iteration
    return sorted(out)


# ---------------------------------------------------------------- commands

def cmd_init(a):
    ws = Path(a.workspace).expanduser().resolve()
    if not ws.is_dir():
        raise OrchError(f"workspace not found: {ws}")
    run_id = a.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    repos = [str(Path(r).expanduser().resolve()) for r in a.repo] if a.repo else discover_repos(ws)
    if not repos and not a.no_git:
        raise OrchError(f"{ws} is not a Git repository and contains none, so changed files cannot be detected. "
                        "Pass --no-git to continue and rely on the files each agent reports", EXIT_NOT_REPO)
    path = runs_root(ws) / run_id
    if path.exists():
        raise OrchError(f"run already exists: {path}")
    for d in ("baseline", "briefs", "results", "requests", "runner-logs"):
        mkdir_private(path / d)
    state = {
        "schema": 1, "run_id": run_id, "workspace": str(ws), "repos": repos,
        "created": now(), "updated": now(), "phase": "intake", "mode": None,
        "iteration": 1, "iterations": {"1": {"started": now(), "baseline": None}},
        "name_prefix": a.name_prefix or "", "plan_sha256": None,
        "coordinator": {"engine": chat_engine()}, "notices": [], "watchers": {},
        "herdr": {"tabs": {}, "tab_panes": {}, "coordinator_pane": os.environ.get("HERDR_PANE_ID"),
                  "panel_pane": None},
        "agents": {}, "tasks": {}, "task_order": [], "runner_requests": {}, "seq": 0, "counters": {},
    }
    run = Run(path)
    run.state = state
    run.event("run-init", workspace=str(ws), repos=repos)
    run.save()
    (path / "handoff.md").write_text(f"# Handoff\n\nRun {run_id} initialised {now()}. No iterations finished yet.\n")
    print(run_id)
    print(path)


def cmd_baseline(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        it = str(a.iter or run.state["iteration"])
        snap = {r: snapshot_repo(r) for r in run.state["repos"]}
        lines = [f"baseline iteration {it} at {now()}"]
        for r, s in snap.items():
            lines.append(f"\n## {r}\ndiff-sha256: {s['diff_sha256']}\n")
            lines += [f"{e['code']} {p}  {e['hash']}" for p, e in sorted(s["entries"].items())] or ["(clean)"]
        rel(run, "baseline", f"{it}.txt").write_text("\n".join(lines) + "\n")
        rel(run, "baseline", f"{it}.json").write_text(json.dumps(snap, indent=1))
        run.state["iterations"].setdefault(it, {"started": now()})["baseline"] = f"baseline/{it}.txt"
        run.event("baseline", iteration=int(it), repos=list(snap),
                  dirty={r: len(s["entries"]) for r, s in snap.items()})
    print(f"baseline/{it}.txt: " + "; ".join(f"{Path(r).name} {len(s['entries'])} pre-existing changes"
                                            for r, s in snap.items()))


def cmd_changed(a):
    run = Run(resolve_run(a.run))
    state = load_state(run.path)
    it = str(a.iter or state["iteration"])
    if not state["repos"]:
        print("no Git in this run: listing the files the agents reported", file=sys.stderr)
        print("\n".join(sorted({f for t in state["tasks"].values() if str(t["iteration"]) == it
                                for f in t["changed_files"]})))
        return
    bf = rel(run, "baseline", f"{it}.json")
    if not bf.exists():
        raise OrchError(f"no baseline for iteration {it}; run `baseline` first")
    base = json.loads(bf.read_text())
    for r in state["repos"]:
        for p in changed_since(base.get(r, {"entries": {}}), snapshot_repo(r)):
            print(os.path.join(r, p) if a.absolute else f"{Path(r).name}/{p}")


def cmd_task_add(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        st = run.state
        deps = expand_deps(st, split_list(a.depends_on))
        t = new_task(st, a.id, a.title, a.profile, split_list(a.files), deps, a.kind, a.steps_total)
        trial = dict(st["tasks"], **{a.id: t})
        check_graph(trial)
        st["tasks"][a.id] = t
        st["task_order"].append(a.id)
        run.event("task-add", task=a.id, depends_on=deps, profile=a.profile)
        promote_ready(run)
        warn_conflicts(st["tasks"])
    print(f"{a.id}: {st['tasks'][a.id]['phase']}")


def cmd_task_import(a):
    run = Run(resolve_run(a.run))
    parsed = parse_plan_tasks(Path(a.plan).read_text())
    if not parsed:
        raise OrchError("no `### <id>: <title>` task blocks found")
    with run.locked():
        st = run.state
        if st["mode"] == "plan" or Path(a.plan).resolve() == rel(run, "plan.md").resolve():
            if not st["plan_sha256"]:
                raise OrchError("this plan is not approved: show it to the user, then `run --approve-plan`")
            if hashlib.sha256(Path(a.plan).read_bytes()).hexdigest() != st["plan_sha256"]:
                raise OrchError("this plan changed after the user approved it: show it again, then `run --approve-plan`")
        trial = dict(st["tasks"])
        new = {}
        for p in parsed:
            if p["id"] in trial:
                raise OrchError(f"task {p['id']} already exists")
            t = new_task(st, p["id"], p["title"], p["profile"], p["files"], p["depends_on"],
                         p["kind"], p["steps_total"])
            t["docs"] = p["docs"]
            trial[p["id"]] = new[p["id"]] = t
        check_graph(trial)
        st["tasks"].update(new)
        st["task_order"] += list(new)
        run.event("task-import", tasks=list(new), source=str(a.plan))
        promote_ready(run)
        warn_conflicts(st["tasks"])
    print(f"imported {len(new)} tasks: {', '.join(new)}")


def warn_conflicts(tasks):
    for x, y, files in file_conflicts(tasks):
        print(f"warning: {x} and {y} are independent but share {', '.join(files)}; "
              f"make one depend on the other", file=sys.stderr)


def cmd_task_set(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        t = run.task(a.id)
        changes = {}
        if a.phase:
            if a.phase not in TASK_PHASES:
                raise OrchError(f"phase must be one of {TASK_PHASES}")
            if a.phase in ("pending", "dispatched", "in_progress") and deps_state(run.state, a.id)[0]:
                raise OrchError(f"{a.id} has unfinished dependencies", EXIT_GRAPH)
            changes["phase"] = a.phase
        if a.profile:
            if a.profile not in PROFILES:
                raise OrchError(f"unknown profile {a.profile}")
            changes.update(profile=a.profile, model=PROFILES[a.profile]["model"],
                           effort=PROFILES[a.profile]["effort"])
        for k in ("agent", "reason", "title", "profile_reason"):
            if getattr(a, k) is not None:
                changes[k] = getattr(a, k)
        if a.files is not None:
            changes["files"] = split_list(a.files)
        if a.steps_total is not None:
            changes["steps_total"] = a.steps_total
        if a.depends_on is not None:
            deps = expand_deps(run.state, split_list(a.depends_on))
            trial = dict(run.state["tasks"], **{a.id: dict(t, depends_on=deps)})
            check_graph(trial)
            changes["depends_on"] = deps
        run.event("task-set", task=a.id, changes=changes)
        t.update(changes)
        promote_ready(run)
    print(f"{a.id}: {t['phase']}")


def cmd_task_ready(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        check_graph(run.state["tasks"])
        promote_ready(run)
        ready = [tid for tid in topo_order(run.state) if run.state["tasks"][tid]["phase"] == "pending"]
        held = [(tid, t["reason"]) for tid, t in run.state["tasks"].items()
                if t["phase"] == "waiting" and (t.get("reason") or "").startswith("dependency")]
    for tid in ready:
        print(tid)
    for tid, why in held:
        print(f"held {tid}: {why}", file=sys.stderr)


def cmd_brief(a):
    """Start a new attempt: bump attempt, write brief and result skeletons."""
    run = Run(resolve_run(a.run))
    with run.locked():
        t = run.task(a.id)
        if t["phase"] == "done":
            raise OrchError(f"{a.id} is done; done tasks are never re-sent")
        if deps_state(run.state, a.id)[0]:
            raise OrchError(f"{a.id} has unfinished dependencies", EXIT_GRAPH)
        n = t["attempt"] + 1
        brief = rel(run, "briefs", f"{a.id}-a{n}.md")
        result = rel(run, "results", f"{a.id}-a{n}.md")
        prof = PROFILES.get(t["profile"] or "", {})
        if prof:  # the configuration may have changed since the task was added
            t.update(model=prof["model"], effort=prof["effort"])
        fields = {
            "task_id": a.id, "attempt": n, "iteration": t["iteration"], "profile": t["profile"] or "",
            "model": t["model"] or "", "effort": t["effort"] or "", "title": t["title"],
            "run_dir": str(run.path), "workspace": run.state["workspace"],
            "profile_doc": str(SKILL_DIR / "profiles" / f"{PROFILE_DOC.get(t['profile'], 'worker')}.md"),
            "result_path": str(result), "requests_dir": str(rel(run, "requests")),
            "files": "\n".join(f"- `{f}`" for f in t["files"]) or "- (decide from the goal; report every file you change)",
            "templates_dir": str(TEMPLATES), "skills": skills_text(t["profile"], prof.get("kind")),
            "extra_rules": "".join(f"- {r}\n" for r in CONFIG["rules"]["extra"]),
            "docs": t.get("docs") or "<fill: from the plan task, or the coordinator's selection; \"none\" if none>",
        }
        run.event("brief", task=a.id, attempt=n, path=str(brief))
        brief.write_text(fill(TEMPLATES / "brief.md", fields))
        result.write_text(fill(TEMPLATES / "result.md", fields))
        t["attempt"] = n
        if t["phase"] in TERMINAL_PHASES:
            t["phase"] = "pending"
    print(brief)


def skills_text(profile, kind):
    """The agent's skills from the configuration, named as its engine knows them."""
    if not profile:
        return "- none"
    lines = []
    for s in CONFIG["agents"][profile]["skills"]:
        when = "load now" if s["load"] == "start" else f"load only when {s['load']}"
        optional = " (optional)" if s.get("optional") else ""
        lines.append(f"- `{s[kind]}`{optional}, {when}. {s['description']}.")
    return "\n".join(lines) or "- none"


def fill(template, fields):
    text = Path(template).read_text()
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(fields.get(m.group(1), m.group(0))), text)


def unique_name(run, base):
    prefix = run.state.get("name_prefix", "")
    taken = set(run.state["agents"])
    try:
        live = herdr("agent", "list")
        for ag in (find_list(live) or []):
            if isinstance(ag, dict) and ag.get("name"):
                taken.add(ag["name"])
    except HerdrError:
        pass
    name, i = f"{prefix}{base}", 2
    while name in taken:
        name, i = f"{prefix}{base}-{i}", i + 1
    if not NAME_RE.match(name):
        raise OrchError(f"invalid Herdr agent name {name!r}: must match {NAME_RE.pattern}")
    return name


def find_list(obj):
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for v in obj.values():
            r = find_list(v)
            if r is not None:
                return r
    return None


def file_rules(run_dir):
    """Claude Code settings: read and write the run's files, read the skill's files, nothing else.

    `--add-dir` would make every agent stop at a trust prompt, because each run directory is new.
    Both spellings of a path are listed: on macOS /tmp is a link to /private/tmp.
    """
    runs = dict.fromkeys((str(run_dir), str(Path(run_dir).resolve())))
    allow = [f"{tool}(/{d}/**)" for d in runs for tool in ("Read", "Edit")] + [f"Read(/{SKILL_DIR}/**)"]
    return json.dumps({"permissions": {"allow": allow}})


def launch_args(profile, run_dir, session_id):
    p = PROFILES[profile]
    if p["kind"] == "claude":
        return ["--model", p["model"], "--effort", p["effort"], "--permission-mode", "auto",
                "--session-id", session_id, "--settings", file_rules(run_dir)]
    args = ["-m", p["model"], "-c", f"model_reasoning_effort={p['effort']}",
            "-s", "workspace-write", "-a", "on-request"]
    if p["network"]:
        args += ["-c", "sandbox_workspace_write.network_access=true"]
    roots = [str(Path(d).expanduser()) for d in CONFIG["agents"][profile].get("writable_dirs", [])]
    if os.environ.get("DROVER_HOME") and not str(orch_root().resolve()).startswith(("/tmp/", "/private/tmp/")):
        roots.append(str(orch_root()))
    if roots:
        args += ["-c", f"sandbox_workspace_write.writable_roots={json.dumps(roots)}"]
    return args


def resume_args(profile, session_id, run_dir):
    """Command that resumes the session after a Herdr restart (None if unknown)."""
    p = PROFILES[profile]
    if p["kind"] == "claude":
        return ["claude", "--resume", session_id, "--model", p["model"], "--effort", p["effort"],
                "--permission-mode", "auto", "--settings", file_rules(run_dir)]
    return None  # Codex has no preset session id; see references/startup.md


def obtain_pane(run, tab, split, label):
    st, ws = run.state, run.state["workspace"]
    if split:
        pane_id, _, direction = split.rpartition(":")
        if direction not in ("right", "down") or not pane_id:
            raise OrchError("--split expects <pane-id>:right|down")
        res = herdr("pane", "split", pane_id, "--direction", direction, "--cwd", ws, "--no-focus")
        pane = find_key(res.get("result", res).get("pane", res), ["pane_id"])
        st["herdr"]["tab_panes"].setdefault(tab or "?", []).append(pane)
        return pane
    if not tab:
        raise OrchError("pass --tab or --split")
    panes = st["herdr"]["tab_panes"].setdefault(tab, [])
    if tab not in st["herdr"]["tabs"]:
        # Without --workspace, Herdr uses the one in focus, which may belong to another project.
        own = os.environ.get("HERDR_WORKSPACE_ID")
        res = herdr("tab", "create", "--label", tab, "--cwd", ws, "--no-focus",
                    *(["--workspace", own] if own else []))
        r = res.get("result", res)
        st["herdr"]["tabs"][tab] = find_key(r.get("tab", r), ["tab_id"])
        pane = find_key(r.get("root_pane", r), ["pane_id"])
        panes.append(pane)
        return pane
    direction = "right" if len(panes) % 2 == 1 else "down"
    res = herdr("pane", "split", panes[-1], "--direction", direction, "--cwd", ws, "--no-focus")
    pane = find_key(res.get("result", res).get("pane", res), ["pane_id"])
    panes.append(pane)
    return pane


def find_reusable(run, profile):
    """Oldest idle agent of this profile (pane open, no task running). Busy ones are skipped, and so
    are agents started with an engine, model or effort the configuration no longer asks for."""
    want = PROFILES[profile]
    for a in run.state["agents"].values():
        if (a["profile"] == profile and a["state"] in ("waiting", "done")
                and all(a.get(k, want[k]) == want[k] for k in ("kind", "model", "effort"))):
            return a
    return None


def next_name(run, profile):
    """`<profile>-NNN`: 3-digit counter per profile, never reused within a run."""
    c = run.state.setdefault("counters", {})
    c[profile] = c.get(profile, 0) + 1
    return f"{profile}-{c[profile]:03d}"


def close_agent(run, name):
    """Close the agent's pane and mark it closed. A working agent is refused."""
    ag = run.state["agents"].get(name)
    if not ag:
        raise OrchError(f"unknown agent {name}")
    if ag["state"] == "working":
        raise OrchError(f"{name} is working; wait for it or set it done/failed first", EXIT_EXISTS)
    if ag["state"] == "closed":
        return
    pane = ag.get("pane")
    if pane:
        try:
            herdr("pane", "close", pane)
        except HerdrError as e:
            run.event("close-failed", agent=name, error=str(e))
        panes = run.state["herdr"]["tab_panes"].get(ag.get("tab"), [])
        if pane in panes:
            panes.remove(pane)
        if not panes:  # herdr closes a tab with its last pane; let the next spawn recreate it
            run.state["herdr"]["tabs"].pop(ag.get("tab"), None)
    ag["state"] = "closed"
    run.event("agent-closed", agent=name, pane=pane)


def spawn(run, profile, tab=None, split=None, timeout_ms=60000, label=None, fresh=False, name=None):
    """Return (name, ok) for an agent of `profile` that is ready for a task.

    Reuse profiles: an idle agent is reused (no new pane); when all are busy a new one starts.
    Reviewer profiles: live reviewers of the profile are closed first, then a new one starts.
    `name` is for runners (`runner-00N`); everything else is `<profile>-NNN`.
    """
    if profile not in PROFILES:
        raise OrchError(f"unknown profile {profile}")
    prof = PROFILES[profile]
    if profile in REUSE_PROFILES and not fresh:
        old = find_reusable(run, profile)
        if old:
            run.event("agent-reused", agent=old["name"], profile=profile)
            return old["name"], True
    if profile in REVIEWER_PROFILES:
        for a in list(run.state["agents"].values()):
            if a["profile"] == profile and a["state"] != "closed":
                close_agent(run, a["name"])
    base = name or next_name(run, profile)
    name = unique_name(run, base)
    sid = str(uuid.uuid4()) if prof["kind"] == "claude" else None
    pane = obtain_pane(run, tab, split, label)
    try:
        herdr("pane", "rename", pane, label or name)
    except HerdrError:
        pass
    args = launch_args(profile, run.path, sid)
    agent = {"name": name, "label": label or name, "profile": profile, "kind": prof["kind"],
             "model": prof["model"], "effort": prof["effort"], "character": prof["character"],
             "pane": pane, "tab": tab, "session_id": sid,
             "state": "free" if profile == "runner" else "waiting", "task": None,
             "started": now(), "resume": resume_args(profile, sid, run.path) if sid else None}
    run.state["agents"][name] = agent
    run.event("spawn-intent", agent=name, profile=profile, pane=pane, args=args)
    ok = True
    # A fresh pane's shell may still be loading its rc files (nvm etc.); herdr then
    # reports "not an available shell". Retry until the prompt is ready.
    for attempt in range(8):
        try:
            herdr("agent", "start", name, "--kind", prof["kind"], "--pane", pane,
                  "--timeout", str(timeout_ms), "--", *args)
            break
        except HerdrError as e:
            if "not an available shell" in str(e) and attempt < 7:
                time.sleep(3)
                continue
            ok = handle_start_blocker(run, agent, e)
            break
    if ok:
        run.event("spawned", agent=name, pane=pane)
        if agent["resume"]:
            try:
                herdr("pane", "report-agent-session", pane, "--source", "agent-drover",
                      "--agent", prof["kind"], "--agent-session-id", sid, "--", *agent["resume"])
                run.event("resume-registered", agent=name)
            except HerdrError as e:
                run.event("resume-register-failed", agent=name, error=str(e))
    return name, ok


def handle_start_blocker(run, agent, err):
    """Classify a startup blocker. Only rule with keys: Esc on the Codex update notice."""
    text = read_agent(agent["name"])
    reason = classify_blocker(text)
    run.event("start-blocked", agent=agent["name"], herdr_code=err.herdr_code, reason=reason)
    if reason == "update" and agent["kind"] == "codex":
        try:
            herdr("agent", "send-keys", agent["name"], "esc")
            run.event("keys-sent", agent=agent["name"], keys="esc", why="codex update notice")
            herdr("agent", "wait", agent["name"], "--until", "idle", "--timeout", "20000")
            return True
        except HerdrError:
            text = read_agent(agent["name"])
            reason = classify_blocker(text)
    agent["state"] = "blocked"
    agent["blocked_reason"] = reason
    tail = "\n".join(text.strip().splitlines()[-15:])
    print(f"BLOCKED {agent['name']}: {reason} ({err})\n--- pane tail ---\n{tail}", file=sys.stderr)
    return False


def cmd_spawn(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        name, ok = spawn(run, a.profile, a.tab, a.split, a.timeout, a.label, a.fresh)
    print(name)
    return 0 if ok else EXIT_BLOCKED


def cmd_close(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        close_agent(run, a.name)
    print(f"{a.name}: closed")


def cmd_open_panel(a):
    """Name the coordinator tab CHAT and open the Team-Watch panel below the coordinator."""
    run = Run(resolve_run(a.run))
    with run.locked():
        h = run.state["herdr"]
        coord = a.pane or os.environ.get("HERDR_PANE_ID") or h.get("coordinator_pane")
        tab = os.environ.get("HERDR_TAB_ID")
        if not coord:
            raise OrchError("no coordinator pane: run inside Herdr or pass --pane")
        if tab:
            herdr("tab", "rename", tab, "CHAT")
            h["tabs"]["CHAT"] = tab
        old = h.get("panel_pane")
        if a.reset and old:
            try:
                herdr("pane", "close", old)
            except HerdrError as e:
                run.event("close-failed", pane=old, error=str(e))
        res = herdr("pane", "split", coord, "--direction", "down", "--ratio", str(a.ratio),
                    "--cwd", run.state["workspace"], "--no-focus")
        pane = find_key(res.get("result", res).get("pane", res), ["pane_id"])
        h.update(coordinator_pane=coord, panel_pane=pane)
        try:
            herdr("pane", "rename", pane, "Team-Watch")
        except HerdrError:
            pass
        # Mode: --text / --kitty, then env DROVER_PANEL=text, then the mode recorded for this run,
        # then `panel.mode` of the configuration.
        if a.text:
            mode = "text"
        elif a.kitty:
            mode = "kitty"
        elif os.environ.get("DROVER_PANEL", "").lower() == "text":
            mode = "text"
        else:
            mode = h.get("panel_mode") or ("text" if CONFIG["panel"]["mode"] == "text" else "kitty")
        h["panel_mode"] = mode
        cmd = shlex.join(["python3", str(SKILL_DIR / "scripts" / "panel.py"), str(run.path)]
                         + (["--kitty"] if mode == "kitty" else []))
        herdr("pane", "run", pane, cmd)
        run.event("panel-open", pane=pane, mode=mode)
    print(pane)


def cmd_send(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        t = run.task(a.id)
        if t["phase"] == "done":
            raise OrchError(f"{a.id} is done; done tasks are never re-sent")
        open_, _ = deps_state(run.state, a.id)
        if open_:
            raise OrchError(f"{a.id} waits for {', '.join(open_)}", EXIT_GRAPH)
        agent = a.agent or t["agent"]
        if not agent or agent not in run.state["agents"]:
            raise OrchError(f"no agent for {a.id}; pass --agent <name> from `spawn`")
        n = t["attempt"]
        brief = rel(run, "briefs", f"{a.id}-a{n}.md")
        if n < 1 or not brief.exists():
            raise OrchError(f"no brief for {a.id} attempt {n}; run `brief` first")
        if "<fill:" in brief.read_text():
            raise OrchError(f"{brief} still has <fill: ...> placeholders")
        if a.continue_:
            msg = (f"Task {a.id}, attempt {n}: your request is answered in {rel(run, 'requests')}. "
                   f"Read the answer and continue the brief {brief}.")
        else:
            msg = f"Task {a.id}, attempt {n}. Read {brief} and follow it."
        # Write-ahead: intent is on disk before the prompt leaves.
        run.event("dispatch-intent", task=a.id, attempt=n, agent=agent, prompt=msg)
        t.update(agent=agent, phase="dispatched")
        run.state["agents"][agent].update(task=a.id, state="working")
        run.save()
        try:
            herdr("agent", "prompt", agent, msg)
        except HerdrError as e:
            run.event("dispatch-failed", task=a.id, attempt=n, error=str(e), herdr_code=e.herdr_code)
            t["phase"] = "pending"
            run.state["agents"][agent]["state"] = "blocked" if e.herdr_code == "agent_blocked" else "waiting"
            run.save()
            raise
        run.event("dispatched", task=a.id, attempt=n, agent=agent)
        phase = KIND_PHASE.get(t.get("kind"), "executing")
        if run.state["phase"] != phase:
            run.event("phase", phase=phase, task=a.id)
            run.state["phase"] = phase
    print(f"dispatched {a.id} a{n} to {agent}")


def collect_task(run, tid):
    """Validate the result file of the current attempt and update task/agent."""
    t = run.task(tid)
    n = t["attempt"]
    agent = run.state["agents"].get(t["agent"] or "", {})
    f = rel(run, "results", f"{tid}-a{n}.md")
    if t["phase"] == "done":
        run.event("result-ignored", task=tid, attempt=n, reason="duplicate: task already done")
        return "duplicate"
    if not f.exists():
        run.event("result-missing", task=tid, attempt=n)
        agent["state"] = "waiting"
        return "missing"
    text = f.read_text()
    h = parse_header(text)
    if h.get("task-id") != tid or h.get("attempt") != str(n):
        run.event("result-ignored", task=tid, attempt=n, reason="header mismatch",
                  header={k: h.get(k) for k in ("task-id", "attempt", "status")})
        agent["state"] = "waiting"
        return "ignored"
    status = h.get("status", "")
    t["steps_done"], total = count_steps(text)
    t["steps_total"] = total or t["steps_total"]
    t["changed_files"] = bullet_items(section(text, "Changed files"))
    if status not in RESULT_STATUSES:
        run.event("turn-ended", task=tid, attempt=n, status=status or None)
        agent["state"] = "waiting"
        t["phase"] = "in_progress"
        return status or "no-status"
    run.event("result", task=tid, attempt=n, status=status, steps=f"{t['steps_done']}/{t['steps_total']}",
              changed=t["changed_files"])
    t["result_status"] = status
    if status == "needs-input":
        t["phase"] = "in_progress"
        agent["state"] = "waiting"
        reqs = sorted(str(p) for p in rel(run, "requests").glob(f"{tid}-*.md"))
        t["requests"] = reqs
    else:
        t["phase"] = status
        agent["state"] = status
    promote_ready(run)
    return status


def cmd_collect(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        if a.id in run.state["runner_requests"]:
            status = collect_runner(run, a.id)
        else:
            status = collect_task(run, a.id)
        line = status_line(run.state)
    print(f"{a.id}: {status}")
    print(line)
    return 0


def wait_agent(name, timeout_ms):
    """Wait for activity, then for a settled state. Returns the Herdr state or 'timeout'."""
    try:
        herdr("agent", "wait", name, "--until", "working", "--until", "blocked", "--timeout", "20000")
    except HerdrError:
        pass  # already settled or very fast turn; the settled wait decides
    try:
        res = herdr("agent", "wait", name, "--timeout", str(timeout_ms))
    except HerdrError as e:
        if e.herdr_code == "timeout" or "timed out" in str(e).lower():
            return "timeout"
        raise
    return agent_status(res)


def result_ready(run_path, state, tid):
    """Read-only check: does the current attempt's result have a valid, terminal header?"""
    t = state["tasks"][tid]
    f = Path(run_path) / "results" / f"{tid}-a{t['attempt']}.md"
    try:
        h = parse_header(f.read_text())
    except OSError:
        return False
    return (h.get("task-id") == tid and h.get("attempt") == str(t["attempt"])
            and h.get("status") in RESULT_STATUSES)


def watch_once(path, target, timeout):
    """Wait until the agent of a task or runner request settles, then collect. Returns (status, exit code, line).

    A task is closed only from a valid result file, never from the Herdr state alone.
    """
    run = Run(path)
    st = load_state(run.path)
    is_req = target in st["runner_requests"]
    agent = (st["runner_requests"][target].get("runner") if is_req else st["tasks"].get(target, {}).get("agent"))
    if not agent:
        raise OrchError(f"{target} has no agent")
    hstate = wait_agent(agent, timeout)
    if hstate not in ("timeout", "blocked") and not is_req and st["tasks"][target]["phase"] != "done":
        # The agent may settle a moment before the result header is written.
        for _ in range(RESULT_RETRIES):
            if result_ready(run.path, load_state(run.path), target):
                break
            time.sleep(RESULT_RETRY_SECONDS)
    with run.locked():
        run.event("watch-wake", target=target, agent=agent, herdr_state=hstate)
        ag = run.state["agents"][agent]
        code = 0
        if hstate == "timeout":
            run.event("timeout", target=target, agent=agent)
            status = "timeout"
            code = EXIT_TIMEOUT
        elif hstate == "blocked":
            reason = classify_blocker(read_agent(agent))
            ag.update(state="blocked", blocked_reason=reason)
            if is_req:
                run.state["runner_requests"][target]["state"] = "blocked"
            else:
                run.state["tasks"][target]["phase"] = "blocked"
            run.event("agent-blocked", target=target, agent=agent, reason=reason)
            status, code = f"blocked ({reason})", EXIT_BLOCKED
        elif is_req:
            status = collect_runner(run, target)
        else:
            status = collect_task(run, target)
            if status not in RESULT_STATUSES and status != "duplicate":
                ag.update(state="blocked", blocked_reason="idle without result")
                run.event("idle-without-result", task=target, agent=agent, herdr_state=hstate, result=status)
                status, code = f"idle without result ({status}; herdr {hstate}): inspect the pane", EXIT_BLOCKED
        line = status_line(run.state)
    return status, code, line


def cmd_watch(a):
    """Claude Code runs it in background and wakes up when it ends. Codex needs `--notify`."""
    path = resolve_run(a.run)
    if a.notify:
        return start_watcher(path, a.id, a.timeout)
    if a.notify_child:
        return watch_and_notify(path, a.id, a.timeout)
    status, code, line = watch_once(path, a.id, a.timeout)
    print(f"{a.id}: {status}")
    print(line)
    return code


# ---------------------------------------------------------------- notices to a Codex coordinator
#
# A finished background command does not wake a Codex chat. A detached watcher writes to the chat instead.
# The text a person is typing there must never be sent or lost, so a notice goes out only when the
# composer is seen empty twice in a row. Any doubt means waiting.

NOTICE_POLL_SECONDS = 2
NOTICE_SETTLE_SECONDS = 0.6
SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")


def chat_engine():
    """Engine of the chat that runs this command."""
    return "codex" if os.environ.get("CODEX_THREAD_ID") else "claude"


def composer_empty(screen):
    """True only when the Codex composer shows nothing but its dimmed hint."""
    lines = [x for x in screen.splitlines() if "›" in x]
    if not lines:
        return False
    dim, hint, typed = False, "", ""
    for i, part in enumerate(SGR_RE.split(lines[-1].rpartition("›")[2])):
        if i % 2:  # style codes; a colour such as 38;2;r;g;b also holds a 2, so only a bare one counts
            dim = part == "2" or (dim and part not in ("", "0", "22"))
        elif dim:
            hint += part
        else:
            typed += part
    return bool(hint.strip()) and not typed.strip()


def chat_is_free(pane):
    for look in range(2):
        if look:
            time.sleep(NOTICE_SETTLE_SECONDS)
        if agent_status(herdr("agent", "get", pane)) not in ("idle", "done"):
            return False
        if not composer_empty(herdr("agent", "read", pane, "--source", "visible", "--format", "ansi").get("text", "")):
            return False
    return True


def add_notice(path, target, status):
    run = Run(path)
    with run.locked():
        run.state.setdefault("notices", []).append({"target": target, "status": status, "state": "pending", "ts": now()})
        run.event("notice", target=target, status=status)


def set_notices(path, old, new):
    """Move the notices in state `old` to `new`; returns them."""
    run = Run(path)
    with run.locked():
        moved = [n for n in run.state.get("notices", []) if n["state"] == old]
        for n in moved:
            n["state"] = new
        if moved:
            run.event("notices-" + new, targets=[n["target"] for n in moved])
    return moved


def deliver_notices(path):
    """Send every pending notice to the coordinator chat, once. Returns when none is left or the chat is gone."""
    with open(Path(path) / ".notify.lock", "a") as lock:  # one sender at a time
        fcntl.flock(lock, fcntl.LOCK_EX)
        while True:
            st = load_state(path)
            if st.get("coordinator", {}).get("engine") != "codex" \
                    or not any(n["state"] == "pending" for n in st.get("notices", [])):
                return
            pane = st["herdr"]["coordinator_pane"]
            try:
                if chat_is_free(pane):
                    sent = set_notices(path, "pending", "sending")
                    if not sent:
                        return
                    herdr("agent", "prompt", pane, f"$agent-drover Run {path}: "
                          + "; ".join(f"{n['target']}: {n['status']}" for n in sent)
                          + ". Continue the dispatch loop.")
                    set_notices(path, "sending", "sent")
                    return
            except HerdrError as e:
                set_notices(path, "sending", "pending")
                if e.herdr_code == "agent_not_found":
                    return  # chat closed: `resume` shows what is left
            time.sleep(NOTICE_POLL_SECONDS)


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except (OSError, TypeError):
        return False


def start_watcher(path, target, timeout):
    """Start a detached watcher for one task and return at once."""
    run = Run(path)
    st = load_state(path)
    if st.get("coordinator", {}).get("engine") != "codex":
        raise OrchError("--notify is for a Codex coordinator. In Claude Code run `watch` in background")
    herdr("agent", "get", st["herdr"]["coordinator_pane"])  # fails here, not later in the detached process
    with run.locked():
        if alive(run.state.setdefault("watchers", {}).get(target)):
            print(f"{target}: already being watched")
            return 0
        with open(run.path / "watchers.log", "a") as log:
            p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "watch", str(path), target,
                                  "--timeout", str(timeout), "--notify-child"],
                                 stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        run.state["watchers"][target] = p.pid
    print(f"{target}: watching. This chat gets a message when it settles; end your turn")
    return 0


def watch_and_notify(path, target, timeout):
    try:
        status, code, _ = watch_once(path, target, timeout)
    except OrchError as e:
        status, code = f"watcher failed ({e})", e.code
    run = Run(path)
    with run.locked():
        run.state.setdefault("watchers", {}).pop(target, None)
    if status != "duplicate":
        add_notice(path, target, status)
    deliver_notices(path)
    return code


def register_coordinator(path):
    """The chat that resumes a run becomes its coordinator. Prints the notices the old chat never got."""
    run = Run(path)
    with run.locked():
        run.state["coordinator"] = {"engine": chat_engine()}
        run.state["herdr"]["coordinator_pane"] = os.environ.get("HERDR_PANE_ID")
        run.event("coordinator", engine=chat_engine(), pane=os.environ.get("HERDR_PANE_ID"))
    # "sending" means the sender died halfway: showing it twice is better than losing it.
    for n in set_notices(path, "sending", "sent") + set_notices(path, "pending", "sent"):
        print(f"undelivered: {n['target']}: {n['status']}")




# ---------------------------------------------------------------- runners

def parse_request(path):
    text = Path(path).read_text()
    fields = parse_header(text) or {}
    for line in text.splitlines():  # also accept bare `key: value` lines
        m = re.match(r"^(cmd|cwd|timeout|idempotent|why|kind|task-id):\s*(.+)$", line.strip())
        if m and m.group(1) not in fields:
            fields[m.group(1)] = m.group(2).strip().strip("`")
    return fields


def pick_runner(state):
    """Return ('free', name) | ('spawn', next-number) | ('queue', None)."""
    limit = CONFIG["agents"]["runner"]["max"]
    runners = {n: a for n, a in state["agents"].items() if a["profile"] == "runner"}
    for n, a in runners.items():
        if a["state"] in ("free", "done"):
            return "free", n
    if sum(a["state"] == "running" for a in runners.values()) < limit:
        used = {int(m.group(1)) for a in runners.values() if (m := re.search(r"runner-(\d+)$", a["label"]))}
        return "spawn", min(set(range(1, len(used) + 2)) - used)
    return "queue", None


def cmd_runner(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        rr = run.state["runner_requests"]
        if a.close_pool:
            for n, ag in run.state["agents"].items():
                if ag["profile"] == "runner" and ag["state"] == "free":
                    ag["state"] = "done"
            run.event("runner-pool-closed")
            print("runner pool closed")
            return 0
        if a.request:
            path = Path(a.request)
            path = path if path.is_absolute() else rel(run, "requests", path.name)
            if not path.exists():
                raise OrchError(f"request not found: {path}")
            rid = path.stem
            req = parse_request(path)
            if "cmd" not in req:
                raise OrchError("runner request needs at least `cmd:`")
            prev = rr.get(rid)
            if prev and prev["state"] in ("running", "queued"):
                raise OrchError(f"{rid} is already {prev['state']}")
            if prev and not a.retry:
                raise OrchError(f"{rid} already ran ({prev['state']}); pass --retry to run it again")
            if prev and req.get("idempotent", "no").lower() not in ("yes", "true") and not a.confirmed:
                if prev["state"] != "confirm":
                    prev["state"] = "confirm"
                    run.event("runner-confirm-needed", request=rid)
                    run.save()
                raise OrchError(f"{rid} is not idempotent: ask the user, then pass --retry --confirmed")
            rr[rid] = {"id": rid, "path": str(path), "task": req.get("task-id") or rid.rsplit("-", 1)[0],
                       "cmd": req["cmd"], "cwd": req.get("cwd"), "timeout": req.get("timeout"),
                       "idempotent": req.get("idempotent", "no"), "why": req.get("why"),
                       "state": "queued", "runner": None, "exit_code": None, "queued": now()}
            run.event("runner-request", request=rid, cmd=req["cmd"], retry=bool(prev) or None)
        started = drain(run)
    for rid, runner in started:
        print(f"{rid} -> {runner}  (watch it: orch.py watch {run.path} {rid})")
    queued = [r for r, v in run.state["runner_requests"].items() if v["state"] == "queued"]
    if queued:
        print(f"queued: {', '.join(queued)}")
    return 0


def runner_prompt(kind, rid, request, log, summary):
    skills = ", ".join(s[kind] for s in CONFIG["agents"]["runner"]["skills"] if s["load"] == "start")
    msg = (f"Runner request {rid}. Your role: {SKILL_DIR / 'profiles' / 'runner.md'}. Skills: {skills or 'none'}. "
           f"Read {request} and follow it. Log: {log}. Summary: {summary}.")
    if CONFIG["rules"]["extra"]:
        msg += " Extra rules: " + " ".join(CONFIG["rules"]["extra"])
    return msg


def drain(run):
    """Assign queued requests to free runners, creating runners up to `agents.runner.max`."""
    started = []
    for rid, req in run.state["runner_requests"].items():
        if req["state"] != "queued":
            continue
        kind, val = pick_runner(run.state)
        if kind == "queue":
            break
        if kind == "spawn":
            name, ok = spawn(run, "runner", tab="RUNNERS", name=f"runner-{val:03d}")
            if not ok:
                break
            val = name
        runner = val
        log = rel(run, "runner-logs", f"{rid}.log")
        summ = rel(run, "runner-logs", f"{rid}.summary.md")
        msg = runner_prompt(run.state["agents"][runner]["kind"], rid, req["path"], log, summ)
        run.event("runner-dispatch-intent", request=rid, runner=runner)
        req.update(state="running", runner=runner, started=now())
        run.state["agents"][runner].update(state="running", task=rid)
        run.save()
        try:
            herdr("agent", "prompt", runner, msg)
        except HerdrError as e:
            run.event("runner-dispatch-failed", request=rid, error=str(e))
            req.update(state="queued", runner=None)
            run.state["agents"][runner]["state"] = "blocked"
            continue
        run.event("runner-dispatched", request=rid, runner=runner)
        started.append((rid, runner))
    return started


def collect_runner(run, rid):
    req = run.state["runner_requests"][rid]
    runner = run.state["agents"].get(req["runner"] or "", {})
    f = rel(run, "runner-logs", f"{rid}.summary.md")
    h = parse_header(f.read_text()) if f.exists() else {}
    if h.get("request-id") != rid or "exit-code" not in h:
        run.event("runner-summary-invalid", request=rid, exists=f.exists())
        req["state"] = "blocked"
        runner["state"] = "blocked"  # out of the pool until inspected
        return "blocked (no valid summary)"
    req.update(state="done", exit_code=h["exit-code"], finished=now())
    runner.update(state="free", task=None)
    run.event("runner-result", request=rid, exit_code=h["exit-code"])
    return f"exit {h['exit-code']} (summary: {f})"


# ---------------------------------------------------------------- run, status, resume

def cmd_run_set(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        st = run.state
        if a.next_iteration:
            st["iteration"] += 1
            st["iterations"][str(st["iteration"])] = {"started": now(), "baseline": None}
            run.event("iteration-start", iteration=st["iteration"])
        if a.phase:
            st["phase"] = a.phase
            run.event("phase", phase=a.phase)
        if a.mode:
            st["mode"] = a.mode
            run.event("mode", mode=a.mode)
        if a.approve_plan:
            plan = rel(run, "plan.md")
            if not plan.exists():
                raise OrchError("plan.md missing")
            st["plan_sha256"] = hashlib.sha256(plan.read_bytes()).hexdigest()
            run.event("plan-approved", sha256=st["plan_sha256"])
    print(status_line(run.state))


def cmd_agent_set(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        ag = run.state["agents"].get(a.name)
        if not ag:
            raise OrchError(f"unknown agent {a.name}")
        valid = RUNNER_STATES if ag["profile"] == "runner" else AGENT_STATES
        if a.state not in valid:
            raise OrchError(f"state must be one of {valid}")
        run.event("agent-set", agent=a.name, state=a.state, note=a.note)
        ag["state"] = a.state
    print(f"{a.name}: {a.state}")


def cmd_event(a):
    run = Run(resolve_run(a.run))
    with run.locked():
        rec = run.event(a.type, task=a.task, agent=a.agent, msg=a.msg)
    print(json.dumps(rec, ensure_ascii=False))


def status_line(state):
    it = state["iteration"]
    tasks = [t for t in state["tasks"].values() if t["iteration"] == it]
    done = sum(t["phase"] == "done" for t in tasks)
    parts = [f"Iteration {it}: {done}/{len(tasks)} tasks done"]
    for tid in topo_order(state):
        t = state["tasks"][tid]
        if t["iteration"] != it:
            continue
        if t["phase"] == "waiting":
            open_, bad = deps_state(state, tid)
            parts.append(f"{tid} held by {', '.join(bad)}" if bad else f"{tid} waits for {', '.join(open_)}")
        elif t["phase"] in ("failed", "blocked"):
            parts.append(f"{tid} {t['phase']}")
    q = sum(r["state"] == "queued" for r in state["runner_requests"].values())
    if q:
        parts.append(f"{q} runner request(s) queued")
    return "; ".join(parts)


def cmd_status(a):
    print(status_line(load_state(resolve_run(a.run))))


def cmd_resume(a):
    """List non-terminal work and the next action for each item, and make this chat the coordinator."""
    path = resolve_run(a.run)
    if not a.offline:
        register_coordinator(path)
    st = load_state(path)
    print(f"run {st['run_id']} phase={st['phase']} iteration={st['iteration']} mode={st['mode']}")
    print(f"read: {path / 'handoff.md'}, {path / 'events.jsonl'} (last events below)")
    print(f"panel: {st.get('herdr', {}).get('panel_mode') or 'kitty'} (reopen: orch open-panel <run>, same mode)")
    how = "run `watch --notify`" if st.get("coordinator", {}).get("engine") == "codex" else "run `watch` in background"
    live = None
    if not a.offline:
        try:
            live = {ag.get("name"): ag for ag in (find_list(herdr("agent", "list")) or []) if isinstance(ag, dict)}
        except HerdrError as e:
            print(f"herdr unavailable ({e}); treating every agent as gone")
            live = {}
    for tid in topo_order(st):
        t = st["tasks"][tid]
        if t["phase"] == "done":
            continue
        ag = t.get("agent")
        alive = None if live is None else bool(ag and ag in live)
        steps = f"{t['steps_done']}/{t['steps_total']}" if t["steps_total"] else "-"
        if t["phase"] in ("waiting", "pending"):
            nxt = "dispatch when ready (task ready)" if t["phase"] == "pending" else t.get("reason") or "waiting"
        elif alive is None:
            nxt = "check agent with herdr (offline mode)"
        elif alive:
            hs = agent_status({"result": {"agent": live[ag]}})
            nxt = f"agent alive ({hs}): {how}, or `collect` if idle"
        else:
            nxt = ("agent gone: compare scope with `changed`, read results file, then `brief` a new attempt "
                   "telling the worker to verify partial work and continue from the last checked step")
        print(f"{tid} [{t['phase']}] agent={ag or '-'} attempt={t['attempt']} steps={steps} -> {nxt}")
    for rid, r in st["runner_requests"].items():
        if r["state"] in ("queued", "running", "blocked"):
            rerun = "re-run allowed" if r["idempotent"].lower() in ("yes", "true") else "NOT idempotent: ask the user"
            print(f"{rid} [runner {r['state']}] runner={r['runner'] or '-'} -> {rerun}")
    events = (path / "events.jsonl").read_text().splitlines()[-a.events:]
    print("--- last events ---")
    print("\n".join(events))


def cmd_profiles(a):
    """Every agent with its engine, model, effort and purpose (`--flags`: exact launch flags)."""
    for name, p in PROFILES.items():
        print(f"{name:14} {p['character']:10} {p['kind']:6} {p['model']:18} {p['effort']:7} {p['description']}")
        if a.flags:
            print("    " + " ".join(launch_args(name, "<run>", "<uuid>")))


def cmd_config(a):
    if a.action == "init":
        print(f"created {config.init()}\nEdit it, then run `config check`.")
        return 0
    cfg = config.load()
    own = config.user_path()
    print(f"defaults: {config.DEFAULTS}")
    print(f"yours:    {own}" + ("" if own.exists() else " (not created; run `config init`)"))
    if a.action == "check":
        print("ok")
        return 0
    print(f"engines:  {', '.join(cfg['engines'])}\npanel:    {cfg['panel']['mode']}")
    for r in cfg["rules"]["extra"]:
        print(f"rule:     {r}")
    for name, ag in cfg["agents"].items():
        if name == "coordinator":
            kind, head = chat_engine(), "the chat where you call the skill (its model is set there)"
        else:
            p = config.launch_profile(cfg, name)
            kind, head = p["kind"], f"{p['kind']} {p['model']} {p['effort']}"
        print(f"\n{name}: {head}\n  {ag['description']}")
        for s in ag["skills"]:
            print(f"  - {s[kind]} [{s['load']}]: {s['description']}")
    return 0


def cmd_coordinator(a):
    """Compare the chat's own model with the accepted list. Exit 7: ask the user first."""
    c = CONFIG["agents"]["coordinator"]
    a.engine = a.engine or chat_engine()
    if not a.model:
        import doctor
        a.model = (doctor.codex_session_model() if a.engine == "codex" else None) or "unknown"
    if config.model_accepted(a.model, c[f"{a.engine}_accepted"]):
        print(f"ok: {a.model}")
        return 0
    rec = c[f"{a.engine}_recommended"]
    print(f"This chat is the coordinator and runs on \"{a.model}\". Recommended: {rec['model']}, effort "
          f"{rec['effort']}. Also accepted: {', '.join(c[f'{a.engine}_accepted'])}.\n"
          f"Only the user can change it, with /model. Ask: change the model, or continue with this one?")
    return EXIT_ASK_USER


def cmd_doctor(a):
    import doctor
    return doctor.report(CONFIG, chat_engine())


# ---------------------------------------------------------------- CLI

EPILOG = """exit codes: 0 ok, 1 error, 2 usage or spawn name in use,
3 dependency graph (cycle, unknown or unfinished deps), 4 agent blocked, 5 timeout,
6 not a git work tree, 7 ask the user first. <run> is a run dir, or a run-id under the runs of $ORCH_WORKSPACE or the cwd. Runs live in $DROVER_HOME or /tmp/claude-<uid>/agent-drover."""


def build_parser():
    p = argparse.ArgumentParser(prog="orch.py", description=__doc__.splitlines()[0], epilog=EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create <root>/<slug>/runs/<run-id>/ outside the workspace and print the run-id")
    s.add_argument("workspace")
    s.add_argument("--run-id")
    s.add_argument("--repo", action="append", help="git repo to baseline (repeatable; default: auto)")
    s.add_argument("--no-git", action="store_true", help="accept a workspace without any Git repository")
    s.add_argument("--name-prefix", help="prefix for Herdr agent names, e.g. run2-")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("baseline", help="record git status + diff hash per repo (read-only Git)")
    s.add_argument("run")
    s.add_argument("--iter", type=int)
    s.set_defaults(fn=cmd_baseline)

    s = sub.add_parser("changed", help="files changed since the iteration baseline")
    s.add_argument("run")
    s.add_argument("--iter", type=int)
    s.add_argument("--absolute", action="store_true")
    s.set_defaults(fn=cmd_changed)

    t = sub.add_parser("task", help="manage tasks: add | import | set | ready").add_subparsers(dest="tcmd", required=True)
    s = t.add_parser("add")
    s.add_argument("run")
    s.add_argument("--id", required=True)
    s.add_argument("--title", required=True)
    s.add_argument("--profile")
    s.add_argument("--files", default="")
    s.add_argument("--depends-on", default="", help="comma list; @iteration = all impl tasks of this iteration")
    s.add_argument("--kind", default="impl", choices=["plan", "impl", "review", "verify"])
    s.add_argument("--steps-total", type=int, default=0)
    s.set_defaults(fn=cmd_task_add)
    s = t.add_parser("import", help="import `### T1: title` blocks from a plan file")
    s.add_argument("run")
    s.add_argument("plan")
    s.set_defaults(fn=cmd_task_import)
    s = t.add_parser("set")
    s.add_argument("run")
    s.add_argument("id")
    s.add_argument("--phase")
    s.add_argument("--profile")
    s.add_argument("--profile-reason")
    s.add_argument("--agent")
    s.add_argument("--reason")
    s.add_argument("--title")
    s.add_argument("--files")
    s.add_argument("--depends-on")
    s.add_argument("--steps-total", type=int)
    s.set_defaults(fn=cmd_task_set)
    s = t.add_parser("ready", help="promote waiting->pending; print dispatchable task IDs")
    s.add_argument("run")
    s.set_defaults(fn=cmd_task_ready)

    s = sub.add_parser("brief", help="new attempt: write briefs/<id>-a<n>.md and the result skeleton")
    s.add_argument("run")
    s.add_argument("id")
    s.set_defaults(fn=cmd_brief)

    s = sub.add_parser("spawn", help="create a pane, start an agent, record IDs")
    s.add_argument("run")
    s.add_argument("profile", choices=config.AGENTS)
    s.add_argument("--tab", help="tab label: PLANNING | IMPLEMENTATION | RUNNERS")
    s.add_argument("--split", help="<pane-id>:right|down")
    s.add_argument("--label")
    s.add_argument("--timeout", type=int, default=60000, help="startup timeout in ms")
    s.add_argument("--fresh", action="store_true", help="start a new agent even when an idle one of the profile exists")
    s.set_defaults(fn=cmd_spawn)

    s = sub.add_parser("open-panel", help="rename this tab CHAT and open the Team-Watch panel below")
    s.add_argument("run")
    s.add_argument("--pane", help="coordinator pane (default $HERDR_PANE_ID)")
    s.add_argument("--reset", action="store_true", help="close the current panel pane first and open a fresh one")
    s.add_argument("--ratio", type=float, default=0.7)
    s.add_argument("--text", action="store_true",
                   help="text panel (no Kitty graphics); also DROVER_PANEL=text, e.g. in Apple Terminal")
    s.add_argument("--kitty", action="store_true", help="card panel (default); overrides a recorded text mode")
    s.set_defaults(fn=cmd_open_panel)

    s = sub.add_parser("close", help="close an agent's pane (not while it is working) and mark it closed")
    s.add_argument("run")
    s.add_argument("name")
    s.set_defaults(fn=cmd_close)

    s = sub.add_parser("send", help="write-ahead dispatch of the current attempt's brief")
    s.add_argument("run")
    s.add_argument("id")
    s.add_argument("--agent")
    s.add_argument("--continue", dest="continue_", action="store_true", help="resume after a request is answered")
    s.set_defaults(fn=cmd_send)

    s = sub.add_parser("watch", help="block until the agent settles, then collect (run in background)")
    s.add_argument("run")
    s.add_argument("id", help="task ID or runner request ID")
    s.add_argument("--timeout", type=int, default=3600000, help="ms")
    s.add_argument("--notify", action="store_true",
                   help="Codex coordinator: return at once and send this chat a message when the agent settles")
    s.add_argument("--notify-child", action="store_true", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("collect", help="validate the result/summary file now, without waiting")
    s.add_argument("run")
    s.add_argument("id")
    s.set_defaults(fn=cmd_collect)

    s = sub.add_parser("runner", help="queue a runner request and dispatch to the pool (agents.runner.max)")
    s.add_argument("run")
    s.add_argument("request", nargs="?", help="requests/<task>-<n>.md (omit to drain the queue)")
    s.add_argument("--retry", action="store_true")
    s.add_argument("--confirmed", action="store_true", help="user confirmed re-running a non-idempotent command")
    s.add_argument("--close-pool", action="store_true", help="end of run: free runners -> done")
    s.set_defaults(fn=cmd_runner)

    s = sub.add_parser("run", help="run-level changes: phase, mode, iteration, plan approval")
    s.add_argument("run")
    s.add_argument("--phase")
    s.add_argument("--mode", choices=["plan", "direct"])
    s.add_argument("--next-iteration", action="store_true")
    s.add_argument("--approve-plan", action="store_true", help="hash plan.md and log approval")
    s.set_defaults(fn=cmd_run_set)

    s = sub.add_parser("agent", help="set an agent's orchestrator state")
    s.add_argument("run")
    s.add_argument("name")
    s.add_argument("state")
    s.add_argument("--note")
    s.set_defaults(fn=cmd_agent_set)

    s = sub.add_parser("event", help="append a free-form event")
    s.add_argument("run")
    s.add_argument("type")
    s.add_argument("--task")
    s.add_argument("--agent")
    s.add_argument("--msg")
    s.set_defaults(fn=cmd_event)

    s = sub.add_parser("status", help="one-line summary for the console")
    s.add_argument("run")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("resume", help="list non-done work and next actions; this chat becomes the coordinator")
    s.add_argument("run")
    s.add_argument("--offline", action="store_true", help="read-only: do not query herdr or change the coordinator")
    s.add_argument("--events", type=int, default=15)
    s.set_defaults(fn=cmd_resume)

    s = sub.add_parser("profiles", help="print every agent: engine, model, effort, purpose")
    s.add_argument("--flags", action="store_true", help="also print the exact launch flags")
    s.set_defaults(fn=cmd_profiles)

    s = sub.add_parser("config", help="init: create your own agents.toml | show: merged result | check: validate")
    s.add_argument("action", choices=["init", "show", "check"])
    s.set_defaults(fn=cmd_config, own_config=True)

    s = sub.add_parser("doctor", help="check requirements: Python, Herdr, engines, models and skills (read-only)")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("coordinator", help="check the model of the chat that runs the skill")
    s.add_argument("model", nargs="?", help="model ID of this chat, or `unknown`; Codex chats leave it out")
    s.add_argument("--engine", choices=config.ENGINES, help="default: the engine of this chat")
    s.set_defaults(fn=cmd_coordinator)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if not getattr(args, "own_config", False):
            load_config()
        return args.fn(args) or 0
    except config.ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR
    except OrchError as e:
        print(f"error: {e}", file=sys.stderr)
        return e.code


if __name__ == "__main__":
    sys.exit(main())
