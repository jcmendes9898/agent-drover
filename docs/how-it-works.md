# How it works

## The pieces

| Piece | Role |
|---|---|
| `SKILL.md` | Instructions for the coordinator, the chat where you call the skill. |
| `agents.toml` | Agents, engines, models and skills. |
| `profiles/` | The role and rules of each kind of agent. |
| `templates/` | The format of plans, briefs, results and requests. |
| `references/` | Details the coordinator reads when it needs them. |
| `scripts/orch.py` | Keeps the state of the run and talks to Herdr. |
| `scripts/panel.py` | Draws the `Team-Watch` panel. It only reads. |
| `scripts/config.py`, `scripts/doctor.py` | Configuration and setup check. |

## The flow

1. The coordinator classifies your request. A question gets an answer, without agents.
2. For a code change it asks: plan first, or execute directly?
3. With a plan, the architect writes it, a reviewer checks it once, and you approve it. The approval is tied to that exact text: if the plan changes, it needs approval again.
4. Each task goes to the lightest worker that can handle its risk. Tasks run in parallel unless one depends on another.
5. When all are done, a fresh reviewer reads every changed file. Each finding goes back to the worker that wrote the code, who applies it or rejects it with a reason.
6. A runner executes the verification commands, and you get a report.

## How agents talk

Through files, not through the terminal. The coordinator writes a *brief*; the agent works and writes a *result*. A task only counts as done when its result file says so, never because a terminal went quiet.

Long commands go to *runners*, so workers do not sit waiting for a build. A command that is not safe to repeat is never run again without asking you.

## Where runs are kept

In `/tmp/claude-<uid>/agent-drover/`, never inside your project. That folder is emptied when the computer restarts. Set `DROVER_HOME` to another folder to keep runs; if you use the Claude Code sandbox, allow writing to that folder in its settings.

## About the animations

The panel does not play GIFs. It draws PNG sprite sheets with the Kitty graphics protocol, which works through Herdr as long as the terminal around it supports it. The GIFs in `docs/images` are only for this documentation.

From inside Herdr it is not possible to know which terminal is around it, which is why the panel mode is a setting.
