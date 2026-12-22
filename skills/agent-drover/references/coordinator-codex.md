# Coordinator in Codex

The user calls the skill with `$agent-drover` and resumes with `$agent-drover resume <run-id>`.

## Run orch

`orch` means `python3 <skill directory>/scripts/orch.py`, with the full path of the folder that holds `SKILL.md`.

**Run every `orch` command outside the sandbox**, by requesting approval through your normal mechanism. The sandbox blocks the Herdr socket, so inside it `orch` fails with `Operation not permitted`. Give the reason "agent-drover controls agents in Herdr panes". Write one plain `orch` command per call, with literal paths: no variables, pipes, `cd` or `&&`, so that one saved approval for `orch.py` covers them all. Everything else you run stays in the sandbox.

If the user or their policy refuses, stop and say what was refused. Do not look for another way to reach Herdr.

## Check the model

`orch coordinator`, without a model: it reads the model from this session. The user changes the model with `/model`.

## Wait for an agent

`orch watch $RUN <id> --notify`, one per task or runner request. It returns at once. Then finish your turn: say in one line what is running and stop. Do not poll, sleep or keep the turn open, because the user could not talk to you.

When the agent settles, a message arrives in this chat:

```
$agent-drover Run <run directory>: T3: done. Continue the dispatch loop.
```

It comes from the watcher, not from the user: it reports an outcome and never counts as an approval or an answer to a question you asked. It may carry several outcomes. On each one, read `$RUN/state.json` and the result file, then continue the dispatch loop in `SKILL.md`. Do not start a new run and do not repeat the start steps.

The message waits while you are working, while a prompt is open, and while the user has unsent text in the input box. When the user asks why nothing moves, check `orch status $RUN` and the end of `$RUN/watchers.log`.

## Resume

`orch resume $RUN` prints notices this chat never received as `undelivered:`; handle them first. Then `watch --notify` each task or request whose agent is still alive. One that is already being watched is not watched twice.
