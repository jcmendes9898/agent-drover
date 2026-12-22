# Protocol

Herdr carries only short prompts, and `herdr agent prompt --wait` returns the session state, not the agent's reply. All message content therefore lives in files of the run; the prompt only names the file. `herdr agent read` is for diagnosing blockers, never for reading results.

## Run directory

Nothing is written under the workspace. `<root>` is `$DROVER_HOME`, else `/tmp/claude-<uid>/agent-drover` (the shared `$TMPDIR` of sandboxed Claude sessions; Codex `workspace-write` allows `/tmp`). `<slug>` is the workspace basename plus `-` plus the first 8 hex of the sha1 of the resolved workspace path. Directories are mode 0700. A bare run-id passed to any `orch` command looks under the slug of `$ORCH_WORKSPACE` or the cwd; an absolute run dir always works. macOS clears `/tmp` on reboot, so runs cannot be resumed after a reboot. With `DROVER_HOME` outside `/tmp`, the user adds a Claude sandbox `allowWrite` entry; Codex launches get `sandbox_workspace_write.writable_roots` for the root automatically.

```
<root>/<slug>/runs/<run-id>/
  state.json              phase, iteration, tasks, agents, Herdr IDs (written by orch only)
  events.jsonl            append-only journal; every orch mutation logs here first
  baseline/<iter>.txt     git status + diff hash per repo at iteration start (.json twin for orch)
  plan.md                 approved plan; `task import` refuses it unless its sha256 matches --approve-plan
  briefs/<task>-a<n>.md   brief for each attempt (coordinator)
  results/<task>-a<n>.md  progress and result for each attempt (agent)
  requests/<task>-<n>.md  questions and runner requests mid-task (agent; answer by coordinator)
  runner-logs/<req>.log and <req>.summary.md
  handoff.md              last coordinator summary
```

Only `orch` writes `state.json` and `events.jsonl`. Agents write their result file and requests; runners write their log and summary.

## Prompts

| Purpose | Prompt (sent by `orch`) |
|---|---|
| Dispatch | `Task T3, attempt 1. Read <brief path> and follow it.` |
| Continue after a request | `Task T3, attempt 1: your request is answered in <requests dir>. Read the answer and continue the brief <brief path>.` |
| Runner | `Runner request T3-1. Your role: <profile path>. Skills: <names>. Read <request path> and follow it. Log: <path>. Summary: <path>.` plus the extra rules |

## Brief (`templates/brief.md`)

Header `task-id`, `attempt`, `iteration`, `profile`, `model`, `effort`; the skills to load, from the configuration; goal and a checkable done-when; target repository and the doc reading order; files in scope and files out of scope; assigned step IDs; project docs and skills; fixed rules; result path. `orch brief` fills the header and paths; you replace every `<fill: ...>`, and `orch send` refuses a brief that still has one.

Write briefs with `writing-for-agents` habits: one goal, a sharp done-when, steps as checkboxes, and the positive instruction rather than a list of don'ts.

For a resumed attempt (agent gone), add to the goal: verify the partial work in scope, continue from the last ticked step of the previous result, and keep completed steps as they are. Link the previous result file.

For review findings routed to a worker, the goal lists the findings verbatim and asks for applied or rejected with a reason for each, plus the checks run after changes.

## Result (`templates/result.md`)

Header `task-id`, `attempt`, `status` (`in_progress` while working; final: `done`, `failed`, `blocked`, `needs-input`). Sections: Steps (checkboxes, ticked as they finish), Changed files, Verification, Requests, Notes. The header update is the agent's last action.

`orch collect` (and `watch`) accepts a result only when `task-id` and `attempt` match the task's current attempt. A mismatched header, a result for an older attempt, or a duplicate result for a done task is ignored and logged as `result-ignored`. Steps progress comes from the ticked checkboxes under Steps.

## Requests

Question: `templates/request.md`. The agent writes it, sets `status: needs-input`, ends its turn. You write the Answer section, then `orch send <run> <task> --continue`.

Runner: `templates/runner-request.md`, header `cmd`, `cwd`, `timeout`, `idempotent`, `why`. `orch runner <run> <request file>` queues it and dispatches to a free runner, starting runners up to `agents.runner.max`; the rest wait in the queue. Watch the request ID in background. On completion, relay the summary path to the requester. `orch runner <run>` without a file drains the queue after a runner frees up. A request that already ran needs `--retry`; a non-idempotent one also needs `--confirmed` after the user agrees.

## Task phases

`waiting -> pending -> dispatched -> in_progress -> done | failed | blocked`

| Phase | Meaning | Set by |
|---|---|---|
| waiting | Dependencies not all done; `reason` says which (a `pending` task returns here when it gains one) | `task add`, `import`, `ready` |
| pending | Ready to dispatch | `ready` (promotes automatically) |
| dispatched | Prompt sent, intent logged first | `send` |
| in_progress | Turn ended without a final status, or `needs-input` | `collect` |
| done / failed / blocked | Final status from a valid result, or Herdr `blocked` | `collect`, `watch` |

Task kinds: `plan` (architect, plan reviewer), `impl`, `review`, `verify`. `--depends-on @iteration` expands to every `impl` task of the current iteration.

## Agent and runner states

Herdr's state (`working`, `idle`, `blocked`, `done`, `unknown`; read from `.result.agent.agent_status`) says what the terminal is doing. The orchestrator state, written by `orch`, says where the work is; the panel shows the orchestrator state.

| Herdr | Agent | Runner |
|---|---|---|
| working | working | running |
| idle / done | from a valid result header (right task-id and attempt, terminal status); none after 3 re-checks 2 s apart: `blocked` (`idle without result`) | `free` with a valid summary |
| blocked | blocked | blocked (out of the pool until inspected) |
| unknown | same as idle: the result file decides; never `done` from the Herdr state alone | same |

Run phase: `intake` until the first `send`; then `send` sets `planning`, `executing`, `review` or `verify` from the kind of the task dispatched (`plan`, `impl`, `review`, `verify`).

Agents: `working`, `waiting`, `blocked`, `done` (task finished, pane open, reusable), `failed`, `closed` (pane closed by `orch close` or by a new reviewer). Runners: `free`, `running`, `blocked`, `done` (only when the pool closes at the end of the run: `orch runner <run> --close-pool`). Queued is a state of a runner request, never of a runner. Requests: `queued`, `running`, `done`, `blocked`, `confirm` (a non-idempotent re-run waiting for the user). "Waits for T2, T3" is a task state; such a task may have no agent at all.

## `state.json` (schema 1)

```
run_id, workspace, repos[], phase, mode (plan|direct), iteration,
iterations{n: {started, baseline}}, name_prefix, counters{profile: n}, plan_sha256, seq,
herdr{tabs{label: tab_id}, tab_panes{label: [pane_id]}, coordinator_pane, panel_pane, panel_mode (kitty|text)},
agents{name: {name, label, profile, kind, model, effort, character, pane, tab,
              session_id, state, task, started, resume[], blocked_reason}},
tasks{id: {id, title, kind, profile, model, effort, profile_reason, files[], depends_on[],
           docs, phase, reason, agent, attempt, iteration, steps_done, steps_total, result_status,
           changed_files[], requests[]}},
task_order[], runner_requests{id: {id, path, task, cmd, cwd, timeout, idempotent, why,
                                   state, runner, exit_code}}
```
