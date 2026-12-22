# Coordinator in Claude Code

The user calls the skill with `/agent-drover` and resumes with `/agent-drover resume <run-id>`.

## Run orch

`orch` means `python3 "<skill directory>/scripts/orch.py"`. `SKILL.md` gives the full path of the skill directory.

## Check the model

`orch coordinator <your model ID>`, or `orch coordinator unknown` when you cannot tell. The user changes the model with `/model`.

## Wait for an agent

Start `orch watch $RUN <id>` with Bash `run_in_background: true`, one per task or runner request. You are woken when it ends: read its output. Exit 0 is an outcome to handle, 4 is blocked, 5 is a timeout.

Do not poll, and never run `watch` in the foreground.

## Resume

After `orch resume $RUN`, start a background `watch` for each task or request whose agent is still alive. Watchers of a previous chat may still be running: a `duplicate` outcome means the result was already collected, so read it from the journal.
