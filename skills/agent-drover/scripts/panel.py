#!/usr/bin/env python3
"""Team panel: read-only view of a run (state.json and events.jsonl).

Sections by state: NEEDS YOU, RUNNING, WAITING, COMPLETED, LAST (runner requests sit in the
section of their state; no RUNNERS section). Status is a glyph
plus a colour, never colour alone; colour is off with NO_COLOR or when stdout
is not a TTY. Text is the default. `--kitty` shows every task and runner row as a large
animated card (8x4 sprite, 2 spaces, 4 text lines) in a left-to-right grid per section;
every agent is a card (idle agents and free runners wait, finished agents complete); sheets follow
the state. With a TTY the live panel scrolls: arrows or j/k, PgUp/PgDn, g/G, r redraw, q to quit; NEEDS YOU
and the header stay put. `--once` keeps the fixed fit with a `+N more` line.
Sprites are re-sent after a time gap, a resize, every 20 s and on `r`, because a terminal that lost
its image store (sleep, screen lock, reattach) fails silently.
It needs an outer
terminal with Kitty graphics: works inside Herdr when the outer terminal supports it
(Ghostty verified); Apple Terminal does not (herdrdev/herdr#5295: escapes leak as
text). Below 60 columns it falls back to text. The live loop repaints text only when
rows change; the sprite tick only re-places images. The panel never
writes and never talks to agents or to Herdr.
"""

import argparse
import base64
import json
import os
import re
import shutil
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from orch import PROFILES, deps_state, load_config, resolve_run, topo_order  # noqa: E402
from config import ConfigError  # noqa: E402

ASSETS = Path(__file__).resolve().parent.parent / "assets" / "pixel-art"
QUIET_SECONDS = 600
ACTIVE_PHASES = ("dispatched", "in_progress")

GLYPH = {"working": "●", "waiting": "◌", "attention": "!", "done": "✓", "failed": "✗"}
COLOR = {"working": "36", "waiting": "90", "attention": "33", "done": "32", "failed": "31"}
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def visible_len(s):
    """Length without ANSI colour codes."""
    return len(ANSI_RE.sub("", s))


def clip(text, width):
    text = str(text)
    if width <= 0:
        return ""
    return text if len(text) <= width else text[:max(width - 1, 0)] + "…"


def bar(done, total, width=10):
    if total <= 0:
        return "░" * width
    full = round(width * done / total)
    return "█" * full + "░" * (width - full)


def parse_ts(ts):
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def fmt_elapsed(seconds):
    s = max(int(seconds), 0)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def load_events(run_dir):
    out = []
    try:
        for line in (Path(run_dir) / "events.jsonl").read_text().splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    except OSError:
        pass
    return out


def event_target(e):
    return e.get("task") or e.get("request") or e.get("target") or e.get("agent") or "run"


def event_text(e):
    """One short phrase per event type for the LAST strip."""
    t = e["type"]
    if t == "result":
        return f"{e.get('status')} {e.get('steps', '')}".strip()
    if t in ("dispatched", "brief"):
        return f"{t} a{e.get('attempt')}"
    if t == "result-ignored":
        return f"result ignored: {e.get('reason')}"
    if t in ("start-blocked", "agent-blocked"):
        return f"blocked: {e.get('reason')}"
    if t == "watch-wake":
        return f"woke ({e.get('herdr_state')})"
    if t == "runner-result":
        return f"exit {e.get('exit_code')}"
    if t == "runner-request":
        return f"queued: {e.get('cmd')}"
    if t == "agent-set":
        return f"agent {e.get('state')}" + (f": {e['note']}" if e.get("note") else "")
    if t == "phase":
        return f"phase {e.get('phase')}"
    if t == "tasks-ready":
        return "ready: " + " ".join(e.get("tasks", []))
    return t


def is_verify_node(t):
    """The V<iter> graph node: kind verify, no profile, no agent (a runner runs its commands)."""
    return t.get("kind") == "verify" and not t.get("profile") and not t.get("agent")


def task_char(t):
    return PROFILES.get(t.get("profile") or "", {}).get("character") or ("Runner" if is_verify_node(t) else "?")


def task_tag(t, ag=None):
    """Agent name for the status line; `verify` for the verify node."""
    return (ag or {}).get("name") or ("verify" if is_verify_node(t) else "")


def task_status(state, t):
    """Return (bucket, glyph key, status word) for a task."""
    ag = state["agents"].get(t.get("agent") or "", {})
    ph = t["phase"]
    needs_input = ph == "in_progress" and (
        t.get("result_status") == "needs-input"
        or (t.get("result_status") is None and t.get("requests") and ag.get("state") == "waiting"))
    if ph == "failed":
        return "needs", "failed", "failed"
    if ph == "blocked" or (ph in ACTIVE_PHASES and ag.get("state") == "blocked"):
        return "needs", "attention", "blocked"
    if needs_input:
        return "needs", "attention", "needs-input"
    if ph in ACTIVE_PHASES:
        return "running", "working", ph
    if ph == "done":
        return "done", "done", "done"
    return "waiting", "waiting", "ready" if ph == "pending" else "waiting"


GRID_GAP = 2
TEXT_WIDTH = 36        # card text width (min 28)
SPRITE_PAD = 10        # 8 sprite cells + 2 spaces
CARD_MIN_WIDTH = 60
CELLS = (8, 4)         # sprite cells (wide, high)
SECTION_ORDER = ["needs", "running", "waiting", "done"]  # priority; the drop order is the reverse


class Painter:
    """Builds rows: (character or None, line). Colour goes on the glyph only,
    after every width calculation, so ANSI codes never count as width."""

    def __init__(self, width, color):
        self.width, self.color, self.rows = width, color, []

    def glyph(self, key):
        g = GLYPH[key]
        return f"\x1b[{COLOR[key]}m{g}\x1b[0m" if self.color else g

    def dim(self, text):
        return f"\x1b[2m{text}\x1b[0m" if self.color else text

    def text(self, line=""):
        self.rows.append((None, clip(line, self.width)))

    def row(self, key, left, flex, right="", character=None, dim=False):
        """` G  <left><flex...>  <right>`; `flex` takes the remaining width.
        The right field is never cut: the title shrinks first, then `left`."""
        tail = len(right) + 2 if right else 0
        avail = self.width - 4
        left = clip(left, max(avail - tail, 0)) if len(left) + tail > avail else left
        room = avail - len(left) - tail
        body = left + clip(flex, room).ljust(max(room, 0)) + ("  " + right if right else "")
        body = body if right else body.rstrip()
        self.rows.append((character, f" {self.glyph(key)}  " + (self.dim(body) if dim else body)))


class Analysis:
    """Everything both layouts need, computed once from state and events."""

    def __init__(self, state, events, now, run_dir):
        self.state, self.now = state, now
        self.it = state["iteration"]
        order = [tid for tid in topo_order(state) if state["tasks"][tid]["iteration"] == self.it]
        self.tasks = [state["tasks"][tid] for tid in order]
        self.agents = agents = state["agents"]
        self.idw = max([3] + [len(t["id"]) for t in self.tasks]) + 2

        # Elapsed: last `dispatched` event of the current attempt. Activity: last event or result write.
        self.dispatched, self.activity = {}, {}
        for e in events:
            tid = e.get("task")
            if not tid:
                continue
            ts = parse_ts(e["ts"])
            self.activity[tid] = max(self.activity.get(tid, 0), ts)
            if e["type"] == "dispatched":
                self.dispatched[(tid, e.get("attempt"))] = ts
        if run_dir:
            for t in self.tasks:
                try:
                    mtime = (Path(run_dir) / "results" / f"{t['id']}-a{t['attempt']}.md").stat().st_mtime
                    self.activity[t["id"]] = max(self.activity.get(t["id"], 0), mtime)
                except OSError:
                    pass

        self.buckets = {"needs": [], "running": [], "waiting": [], "done": []}
        for t in self.tasks:
            b, key, word = task_status(state, t)
            self.buckets[b].append((t, key, word))

        # An agent whose task has a card in this iteration (any bucket) is covered by that card.
        # Loose agents (no task card, or blocked while their task card is not in NEEDS): blocked ones go to
        # NEEDS YOU; idle ones wait and finished ones complete as cards (counts kept for the text panel).
        in_needs = {t.get("agent") for t, _, _ in self.buckets["needs"]}
        task_agents = {t.get("agent") for b in self.buckets.values() for t, _, _ in b}
        loose = [a for a in agents.values() if a["profile"] != "runner" and a["state"] != "closed"
                 and (a["name"] not in task_agents or (a["state"] == "blocked" and a["name"] not in in_needs))]
        self.blocked_agents = [a for a in loose if a["state"] == "blocked"]
        # A finished (done) agent keeps its pane and is reusable, so it counts as idle.
        self.finished = [a for a in loose if a["state"] == "failed"]
        self.idle = [a for a in loose if a["state"] not in ("blocked", "failed")]
        self.reqs = state.get("runner_requests", {})
        self.req_needs = [r for r in self.reqs.values() if r["state"] in ("blocked", "confirm")]
        self.runners = [a for a in agents.values() if a["profile"] == "runner"]
        self.needs_n = len(self.buckets["needs"]) + len(self.blocked_agents) + len(self.req_needs)
        self.done_n = len(self.buckets["done"])

    def meta(self, t, with_dash=False):
        """(step bar, elapsed with `quiet`) for a task."""
        steps = (f"{bar(t['steps_done'], t['steps_total'], 5)} {t['steps_done']}/{t['steps_total']}"
                 if t["steps_total"] else "")
        start = self.dispatched.get((t["id"], t["attempt"]))
        el = fmt_elapsed(self.now - start) if start else ("-" if with_dash else "")
        if el and self.now - self.activity.get(t["id"], self.now) > QUIET_SECONDS:
            el += " quiet"
        return steps, el

    def why_needs(self, t, word, ag):
        if word == "needs-input":
            return ", ".join("requests/" + Path(r).name for r in t.get("requests", [])) or "see result"
        if word == "blocked":
            return ag.get("blocked_reason") or t.get("reason") or "inspect pane"
        return t.get("reason") or f"result a{t['attempt']}"

    def why_waiting(self, t, word):
        if word == "ready":
            return "ready"
        open_, bad = deps_state(self.state, t["id"])
        return f"held by {', '.join(bad)}" if bad else f"waits for {', '.join(open_)}"

    def running_reqs(self):
        """[(runner agent, request, elapsed text)] for running runner requests."""
        out = []
        for r in self.reqs.values():
            if r["state"] == "running":
                start = parse_ts(r["started"]) if r.get("started") else None
                out.append((self.agents.get(r.get("runner") or "", {}), r,
                            fmt_elapsed(self.now - start) if start else "-"))
        return out

    def queued_reqs(self):
        return [r for r in self.reqs.values() if r["state"] == "queued"]

    def done_reqs(self):
        """[(runner agent, request, total time text or "")] for finished runner requests."""
        out = []
        for r in self.reqs.values():
            if r["state"] == "done":
                try:
                    total = fmt_elapsed(parse_ts(r["finished"]) - parse_ts(r["started"]))
                except (KeyError, ValueError):
                    total = ""
                out.append((self.agents.get(r.get("runner") or "", {}), r, total))
        return out

    def free_runners(self):
        return sum(x["state"] == "free" for x in self.runners)

    def footer(self, extra="", free=True):
        free = self.free_runners() if free else 0
        call = "$" if self.state.get("coordinator", {}).get("engine") == "codex" else "/"
        parts = [f"resume: {call}agent-drover resume {self.state['run_id']}"]
        if free:
            parts.append(f"{free} free runner{'s' if free != 1 else ''}")
        if extra:
            parts.append(extra)
        return " · ".join(parts)

    def agent_counts(self):
        return " · ".join(f"+{len(g)} {w}" for g, w in ((self.idle, "idle"), (self.finished, "finished")) if g)


def render(state, events, width=100, color=False, now=None, run_dir=None, last_n=3, collapse=False):
    """Text layout: a list of (character, line) rows for the Team-Watch panel."""
    now = time.time() if now is None else now
    a = Analysis(state, events, now, run_dir)
    p = Painter(width, color)
    agents, buckets, idw = a.agents, a.buckets, a.idw

    clock = datetime.fromtimestamp(now).strftime("%H:%M")
    head = f"Team-Watch · {state['run_id']} · iteration {a.it} · {state['phase']}"
    p.text(head + " " * max(width - len(head) - len(clock), 1) + clock)
    p.text(f"{bar(a.done_n, len(a.tasks))} {a.done_n}/{len(a.tasks)} tasks · {a.needs_n} needs you · "
           f"{len(buckets['running'])} running · {len(buckets['waiting'])} waiting")

    if a.needs_n:
        p.text()
        p.text("NEEDS YOU")
        for t, key, word in buckets["needs"]:
            ag = agents.get(t.get("agent") or "", {})
            char = ag.get("character") or task_char(t)
            p.row(key, f"{t['id']:<{idw}}{char:<12}{word:<13}", a.why_needs(t, word, ag),
                  ag.get("pane") or "", char)
        for b in a.blocked_agents:
            p.row("attention", f"{b['name']:<{max(idw, len(b['name']) + 2)}}{b['character']:<12}{'blocked':<13}",
                  b.get("blocked_reason") or "inspect pane", b.get("pane") or "", b["character"])
        for r in a.req_needs:
            runner = agents.get(r.get("runner") or "", {})
            note = " (not idempotent)" if r["state"] == "confirm" else ""
            p.row("attention", f"{r['id']:<{max(idw, len(r['id']) + 2)}}{'Runner':<12}{r['state']:<13}",
                  r["cmd"] + note, runner.get("pane") or "", "Runner")

    run_reqs, queued, done_reqs = a.running_reqs(), a.queued_reqs(), a.done_reqs()
    if buckets["running"] or run_reqs:
        p.text()
        p.text("RUNNING")
        for t, key, _ in buckets["running"]:
            ag = agents.get(t.get("agent") or "", {})
            steps, el = a.meta(t, with_dash=True)
            steps = steps or task_tag(t, ag) if is_verify_node(t) else steps
            char = ag.get("character") or task_char(t)
            p.row(key, f"{t['id']:<{idw}}{char:<12}{steps:<11}{el:<13}", t["title"], ag.get("pane") or "", char)
        for ra, r, el in run_reqs:
            p.row("working", f"{r['id']:<{idw}}{'Runner':<12}{'':<11}{el:<13}", r.get("cmd", ""),
                  ra.get("pane") or "", "Runner")

    if (buckets["waiting"] or queued) and not collapse:
        p.text()
        p.text("WAITING")
        for t, key, word in buckets["waiting"]:
            ag = agents.get(t.get("agent") or "")
            char = ag["character"] if ag else f"({task_char(t)})"
            p.row(key, f"{t['id']:<{idw}}{char:<14}{clip(a.why_waiting(t, word), 22):<24}", t["title"],
                  character=char.strip("()"), dim=not ag)
        for r in queued:
            p.row("waiting", f"{r['id']:<{idw}}{'(Runner)':<14}{'queued':<24}", r.get("cmd", ""),
                  character="Runner", dim=True)

    if (buckets["done"] or done_reqs or a.idle or a.finished) and not collapse:
        p.text()
        ids = " ".join([t["id"] for t, _, _ in buckets["done"]] + [r["id"] for _, r, _ in done_reqs])
        counts = a.agent_counts()
        tail = ("   " if ids and counts else "") + counts
        p.rows.append((None, "COMPLETED  " + p.glyph("done") + " " + clip(ids + tail, width - 13)))

    if collapse:
        parts = [f"{n} {c}" for n, c in (("WAITING", len(buckets["waiting"]) + len(queued)),
                                         ("COMPLETED", len(buckets["done"]) + len(done_reqs))) if c]
        if parts:
            p.text()
            p.text(" · ".join(parts))

    if events and last_n > 0:
        p.text()
        p.text("LAST")
        for e in reversed(events[-last_n:]):
            hhmmss = datetime.fromtimestamp(parse_ts(e["ts"])).strftime("%H:%M:%S")
            p.text(f" {hhmmss} {event_target(e)} {event_text(e)}")

    p.text()
    p.text(a.footer())
    return p.rows


# ---------------------------------------------------------------- Kitty grid of cards

def grid_geometry(width):
    """(text width, columns) for cards: text width 36 (min 28), columns by floor((w + gap) / (card + gap))."""
    tw = max(28, min(TEXT_WIDTH, width - SPRITE_PAD))
    card_w = SPRITE_PAD + tw
    return tw, max(1, (width + GRID_GAP) // (card_w + GRID_GAP))


def grid_items(a):
    """Cards in priority order: dicts with section, id, glyph key, texts and sheet state."""
    items, agents = [], a.agents

    def add(sec, key, ident, char, pane, l2, l3, l4, sheet=None, dim=False):
        """`sheet`: sprite sheet key; default is the character's base sheet."""
        items.append(dict(sec=sec, key=key, id=ident, char=char, pane=pane or "", l2=l2, l3=l3, l4=l4,
                          sheet=sheet or char.lower(), dim=dim))

    for t, key, word in a.buckets["needs"]:
        ag = agents.get(t.get("agent") or "", {})
        char = ag.get("character") or task_char(t)
        steps, el = a.meta(t)
        l3 = " ".join(x for x in (steps, el) if x)
        why = a.why_needs(t, word, ag)
        add("needs", key, t["id"], char, ag.get("pane"), " · ".join(x for x in (word, task_tag(t, ag)) if x),
            l3 or t["title"], why)
    for b in a.blocked_agents:
        add("needs", "attention", b["name"], b["character"], b.get("pane"), f"blocked · {b['name']}",
            b.get("label") or "", b.get("blocked_reason") or "inspect pane")
    for r in a.req_needs:
        runner = agents.get(r.get("runner") or "", {})
        add("needs", "attention", r["id"], "Runner", runner.get("pane"),
            " · ".join(x for x in (r["state"], runner.get("name")) if x), r["cmd"],
            "not idempotent" if r["state"] == "confirm" else "")
    for t, key, _ in a.buckets["running"]:
        ag = agents.get(t.get("agent") or "", {})
        steps, el = a.meta(t, with_dash=True)
        char = ag.get("character") or task_char(t)
        add("running", key, t["id"], char, ag.get("pane"),
            " · ".join(x for x in (t["phase"], task_tag(t, ag)) if x), " ".join(x for x in (steps, el) if x),
            t["title"])
    for ra, r, el in a.running_reqs():
        add("running", "working", r["id"], "Runner", ra.get("pane"),
            " · ".join(x for x in ("running", ra.get("name")) if x), el, r.get("cmd", ""))
    for t, key, word in a.buckets["waiting"]:
        ag = agents.get(t.get("agent") or "")
        char = ag["character"] if ag else task_char(t)
        add("waiting", key, t["id"], char, ag.get("pane") if ag else "",
            " · ".join(x for x in (word, task_tag(t, ag)) if x), a.why_waiting(t, word),
            t["title"], sheet=char.lower() + ":done", dim=not ag)
    for r in a.queued_reqs():
        add("waiting", "waiting", r["id"], "Runner", "", "waiting", "queued", r.get("cmd", ""),
            sheet="runner:idle", dim=True)
    for b in a.idle:
        add("waiting", "waiting", b["name"], b["character"], b.get("pane"), f"idle · {b['name']}", "free", "",
            sheet=b["character"].lower() + ":done")
    for x in a.runners:
        if x["state"] == "free":
            add("waiting", "waiting", x.get("label") or x["name"], "Runner", x.get("pane"),
                f"idle · {x['name']}", "free", "", sheet="runner:idle")
    for t, key, _ in a.buckets["done"]:
        ag = agents.get(t.get("agent") or "", {})
        start, last = a.dispatched.get((t["id"], t["attempt"])), a.activity.get(t["id"])
        total = f" · {fmt_elapsed(last - start)}" if start and last and last >= start else ""
        add("done", key, t["id"], ag.get("character") or task_char(t),
            ag.get("pane"), task_tag(t, ag) or "done", "done" + total, t["title"],
            sheet=(ag.get("character") or task_char(t)).lower() + ":done")
    for ra, r, total in a.done_reqs():
        code = r.get("exit_code")
        add("done", "done" if code is None or str(code) == "0" else "failed", r["id"], "Runner", ra.get("pane"),
            " · ".join(x for x in (f"exit {code}" if code is not None else "done", ra.get("name")) if x),
            "done" + (f" · {total}" if total else ""), r.get("cmd", ""), sheet="runner:done")
    for b in a.finished:
        add("done", "failed" if b["state"] == "failed" else "done", b["name"], b["character"], b.get("pane"),
            f"{b['state'] if b['state'] == 'failed' else 'done'} · {b['name']}", b.get("label") or "", "",
            sheet=b["character"].lower() + ":done")
    return items


def card_lines(item, tw, color):
    """The 4 text lines of one card, each exactly `tw` visible columns wide."""
    p = Painter(tw, color)
    g = p.glyph(item["key"])
    pane = item["pane"]
    left = clip(f"{item['id']} {item['char']}", max(tw - 2 - (len(pane) + 2 if pane else 0), 0))
    l1 = g + " " + left
    if pane:
        l1 += " " * max(tw - visible_len(l1) - len(pane), 1) + pane
    out = [l1]
    for x in (item["l2"], item["l3"], item["l4"]):
        x = clip(x, tw)
        out.append(p.dim(x) if item["dim"] and x else x)
    return [ln + " " * max(tw - visible_len(ln), 0) for ln in out]


SEC_TITLE = {"needs": "NEEDS YOU", "running": "RUNNING", "waiting": "WAITING", "done": "COMPLETED"}
KEYS_HINT = "↑↓ scroll · PgUp/PgDn page · g/G top/bottom · r redraw"


def grid_units(items, sec, shown, tw, cols, color, width):
    """Units of one section: the heading (with its blank line) joins the first card row.
    A unit = dict(lines, cards=[(relative line, sheet, column)], n=card count)."""
    group = [i for i in shown if i["sec"] == sec]
    total = sum(i["sec"] == sec for i in items)
    units, card_w = [], SPRITE_PAD + tw
    for r0 in range(0, len(group), cols):
        row = group[r0:r0 + cols]
        texts = [card_lines(i, tw, color) for i in row]
        lines = ["", clip(f"{SEC_TITLE[sec]} {total}", width)] if r0 == 0 else [""]
        base = len(lines)
        cards = [(base, i["sheet"], k * (card_w + GRID_GAP)) for k, i in enumerate(row)]
        lines += [(" " * GRID_GAP).join(" " * SPRITE_PAD + t[j] for t in texts).rstrip() for j in range(4)]
        units.append(dict(lines=lines, cards=cards, n=len(row)))
    return units


def last_lines(events, last_n, width):
    out = []
    if events and last_n > 0:
        out = ["", "LAST"]
        for e in reversed(events[-last_n:]):
            hhmmss = datetime.fromtimestamp(parse_ts(e["ts"])).strftime("%H:%M:%S")
            out.append(clip(f" {hhmmss} {event_target(e)} {event_text(e)}", width))
    return out


def head_lines(a, state, width, now):
    clock = datetime.fromtimestamp(now).strftime("%H:%M")
    head = f"Team-Watch · {state['run_id']} · iteration {a.it} · {state['phase']}"
    return [head + " " * max(width - len(head) - len(clock), 1) + clock,
            clip(f"{bar(a.done_n, len(a.tasks))} {a.done_n}/{len(a.tasks)} "
                 f"tasks · {a.needs_n} needs you · {len(a.buckets['running'])} running · "
                 f"{len(a.buckets['waiting'])} waiting", width)]


def render_grid(state, events, width, color, now, run_dir, height, show=None, last_n=3):
    """Kitty layout, whole. Returns (lines, cards, items); cards = [(line, sheet, col)].
    `show` = number of cards kept (priority order); the rest are listed on a `+N more` line."""
    a = Analysis(state, events, now, run_dir)
    items = grid_items(a)
    shown = items if show is None else items[:show]
    tw, cols = grid_geometry(width)
    lines, cards = head_lines(a, state, width, now), []
    for sec in SECTION_ORDER:
        for u in grid_units(items, sec, shown, tw, cols, color, width):
            cards += [(len(lines) + r, sh, c) for r, sh, c in u["cards"]]
            lines += u["lines"]
    rest = items[len(shown):]
    if rest:
        lines += ["", clip("+%d more: %s" % (len(rest), " ".join(i["id"] for i in rest)), width)]
    lines += last_lines(events, last_n, width)
    lines += ["", clip(a.footer(free=False), width)]
    return [ln.rstrip() for ln in lines], cards, items


# ---------------------------------------------------------------- scrolling

def build_layout(state, events, width, color, now, run_dir, kitty):
    """Full content split for scrolling: fixed top, pinned units (NEEDS YOU), scrolling units, fixed foot."""
    a = Analysis(state, events, now, run_dir)
    if kitty and width + 1 >= CARD_MIN_WIDTH:
        items = grid_items(a)
        tw, cols = grid_geometry(width)
        top = head_lines(a, state, width, now)
        pinned = grid_units(items, "needs", items, tw, cols, color, width)
        units = []
        for sec in SECTION_ORDER[1:]:
            units += grid_units(items, sec, items, tw, cols, color, width)
        tail = last_lines(events, 3, width)
        if tail:
            units.append(dict(lines=tail, cards=[], n=0))
        return dict(top=top, pinned=pinned, units=units, foot=["", clip(a.footer(free=False), width)])
    rows = [ln for _, ln in render(state, events, width, color, now, run_dir, 3, False)]
    return dict(top=rows[:2], pinned=[], units=[dict(lines=[ln], cards=[], n=1) for ln in rows[2:-2]],
                foot=rows[-2:])


def place_hint(title, width, counts):
    """Put the scroll hint into the title line, left of the clock. The counts always survive."""
    clock = title[-5:]
    head = title[:-5].rstrip()
    room = width - len(head) - len(clock) - 4
    hint = f"{KEYS_HINT} · {counts}"
    if len(hint) > room:
        hint = counts if len(counts) <= room else clip(counts, max(room, 0))
    return head + "  " + hint + " " * max(width - len(head) - 2 - len(hint) - len(clock), 1) + clock


def scroll_frame(lay, width, height, offset=0):
    """Return (lines, cards, info). Fixed top, NEEDS YOU and foot; the middle scrolls by unit.
    info = dict(offset, page, maxoff, overflow)."""
    flat = lambda us: sum(len(u["lines"]) for u in us)
    top, pin, body, foot = lay["top"], lay["pinned"], lay["units"], lay["foot"]
    total = len(top) + flat(pin) + flat(body) + len(foot)
    if height is None or total <= height:
        units, o, nvis, above, below, over = pin + body, 0, len(body), 0, 0, False
        info = dict(offset=0, page=len(body), maxoff=0, overflow=False)
    else:
        avail = height - len(top) - flat(pin) - len(foot)
        if avail < 6:  # NEEDS YOU alone would starve the rest: let everything scroll
            body, pin = pin + body, []
            avail = height - len(top) - len(foot)
        avail = max(avail, 1)
        maxoff = len(body) - 1
        for k in range(len(body)):
            if flat(body[k:]) <= avail:
                maxoff = k
                break
        o = min(max(offset, 0), maxoff)
        nvis, used = 0, 0
        for u in body[o:]:
            if nvis and used + len(u["lines"]) > avail:
                break
            nvis, used = nvis + 1, used + len(u["lines"])
        above, below = sum(u["n"] for u in body[:o]), sum(u["n"] for u in body[o + nvis:])
        units = pin + body[o:o + nvis]
        over = True
        info = dict(offset=o, page=max(nvis, 1), maxoff=maxoff, overflow=True)
    lines = list(top)
    if over:
        lines[0] = place_hint(lines[0], width, f"↑ {above} above · ↓ {below} below")
    cards = []
    for u in units:
        cards += [(len(lines) + r, sh, c) for r, sh, c in u["cards"]]
        lines += u["lines"]
    return lines + foot, cards, info


def frame_scroll(run_dir, width=None, kitty=False, height=None, offset=0):
    state = json.loads((Path(run_dir) / "state.json").read_text())
    width = (width or shutil.get_terminal_size((100, 30)).columns) - 1  # last column stays free
    lay = build_layout(state, load_events(run_dir), width, use_color(), time.time(), run_dir, kitty)
    return scroll_frame(lay, width, height, offset)


KEY_RE = re.compile(r"\x1b\[5~|\x1b\[6~|\x1b\[A|\x1b\[B|\x1bOA|\x1bOB|[jkgGqr]")
KEY_ACTION = {"\x1b[A": "up", "k": "up", "\x1bOA": "up", "\x1b[B": "down", "j": "down", "\x1bOB": "down",
              "\x1b[5~": "pgup", "\x1b[6~": "pgdn", "g": "top", "G": "bottom", "q": "quit", "r": "refresh"}


def apply_keys(data, offset, info):
    """Apply a chunk of key input. Returns (new offset, quit?, refresh?)."""
    refresh = False
    for m in KEY_RE.findall(data):
        act = KEY_ACTION[m]
        if act == "quit":
            return offset, True, refresh
        if act == "refresh":
            refresh = True
            continue
        page, top = info.get("page", 1), info.get("maxoff", 0)
        offset = {"up": offset - 1, "down": offset + 1, "pgup": offset - page, "pgdn": offset + page,
                  "top": 0, "bottom": top}[act]
        offset = min(max(offset, 0), top)
    return offset, False, refresh


REFRESH_SECONDS = 20  # safety net: re-send sprites even when nothing seemed to change


class RefreshPolicy:
    """When to re-send the sprite sheets. The terminal can drop its image store (sleep, screen lock,
    Herdr reattach, GPU reset) and `a=p` then fails silently, so the panel re-sends on: a time gap
    between ticks (process was suspended), a size change, a periodic timer, or the `r` key."""

    def __init__(self, now):
        self.last_tick = self.last_refresh = now
        self.size = None

    def check(self, now, wait, size, manual=False):
        """Return None, or "clear" (full repaint) / "soft" (re-send only), for this tick."""
        gap = now - self.last_tick > max(5, 3 * wait)
        resized = self.size is not None and size != self.size
        self.last_tick, self.size = now, size
        if manual or gap or resized:
            self.last_refresh = now
            return "clear"
        if now - self.last_refresh >= REFRESH_SECONDS:
            self.last_refresh = now
            return "soft"
        return None


# ---------------------------------------------------------------- Kitty cards

def gr(params, payload=""):
    return f"\x1b_G{params};{payload}\x1b\\"


DELETE_PLACEMENTS = gr("a=d,d=a,q=2")
DELETE_ALL = gr("a=d,d=A,q=2")


def png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    return struct.unpack(">II", head[16:24])


class Sprites:
    """Sprite sheets sent once per process (image id per character); each tick only
    re-places the current frame with a stable image id and placement id."""

    def __init__(self):
        self.sheets, self.sent, self.layout = {}, set(), None
        meta_file = ASSETS / "animations.json"
        meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
        files = {}
        for name, m in meta.items():
            files[name] = (m["file"], m)
            for state, sm in (m.get("states") or {}).items():  # each state sheet: own image id
                files[f"{name}:{state}"] = (sm["file"], m)  # same grid, frames and timing
        for i, (key, (fname, m)) in enumerate(sorted(files.items()), 1):
            path = ASSETS / fname
            if not path.exists():
                continue
            w, h = png_size(path)
            self.sheets[key] = dict(id=i, path=path, cols=m["columns"], fw=w // m["columns"],
                                    fh=h // m["rows"], frames=m["frames"], ms=m["frame_duration_ms"])

    def refresh(self):
        """Forget what was sent: the next paint() deletes placements, re-transmits the sheets and re-places."""
        self.sent.clear()
        self.layout = None

    def tick_seconds(self):
        return min([x["ms"] for x in self.sheets.values()] or [300]) / 1000

    def transmit(self, name):
        sh = self.sheets.get(name)
        if not sh or name in self.sent:
            return ""
        self.sent.add(name)
        payload = base64.standard_b64encode(str(sh["path"]).encode()).decode()
        return gr(f"a=t,f=100,t=f,i={sh['id']},q=2", payload)

    def place_cmd(self, name, pid, now):
        """Frame for `now`, 8x4 cells; every card animates."""
        cells = CELLS
        sh = self.sheets[name]
        f = sh["frames"][int(now * 1000 // sh["ms"]) % len(sh["frames"])]
        x, y = (f % sh["cols"]) * sh["fw"], (f // sh["cols"]) * sh["fh"]
        return gr(f"a=p,i={sh['id']},p={pid},x={x},y={y},w={sh['fw']},h={sh['fh']},"
                  f"c={cells[0]},r={cells[1]},C=1,q=2")

    def paint(self, cards, now, width, out):
        """cards: [(screen line index, sheet, column)]. Replace placements when the layout changes."""
        layout = (width, tuple(cards))
        buf = ""
        if layout != self.layout:
            buf += DELETE_PLACEMENTS
            self.layout = layout
        for pid, (line, name, col) in enumerate(cards, 1):
            name = name.lower()
            if name in self.sheets:
                buf += self.transmit(name) + f"\x1b[{line + 1};{col + 1}H" + self.place_cmd(name, pid, now)
        if buf:
            out.write(buf)
            out.flush()


def use_color():
    return sys.stdout.isatty() and "NO_COLOR" not in os.environ


def fit_rows(state, events, width, color, run_dir, kitty, height, now=None):
    """Return (lines, cards). `cards` = [(line index, sheet, column)], empty in text layout.
    Kitty grid: if it is too tall, LAST shrinks to 1 then hides, then the lowest-priority
    cards are dropped (COMPLETED, WAITING, RUNNING, ...) and listed on a `+N more` line.
    Text: LAST shrinks, then sections collapse to a count line, then `+N more`."""
    now = time.time() if now is None else now

    def cut(lines):
        keep = max(height - 2, 0)  # header, progress, ... `+N more`, footer
        more = len(lines) - 1 - keep
        return (lines[:keep] + [clip(f"+{more} more", width)] + lines[-1:])[-height:]

    if kitty and width + 1 >= CARD_MIN_WIDTH:
        lines, cards, items = render_grid(state, events, width, color, now, run_dir, height)
        if height is None:
            return lines, cards
        for last_n in (3, 1, 0):
            lines, cards, _ = render_grid(state, events, width, color, now, run_dir, height, last_n=last_n)
            if len(lines) <= height:
                return lines, cards
        for show in range(len(items) - 1, -1, -1):
            lines, cards, _ = render_grid(state, events, width, color, now, run_dir, height, show, 0)
            if len(lines) <= height:
                more, c2, _ = render_grid(state, events, width, color, now, run_dir, height, show, 1)
                return (more, c2) if len(more) <= height else (lines, cards)
        return cut(lines), []
    for last_n, collapse in ((3, False), (1, False), (0, False), (0, True)):
        rows = [ln for _, ln in render(state, events, width, color, now, run_dir, last_n, collapse)]
        if height is None or len(rows) <= height:
            return rows, []
    return cut(rows), []


def frame_rows(run_dir, width=None, kitty=False, height=None):
    """Return (screen lines, cards) for the current state, at most `height` lines when given."""
    state = json.loads((Path(run_dir) / "state.json").read_text())
    width = width or shutil.get_terminal_size((100, 30)).columns
    # Keep the last column free: a line that fills it loses its final char when
    # followed by clear-to-EOL (pending-wrap) in some terminals, e.g. Herdr panes.
    return fit_rows(state, load_events(run_dir), width - 1, use_color(), run_dir, kitty, height)


class Screen:
    """Flicker-free repaint: home, each row + clear-to-EOL, clear-below once.
    Writes nothing when the rows are unchanged."""

    def __init__(self, out=None):
        self.out, self.last, self.width, self.clear = out or sys.stdout, None, None, False

    def reset(self, clear=True):
        """Force a full repaint on the next paint (`clear`: also erase the screen first)."""
        self.last, self.clear = None, self.clear or clear

    def paint(self, rows, width=None):
        if rows == self.last and width == self.width:
            return False
        full = (self.last is not None and width != self.width) or self.clear
        self.clear = False
        buf = ("\x1b[2J" if full else "") + "\x1b[H"
        buf += "\n".join(row + "\x1b[K" for row in rows) + "\x1b[J"  # no trailing newline: never scroll
        self.out.write(buf)
        self.out.flush()
        self.last, self.width = list(rows), width
        return True


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("run", help="run dir or run-id")
    p.add_argument("--once", action="store_true", help="render once and exit (no screen clear)")
    p.add_argument("--width", type=int, help="override the terminal width")
    p.add_argument("--height", type=int, help="override the terminal height (lines)")
    p.add_argument("--kitty", "--force-kitty", dest="kitty", action="store_true",
                   help="Kitty graphics; needs an outer terminal with Kitty support (Ghostty, Kitty, "
                        "WezTerm). Not Apple Terminal.")
    p.add_argument("--interval", type=float, default=1.0, help="redraw seconds (clock and elapsed times)")
    a = p.parse_args(argv)
    try:
        load_config()
    except ConfigError as e:
        sys.exit(f"error: {e}")
    run = resolve_run(a.run)
    sprites = Sprites() if a.kitty else None
    if a.once:
        height = a.height or (shutil.get_terminal_size().lines if sys.stdout.isatty() else None)
        lines, cards = frame_rows(run, a.width, a.kitty, height)
        if cards:  # place each sprite at its column as its first line is printed
            now = time.time()
            for pid, (i, name, col) in enumerate(cards, 1):
                if name in sprites.sheets:
                    lines[i] = (f"\x1b[{col + 1}G" + sprites.transmit(name) + sprites.place_cmd(name, pid, now)
                                + "\x1b[1G" + lines[i])
        sys.stdout.write("\n".join(lines) + "\n")
        sys.stdout.flush()
        return 0
    screen = Screen()
    sys.stdout.write("\x1b[?25l")
    keys_fd, old_tty, offset, info = None, None, 0, {}
    policy, wait, manual = RefreshPolicy(time.time()), a.interval, False
    if sys.stdin.isatty():  # key scrolling needs a TTY; otherwise the panel is display-only
        try:
            import termios
            import tty
            keys_fd = sys.stdin.fileno()
            old_tty = termios.tcgetattr(keys_fd)
            tty.setcbreak(keys_fd)
        except (ImportError, OSError, ValueError):
            keys_fd = None
    try:
        while True:
            try:
                width = a.width or shutil.get_terminal_size((100, 30)).columns  # re-read: resize
                height = a.height or shutil.get_terminal_size((100, 30)).lines  # re-read: resize
                mode = policy.check(time.time(), wait, (width, height), manual)
                manual = False
                if mode:  # the terminal may have lost its images: re-send sheets, repaint text
                    if sprites:
                        sprites.refresh()
                    screen.reset(clear=mode == "clear")
                lines, cards, info = frame_scroll(run, width, a.kitty, height, offset)
                offset = info["offset"]  # clamped on resize or when the state changes
                screen.paint(lines, (width, height))
                if sprites and (cards or sprites.layout):
                    sprites.paint(cards, time.time(), (width, height), sys.stdout)
            except (OSError, json.JSONDecodeError):
                pass  # state.json mid-replace or removed; retry next tick
            wait = (min(a.interval, sprites.tick_seconds()) if sprites and sprites.layout and sprites.layout[1]
                    else a.interval)
            if keys_fd is None:
                time.sleep(wait)
                continue
            import select
            if select.select([keys_fd], [], [], wait)[0]:
                data = os.read(keys_fd, 64).decode("utf-8", "ignore")
                offset, quit_, refresh = apply_keys(data, offset, info)
                manual = manual or refresh
                if quit_:
                    return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if keys_fd is not None:
            import termios
            termios.tcsetattr(keys_fd, termios.TCSADRAIN, old_tty)
        sys.stdout.write((DELETE_ALL if sprites else "") + "\x1b[?25h")
        sys.stdout.flush()


if __name__ == "__main__":
    sys.exit(main())
