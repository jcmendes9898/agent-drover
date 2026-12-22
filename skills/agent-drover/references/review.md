# Code review

One review per iteration that changed code, by the `code-reviewer` profile (GPT-6.1 Sol medium). The reviewer's scope, axes and finding format live in `profiles/code-reviewer.md`; this file covers your side.

## Inputs

1. The review task `R<iter>` depends on `@iteration`, so it becomes ready only when every implementation task of the iteration is done.
2. `orch changed <run>` lists every file changed since the iteration baseline, planned or not. Changes that existed before the baseline are out of scope and are not attributed to workers.
3. Spawn a fresh reviewer (`orch spawn <run> code-reviewer --tab IMPLEMENTATION`); it closes the reviewer from an earlier review first. Reviewers are never reused. Then `orch brief <run> R<iter>`. In the brief put: the changed-file list, the approved plan (or the direct-execution task list), the paths of the iteration's briefs and results, the project docs and skills of the changed areas, and the verification results so far.

## Routing findings

For each finding, find the owner: cross the finding's `file:line` with each task's `changed_files` in `state.json`. Use the files actually changed, not only the planned ones.

- One owner: send the finding to that worker as a new task (e.g. `F<iter>-T3`, profile of the original worker, depends on `R<iter>`), dispatched to the original agent with `--agent`. It already holds the context.
- Several owners: pick one responsible worker and make the others' follow-up tasks depend on it, so two workers never edit the same file at once.
- Ambiguous origin: read the code and results first; never assign authorship from the file name alone.
- Original worker gone: brief another or a new worker with the approved plan, the relevant scope, the finding, the existing changes and the checks needed. A new worker is also right when an independent look is worth the cost of rebuilding context.

Group several findings for the same worker into one task.

## After the fixes

Workers apply or reject each finding with a reason and run the checks the project requires. The reviewer does not run again in this iteration, including after fixes. The review covers the code before the fixes; the fixes are verified by the workers only.

## Report to the user

List the findings applied and rejected, the reasons, the checks with results, and the risks still open. A rejected finding can still be a risk: say so when it is.

`API to confirm` findings: before routing, ask the architect (plan) or the owning worker (code) to check with `find-docs`, and include the answer in the report.
