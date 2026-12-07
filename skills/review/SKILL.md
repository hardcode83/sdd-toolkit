---
name: review
model: sonnet
context: fork
background: false
description: Detect drift between sdd/specs/ and code, or validate an implemented change locally and mark it READY_FOR_PR. Use when the user runs /sdd:review, asks whether specs are up to date, or wants a spec-vs-implementation check.
---

Read `${CLAUDE_PLUGIN_ROOT}/rules.md` first (shared rules for all SDD phases).

# SDD — Review

The feature-scale panel uses the shared logical plan and result gate in
`skills/reviewer-panel/`; runtime selection must not change reviewer coverage.
For Codex, native child handles are bound to expected reviewer IDs and every
child is waited for and collected under the read-only worktree boundary before
the existing certification sequence can run.

Operational gate: feature review must call `build_reviewer_plan()` once,
dispatch the selected plan through the runtime adapter, and require
`evaluate_panel_gate()`/`PanelResult.passed` immediately before any
`mark-local-verified`, `mark-ready`, or `mark-recertified` command.

The executable feature-review call is `review_panel(...)`; certification is
reachable only after its returned `PanelResult.passed` capability is true.
The shell-facing boundary is `scripts/reviewer_panel.py --phase review`; a
non-zero gate exit prevents all certification commands.

Two modes:

- `<feature>` — **change review**: verify the implementation of `sdd/changes/<feature>/` against its proposal.
- no argument — **drift check**: compare `sdd/specs/` against the codebase.
- `drift` — the drift check named explicitly, for when active changes exist and the caller already chose (see below).

## Choosing the mode when no argument was given

**Look before choosing, and across every worktree.** A feature isolated in its own
worktree committed `sdd/changes/<feature>/` on its branch, so from the main
worktree that change does not exist — and picking the mode by what this directory
happens to contain is how `/sdd:review` silently ran a drift check on somebody who
had just finished implementing. That was survivable while the conversation
remembered which feature was in flight. Once phases start in a fresh context
(shared rule 11) nothing remembers, so ask git:

```bash
git worktree list
```

For this directory and every other worktree, read each `sdd/changes/*/STATE.md`
that is not archived — the same enumeration `/sdd:status` does, and for the same
reason. Then:

- **No active change anywhere** → drift check. If `sdd/specs/` is also missing or
  empty there is nothing to check at all: say so and point to `/sdd:new`.
- **One or more active changes** → both modes are legitimate and you cannot tell
  which was meant, so **hand the choice back** (shared rule 11 — this phase runs
  forked and has no `AskUserQuestion`): end the turn with a `HANDOFF` listing the
  active changes as options, each labelled with its state and the worktree it
  lives in, plus "drift check" as the alternative, and the exact command per
  option (`/sdd:review <feature>` or `/sdd:review drift`). Recommend the change
  whose tasks are all checked — that is the one waiting for exactly this phase.
  Guessing here is not a small error: a drift check reports on specs instead of
  certifying an implementation, and it does it without failing, so the user
  reads a report about the wrong thing.

**Never applies under `/sdd:auto`**, which always passes the feature name.

## Drift check

1. Read `sdd/project.md` and every file in `sdd/specs/`.
2. For each spec requirement, verify the code still behaves that way (read the relevant code; run tests only if cheap).
3. Report a findings list, most severe first:
   - **Broken**: spec says X, code does Y.
   - **Undocumented**: significant behavior with no spec coverage.
   - **Stale**: spec references removed code/features.
4. Offer to update the affected spec files (with user approval, one file at a time).

## Change review

0. **You are running in a fresh context by construction** (shared rule 11): this
   skill declares `context: fork`, so nothing of the conversation that ran
   `/sdd:run` is here — and nothing is missing, because everything this phase
   needs (proposal, design, tasks, the diff, `STATE.md`) is on disk. It used to
   be the most expensive phase per request in the flow (571k of context on
   average in the first measured corpus, 351k in the second) precisely because
   it inherited a long `/sdd:run`. If a runtime runs this skill inline anyway
   (Codex does) and the session already carries the implementation it is about
   to review, say so once and recommend `/clear`; then continue either way —
   this is advice, not
   a gate.

1. **Worktree first** (shared rule 10): `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_session.py" --root . resolve <feature>`. If it prints a path that is not the current directory, work there for the rest of the phase: prefix every command with `cd <path> &&` (or pass `--root <path>` to the SDD scripts) and read files by absolute path — `cd` does not persist between calls in a forked phase and `EnterWorktree` is not to be relied on there (shared rule 11). This phase records `implementation_sha` from HEAD, so reviewing from the wrong working directory would certify the wrong commit. Nothing printed means the feature has no worktree; continue here. Protocol: `${CLAUDE_PLUGIN_ROOT}/references/isolation.md`.

   **Then the branch guard, before reading a single diff.** Verify `git branch --show-current` is `sdd/<feature>` (or the branch `STATE.md` records). If it is not, **STOP** and report it — do not "fix" it with a checkout. `/sdd:run` has carried this guard since worktrees existed because it writes code; review needs it just as much because it *certifies*: `mark-ready` records `head_branch` and `implementation_sha` as the merge gate's evidence, and a review run from the base branch would sign a range that is not the change. Until now the conversation usually carried the right directory over from run; a phase that starts in a fresh context (shared rule 11) has only what it asks for.

   Then read the change's `proposal.md`, `design.md` (if any), and `tasks.md`. Mark the phase for usage attribution: `bash "${CLAUDE_PLUGIN_ROOT}/scripts/usage-mark.sh" <feature> review` (run it unconditionally — the script itself no-ops when tracking is off; NEVER skip it based on your own assessment of whether metrics are enabled). Without this mark, review's spend is attributed to whichever phase ran last.
2. **Provider preflight (hard stop).** Before the first `Agent` launch, run:
   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/provider_profile.py" check --aliases sonnet,opus
   ```
   This phase launches agents on the `sonnet` and `opus` aliases; on a provider gateway (`ANTHROPIC_BASE_URL` set), each alias needs its `ANTHROPIC_DEFAULT_<ALIAS>_MODEL` mapping. On exit 1, **stop the phase** and report the exact missing variable names it prints to stderr (variable names only, never values) — set them and re-run; never launch an agent on an unmapped alias. Exit 2 is a usage error: report it as a toolkit bug, not a provider gap. With `ANTHROPIC_BASE_URL` unset the check exits 0 silently and nothing changes. **Runtime scope: Claude Code only.** The step exists because Claude Code resolves the `sonnet`/`opus` aliases through `ANTHROPIC_DEFAULT_<ALIAS>_MODEL`; under Codex, skip it — Codex runs on the model its own configuration names and never consumes `ANTHROPIC_*` variables (`docs/codex.md`, "Configuration surface"), so a set `ANTHROPIC_BASE_URL` would stop the phase demanding variables Codex cannot use.
   **Launch the review panel in parallel** — every `Agent` call in a **single**
   assistant message, sent together: the three core reviewers — `sdd-architect`,
   `sdd-security`, `sdd-qa` — plus every project reviewer at
   `.claude/agents/sdd-review-*.md` (same discovery and contract as in `/sdd:run`).
   **In the foreground, and wait in this turn** (shared rule 11): this phase is
   a fork, and a fork that ends its turn is finished — no notification will
   wake it. Never launch reviewers in the background and never "pause until
   they report back": on the first real auto run this fork did exactly that and
   was ended with `sdd-qa` still running, so the verdict had to be rebuilt by
   the calling session.
   The tell that it is happening again: a tool result that is a task id or
   "running in background" instead of the reviewer's JSON. Never end the turn
   waiting for it: the gate of step 4 with `--wait` blocks inside this turn
   until its report lands (the harness backgrounds calls made from a fork even
   when asked for the foreground); relaunch it in the same turn only if the
   gate reports it failed. It recurred on 2026-09-21 in the delegated
   review of `/sdd:auto`, twice in one session, which is why the rule sits
   here, next to the call, and not only in shared rule 11.
   Launch `sdd-security` with `model: opus` here: its agent file defaults to
   Sonnet for the per-section panels of `/sdd:run`, and feature scale — the
   whole change, trust boundaries across sections — is where the stronger
   model earns its price.
   One call per message costs 2N round-trips of the most expensive context in the
   flow instead of 2, and lets each prompt be written after reading the previous
   verdict; `/sdd:run`'s step 3 has the measurement and the reasoning, including
   the rule that reviewers get their referents (R# text, quoted D#, quoted
   steering rules, diff range) **inline in the prompt** rather than going to find
   them.
   **Incremental scope — don't pay twice for what already PASSed**: read the `<!-- panel: PASS ... -->` annotations on `tasks.md` section headings first.
   - A PASS annotation counts only when the gate wrote it: it carries `receipt:<id>` and `<git common dir>/sdd/receipts/<feature>-run-<N>.json` exists with that `id` and `gate: PASS`. An annotation without the id, or whose receipt is missing, was written by hand (ADR 0008; `/sdd:doctor` `SDD032`): treat that section as **without** PASS.
   - Sections **with** a verified PASS annotation: instruct the reviewers to NOT re-audit them line by line — for those, the scope is only what section-level review structurally can't see: interactions *between* sections, global design coherence (D# consistency across the whole change), and anything a later section changed in files an earlier PASSed section owned.
   - Sections **without** PASS (panel skipped, interrupted, or `solo` mode): full review scope, as if the section panel were running now.
   - Always at feature scale regardless of annotations: the R# completeness matrix (met/partially/unmet with `file:line` — qa) and cumulative scope creep.
   Give each reviewer the feature name, all requirement IDs, the annotation summary (which sections are pre-verified), and the full diff (or the file list if no git history delimits it).
3. **Synthesize**: merge the three reports, dedupe, and drop any finding without a referent (R#, D#, or quoted steering rule). Present per requirement: **met / partially met / unmet** with `file:line` of implementation and test (from the QA report), then the surviving findings most severe first, then scope creep.
4. Route the selected logical plan through the shared reviewer-panel boundary with **one static command**, exactly as `/sdd:run` step 3 does: `--plan` first, then `python3 ${CLAUDE_PLUGIN_ROOT}/scripts/reviewer_panel.py --root . --phase review --feature <feature> --scope '<scope>' --collect --invocations '{"<planned reviewer id>":"<agentId its Agent call printed>", …}' --wait 540` (with `--worktree <path>` when the feature lives elsewhere; the Bash call with a 600000 ms timeout). The literal path, no `G=…;` variable. The gate reads Claude Code's record of each `Agent` call — the launched agent type is the trusted identity (what `planned_reviewer_id` means in the legacy shape: never a `reviewer_id` read out of the reviewer's JSON), the reviewer's delivered JSON is the verdict — so **you never write a verdict**: no `"verdict"` JSON in any command, no heredoc or file under `/tmp`, no reading a reviewer's transcript or `tool-results` to rebuild its answer (auto mode refuses all of these as `[CI Bypass]`/`[Self-Approval]`, ADR 0009; `--results` is a legacy path for harnesses that hand the gate the JSON themselves). Every reviewer prompt carries the exact `scope_id` (the gate checks it) and ends with the JSON output contract. A reviewer the harness backgrounded ("running in background") is not a reason to end the turn: `--wait` blocks until its report lands. An unavailable, malformed, incomplete, identity-mismatched, or out-of-scope result is an explicit non-passing result; never turn a degraded panel into certification by inline substitution.

   Use `scope_id: "review:<feature>"` for the whole-feature panel and preserve
   the same scope through planning, collection and an operational retry. When
   the headless launcher binds an attempt, `--plan` returns the exact Git
   range, files and referents in `scope`. Copy the returned `prompt_scope`
   line verbatim into each Agent prompt and use the returned `scope` object
   for `--collect`.

   **The gate writes the receipt.** On every evaluation `reviewer_panel.py` persists the verdict per reviewer, the gate and the HEAD it judged, in `<git common dir>/sdd/receipts/<feature>.json` — machine-local, shared by every worktree, invisible to `git status`. `sdd_lifecycle.py receipt <feature>` prints it and says whether it certifies HEAD. Two things follow (ADR 0007):
   - **A reviewer cut by its turn limit is relaunched alone.** Its partial result is a non-PASS for the gate, but the panel does not start over: relaunch **that reviewer** — a new `Agent` call, not a `SendMessage` resume, which hands back twice and is refused as ambiguous — with the same prompt plus "resume from what you already established", and re-run the gate with its new `agentId`. Measured: 15 of 24 turn-limit cuts were `sdd-qa` running full suites at feature scale, and every cut used to relaunch all seven.
   - **A re-review after fixes relaunches only what did not PASS.** Read the receipt: reviewers with `verdict: PASS` at its `sha` stay; relaunch the others scoped to `<receipt sha>..HEAD`, and run the gate with `--carry`, which reuses the recorded PASS verdicts **only** when the diff since the receipt touches no code (`sdd/`, `docs/`, markdown, images). Code changed → `--carry` refuses and names the paths: every reviewer runs again, because a PASS on other code is not a PASS on this one. This applies to interactive reviews. The receipt written by the gate also records, per PASS slot, an input identity (worktree, HEAD, whole-tree digest, scope, effective definition) and its native provenance. `--plan` records that identity and the canonical prompt of each slot before launch (print: `plan_id`, per-slot `prompt`): launch each Agent with its `prompt` verbatim and collect with `--plan-id`; `--plan --carry` then lists the slots it can reuse in `carried` and asks to launch only the rest; `--collect --carry` re-checks the same predicate before and after collecting and re-authenticates every carried PASS against Claude Code's own record of its Agent call. Any changed input, missing provenance or session, or a receipt written before this contract carries nothing and every affected slot runs again. The gate still needs every required result.
   - **`--carry` is refused inside a delegated attempt.** Under the headless launcher the gate collects every reviewer from the runtime's records; a legacy `--carry` cannot supply reviewer evidence there.
4b. On gate `FAIL`, read `panel_diagnostic` before `findings`.
   `panel_incomplete` names affected reviewers and their collection causes.
   Preserve any complete findings alongside it. Collect the pending slots
   first. Keep complete Agent IDs only if they resolve in the same native
   collection. If that collection has ended, carry pending-slot causes and
   actionable findings into a fresh panel. If the same operational cause
   persists after a comparable retry,
   run `sdd_lifecycle.py --root <path> block <feature> --phase review --type
   decision --title "Panel collection incomplete" --why "<slot causes>"
   --resume "/sdd:review <feature>"` and stop with `BLOCKED`. Include both
   channels and the exact resume command in the outcome when present.
   A failed or mixed panel starts zero implementers and records zero review
   milestones. Under auto, when yielding an operational failure for recovery,
   return `outcome: FAILED` with the gate's `panel_diagnostic` and any valid
   `findings`.

   When collection is complete and the gate reports actionable findings,
   fill the outcome object's `findings` (reviewer, severity, file and line,
   referent, description and fix direction) and return `outcome: FAILED`.
   Review is report-only: auto runs the fix
   ladder (the Sonnet and Opus repairs) and re-invokes review to verify the changes:
   - **Re-review what you fixed.** Start a fresh panel on the updated revision
     and include each open finding and its fix in the scope.
   - **Two fix rounds, then stop and hand it to the user.** If a third round would
     be needed, say so and present what is open instead of iterating. Findings that
     keep reappearing in the same place are usually a structural problem — the same
     statement duplicated across several artifacts, a contract with no single home —
     and another round of edits will not fix that; naming it will. Record what is
     open with `sdd_lifecycle.py --root <path> block <feature> --phase review
     --type decision …` — never write `BLOCKED.md` by hand: the script derives the
     path from the change, and a fork that wrote it by hand left it at the
     worktree root (ADR 0006).
   - **An open `<!-- manual -->` task is not a FAIL.** If `mark-local-verified`
     refuses because a task marked `<!-- manual -->` is unchecked, record it as
     `deferred` naming the task (`block … --type deferred --task N.M --resume
     "/sdd:run <feature> N.M"`) and retry: `deferred` and `assumed` entries and
     the manual tasks they name travel with the PR, where the human performs the
     check; only `decision` entries stop `READY_FOR_PR`. An unchecked task
     **without** the marker is unfinished work and the refusal stands.
   Prefer verifying a text fix by grepping the superseded wording across the whole
   change, not by re-reading the passage you just rewrote: the corrected sentence
   tends to land in the explanatory copy while the stale one survives in the
   artifact that reaches the next implementer.
   **Any commit made to close findings invalidates the recorded
   `implementation_sha`** — re-run the lifecycle validation so the merge gate
   certifies the reviewed anchor and every later commit is an authorized
   STATE-only lifecycle commit. A later code/spec/evidence/metrics commit is
   drift and must be reviewed again; lifecycle metadata is not functional
   drift. When the change is already at `PR_OPEN`, the supported path is
   `/sdd:review <feature>` itself: step 5 below branches on `state == PR_OPEN`
   and calls `mark-recertified`, which re-anchors `implementation_sha` to the
   new reviewed HEAD on the same open PR. The user must `git push origin
   <head_branch>` (never `--force`) before invoking review in this case, so
   `mark-recertified` can verify the new HEAD is in the PR's `commits[]`.
5. Conclude with a verdict: locally verified or list what's missing. If the
   verdict passes, persist the lifecycle milestones **in this same turn** —
   `mark-local-verified` refuses without a PASS receipt at HEAD, and a fork that
   ends after "the panel passed" without recording the milestone leaves
   `STATE.md` at `ACTIVE`, which is how eight passing panels on one change
   certified nothing (ADR 0007). The receipt, the milestone and the metrics are
   the phase's output; the prose is a summary of them. **Branch on `state`** —
   the change may already be at `PR_OPEN`, in which case the milestones below
   would be a no-op or an error:

   - `ACTIVE` or `LOCAL_VERIFIED` → record-review walks the canonical two-
     milestone sequence atomically and produces a metrics commit when
     one is pending, leaving a suffix `validate-ship` accepts:

     ```bash
     python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . record-review <feature> --base <target-base-branch>
     python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . validate-ship <feature>
     ```

     The two lifecycle commits are `mark-local-verified`'s
     `ACTIVE -> LOCAL_VERIFIED` and `mark-ready`'s
     `LOCAL_VERIFIED -> READY_FOR_PR`; the optional third is the
     metrics-only commit, only made when the metrics ledgers are dirty.
     `record-review` is the canonical re-entry; do not call
     `mark-local-verified` and `mark-ready` separately, do not hand-write
     the metrics commit, and do not bundle `STATE.md` into a non-lifecycle
     commit.

   - `PR_OPEN` → recertification: launch the panel over the range
     `implementation_sha..HEAD` (the new fix, not the whole branch) and, on
     PASS, call:

     ```bash
     python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . mark-recertified <feature>
     python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . validate-ship <feature>
     ```

     `mark-recertified` re-anchors `implementation_sha` to the parent SHA of
     the new lifecycle commit (the reviewed HEAD), preserves every PR
     identity field, refuses when the PR is `MERGED` or `CLOSED`, refuses
     when `HEAD` is not in the PR's `commits[]` (i.e. the user has not
     pushed), and never invokes `git push`. Validate-ship confirms the
     resulting suffix is lifecycle-only.

   Determine the target base from the current workflow/remote; if it is
   ambiguous, ask rather than guessing — **except under `/sdd:auto`**, which
   passes its recorded BASE explicitly and must never be interrupted with this
   question. The resulting `STATE.md` has
   `state: READY_FOR_PR` (or remains `PR_OPEN` after recertification),
   `local_review: APPROVED`, repository, branches, and the reviewed
   implementation SHA. This is not remote review, merge, spec fusion,
   roadmap completion, or archive.

   `mark-local-verified` persists `ACTIVE -> LOCAL_VERIFIED` as the first
   STATE-only lifecycle commit when the change's ACTIVE STATE is already in the
   implementation anchor. `mark-ready` then persists
   `LOCAL_VERIFIED -> READY_FOR_PR`; both transitions leave a clean worktree.
   `mark-recertified` (the recertification branch) persists the self-loop
   `PR_OPEN -> PR_OPEN` — the canonical state stays `PR_OPEN`, but the
   recorded `implementation_sha` advances to the reviewed HEAD on the same
   open PR; this is the supported path when a defect is found after the PR
   is opened.

6. **Metrics.** Run both unconditionally (each no-ops when tracking is off; NEVER
   skip them based on your own assessment of whether metrics are enabled):

   ```bash
   bash "${CLAUDE_PLUGIN_ROOT}/scripts/usage-phase.sh" <feature> review
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/usage-sync.py" --root . sync <feature>
   ```

   `sync` rebuilds every phase row from the captured log and refreshes the
   consolidated row in `sdd/metrics.md`, so a change waiting for its merge
   already has complete metrics instead of none until archive. **Commit
   those metrics files through the toolkit, not by hand.** The lifecycle
   helper

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . record-review <feature> --base <target-base-branch>
   ```

   walks the canonical milestone sequence (`mark-local-verified`,
   `mark-ready --base <base>`) atomically and commits the metrics files as a
   `sdd(<feature>): review metrics` commit whose only paths are
   `sdd/changes/<feature>/metrics.md` and `sdd/metrics.md`. State.md is never
   on its path list, so the suffix is always a ship-valid shape (a
   hand-crafted metrics commit that also touched `STATE.md` once left
   `READY_FOR_PR` in deadlock — `validate-ship` rejected the bundle, no
   canonical recovery existed, and the historic fix was `git reset --soft
   HEAD~1`, which the ship skill now refuses). `record-review` is idempotent:
   re-running on a branch that already reached `READY_FOR_PR` or finished
   recertifying `PR_OPEN` only emits a metrics commit if the metrics files
   are dirty. For a recertified `PR_OPEN` change, append `--metrics-only`.
   The receipt and recertification suffix must validate before the metrics
   commit.

   **Recovery from a stale bundle.** If the suffix is already in the
   bad-bundle shape (a single commit touching `STATE.md` plus the metrics
   files), `repair-review-suffix` rewinds it to `implementation_sha` and
   replays the canonical sequence:

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . repair-review-suffix <feature>
   ```

   It refuses on any functional drift (a commit that also touches code,
   specs, evidence or archive — that is genuine drift, not a metrics
   bundling error), and on `PR_OPEN`/`MERGED`/`ARCHIVED` (the suffix may
   already be published). Never fold a metrics change into a `STATE.md`
   lifecycle commit and never hand-write the metrics commit: the toolkit
   alone produces the suffix the gate accepts.

7. **Offer to publish — one question, not five instructions.** On a passing
   verdict, `READY_FOR_PR` is a change that is finished locally and invisible to
   everyone else: the branch is unpushed and no PR exists. End the turn with a
   `HANDOFF` (shared rule 11 — a forked phase cannot ask) whose single question
   is whether to run `/sdd:ship <feature>` now, recommending yes; the calling
   conversation asks it once and, on yes, runs `/sdd:ship <feature>`, which
   follows `${CLAUDE_PLUGIN_ROOT}/skills/ship/SKILL.md`.
   Ship stays a separate phase — review is report-only and must not grow a
   publishing contract — but *reaching* it should cost one tap, not a sequence
   of typed orders. If the user declines, `STATE.md` holds the next
   action and `/sdd:status` will keep surfacing it (shared rule 1).
   **Skip this question entirely under `/sdd:auto`**, which drives ship itself.

Do not fix findings in either mode. A passing change review may write the
lifecycle metadata above and the metrics ledger, and may hand off to
`/sdd:ship` with the user's explicit yes; all other review behavior remains
report-only.
