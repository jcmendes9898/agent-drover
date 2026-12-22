# agent-drover

Turn one chat into a small software team. You describe what you want in a single conversation; a crew of coding agents plans, writes, reviews and tests it, each one in its own [Herdr](https://herdr.dev) pane, while a live panel shows who is doing what.

<p>
  <img src="docs/images/architect.gif" width="110" alt="Architect">
  <img src="docs/images/builder.gif" width="110" alt="Builder">
  <img src="docs/images/engineer.gif" width="110" alt="Engineer">
  <img src="docs/images/inspector.gif" width="110" alt="Inspector">
  <img src="docs/images/runner.gif" width="110" alt="Runner">
</p>

```
your request -> plan -> plan review -> you approve
             -> workers in parallel -> code review -> fixes -> tests -> report
```

You can also skip the plan and go straight to execution. Agents never write to Git: committing stays with you.

## The coordinator is your chat

**The coordinator is the chat where you call the skill.** It is not an extra agent: it is the conversation in which you type `/agent-drover` (Claude Code) or `$agent-drover` (Codex), and the only one you write to.

That means the skill cannot choose its model. It uses whatever that chat is already using, so pick the model before you start, with `/model`:

| Chat | Recommended | Stronger option | Asks you first |
|---|---|---|---|
| Claude Code | Sonnet 5.6, effort high | Opus 5.6 | Haiku, and any model not listed in the configuration |
| Codex | gpt-6.1-terra, effort high | gpt-6.2-sol | gpt-6-luna, and any model not listed in the configuration |

The recommended model is enough for most work, because the coordinator plans the flow and passes messages while other agents write the code. The stronger one helps with large or unclear requests, and uses more of your quota.

Every other agent is started by the skill with the model set in the [configuration](#configuration).

## What you need

| Requirement | Why |
|---|---|
| [Herdr](https://herdr.dev) (tested with 0.9.5) | Opens and controls the panes. The chat must run **inside** a Herdr pane. |
| [Claude Code](https://code.claude.com/docs), signed in | Runs the agents set to Claude, and the chat if you start it there. Not needed if you turn Claude off and use a Codex chat. |
| [Codex CLI](https://github.com/openai/codex), signed in | Runs the agents set to Codex, and the chat if you start it there. Not needed if you turn Codex off and use a Claude Code chat. |
| Python 3.11 or newer | Runs the scripts. No packages to install. macOS ships 3.9, which is too old. |
| [Ghostty](https://ghostty.org), [Kitty](https://sw.kovidgoyal.net/kitty/) or [WezTerm](https://wezterm.org) | Only for the animated characters. They use the Kitty graphics protocol, which Apple Terminal does not support. Any other terminal works with the [text panel](#the-panel-shows-strange-characters). |
| [The skills below](#skills-each-agent-uses) | Agents still work when one is missing, but less well. |

## Install

Install it for the tool you will chat in, or for both:

```
npx skills add jcmendes9898/agent-drover -g -a claude-code
npx skills add jcmendes9898/agent-drover -g -a codex
```

Then, inside Herdr, open that tool in your project and call the skill:

| Chat | Start | Resume |
|---|---|---|
| Claude Code | `/agent-drover` | `/agent-drover resume <run-id>` |
| Codex | `$agent-drover` | `$agent-drover resume <run-id>` |

It checks your setup before it starts, and prints the install command of anything that is missing.

Update with `npx skills update -g`. Your configuration is kept: it lives outside the skill folder.

## First use

1. Open Ghostty (or another supported terminal) and start `herdr`.
2. In a pane, go to your project. The first time in a project, start `claude` and `codex` there once each, answer *"Trust this folder?"*, and leave. Otherwise every new agent stops at that question. The skill never answers it for you.
3. Start `claude` or `codex`. This chat is the coordinator.
4. Type `/agent-drover` (`$agent-drover` in Codex), then your request, for example: *"Add a CSV export to the orders page. Plan first."*
5. Read the plan and approve it, or ask for changes.
6. Follow the work in the `Team-Watch` panel. Cards under **NEEDS YOU** are waiting for an answer from you, in the chat.

To continue an interrupted run, resume it with its run ID, from either tool. Runs live in `/tmp` and disappear when the computer restarts; [set `DROVER_HOME`](docs/how-it-works.md#where-runs-are-kept) to keep them.

### If your chat is Codex

Codex runs commands in a sandbox that blocks Herdr. The coordinator therefore asks to run one script, `orch.py`, outside it. Everything else it does stays in the sandbox. Approve the request when it appears, or allow that script once and for all in `~/.codex/rules/default.rules`, with your own user name in the path:

```
prefix_rule(
    pattern = ["python3", "/Users/you/.agents/skills/agent-drover/scripts/orch.py"],
    decision = "allow",
)
```

Know what you are allowing: that script opens panes and starts agents, and those are not limited by the sandbox of your chat.

When an agent finishes, a message that starts with `$agent-drover Run ...` appears in your chat. The skill sends it to wake the coordinator up. It waits while you have text in the input box, so your draft is neither sent nor lost: send or clear the draft to let the run go on. If you start typing in the same instant that a message arrives, the two can still end up together.

## The crew

In the recommended setup, **Claude Code plans and implements, while Codex reviews and runs the long tasks** (builds and tests, in the runners). The reviewer is then never from the same vendor as the author.

| | Agent | What it does | Prefers | In Claude Code | In Codex |
|---|---|---|---|---|---|
| <img src="docs/images/architect.gif" width="72" alt="Architect"> | **architect**<br>`PLANNING` | Writes the plan and revises it after the review | Claude Code | `claude-opus-5-6` medium | `gpt-6.2-sol` medium |
| <img src="docs/images/analyst.gif" width="72" alt="Analyst"> | **plan-reviewer**<br>`PLANNING` | Reviews the plan once | Codex | `claude-opus-5-6` high | `gpt-6.2-sol` high |
| <img src="docs/images/helper.gif" width="72" alt="Helper"> | **helper**<br>`IMPLEMENTATION` | Labels, texts and small configs that are easy to verify | Claude Code | `claude-haiku-5-5` medium | `gpt-6-luna` medium |
| <img src="docs/images/builder.gif" width="72" alt="Builder"> | **builder**<br>`IMPLEMENTATION` | Bounded feature, or a fix with known cause and solution | Claude Code | `claude-sonnet-5-6` medium | `gpt-6.1-terra` medium |
| <img src="docs/images/crafter.gif" width="72" alt="Crafter"> | **crafter**<br>`IMPLEMENTATION` | Several steps or edge cases, with the approach defined | Claude Code | `claude-sonnet-5-6` high | `gpt-6.1-terra` high |
| <img src="docs/images/engineer.gif" width="72" alt="Engineer"> | **engineer**<br>`IMPLEMENTATION` | Several related rules or components, with a clear path | Claude Code | `claude-opus-5-6` medium | `gpt-6.2-sol` medium |
| <img src="docs/images/specialist.gif" width="72" alt="Specialist"> | **specialist**<br>`IMPLEMENTATION` | Unknown cause, concurrency or a high-risk change | Claude Code | `claude-opus-5-6` high | `gpt-6.2-sol` high |
| <img src="docs/images/inspector.gif" width="72" alt="Inspector"> | **code-reviewer**<br>`IMPLEMENTATION` | Reviews the code of an iteration once | Codex | `claude-opus-5-6` medium | `gpt-6.2-sol` medium |
| <img src="docs/images/runner.gif" width="72" alt="Runner"> | **runner**<br>`RUNNERS` | Runs builds, tests and other long commands | Codex | `claude-haiku-5-5` medium | `gpt-6-luna` medium |

Under each name is the Herdr tab where you find that agent. Your own chat and the `Team-Watch` panel are in the `CHAT` tab. In the panel, `plan-reviewer` appears as *Analyst* and `code-reviewer` as *Inspector*; the others keep their name.

An agent runs in the engine it prefers. If you turn that engine off, it runs in the other one.

## Skills each agent uses

| Agent | Loaded at start | Loaded only when needed |
|---|---|---|
| **coordinator** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [humanizer](https://github.com/blader/humanizer), [handoff](https://github.com/thedotmack/claude-mem) | [grilling](https://github.com/mattpocock/skills): when the user asks for it |
| **architect** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [humanizer](https://github.com/blader/humanizer), [writing-plans](https://github.com/obra/superpowers), [receiving-code-review](https://github.com/obra/superpowers), [find-docs](https://github.com/upstash/context7) | [codebase-design](https://github.com/mattpocock/skills): when the plan designs modules or interfaces<br>[graphify](https://github.com/Graphify-Labs/graphify) (optional): when the repo has a knowledge graph, or the task is about its structure |
| **helper** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [executing-plans](https://github.com/obra/superpowers), [find-docs](https://github.com/upstash/context7) | [receiving-code-review](https://github.com/obra/superpowers): when the brief contains review findings<br>[test-driven-development](https://github.com/obra/superpowers): when the task changes code<br>[humanizer](https://github.com/blader/humanizer): when you write docs or comments |
| **builder** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [executing-plans](https://github.com/obra/superpowers), [find-docs](https://github.com/upstash/context7) | [receiving-code-review](https://github.com/obra/superpowers): when the brief contains review findings<br>[test-driven-development](https://github.com/obra/superpowers): when the task changes code<br>[humanizer](https://github.com/blader/humanizer): when you write docs or comments |
| **crafter** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [executing-plans](https://github.com/obra/superpowers), [find-docs](https://github.com/upstash/context7) | [receiving-code-review](https://github.com/obra/superpowers): when the brief contains review findings<br>[test-driven-development](https://github.com/obra/superpowers): when the task changes code<br>[humanizer](https://github.com/blader/humanizer): when you write docs or comments |
| **engineer** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [executing-plans](https://github.com/obra/superpowers), [find-docs](https://github.com/upstash/context7) | [receiving-code-review](https://github.com/obra/superpowers): when the brief contains review findings<br>[test-driven-development](https://github.com/obra/superpowers): when the task changes code<br>[humanizer](https://github.com/blader/humanizer): when you write docs or comments |
| **specialist** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [executing-plans](https://github.com/obra/superpowers), [find-docs](https://github.com/upstash/context7) | [receiving-code-review](https://github.com/obra/superpowers): when the brief contains review findings<br>[test-driven-development](https://github.com/obra/superpowers): when the task changes code<br>[humanizer](https://github.com/blader/humanizer): when you write docs or comments<br>[systematic-debugging](https://github.com/obra/superpowers): when the task is a bug |
| **plan-reviewer** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail](https://github.com/DietrichGebert/ponytail), [codebase-design](https://github.com/mattpocock/skills) | [domain-modeling](https://github.com/mattpocock/skills): when the plan touches business rules or domain names |
| **code-reviewer** | [caveman](https://github.com/JuliusBrussee/caveman), [ponytail-review](https://github.com/DietrichGebert/ponytail), [codebase-design](https://github.com/mattpocock/skills) | [security-best-practices](https://github.com/openai/skills): when the change touches authentication, input handling or secrets |
| **runner** | [caveman](https://github.com/JuliusBrussee/caveman) | none |

Agents also read the skills of the project they work in.

### Where the skills come from

These skills are the work of other people. Follow the links for documentation and licences.

| Skill | What it is for | Original repository |
|---|---|---|
| caveman | Short, compressed messages between agents | <https://github.com/JuliusBrussee/caveman> |
| ponytail | Keeps changes small and avoids over-engineering | <https://github.com/DietrichGebert/ponytail> |
| humanizer | Makes written prose sound natural | <https://github.com/blader/humanizer> |
| handoff | Writes a summary so work can be resumed later | <https://github.com/thedotmack/claude-mem> |
| grilling | Questions a plan in depth | <https://github.com/mattpocock/skills> |
| writing-plans | Writes a step-by-step implementation plan | <https://github.com/obra/superpowers> |
| receiving-code-review | Accepts or rejects review findings with a reason | <https://github.com/obra/superpowers> |
| find-docs | Fetches current library documentation (needs network) | <https://github.com/upstash/context7> |
| codebase-design | Designs modules and interfaces | <https://github.com/mattpocock/skills> |
| graphify | Maps a codebase as a graph (optional) | <https://github.com/Graphify-Labs/graphify> |
| executing-plans | Follows the steps of a plan in order | <https://github.com/obra/superpowers> |
| test-driven-development | Writes the failing test before the code | <https://github.com/obra/superpowers> |
| systematic-debugging | Finds the root cause of a bug before fixing it | <https://github.com/obra/superpowers> |
| domain-modeling | Sharpens business terms and rules | <https://github.com/mattpocock/skills> |
| ponytail-review | Reviews a change for needless complexity | <https://github.com/DietrichGebert/ponytail> |
| security-best-practices | Reviews code for security problems | <https://github.com/openai/skills> |

Install one with the command that the setup check prints, for example:

```
npx skills add https://github.com/obra/superpowers --skill writing-plans -g -a claude-code
npx skills add https://github.com/obra/superpowers --skill writing-plans -g -a codex
```

Claude Code and Codex keep their skills separately. Install a skill in each engine whose agents use it.

## Configuration

Everything about the agents is in one file. Create your own copy and edit it:

```
python3 ~/.claude/skills/agent-drover/scripts/orch.py config init
```

(With the Codex installation the folder is `~/.agents/skills/agent-drover`. Both use the same configuration file.)

This writes `~/.config/agent-drover/agents.toml`, with every agent written out in full and commented.

**Only Claude Code** (start the chat in Claude Code)

```toml
engines = ["claude"]
```

**Only Codex** (start the chat in Codex too, and Claude Code is not needed)

```toml
engines = ["codex"]
```

**Another model for one agent**

```toml
[agents.builder]
claude = { model = "claude-opus-5-6", effort = "medium" }
```

**Your own rules, sent to every agent**

```toml
[rules]
extra = ["No new tests in the legacy package."]
```

Check it with `config check` and see the result with `config show`. All options are in [docs/configuration.md](docs/configuration.md).

Two things to know before using a single engine:

- With both, the plan and the code are reviewed by a different vendor's model than the one that wrote them. With one engine you lose that second opinion.
- Codex agents run inside the Codex sandbox. Claude Code agents run in its `auto` permission mode, without that sandbox. With only Claude Code, that includes the reviewers and the runners.

## Troubleshooting

### The panel shows strange characters

Your terminal does not support Kitty graphics. Set this in your configuration:

```toml
[panel]
mode = "text"
```

### "this chat is not inside a Herdr pane"

Start `herdr` first and open the chat in one of its panes.

### "agent-drover needs Python 3.11 or newer"

`python3` points to an older version. Install a newer one, for example with `brew install python`, and open a new terminal.

### An agent is blocked

Look at its pane: it is usually asking for permission, for a login, or to trust the folder. Answer there and tell the coordinator to continue.

### The run stopped moving in a Codex chat

Check the input box: a message from the skill waits for as long as there is unsent text in it. If the box is empty, call `$agent-drover resume <run-id>`.

### "Operation not permitted" in a Codex chat

The script ran inside the sandbox. [Approve it](#if-your-chat-is-codex) to run outside.

### Check everything again

```
python3 ~/.claude/skills/agent-drover/scripts/orch.py doctor
```

## Development

```
git clone https://github.com/jcmendes9898/agent-drover
ln -s "$PWD/agent-drover/skills/agent-drover" ~/.claude/skills/agent-drover
python3 tests/test_orch.py & python3 tests/test_config.py & python3 tests/test_notify.py & wait
```

The tests need neither Herdr nor any agent. How it works inside: [docs/how-it-works.md](docs/how-it-works.md).

## Licence

[MIT](LICENSE)
