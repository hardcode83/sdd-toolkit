---
name: tasks
model: sonnet
description: Break an SDD change into an implementation checklist (sdd/changes/<feature>/tasks.md) of small, verifiable tasks referencing the requirements. Use when the user runs /sdd:tasks after proposal (and design, if any) are approved.
---

Read `${CLAUDE_PLUGIN_ROOT}/rules.md` first (shared rules for all SDD phases).

# SDD — Tasks

Produce the implementation checklist. Argument: the feature name; if omitted and exactly one non-archived change exists in `sdd/changes/`, use it — otherwise ask.

## Steps

1. **Load context.** Read `sdd/project.md`, the change's `proposal.md`, and `design.md` if it exists. If there is no proposal, stop and point to `/sdd:new`. Mark the phase for usage attribution: `bash "${CLAUDE_PLUGIN_ROOT}/scripts/usage-mark.sh" <feature> tasks` (run it unconditionally — the script itself no-ops when tracking is off; NEVER skip it based on your own assessment of whether metrics are enabled).
   - **Worktree** (shared rule 10): `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_session.py" --root . resolve <feature>`. If it prints a path that is not the current directory, enter it with `EnterWorktree` (`path`) before reading anything else. Nothing printed means the feature has no worktree; work here. Protocol: `${CLAUDE_PLUGIN_ROOT}/references/isolation.md`.
   - **Steering**: if `sdd/steering/` exists, read each doc's frontmatter and fully load those whose `phases` (if present) include `tasks` and whose `applies_to` (if present) matches the change's scope.
2. **Write** `sdd/changes/<feature>/tasks.md` using `${CLAUDE_PLUGIN_ROOT}/templates/tasks-template.md` — but first apply shared rule 6 (never silently overwrite an existing document; if `tasks.md` already exists, show it and ask regenerate/amend/keep — extra caution if any task is already `[x]`, since run may already be underway). Rules for the content:
   - Tasks are grouped in numbered sections, ordered so the system stays working after each section when possible.
   - Each task is a checkbox, small enough to complete and verify in one sitting, and states **which files** it touches and **which requirement(s)** it satisfies (`[R1]`).
   - Testing is part of the task that introduces the behavior, not a separate "write tests" section at the end. A final section titled `Verification` covers integration using the exact commands from `sdd/project.md`, one command in backticks per automated task: the run coordinator executes that section once through `scripts/sdd_run_verification.py`, and the implementers never do.
   - Only coding/verification activities — no "deploy to prod", "get approval" or meeting-shaped tasks.
   - Every requirement must be covered by at least one task; check this before finishing.
   - **Section size is a cost**: `/sdd:run` delegates each section to a fresh implementer and runs the review panel at its close, so a section is the unit of both context and review. Prefer 4–8 sections that each leave the system working over 13 sections of two tasks; merge sections that would be reviewed together anyway.
   - **Mark the hard sections**: append `<!-- hard -->` to the heading of a section whose tasks have real solution variance (algorithms, state machines, tricky concurrency). `/sdd:run` implements those on the stronger model and the rest on the cheaper one; the marker is the only thing that escalates the model, so use it deliberately and say why at the gate.
   - **Mark the manual tasks**: append `<!-- manual -->` to a task only a human, or an environment the flow cannot reach from the worktree, can perform — a browser pass that needs a running stack, a console step, an external system. `/sdd:run` leaves them to the human, and `mark-local-verified` lets them travel with the PR as a `deferred` entry instead of blocking it; `/sdd:archive` still requires them done (ADR 0006). Everything that can be verified with a command is not manual.
   - **Implementation Notes**: keep the template's closing `## Implementation Notes` section (empty). Implementers append to it what the next section needs — decisions, names, gotchas — so a fresh implementer per section loses nothing.
   - **Adopted in-flight work**: if part of the change is already implemented, include those tasks anyway and pre-check them `[x]` — but only after verifying each against the actual code (and its tests), noting `(preexistente)`. Never pre-check on the user's word alone.
3. **Metrics.** Run `bash "${CLAUDE_PLUGIN_ROOT}/scripts/usage-phase.sh" <feature> tasks` (run it unconditionally — the script itself no-ops when tracking is off; NEVER skip it based on your own assessment of whether metrics are enabled).
4. **Gate.** Show the full `tasks.md` you just wrote (every section and task, not just a count — the user is approving the actual checklist, not a summary of it), wait for approval, then suggest `/sdd:run`.
