# Plan: <title>

Request: <the user's request, one paragraph>
Repositories: <absolute paths>

## Approach

<Prose for the user: the design, the main decisions and why, risks. Normal prose, not caveman.>

## Review decisions

<Filled after the single plan review: each finding, accepted or rejected, with the reason.>

## Tasks

<!--
One block per task. `orch.py task import` parses these blocks, so keep the keys exactly:
profile (helper|builder|crafter|engineer|specialist), files (comma list), depends-on (comma list or none),
docs (project docs and skills to load), steps (checkboxes). Independent tasks never share files.
-->

### T1: <title>
- profile: builder
- files: path/a.ts, path/b.ts
- depends-on: none
- docs: AGENTS.md, .agents/skills/<skill>
- steps:
  - [ ] 1. <step>
  - [ ] 2. <step>

### T2: <title>
- profile: helper
- files: path/c.json
- depends-on: T1
- docs: none
- steps:
  - [ ] 1. <step>

## Verification

<Commands that prove the plan worked; the coordinator sends them to runners after the code review.>
