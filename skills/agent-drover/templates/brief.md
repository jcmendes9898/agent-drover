---
task-id: {{task_id}}
attempt: {{attempt}}
iteration: {{iteration}}
profile: {{profile}}
model: {{model}}
effort: {{effort}}
---
# Brief {{task_id}}, attempt {{attempt}}: {{title}}

Read your profile first: `{{profile_doc}}`. It holds your role, overrides and fixed rules. The templates it mentions are in `{{templates_dir}}`.

## Goal

<fill: one paragraph: what to change and why, in the user's terms>

**Done when:** <fill: a checkable condition, e.g. "every listed label renders from i18n keys and `npm run lint` passes">

## Skills

{{skills}}

A name like `plugin:skill` that is not found may be installed as plain `skill`.

## Repository and context

- Target repository: <fill: absolute path>
- Workspace: `{{workspace}}`
- Read, in this order, the ones that exist: the repo `AGENTS.md`, `CLAUDE.md`, and the docs those files name.
- Project docs and skills for this task: {{docs}}
- Approved plan: <fill: `{{run_dir}}/plan.md` and the task IDs, or "direct execution: no plan">

## Scope

May change:
{{files}}

Must not change: <fill: files or areas outside scope, or "anything not listed above">

## Assigned steps

<fill: the plan steps for this task as `- [ ] 1. ...` lines; copy them into the result file's Steps section>

## Fixed rules

- No Git writes of any kind (no commit, add, stash, checkout, reset, branch, push, tag).
- No attribution to Claude, AI or assistants in code, comments, docs or messages.
{{extra_rules}}- Work only on the task IDs above; no subagents.
- Builds, test suites and other long commands go to a runner through a request (see your profile).

## Output

- Result file: `{{result_path}}` (skeleton already there). Tick steps as you finish them.
- Requests: `{{requests_dir}}/{{task_id}}-<n>.md`, then set `status: needs-input` and end your turn.
- Last action: set the header `status:` to `done`, `failed`, `blocked` or `needs-input`, then end your turn.
- Messages to the coordinator (result notes, requests) use caveman, in English.
