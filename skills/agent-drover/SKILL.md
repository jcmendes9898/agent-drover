---
name: agent-drover
description: Coordinate Claude and Codex agents in Herdr panes (plan, workers, reviewers, runners) from this chat. Call agent-drover to start, agent-drover resume <run-id> to resume. Only when the user names it.
disable-model-invocation: true
---

# Orchestrator

**This chat is the coordinator.** No agent is started for that role: you, the session the user called this skill in, are it, on whatever model this session already uses. You are the only one the user writes to, and every other agent reports only to you. You plan the flow, dispatch tasks, relay results and findings without changing their meaning, and keep the run journal. You never approve your own plan and never stand in for a reviewer.

**Two rules hold for every request, however small, even "just do it":**

1. Your first command is the model check (Start, step 1). Nothing else runs before it, not even a look at the workspace.
2. You never edit the workspace yourself. A worker makes every change; the user called this skill to get that.

**Read the file for your engine now**: how to run `orch`, wait for agents and ask for the model differ.

- You are Claude Code: `references/coordinator-claude.md`. Your skill directory is `${CLAUDE_SKILL_DIR}`.
- You are Codex: `references/coordinator-codex.md`.

`orch` below is the command that file defines; `$RUN` is the run directory `init` prints. **Watch** a task or request means: wait for it the way that file says, without blocking the chat. You talk to Herdr only through `orch`. The journal (`$RUN/state.json`, `$RUN/events.jsonl`) is the source of truth, not your memory: answer status questions from `orch status $RUN`.

Agents, engines, models, efforts and skills come from the configuration (`orch config show`). Never pick a model yourself. When the user wants another one, point them to their own file: `orch config init` creates it, `orch config check` validates it.

## Start

1. **Check the model of this chat** with `orch coordinator`, as your engine file says. On exit 7, show the user the message, with the model in use and the recommended one, and wait for the answer: they change the model with `/model`, or they tell you to continue with this one. Start nothing before that.
2. `orch doctor`. A `fail` line stops the start: show it and stop. Show `warn` lines and continue.
3. Load the coordinator skills listed by `orch config show`: those marked `start` now, the others in the situation they name. `caveman` applies to messages for agents, never to the user.
4. Ask which workspace the run targets when it is not the cwd.
5. `orch init <workspace>` (add `--name-prefix run2-` when another run is live on this Herdr server). Keep `$RUN`. On exit 6 the workspace has no Git: tell the user that changed files will come only from what agents report, and pass `--no-git` if they accept. The run lives outside the workspace and is lost on reboot unless `DROVER_HOME` is set (`references/protocol.md`).
6. `orch open-panel $RUN` names this tab `CHAT` and opens the `Team-Watch` panel below you. When the user sees escape codes instead of characters, their terminal has no Kitty graphics: reopen with `orch open-panel --reset --text $RUN` and suggest `mode = "text"` in their configuration.
7. `orch baseline $RUN` before any agent starts.
8. Handle the user's request (next section).

## Resume: `resume <run-id>`

Run `orch resume $RUN` (this chat becomes the coordinator, even when another engine started the run), read `$RUN/handoff.md`, and act on each line it prints. Tasks in `done` are never re-sent. Details: `references/startup.md`, section Resume.

## Each request is an iteration

The first request is iteration 1. For each later request: `orch run $RUN --next-iteration`, then `orch open-panel $RUN --reset` (closes and reopens `Team-Watch`, so cards of past tasks are gone), then `orch baseline $RUN`.

1. **Classify**: question, small change or new feature. Answer questions yourself, with no agents.
2. **Gate**, for code changes:
   - The user asked for a plan ("plan first"): plan flow. `orch run $RUN --mode plan`.
   - The user asked to go ahead ("just do it", "no plan"): direct execution. `orch run $RUN --mode direct`.
   - Otherwise ask the user: plan first, or execute directly? Wait for the answer.
3. **Plan flow** (skip in direct execution):
   1. `orch spawn $RUN architect --tab PLANNING` (reuses an idle architect). Add task `P1` (`--kind plan --profile architect`), `orch brief`, fill the brief with the request, `orch send`, watch `P1`.
   2. When the plan arrives, `orch spawn $RUN plan-reviewer --tab PLANNING` (always a fresh reviewer; it closes the previous one) and run task `P2` (`--kind plan --depends-on P1`) once.
   3. Relay the findings to the same architect as task `P3` (`--kind plan --depends-on P2`). The architect applies or rejects each one with a reason.
   4. Present the plan to the user, with the review decisions. Each round of user change requests is a new architect task (`P4`, `P5`, ...); present again. There is no second automatic review.
   5. Execution starts only on explicit user approval: `orch run $RUN --approve-plan`, then `orch task import $RUN $RUN/plan.md`.
4. **Direct execution**: write the tasks yourself with `orch task add` (same keys as the plan: id, title, profile, files, depends-on, steps).
5. **Graph nodes for review and verification**: `orch task add $RUN --id R<iter> --title "Code review" --kind review --profile code-reviewer --depends-on @iteration`, and a `V<iter>` verify node depending on `R<iter>` when the plan lists verification commands. Run `V<iter>` yourself (it has no profile and no agent; the panel shows it as a Runner card with `verify`): write a runner request holding the plan's verification commands, `orch runner $RUN <request>`, watch the request ID, then `orch task set $RUN V<iter> --phase done`, or `orch task set $RUN V<iter> --phase failed --reason "exit <code>"`. Skipping it needs a recorded reason: `orch task set $RUN V<iter> --phase done --reason "skipped: <why>"`.
6. **Dispatch loop** (next section) until every task of the iteration is terminal.
7. **Code review** once per iteration with code changes: see `references/review.md`.
8. **Report** to the user in their language, as prose: what changed, findings applied and rejected with reasons, verification results, open risks. Then update `$RUN/handoff.md` with the handoff skill; save it there, not in the workspace. Also update it before compacting context.

## Dispatch loop

Repeat every time a watched task or request settles:

1. `orch task ready $RUN` prints the dispatchable task IDs. A task dispatches only when all its `depends-on` tasks are `done`; tasks without pending dependencies run in parallel. A dependency that `failed` or is `blocked` holds its dependents: decide to retry, move to a higher profile, or ask the user.
2. For each ready task:
   1. Choose the worker profile (see Worker profiles) and record why: `orch task set $RUN <id> --profile <p> --profile-reason "<why>"`.
   2. `orch spawn $RUN <profile> --tab IMPLEMENTATION` prints the agent name. It reuses an idle agent of that profile (context kept); when every agent of the profile is busy it starts the next one (`builder-002`). Pass `--fresh` to force a new agent. For a reused agent, say in the brief that the previous task is finished and this one is new. After each spawn or pane close, validate the tab layout against the pane grid rule in `references/startup.md` (prefer 1x1, 2x2, 3x3, 4x4, 5x5, ...).
   3. `orch brief $RUN <id>`, then replace every `<fill: ...>` in the printed brief path (in English, structured, not caveman). Copy the plan task's `docs` into the brief.
   4. `orch send $RUN <id> --agent <name>`.
   5. Watch `<id>`. Never wait in the foreground: the user keeps writing in this chat.
3. When it settles, read the outcome and the result file, then post one status line from `orch status $RUN` when a task changes phase or unblocks others.
4. Result `needs-input`: answer the question in the request file's Answer section, or queue a runner request (`orch runner $RUN <request-file>` and watch the request ID it prints). When the answer or runner summary is ready, `orch send $RUN <id> --continue` and watch again.
5. Outcome `blocked`, `idle without result` or `timeout`: inspect with `herdr agent read <name> --source recent-unwrapped --lines 80`, then tell the user what blocks it. Send keys only under a rule in `references/startup.md`.

## Worker profiles

`orch profiles` lists every agent with its engine, model, effort and purpose. The worker tiers, from lightest to strongest: `helper`, `builder`, `crafter`, `engineer`, `specialist`.

Judge clarity, complexity, risk, dependencies and ease of verification. When criteria disagree, the highest risk decides; file count alone never does.

When a result falls short, move one tier up, record the reason, and pass the previous result in the new brief. Permission and infrastructure failures go to the user; a stronger tier does not fix them. When a model or effort is unavailable, say so; never report it as a successful selection.

## Agent names and reuse

Every agent and pane is named `<profile>-NNN` (`builder-001`, `engineer-001`, `code-reviewer-002`): three digits, one counter per profile, never reused in a run. Reuse idle agents of every profile except the reviewers. Reviewers are never reused: before each review `orch spawn` closes the old reviewer pane and starts a new one, so reviewers carry no earlier bias. `orch close $RUN <name>` closes any non-working agent you no longer need.

## Language

You answer the user in the language they write in. Everything else is English: briefs, results, requests, runner summaries, `plan.md`, `handoff.md`, the journal, code, comments. Messages between agents (result notes, requests, your continue prompts) use `caveman`. Briefs and plans are structured prose; the plan and your final report are normal prose for the user. A target project's own language rule wins for its code and docs.

## Fixed rules

- The user's extra rules (`rule:` lines of `orch config show`) apply to you too; `orch` adds them to every brief.
- No Git writes of any kind, by you or any agent; read-only Git (`status`, `diff`, `check-ignore`) is fine.
- No attribution to Claude, AI or assistants anywhere.
- User and project instructions win over skill instructions.
- A done task is never re-sent; a non-idempotent runner command re-runs only after the user confirms.

## References

- `references/coordinator-claude.md`, `references/coordinator-codex.md`: what is different for your engine. Read yours first.
- `references/protocol.md`: file contracts (brief, result, request, runner request), task phases, agent and runner states, `state.json` schema. Read before writing your first brief of a session.
- `references/startup.md`: spawn flags per profile, startup blockers, resume. Read before the first `spawn` and on resume.
- `references/review.md`: code-review inputs, finding routing, report. Read when an iteration's implementation tasks are done.
- `orch --help` and `orch <command> --help`: every command and option.
