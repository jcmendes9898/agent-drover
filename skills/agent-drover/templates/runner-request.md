---
task-id: <task id>
request: <n>
kind: runner
status: open
cmd: <exact command, e.g. npm test>
cwd: <directory relative to the workspace, e.g. backend>
timeout: <e.g. 20m>
idempotent: <yes | no>
why: <caveman: what the result decides>
---
# Runner request <task id>-<n>

## Context

<!-- Optional. Env vars, preconditions, which lines of the output matter. -->

## Runner output contract

The runner writes:

- `runner-logs/<task id>-<n>.log`: the full output.
- `runner-logs/<task id>-<n>.summary.md`, starting with this header:

```
---
request-id: <task id>-<n>
exit-code: <integer, or "timeout">
duration: <e.g. 3m12s>
---
```

then the relevant lines (failures, first error, totals) in caveman. The runner does not analyse or fix failures.
