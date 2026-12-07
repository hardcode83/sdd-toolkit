# Tasks: <feature name>

<!-- Markers, read by /sdd:run and the lifecycle gates (HTML comments, invisible
     when rendered). On a section heading: "hard" makes that section's
     implementer run on the stronger model; "panel: PASS <date> receipt:<id>"
     is written by the panel gate (reviewer_panel.py) when the section's review
     panel passes — never by hand; "panel: skipped — <reason>" records a
     deliberate skip (scaffolding, docs, config). On a task line:
     "manual" marks a task only a human can perform — run leaves it to you and
     it may travel with the PR as a deferred entry; it may sit on any line of
     the task item, not only the checkbox line. -->

## 1. <section, e.g. Data layer>

- [ ] 1.1 <task — files touched — what done looks like> [R1]
- [ ] 1.2 ... [R1, R3]

## 2. <section>

- [ ] 2.1 ... [R2]

## N. Verification

<!-- Use the commands recorded in the consumer project's project.md; this
     template does not prescribe a language, framework, or test runner.
     One command in backticks per automated task: the run coordinator executes
     this section once (scripts/sdd_run_verification.py); implementers do not. -->
- [ ] N.1 Full test suite passes: `<exact command from project.md>`
- [ ] N.2 Lint/typecheck passes: `<exact command>`
- [ ] N.3 Manual check of the end-to-end flow: <how> <!-- manual -->

## Implementation Notes

<!-- Append-only, written by the implementer of each section for the next one:
     decisions taken, names chosen, gotchas found. One bullet each, no prose. -->
