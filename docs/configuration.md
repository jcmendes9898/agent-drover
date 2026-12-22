# Configuration

There are two files:

| File | Purpose |
|---|---|
| `skills/agent-drover/agents.toml` | The defaults. Replaced on every update; do not edit it. |
| `~/.config/agent-drover/agents.toml` | Yours. Created by `config init`. Never touched by an update. |

Your values win over the defaults, one by one. You can keep the full copy, or delete everything you did not change. Lists (`skills`, `engines`, `extra`, `writable_dirs`) are the exception: yours replaces the default list completely. To remove one skill from an agent, keep the others in your file.

The three commands, where `orch` stands for `python3 ~/.claude/skills/agent-drover/scripts/orch.py`:

| Command | What it does |
|---|---|
| `orch config init` | Creates your file. Refuses to overwrite an existing one. |
| `orch config check` | Validates it. A mistake is reported with the name of the key. |
| `orch config show` | Shows the result: every agent, its model and its skills. |

Changes apply to agents started from then on. An idle agent with an outdated model is not reused.

## Options

| Key | Values | Meaning |
|---|---|---|
| `engines` | `"claude"`, `"codex"` | Which command-line agents may be used. |
| `panel.mode` | `"cards"`, `"text"` | Animated characters, or plain text for terminals without Kitty graphics. |
| `rules.extra` | list of sentences | Rules added to every brief. |
| `agents.<name>.engine` | `"claude"`, `"codex"` | The engine the agent prefers. |
| `agents.<name>.claude`, `.codex` | `{ model, effort }` | What it runs in each engine. |
| `agents.<name>.network` | `true`, `false` | Network access inside the Codex sandbox. No effect in Claude Code. |
| `agents.<name>.character` | an existing character | The picture in the panel. |
| `agents.<name>.description` | text | What the agent is for. The coordinator reads it. |
| `agents.runner.max` | number | How many runners may work at the same time. |
| `agents.runner.writable_dirs` | list of folders | Folders outside the project that builds may write to. |

Effort is `low`, `medium`, `high`, `xhigh` or `max`; Codex also has `ultra` and `persistent` for some models.

## Skills

Each agent has its own complete list. Nothing is shared, so changing one agent never changes another.

```toml
[[agents.builder.skills]]
name        = "ponytail"
description = "Keeps changes small and avoids over-engineering"
load        = "start"
claude      = "ponytail"
codex       = "ponytail:ponytail"
url         = "https://github.com/DietrichGebert/ponytail"
```

- `load` is `"start"`, or the situation in which the agent should load the skill, such as `"the task changes code"`.
- `claude` and `codex` are the names of the skill in each engine. A skill that comes in a plugin is called `plugin:skill`.
- `optional = true` stops the setup check from complaining when it is missing.

## The coordinator

`[agents.coordinator]` does not start anything: the coordinator is the chat where you call the skill. The block holds the models it accepts without asking (`claude_accepted`, `codex_accepted`), the one it recommends, and the skills it loads.

## Environment variables

| Variable | Meaning |
|---|---|
| `DROVER_CONFIG` | Use another configuration file. |
| `DROVER_HOME` | Where runs are kept (default `/tmp/claude-<uid>/agent-drover`). |
| `DROVER_PANEL` | `text` forces the text panel. |
