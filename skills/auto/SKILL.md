---
name: auto
model: sonnet
description: Run SDD features through local implementation, review, READY_FOR_PR, and Pull Request creation without archiving before merge. Uses one branch+PR per feature and a BLOCKED queue for human decisions. Use when the user runs /sdd:auto, optionally with a count or feature name.
---

Read `${CLAUDE_PLUGIN_ROOT}/rules.md` first. This skill **overrides rule 3
(phase gates)**: the user has pre-authorized execution by invoking auto —
gates are replaced by the automated substitutes below. Everything else
(documents stay truthful, language, steering loading) applies unchanged.

# SDD — Auto

Auto always carries the shared reviewer-panel plan and validated in-memory
result through its inline or delegated run/review path. It never uses `solo`,
never substitutes for an unavailable core reviewer, and never certifies from a
missing or non-passing handoff.

Operational handoff contract: inline and delegated paths carry the serialized
logical plan and collected results; the receiving run/review path reconstructs
and validates the `PanelResult` before accepting production sections or any
certification command. Auto itself never calls `mark-recertified`.

The executable auto call is `auto_panel(...)`; delegated handoffs carry its
plan/results and are re-gated by the receiving run/review path.
The shell-facing boundary is `scripts/reviewer_panel.py --phase auto`; auto
must stop on a non-zero gate exit and never call `mark-recertified` itself.
Inside Claude Code every panel gate — here and in the run/review paths auto
delegates to — is fed with `--collect --invocations '{"<reviewer>":"<agentId>"}'
--wait 540`, one static command with the literal
`${CLAUDE_PLUGIN_ROOT}/scripts/reviewer_panel.py` path: the gate reads each
verdict from the harness's own record of the `Agent` call. No session of auto
ever writes `"verdict"` JSON, a heredoc or a `/tmp` file for the gate, or reads
a reviewer's `tool-results` back; auto mode's classifier refuses those as
`[CI Bypass]`/`[Self-Approval]` and the run dies on it (ADR 0009).

Arguments: `N` (number of roadmap entries to process; default 1) or a
specific feature name. Only roadmap entries are eligible — auto NEVER
invents scope.

## Preconditions (check all; abort with a clear message if any fails)

1. Git repo with a **clean working tree**. Record the current branch as BASE —
   a *branch*: on a detached HEAD there is nothing to record, and every later
   `base_branch` would be invented, so abort and say so.
2. `sdd/roadmap.md` exists and its **frontier** is non-empty (or the named
   feature is in it):

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_roadmap.py" --root . frontier
   ```

   The frontier is the set of entries whose declared dependencies are all
   closed — the only entries that can be built right now. Abort if it is empty
   while open entries remain: everything left is waiting on something, and
   `sdd_roadmap.py --root . report` says on what. A roadmap that declares no
   relations puts every open entry in the frontier, so this is also the
   pre-existing behaviour for flat roadmaps.
   Any `ERROR` from `sdd_roadmap.py --root . validate` (a cycle, a dependency on
   an entry that does not exist) aborts the run: auto must not pick an order out
   of a graph that is known to be wrong.
3. `sdd/steering/` has at least `architecture.md` or `security.md` or
   `testing.md`. With no steering, the full mandatory reviewer panel in auto has
   weak referents: **do not ask for confirmation** — the user pre-authorized
   this run. Proceed and state the weakness prominently in the final report,
   as the first thing to fix before the next run.

## The gate-conversion rule

**Auto never asks the user anything.** Do not call `AskUserQuestion` while
running auto — not for a gate, not for an ambiguity, not for a missing
argument. A question that cannot be answered by the substitutes below is
recorded as a BLOCKED.md entry and the run continues with the next feature.
Everywhere a phase skill says "ask the user", "wait for approval", or
"stop and ask", auto substitutes:

- **Ambiguity that changes requirements** (new), **blockers** (run: its "stop
  and ask rather than guessing" becomes this), **findings the fix ladder could
  not close** (run/review — the ladder itself is in `/sdd:run` step 3), or any
  DESIGN-CONFLICT that can't be resolved by making the documents match
  already-approved sources → **BLOCK the feature** with a `decision` entry (see
  contract below) and move on. Never guess to keep moving — guessing is exactly
  what gates prevent.
- **Open questions (design) with a recommendation** → when the design skill
  surfaces a choice, recommends an option, and **every** option respects the
  proposal and the steering docs, take the recommended one, materialise it as a
  D#, and record an `assumed` entry (shared rule 5): the option taken, the
  alternatives, why the recommendation, and the D#. The human vetoes it at the
  PR. An open question without a recommendation, or one whose options touch a
  requirement R#, security or an irreversible action → `decision`, BLOCK.
- **`<!-- manual -->` tasks** (a browser pass with no free port, a console
  step, an external system) → never attempt them and never check them off:
  record a `deferred` entry naming the task (`block … --type deferred --task
  N.M`) and continue. The gates let them travel with the PR (ADR 0006); the
  archive still requires them done.
- **Environment contention** (the suite dies of OOM, a stack cannot be raised
  because peers hold the host) is a fact to document in the task and a
  `deferred` entry, not a reason to mark anything done and not a `decision`:
  nobody has to decide anything, the host has to free up.
- **A generic authorisation from the human** ("ok, go ahead") on a blocked
  feature is *not* a decision on a specific option. Take the phase's
  recommended option, record it as `assumed` saying the authorisation was
  generic, and never write the user's name on a choice they did not make.
- **Approvals** → replaced by the automated checks listed per phase.
- **Shared rule 6** (an existing `proposal.md` / `design.md` / `tasks.md`, whose
  question is regenerate/amend/keep) → always **keep**: a document already on
  disk is approved input. Never regenerate, never ask. Only if keeping it is
  impossible — it contradicts the roadmap entry auto is executing — BLOCK.
- **Missing arguments** (the phase skills ask when the feature is ambiguous) →
  never applies: auto always passes the feature name explicitly.
- **`/sdd:new`'s dependency gate** (its question when an entry's `needs` are
  still open) → never applies either, and must never be answered by guessing:
  auto only takes entries from the frontier, and precondition 2 already aborts a
  named feature that is not in it. If it somehow fires, BLOCK — auto overriding
  a declared dependency is exactly the guess gates exist to prevent.
- **Ad-hoc roadmap registration** (`/sdd:new`'s question for features outside
  the roadmap) → never applies either: auto only consumes roadmap entries and
  never invents scope.

## The headless recipe

Every session auto delegates — a whole feature when `N > 1`, the review of
step 6 always — is a fresh `claude -p` session, and it is launched through
**one** script so the flags live in one place and are tested there:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_auto_outcome.py" run "<prompt>" --cwd <dir> [--model sonnet|opus] [--effort …] [--max-budget-usd …]
```

What the recipe does, and why each part is there (measured on Claude Code
2.1.261, `docs/adr/0005-auto-headless-recipe.md`):

- `--permission-mode auto --permission-prompts none`. Until v0.46 the skill said
  `acceptEdits`, and every real auto run died within two minutes on a
  permission prompt for `python3 …/sdd_roadmap.py`: `acceptEdits` approves file
  edits, not shell commands, and a headless session has nobody to answer the
  prompt. In `auto` mode the classifier approves the toolkit's scripts, git and
  the project's tests; `--permission-prompts none` removes `AskUserQuestion`
  from the session and denies, without waiting, anything that would still have
  prompted. That turns "auto never asks" from an instruction into a fact.
- **Never Haiku as the session model.** Auto permission mode is unavailable for
  it: the session silently starts in Manual and denies every command. The
  script refuses `--model haiku`; Sonnet is the default, Opus when the phase
  deserves it.
- `--json-schema`: the sub-session ends with an **outcome object** (`outcome`
  PASS/BLOCKED/FAILED, `next_command`, `decisions`, `summary`, and the review's
  optional `panel_diagnostic` and `findings`). That is what
  reaches this conversation — not its prose, not its diffs.
- `SDD_AUTO_DELEGATED=1` and `SDD_AUTO=1` in the environment, plus a system
  prompt that says the session runs unattended. Any phase skill's "under
  `/sdd:auto`" clause applies when either is present (shared rule 11).

**Obey the script's last line**, `AUTO_OUTCOME: <kind>`, then confirm it on
disk (`STATE.md`, `BLOCKED.md`, `tasks.md`) before acting on it:

| last line | what it means | what auto does |
|---|---|---|
| `PASS` | the phase reports success | verify on disk; continue the pipeline |
| `BLOCKED` | the sub-session wrote `BLOCKED.md` | adopt it; next feature |
| `FAILED` | the phase returned a negative verdict | for review, check `panel_diagnostic` first and follow step 6. Other phases block the feature |
| `DENIED` | `permission_denials` is non-empty | **not a decision — configuration**: `deferred` entry with the exact denied command(s) so the user adds the rule; never retry blind |
| `ERROR` | quota, timeout, budget or turn limit, abnormal exit | preserve the reason. If it names a quota window, wait for the stated reset. Retry the same launch **once**, then write a `deferred` BLOCKED entry with the cause and exact resume command |
| `INCOMPLETE` | the fork ended without a usable outcome | follow `recovery` when supplied. Treat `historical_evidence` as a resume input. Apply the operational retry and BLOCKED path in step 6 when there's insufficient evidence |
| `UNAVAILABLE` | no `claude` on PATH or the process could not start | run that phase **inline** and record the fallback. If the phase still cannot proceed, persist the startup cause and exact resume command with `sdd_lifecycle.py block` |

Verify a reported `PASS` against the phase's disk evidence. When only a
current panel PASS exists, complete the canonical lifecycle recovery before
continuing.

## Per-feature pipeline

Take the next **un-started entry from the frontier**, in the order the frontier
lists it — never the next line in the file. Un-started means no
`sdd/changes/<feature>/` at all (a change sitting at `READY_FOR_PR`, `PR_OPEN`
or `MERGED` is started, and awaits merge/archive, not a fresh run).

Re-read the frontier before each feature: closing one opens the entries that
were waiting on it, so a run of `N` can legitimately reach features that were
not workable when it started. Deferred entries (`deferred-until`) are never in
the frontier and auto never picks them — their trigger is a human judgement.

### Provider preflight (inline path, hard stop)

Before the first `Agent` launch on the **inline path**, run:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/provider_profile.py" check --aliases sonnet,opus
```

This phase launches agents on the `sonnet` and `opus` aliases; on a provider gateway (`ANTHROPIC_BASE_URL` set), each alias needs its `ANTHROPIC_DEFAULT_<ALIAS>_MODEL` mapping. On exit 1, **stop the phase** and report the exact missing variable names it prints to stderr (variable names only, never values) — set them and re-run; never launch an agent on an unmapped alias. Exit 2 is a usage error: report it as a toolkit bug, not a provider gap. With `ANTHROPIC_BASE_URL` unset the check exits 0 silently and nothing changes.

The preflight is **Claude Code only**: it exists because Claude Code resolves the `sonnet`/`opus` aliases through `ANTHROPIC_DEFAULT_<ALIAS>_MODEL`. Under Codex, skip this step entirely — Codex runs on the model its own configuration names and never consumes `ANTHROPIC_*` variables (`docs/codex.md`, "Configuration surface"); running it there would stop the phase demanding variables Codex cannot use.

The **delegated path** must NOT run this step a second time: `sdd_auto_outcome.py` already runs the same check (`provider_warnings`, which wraps `alias_warnings`) when it launches a session.

### One session per feature

**A multi-feature run must not carry feature 1 into feature 4.** Measured over
38 sessions of a real project, the sessions that touched three or more features
burned 5.09 B of the 7.42 B total: every request while building the fourth
feature re-read the diffs, tests and panel reports of the first three, none of
which it needs — the frontier, the branch and the change's documents are all on
disk (shared rules 1 and 11).

So when `N > 1`, run **each feature in its own session** and stay a thin
orchestrator here:

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_auto_outcome.py" run "/sdd:auto <feature>" --cwd . --feature <feature>
```

(the headless recipe above: a fresh `claude -p` session in `auto` permission
mode, no prompts, outcome object at the end).

- **The guard matters**: the script exports `SDD_AUTO_DELEGATED=1`, and that is
  what stops a delegated run from delegating again. If it is already set in the
  environment, you *are* the
  delegated run — execute the pipeline below inline and never spawn another.
- **Read the outcome from disk**, never from the sub-session's prose:
  `STATE.md` (`PR_OPEN`, `READY_FOR_PR`, `MERGED`) and `BLOCKED.md` are the
  facts; the outcome object is a summary for the human. Fold both into your
  report, and act on the `AUTO_OUTCOME` line per the table above. The launcher
  snapshots the feature's worktree before the session and compares it after:
  without an envelope it recovers only a verified lifecycle transition or a
  `BLOCKED.md` entry carrying this attempt (`SDD_AUTO_FEATURE_ATTEMPT`) with one
  resume command for the feature. Unchanged evidence comes back as
  `historical_evidence` (resume input only), and an explicit `BLOCKED` or
  `FAILED` is never promoted to `PASS`.
- **Between features, re-read the frontier here** — that is the orchestration
  that cannot be delegated, since closing one feature opens others.
- **Fallback**: `AUTO_OUTCOME: UNAVAILABLE` (no `claude` on PATH, or it could
  not start) → run that feature's pipeline inline and say so in the report. This
  is a cost optimisation; it never blocks a feature and never aborts a run.

A single-feature run (`/sdd:auto` with `N = 1` or a named feature) is already one
session per feature: execute the pipeline inline.

Then, for the feature at hand:

1. **Branch + claim**: check `git ls-remote --heads origin "sdd/<feature>"`. If
   the branch exists, establish **whose** it is before calling it a claim —
   auto's own earlier runs leave branches behind, since a change stays open
   until it merges:
   - `sdd/changes/<feature>/` exists locally → this is **our own in-flight
     change**, not someone else's claim. Resume it per "Resuming a mid-flight
     feature", and report it by its lifecycle state (`ready for PR` /
     `PR open` / `awaiting archive`) — never as `skipped`.
   - no local change directory → the feature is genuinely claimed by someone
     else: skip it (report it as claimed in the final summary) and take the
     next entry.

   **Isolate before branching** (shared rule 10): run
   `sdd_session.py --root . check --feature <feature>` and obey its **last line**.
   Auto never asks, so both reasons to isolate take the same path — it applies the
   worktree per `${CLAUDE_PLUGIN_ROOT}/references/isolation.md` (base facts from
   the check → `EnterWorktree` → bootstrap from `sdd/project.md` → `claim`) and
   says so in the final report:

   - `ISOLATE` from evidence (`CONFLICT`) — the pre-existing behaviour.
   - `ISOLATE` from policy (`CLEAR` and `sdd/project.md` declares
     `isolation: always`) — identical, on every feature including the first. The
     worktree creates `sdd/<feature>`, so there is no `git checkout -b` in the
     main clone at all, and the run leaves it on BASE with a clean tree.
   - `WORK HERE` — `claim` the feature, `git checkout -b sdd/<feature>` from BASE
     and continue in place.

   Either way, if a remote exists **push the branch immediately** — publishing the
   claim before doing any work, not after. If the bootstrap the project declares
   fails, or the project declares none and verification then fails on a missing
   local file, BLOCK the feature: that is a real gap in `project.md`, not
   something to guess around. A resumed feature uses `resolve` and enters its
   existing worktree instead of creating a second one.

   **When it isolates, the base has to be real.** Precondition 1 recorded BASE;
   the worktree branches from `origin/<BASE>`, not from local HEAD. So on the
   isolating path only, two facts from the check's `base:` line stop the feature
   instead of being guessed past: **local commits not in origin** (the worktree
   would silently leave them behind) and **a base that was never published**
   (`fresh` has nothing to resolve). BLOCK with the exact fix — push the base, or
   set the policy aside for this run. Recording a BASE the worktree did not come
   from is false merge evidence, which is the failure rule 8 exists to prevent.
2. **new** — follow `${CLAUDE_PLUGIN_ROOT}/skills/new/SKILL.md`. Approval
   substitute: the proposal must trace every requirement to the roadmap
   entry (and its source doc, if referenced) and respect `product.md`.
   Commit: `sdd(<feature>): proposal`.
3. **design** — follow the design skill (skip if trivial, as it says).
   Approval substitute: the design skill's fresh-context design review
   (`sdd:design-goldfish`, an `Agent` call with `model: opus` explicit — every
   launch names its alias, `${CLAUDE_PLUGIN_ROOT}/references/models.md`; the
   first dense auto run launched reviewers without one; under Codex, the
   design skill's native-subagent path) following
   `${CLAUDE_PLUGIN_ROOT}/references/design-review.md`, before any code. Same
   limit as the design skill: one review + one re-review, the re-review a new
   launch. Its `high` findings are fixed in the document; a `high` still open
   after the re-review, like an open question, with a recommendation →
   `assumed` (gate-conversion rule above); without one → BLOCK.
   Only a last line of exactly `VERDICT: PASS` or `VERDICT: REVISE` is a
   verdict; anything else — `VERDICT: UNAVAILABLE`, no verdict line, an
   unknown token, a reply cut off by a budget, a write detected by the design
   skill's write guard — or no fresh-context reviewer
   → BLOCK (fail closed: auto has no human gate to fall back on). Commit: `sdd(<feature>): design`.
4. **tasks** — follow the tasks skill (its `Verification` section is executed once by the run coordinator through `sdd_run_verification.py`, never by an implementer). Approval substitute: verify every R#
   is covered by at least one task (the skill already requires this — here
   it's a hard check). Commit: `sdd(<feature>): tasks`.
5. **run** — follow the run skill (one fresh implementer subagent per section
   where the runtime can spawn one, inline otherwise) with the shared
   reviewer-panel plan and panel **mandatory** (`solo` mode
   is forbidden in auto; `tournament` only if the roadmap entry explicitly
   says so). Findings persisting after 2 fix rounds → BLOCK. Commit after
   each completed section: `sdd(<feature>): section <n>`.
6. **review + READY_FOR_PR** — **in a fresh session** (shared rule 11). By this
   point the run has filled this context with diffs, test output and panel
   reports, and review is the most expensive phase per request in the flow. It
   needs none of that: its referents are on disk. So delegate it, from the
   feature's working directory:

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_auto_outcome.py" run "/sdd:review <feature>. The base branch is <BASE>." --cwd <feature working directory> --feature <feature> --json --review-repairs <completed repair rounds>
   ```

   Then read the result from disk, not from the prose it printed: check
   `kind`, `panel_diagnostic` and `findings`. A fork can finish without
   its envelope. The launcher compares its initial HEAD, STATE, pending entries
   and receipt with the evidence left by the current attempt. A receipt under
   `historical_evidence` can inform resumption only. Verify a current PASS
   against the receipt and `sdd_lifecycle.py validate-ship <feature>`.

   Follow the JSON `review_action` from that command. Set
   `--review-repairs 0` initially and increment it only after an implementer
   repair. `complete_lifecycle` supplies the exact canonical recovery command.

   **Recover the panel before opening a repair round.** On `recover_panel`,
   preserve actionable findings and use the named pending slots and their
   causes to begin recovery. In a live collection, keep complete results only
   when their Agent IDs still resolve in the same native collection. When the
   session has ended, give the next review the pending-slot causes and retained
   findings and require a fresh panel. Retry once under the same conditions.
   The launcher keeps the repetition key (class, slots, reason, HEAD) under
   `<git-common-dir>/sdd/panel-retry/` and compares the next attempt with it.
   When the comparable retry repeats the key, `review_action` returns
   `block_operational` (`repeated: true`): execute its exact
   `block_if_repeated` command and report `BLOCKED`. The command's phase and
   resume come from the launched scope (`/sdd:run <feature> <N>` for a
   section). Operational recovery uses
   zero implementer rounds and writes zero lifecycle milestones.

   **`FAILED` is not a block yet** when the panel is complete: a complete
   panel's `repair` action opens the fix ladder and supplies the
   model. `block_findings` means the repair budget is exhausted.
   Use the reviewer, file and line, referent, description, and fix direction
   carried by each finding:
   1. **Round 1** — one `Agent` implementer, `model: sonnet`, in the feature's
      worktree, scoped to those findings (file:line, referent, what, fix
      direction), with the same contract as a run implementer: fix only what
      the findings name, verify, no diffs in the report. Commit
      `sdd(<feature>): review fixes — round 1`. Then **re-run the delegated
      review** (the same `sdd_auto_outcome.py run` line): review is report-only
      and the fix must be seen by the panel; `mark-recertified` handles a
      change already at `PR_OPEN`.
   2. **Round 2** — after another complete panel reports actionable findings:
      implementer on `model: opus`, given the
      new findings **and the round-1 implementer's report**; commit
      `… — round 2`; re-run review.
   3. **Findings remain after two repairs** — stop climbing. Read what persists: the same finding
      with the implementer stating it is wrong is a reviewer/implementer
      disagreement; new findings each round in the same area is a rule too
      vague to converge on. Either way it is a `decision` for the human with
      **both** positions written (`block … --type decision`), and the feature
      is BLOCKED. Two rounds is the cap; a third round of edits would only
      cost.
   Before each repair, check for `panel_diagnostic` again. The operational path
   applies immediately on an incomplete or mixed panel and preserves the
   remaining repair budget. For `ERROR` or `DENIED`, apply the recipe table.

   The sub-session marks its own usage and exports to the same per-repository
   sink, so metrics stay attributed (`${CLAUDE_PLUGIN_ROOT}/references/metrics.md`).

   **Fallback, stated in the report**: on `AUTO_OUTCOME: UNAVAILABLE` (no
   `claude` on PATH, or it could not start), do the review inline. If the
   phase still cannot proceed under the same conditions, use
   `sdd_lifecycle.py block` to persist the original startup cause and the
   exact resume command from `next_command`.

   For `recovery` from the launcher, run its exact `recover-review` command
   and pass `--base <BASE>`. The command carries `--binding-digest`, the
   launcher's digest of the attempt binding: the binding file alone is never
   authority. It rechecks the verified receipt and HEAD before
   calling `record-review`, or `mark-recertified` for `PR_OPEN`, and validates
   the suffix. An inline review records the milestones with BASE explicit:
   `sdd_lifecycle.py --root . mark-local-verified <feature>`, then
   `sdd_lifecycle.py --root . mark-ready <feature> --base <BASE>` (or
   `record-review <feature> --base <BASE>`); the base is never asked.
   Pending metrics written before a `PR_OPEN` recertification are
   held out of the tree during it, restored on every exit and committed after
   it by `record-review --metrics-only`. An inline review follows the same lifecycle commands in the
   review skill. On a refusal, preserve the reason and follow the relevant
   review or recertification path before advancing.

   The change's single `STATE.md` then holds `READY_FOR_PR` with BASE, head
   branch, repository, and reviewed implementation SHA. Commit:
   `sdd(<feature>): ready for PR`.
7. **Publish** — follow `${CLAUDE_PLUGIN_ROOT}/skills/ship/SKILL.md`: validate
   the anchored lifecycle suffix, push, open the PR from `sdd/<feature>` to BASE,
   and record the PR evidence with `record-pr`. `record-pr` creates its own
   STATE-only lifecycle commit and never pushes; ship is the sole push owner.
   That skill is the single home for this stretch (shared rule 1);
   auto used to carry its own copy, and two copies of a publishing contract
   drift. Auto's own conversions still apply on top of it: never ask anything,
   and treat every environment limit (no remote, no `gh`, push refused) as a
   **handoff, not a failure** — leave `READY_FOR_PR`, name the exact manual
   action, and continue with the next feature. Never fabricate a URL and never
   stop the run over it.
8. **STOP before archive.** Do not call `/sdd:archive`, update living specs,
   check off the roadmap, consolidate archive metrics, or move the change.
   Those final effects are permitted only once the merge is objectively proven
   — a `MERGED` PR, or the reviewed commit contained in the base branch.
9. **Return to base and continue.** If this feature ran in its own worktree,
    go back to the main worktree — `ExitWorktree` with `action: "keep"` when
    this session entered it through `EnterWorktree`; otherwise (a session
    pinned to the worktree) `EnterWorktree` cannot target the main worktree
    and `ExitWorktree` no-ops, so run what follows as
    `cd <main_worktree> && <command>` per call — and leave the worktree **on
    disk** — the change is not merged yet, so its work must survive. Otherwise
    `git checkout BASE`. Then take the next entry.
    Never archive or remove a worktree here; that is `/sdd:archive`'s job, after
    the merge is proven.

## Resuming a mid-flight feature

`/sdd:auto <feature>` where `sdd/changes/<feature>/` already exists does NOT start over — it resumes from the change's current phase with the same gate substitutes:

- `BLOCKED.md` with a `decision` entry (or one whose type cannot be read: `sdd_lifecycle.py blocked <feature>` lists them) → do not resume: the feature awaits the user's decision. Report it as blocked and take the next roadmap entry; only a run that targeted this single feature ends here. `deferred` and `assumed` entries alone never stop a resume — they travel with the PR.
- Only `proposal.md` → continue at design (the existing proposal counts as approved: the user drove it).
- `proposal.md` + `design.md` → continue at tasks.
- `tasks.md` with unchecked tasks → continue at run.
- All tasks checked, no lifecycle metadata → continue at review.
- `state: READY_FOR_PR` → run the ship skill (push, PR, `record-pr`); do not re-review.
- `state: PR_OPEN` with `HEAD == implementation_sha` (no unanchored commits) →
  report the PR and wait for remote review/merge.
- `state: PR_OPEN` with `HEAD != implementation_sha` (a functional fix landed
  on the open PR without recertification) → delegate to `/sdd:review
  <feature>` in a fresh delegated session; the review skill detects
  `PR_OPEN`, runs the panel over `implementation_sha..HEAD`, and calls
  `mark-recertified` on PASS. Auto itself does not invoke
  `mark-recertified` — auto never certifies.
- `state: MERGED` → point to `/sdd:archive <feature>`; auto does not archive.

Documents already written by the user's manual phases are treated as approved input — never regenerate them. If the change lives on an existing `sdd/<feature>` branch, switch to it instead of branching anew. This enables the hybrid the gates make expensive: the human drives the thinking phases, auto finishes the mechanical ones.

## Handoff: the steps that stay the user's

Auto is expected to run to the end of the run without the user present, so the
things it cannot do alone — pushing without a remote, opening a PR without `gh`,
merging, archiving — are **handoffs, not failures**. None of them may abort the
run or turn into a question. For every one of them:

1. **Leave nothing uncommitted.** Whatever passed its verification is committed
   on `sdd/<feature>` before auto moves on, so the handoff is a branch the user
   can push, not a dirty tree they must reconstruct.
2. **Leave the next action on disk, not in the conversation.** `STATE.md` is the
   record: `READY_FOR_PR` means "`/sdd:ship <feature>`", `PR_OPEN` means "merge
   it", `MERGED` means "`/sdd:archive <feature>`". `/sdd:status` reads exactly
   that, so the handoff survives the session ending (shared rule 1).
3. **Name it in the report** with the exact command, per feature.
4. **Keep going.** A feature awaiting a human step never stops the run: return
   to BASE and take the next roadmap entry.

## The BLOCKED contract

When blocking a feature:

1. Write the entry with the script, never by hand (shared rule 5 — a forked
   phase once left the file at the worktree root):

   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root <feature dir> block <feature> --phase <phase> --type decision --title "<one line>" --why "<what was tried, the exact question(s) or the findings that persisted>" --resume "<exact command>"
   ```

   This entry is the handoff — write it so the user can decide in one read.
   `deferred` and `assumed` entries use the same command with their type; they
   do not block the feature and the pipeline continues past them.
2. Commit whatever is consistent (documents + code that passed its
   verification) on `sdd/<feature>` — never leave uncommitted work.
3. Do **not** annotate the roadmap. `BLOCKED.md` is the record, and
   `/sdd:status` derives `⛔` from it; annotating the entry too would duplicate
   derived state into a shared file, which is what makes parallel runs conflict
   (`docs/adr/0001-roadmap-structure-and-concurrency.md`, D5).
4. Return to base as in pipeline step 9 (leaving any worktree on disk — the
   blocked work lives there) and continue with the next entry, or finish if none.

Unblocking is human: the user answers in BLOCKED.md's terms, deletes the
file, and resumes with the normal phase skills on that branch.

## Final report (always, even if everything blocked)

- Per feature, the `assumed` entries auto took (option, alternatives, D#): the
  human reads them at the PR, and `/sdd:archive` will not close until each is
  acknowledged by deleting it.
- Per feature: **PR open** (link; archive pending merge) /
  **ready for PR** (exact next action) / **awaiting archive** (already merged →
  `/sdd:archive <feature>`) / **blocked** (phase + one-line reason) /
  **claimed by someone else** (remote branch, no local change) / **skipped**
  (with the reason). Never call a PR-open change shipped or archived, and never
  report one of our own in-flight changes as claimed.
- **Where each feature lives**: if it ran in its own worktree, give the path.
  Without it the user cannot pick the work up — it is not in the directory they
  started the run from. Say that the worktrees stay on disk until archive removes
  them, and that `/sdd:status` lists them.
- Always state that living specs and the definitive roadmap tick remain
  pending until merge, and that the next command after merge is
  `/sdd:archive <feature>`.
- A closing **"yours to run"** list: one line per feature with the single
  command the user has to execute (`git push`, `gh pr create …`, merge the PR,
  `/sdd:archive <feature>`, or the BLOCKED.md question to answer). This is the
  whole point of an unattended run — the user comes back to a list of actions,
  not a transcript to reconstruct.
- If the run proceeded without steering docs, say so first: the panel reviewed
  against weak referents, and fixing that is the highest-value change before
  the next run.
- Cost per feature from `sdd/changes/<feature>/metrics.md` if tracking is on.
- Anything the run revealed about steering docs being too vague to enforce —
  that's the user's lever for making the next auto run better.
