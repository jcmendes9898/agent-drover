# Startup and resume

## Layout

| Tab | Panes |
|---|---|
| CHAT | coordinator (you, top), `Team-Watch` panel (below, `orch open-panel`; cards by default, `--text` or `DROVER_PANEL=text` for terminals without Kitty graphics; scrolls with `↑↓` `PgUp/PgDn` `g/G`, `r` redraws, when focused) |
| PLANNING | `architect-NNN`, `plan-reviewer-NNN` |
| IMPLEMENTATION | `<profile>-NNN` workers (`builder-001`, `engineer-001`, ...), `code-reviewer-NNN` |
| RUNNERS | `runner-001` to `runner-006` |

`orch spawn <run> <name> <profile> --tab <TAB>` creates the tab on first use (its root pane hosts the first agent), then splits the last pane of that tab, alternating right and down. Use `--split <pane-id>:right|down` to place a pane yourself. The pane label is the agent name.

### Pane grid rule

Validate the layout of a tab every time a pane is added or removed (after each `spawn`, and after an agent is closed out and its pane closed).

1. Count the panes N in the tab and read the current rows x columns (`herdr` pane listing, read-only; `orch status $RUN`).
2. Prefer the smallest square grid that holds N: 1 pane = 1x1, 2-4 = 2x2, 5-9 = 3x3, 10-16 = 4x4, 17-25 = 5x5, and so on.
3. When a square is not possible (N between squares, for example 2, 3, 5, 6, 7, 8), use the nearest near-square grid: 2 = 1x2, 3 = 1x3 or 2+1, 5 = 2+3, 6 = 2x3, 8 = 2x4 or 3+3+2. A partial last row or column is fine. Never leave one very wide or very tall pane next to small ones.
4. Build the grid with `--split <pane-id>:right|down`: split right until the first row has its columns, then split down under each column. Do not rely on the default right/down alternation when it breaks the grid.
5. When a removal leaves the layout uneven, rebalance it (or ask the user) before dispatching the next task into that tab.

Agent names follow Herdr's rule `[a-z][a-z0-9_-]{0,31}`; `spawn` builds `<profile>-NNN` itself (`init --name-prefix run2-` prefixes it). Always use the name `spawn` prints; never guess IDs.

### Reuse and naming

`orch spawn <run> <profile> --tab <TAB>`:

- Reuse profiles (architect, helper, builder, crafter, engineer, specialist): an agent that is idle (`waiting`, or `done` with its pane still open) is returned as is, with its context. Every agent of the profile busy (`working`, `blocked`)? A new agent starts with the next number. `--fresh` forces a new one.
- Reviewer profiles (plan-reviewer, code-reviewer): live reviewers of that profile are closed first, then a new one starts. A reviewer is never reused.
- Runners come from the pool (`runner-001` to `runner-006`), not from `spawn` by hand.

`done` means the task is finished and the pane is open, so the agent can take another task. `closed` means the pane is gone (`orch close <run> <name>`; refused while `working`). `failed` and `blocked` agents are not reused. A blocked agent at spawn time shows its classified blocker; after the user clears it, set the agent back with `orch agent <run> <name> waiting`.

## Launch flags

`orch profiles` prints the table; `PROFILES` in `orch.py` is the single source. Today:

- Claude profiles: `--model <id> --effort <level> --permission-mode acceptEdits --session-id <uuid> --add-dir ~/.claude/skills/agent-drover`.
- Codex profiles: `-m <id> -c model_reasoning_effort=<effort> -s workspace-write -a on-request`.

The model IDs and the worker permission mode are confirmed on the first real spawn of each profile. Runners (and only runners) launch with `-c sandbox_workspace_write.network_access=true` and a `writable_roots` list of `~/.gradle`, `~/.m2` and `~/.npm` (plus the `DROVER_HOME` root when it is outside `/tmp`, in the same value); reviewers get no network. When a model or effort is rejected, report it to the user; never substitute silently.

Claude sessions load the project settings, including the rules that deny Git writes. Codex sessions read `AGENTS.md`. Every brief repeats the fixed rules for both. Skills are separate per tool: Codex has its own copies in `~/.codex/skills/` (including `caveman`), and those copies do not follow plugin updates.

Claude sessions that use `find-docs` need network access to `context7.com` and `registry.npmjs.org`. Without it they mark doubts as `API to confirm`, like the Codex reviewers.

## Startup blockers

`spawn` returns exit 4 and prints the pane tail when the agent is blocked at startup, classified as `update`, `trust`, `login`, `permission` or `unknown`. Report the classification and the tail to the user.

Keys are sent only under an explicit rule. The one rule: on a Codex `update` notice, `spawn` sends `Esc` itself and waits for idle. Every other blocker waits for the user.

## Resume registration

Claude workers launch with `--add-dir` for the skill dir and for the run dir. After a successful start, `spawn` registers the resume command with `herdr pane report-agent-session ... -- <command>`, so Herdr can restore the session after a restart. Claude sessions start with a known `--session-id`, so their command is `claude --resume <uuid>` plus the profile flags. Codex sessions have no preset ID, so nothing is registered for them; after a Herdr restart they are treated as gone.

## Resume

`/agent-drover resume <run-id>`: run `orch resume <run>` (add `--offline` without Herdr) and read `handoff.md`. For each task that is not done it prints the next action:

1. Agent still live: run `orch watch` in background, or `orch collect` when it is idle.
2. Agent gone: compare the scope with `orch changed <run>` and read the latest result file. Then `orch brief` a new attempt whose goal says to verify partial work and continue from the last ticked step. Spawn a new worker and send.
3. Runner requests still running or blocked: an idempotent command may re-run (`orch runner <run> <file> --retry`); a non-idempotent one needs the user's confirmation and `--confirmed`.

Done tasks are never re-sent. When the coordinator itself restarts, a new session reads `state.json`, `events.jsonl` and `handoff.md` and continues from there.

Runs live in `/tmp/claude-<uid>/agent-drover/` by default, which macOS clears on reboot: after a reboot `resume` finds nothing. Set `DROVER_HOME` to keep runs elsewhere (a root outside `/tmp` needs a Claude sandbox `allowWrite` entry added by the user).
