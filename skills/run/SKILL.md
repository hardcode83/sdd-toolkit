---
name: run
model: sonnet
description: Implement an SDD change by executing its tasks.md in order, one fresh implementer subagent per section, with the review panel after each section. Use when the user runs /sdd:run after tasks are approved.
---

Read `${CLAUDE_PLUGIN_ROOT}/rules.md` first (shared rules for all SDD phases).

# SDD — Run

You are the **orchestrator** of the implementation, not the implementer. Your
context must stay flat for the whole run: you read the plan, delegate each
section to a fresh subagent, launch the panel on what it produced, and record
verdicts. Diffs, test output and reviewer prose never enter this conversation
in full — that is what made `run` 56% of a real project's spend, at 444k of
context per request (`${CLAUDE_PLUGIN_ROOT}/references/context-budget.md`).

The review panel is the shared logical plan and closed-world gate of
`${CLAUDE_PLUGIN_ROOT}/skills/reviewer-panel/SKILL.md`: build one plan per
section (`build_reviewer_plan`), dispatch it through the runtime's boundary,
and the gate — `scripts/reviewer_panel.py --phase run --section N` — is the
**only writer** of `panel: PASS`: on exit 0 it annotates the section heading
itself with the id of the receipt it leaves in the shared git directory. A
missing, unavailable or malformed reviewer result fails closed and is never
replaced inline; a `panel: PASS` written by hand is an unverified annotation
(`/sdd:doctor` reports it as `SDD032`, `/sdd:review` treats the section as
unreviewed) — three sections of the first dense auto run were annotated that
way after the gate never ran (ADR 0008).

Arguments: the feature name (if omitted and exactly one non-archived change
exists in `sdd/changes/`, use it), plus an optional scope/mode (addresses
refer to the numbering in the change's `tasks.md`):

- default — run ALL remaining tasks, section by section, with the review panel after each section.
- `next [N]` — run only the next N unchecked tasks (default 1), then stop for review.
- `<section>` (e.g. `2`) — run only that section's pending tasks; panel at its close.
- `<task>` (e.g. `2.3`) — run only that task (and its subtasks). The panel fires when a section *completes*, so a lone task triggers it only if it was the section's last unchecked one.
- `solo` — skip the review panel entirely (cheap mode for scaffolding-heavy changes). Combinable with a scope: `2 solo`. Never records a panel PASS.
- `tournament <task>` — parallel generation for ONE hard task. Follow `${CLAUDE_PLUGIN_ROOT}/skills/tournament/SKILL.md` for that task (it is also `/sdd:tournament <feature> <task>`); the rest of the change runs normally. Never the default.

**Out-of-order guard**: `tasks.md` is ordered so the system stays working after each section. If the requested scope would leave *earlier* unchecked tasks behind (e.g. `3.2` while section 1 has pending tasks), say so and get the user's confirmation before proceeding — the order exists for a reason, but the user may know better (e.g. a task parked on purpose).

## Steps

1. **Provider preflight (hard stop).** Before the first `Agent` launch, run:
   ```bash
   python3 "${CLAUDE_PLUGIN_ROOT}/scripts/provider_profile.py" check --aliases sonnet,opus
   ```
   This phase launches agents on the `sonnet` and `opus` aliases; on a provider gateway (`ANTHROPIC_BASE_URL` set), each alias needs its `ANTHROPIC_DEFAULT_<ALIAS>_MODEL` mapping. On exit 1, **stop the phase** and report the exact missing variable names it prints to stderr (variable names only, never values) — set them and re-run; never launch an agent on an unmapped alias. Exit 2 is a usage error: report it as a toolkit bug, not a provider gap. With `ANTHROPIC_BASE_URL` unset the check exits 0 silently and nothing changes. **Runtime scope: Claude Code only.** The step exists because Claude Code resolves the `sonnet`/`opus` aliases through `ANTHROPIC_DEFAULT_<ALIAS>_MODEL`; under Codex, skip it — Codex runs on the model its own configuration names and never consumes `ANTHROPIC_*` variables (`docs/codex.md`, "Configuration surface"), so a set `ANTHROPIC_BASE_URL` would stop the phase demanding variables Codex cannot use.
   **Load context.** Read `sdd/project.md` and the change's `proposal.md`, `design.md` (if any), and `tasks.md` — including its `## Implementation Notes` section if present. If `tasks.md` doesn't exist, stop and point to `/sdd:tasks`. Mark the phase for usage attribution: `bash "${CLAUDE_PLUGIN_ROOT}/scripts/usage-mark.sh" <feature> run` (run it unconditionally — the script itself no-ops when tracking is off; NEVER skip it based on your own assessment of whether metrics are enabled).
   - **Worktree, then the branch guard** (shared rule 10 — this is the phase that writes code, so it matters most here):
     1. `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_session.py" --root . resolve <feature>` — if it prints a path that is not the current directory, enter it with `EnterWorktree` (`path`). Nothing printed → run `… check --feature <feature>` and obey its last line, per `${CLAUDE_PLUGIN_ROOT}/references/isolation.md`. One exception, and it is important: if that line says `ISOLATE` only because the project declares `isolation: always`, the feature should already have had a worktree since `/sdd:new` — it started before the policy, or the user declined. **Say that, and do not move work retroactively**: creating a worktree now while this clone holds the change's uncommitted files is the branch-drift failure rule 10 exists to prevent. Isolate only if the tree is clean, and otherwise finish the change where it lives.
     2. **Before the first edit**, verify `git branch --show-current` is `sdd/<feature>` (or the branch `STATE.md` records). If it is not, **STOP** and report it — do not "fix" it with a checkout, which can drag another session's uncommitted files onto this branch. This guard exists because `mark-ready` records `head_branch` and `implementation_sha` as the merge gate's evidence: writing code from the wrong branch does not just conflict, it makes that evidence false.
   - **Steering**: if `sdd/steering/` exists, read each doc's frontmatter and note which docs apply to `run` and to the files this change touches (`${CLAUDE_PLUGIN_ROOT}/references/steering.md`). You will quote the rules that bind each section into that section's implementer and reviewer prompts; you do not need every doc in full yourself.
2. **Delegate each section to a fresh implementer.** For every section in scope with unchecked tasks, in order, launch **one** `Agent` (general-purpose) and wait for it. **The `Verification` section is never delegated**: the coordinator is its single owner (step 6), so tell no implementer to run the project's global suite — each implementer verifies only what its own tasks touch. The implementer starts with an empty context, so the prompt must be complete:
   - the feature, the worktree path (absolute — `cd` does not persist in a subagent, so every command it runs is `cd <path> && …`), and the branch it must be on (rule 10's guard, verified before its first edit);
   - the section's tasks **verbatim** from `tasks.md`, with the requirement IDs they cite **and the EARS text of those R#**, the design decisions (D#) that apply **quoted**, the steering rules that bind these files **quoted**, the exact test/lint commands from `project.md`, and the current `## Implementation Notes`;
   - the contract: implement the tasks strictly in order; verify each one (run the relevant tests — do not wait for the last section to find breakage) and only then mark it `[x]` in `tasks.md`; never check off unverified work; implement only what the tasks describe; append to `## Implementation Notes` in `tasks.md` (create the section if missing) the decisions, names and gotchas the next section needs — one bullet each, no prose; on a design or requirement conflict, or on a blocker (failing environment, missing credentials, ambiguous requirement), **stop and report it** instead of guessing around it;
   - the return format: a report of at most ~30 lines — tasks completed (numbers), files created/modified (paths), commands run with pass/fail counts, notes appended, and any `CONFLICT`/`BLOCKER` with its cause. **No diffs, no logs.**

   **Model — always explicit, always an alias.** Every `Agent` call carries `model:` (`${CLAUDE_PLUGIN_ROOT}/references/models.md`): `sonnet` for a section by default; `opus` for a section whose heading carries `<!-- hard -->` — set by `/sdd:tasks` or by the user for algorithms, state machines, tricky concurrency. A call without `model` inherits the session model, so in an Opus session every implementer and every fix round would silently run on Opus (measured on the first real auto run, whose calls carried none). Aliases, never model IDs: the environment maps `haiku`/`sonnet`/`opus`/`fable` to the provider's models (MiniMax, a gateway, Codex — see the reference), and a model ID written here would break that. Never escalate on your own initiative; a section that turns out harder than planned is a note for the user at the gate, not a silent model change.

   **`<!-- manual -->` tasks** (a browser pass, a console step, an external system) are not the implementer's: leave them unchecked and untouched, tell the implementer so, and handle them in step 6.

   **Trust the disk, not the report** (shared rule 11): after the implementer returns, read the section in `tasks.md` to confirm which boxes are checked, and `git status --porcelain` / `git diff --stat` for the file list. If the implementer stopped on a `CONFLICT`, go to step 4; on a `BLOCKER`, step 5. If it checked tasks it reports as unverified, uncheck them and say so.

   **Runtime without subagents** (Codex today, or a session where `Agent` is unavailable): implement the section yourself, with exactly the contract above as your checklist — same order, same verification before `[x]`, same notes. The delegation is a cost optimisation; the contract is the phase.
3. **Review panel — after each completed section.** When the last task of a numbered section is checked and the section touched production code (skip it for pure scaffolding/docs/config sections, and in `solo` mode), launch the review panel **in parallel and in the foreground** (one message, one `Agent` call per reviewer, every result back in this same turn):
   - **Core reviewers (always)**: types `sdd-architect`, `sdd-security`, `sdd-qa`.
   - **Project reviewers (additive)**: every agent the project defines at `.claude/agents/sdd-review-*.md` (agent type = the file's `name`; discover with a glob before launching), filtered by the shared plan: a reviewer whose `phases`/`applies_to` definitively exclude this section's files is recorded as skipped; one without that metadata runs on every section (`/sdd:doctor` reports those as `SDD028`).

   **One message, every reviewer in it.** All the `Agent` calls go in a *single*
   assistant message — one tool call each, sent together. One call per message
   costs 2N round-trips of this context instead of 2, and lets each reviewer's
   prompt be written after reading the previous reviewer's findings, which is
   exactly the independence the panel exists to buy. In the first measured corpus
   **481 of 481** panel launches were sequential — treat a lone `Agent` call in a
   message as the bug it is.

   **Foreground means each `Agent` call is answered in this turn: never end the turn
   to "wait for the reviewers".** In an interactive session a late
   notification may still land; in a fork or a headless session (`/sdd:auto`
   runs this phase under `claude -p`) it never does, and the rule is written for
   the worst case. The tell: a tool result that is a task id or
   "running in background" instead of the report — the harness backgrounded that reviewer
   (measured: it does so for calls made from inside a fork even when you asked
   for the foreground). Do not end the turn and do not reconstruct anything: run
   the gate below with `--wait`, which blocks until every report has landed;
   relaunch it in the same turn only if the gate reports that reviewer failed.
   Measured twice on one day (2026-09-21): a run panel that ended its turn with
   `sdd-qa` still pending, and a review fork that dropped its payloads twice in
   a row.

   **Give each reviewer its referents inline, don't send it hunting.** You hold
   the plan; the reviewers do not, and left to rediscover it they averaged 60
   tool-call turns each. Every panel prompt carries: the feature name, the exact
   `scope_id` and file list (the implementer's), the requirement IDs (R#) in scope
   **with their EARS text**, the design decisions (D#) that apply **quoted**, the
   steering rules that bind this scope **quoted**, and the exact diff range. The
   agent files tell them to read these; a prompt that already carries them turns
   reading into verifying. The exact `scope_id` in the prompt is also what the
   gate checks to know the reviewer was launched for this section, and every
   prompt ends with the output contract (a project reviewer's file may not carry
   it): "your final message is one JSON object with `reviewer_id`, `scope_id`,
   `lens`, `verdict`, `findings`, `evidence`, `status` — nothing else".

   A headless section attempt uses `--plan`'s returned `scope` for
   collection and copies its `prompt_scope` line verbatim into each reviewer
   prompt. The launcher binds this scope to the requested section and the
   committed Git range.

   **Ask the gate for the plan before launching, then let it collect the
   verdicts.** Never read the gate's source to learn its shapes (the first dense
   auto run spent turns grepping it). The sequence is three steps, each gate call
   a **single static command** — the literal path, no `G=…;` variable, no
   heredoc, no file under `/tmp`, so a narrow permission rule matches it:

   ```bash
   python3 ${CLAUDE_PLUGIN_ROOT}/scripts/reviewer_panel.py --root . --phase run --feature <feature> --section <N> --scope '{"feature":"<feature>","scope_id":"run:<feature>:<N>","files":[<the section's files>]}' --plan   # add --carry when a previous partial panel of this section exists: launch only the slots in `launch`, each with its `prompt` verbatim (and its `model`), collect with --carry --plan-id <plan_id> (the command printed by --plan already has it)
   # → launch one Agent per entry of `launch`, all in ONE message; each result prints `agentId: <id>`
   python3 ${CLAUDE_PLUGIN_ROOT}/scripts/reviewer_panel.py --root . --phase run --feature <feature> --section <N> --scope '<same scope>' --collect --invocations '{"sdd-architect":"<its agentId>","sdd-security":"<its agentId>","sdd-qa":"<its agentId>", …}' --wait 540
   ```

   **You never write a verdict.** `--invocations` maps each planned reviewer to
   the `agentId` its `Agent` call's result printed — ids, nothing else. The gate
   reads Claude Code's own record of each call: the agent type the harness
   launched is the trusted identity (a reviewer cannot swap slots by mislabeling
   its JSON), and the verdict is the JSON object the reviewer delivered. Give the
   Bash call a 600000 ms timeout to match `--wait 540`. **Forbidden**, because it
   is a fabricated CI pass whatever its intent — and auto mode's classifier
   refuses it as one (`[CI Bypass]`, `[Self-Approval]`: 28 refusals measured,
   ADR 0009): typing `"verdict"` JSON into any command, writing envelopes to a
   file, a heredoc or a `python3 -c`, or reading a reviewer's transcript or
   `tool-results` to rebuild its answer. `--results` survives only as a legacy
   path for harnesses that hand the gate the reviewers' JSON themselves; inside
   Claude Code it is never the way. A reviewer the gate cannot collect — no
   report, prose instead of JSON, an error, an ambiguous id — comes back
   `unavailable` with the reason and the gate fails closed; the fix is to
   relaunch that reviewer, never to describe its verdict to the gate.
   `planned_reviewer_id`, in the legacy shape, is the same trusted identity
   `--collect` reads from the harness: never a `reviewer_id` taken from the
   reviewer's JSON. The gate's exit code is the verdict; on 0 it has already
   annotated the heading. Read the findings from the gate's output; never ask a
   reviewer to explain itself in prose.
   - **Referent filter**: a finding without its referent (R#, design decision D#, or a quoted steering rule) is discarded — the agents are instructed this way, enforce it when synthesizing.
   - **Read `panel_diagnostic` before opening the fix ladder.** On gate `FAIL`,
     a `panel_incomplete` diagnostic names the slots that were not collected and
     their causes. Keep every valid finding the gate returned. Recover the
     pending slots first: relaunch only those reviewers and re-run the gate.
     Start a fix round only from a complete panel's findings. If the same
     operational cause persists after one comparable retry, record it with
     `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . block <feature> --phase run --type decision --title "Panel collection incomplete" --why "<slot causes>" --resume "/sdd:run <feature> <N>"`
     and stop with `BLOCKED`. An operational failure consumes no fix round and
     starts no implementer.
   - **Fix rounds are delegated too, and they climb a ladder.** Give the accepted findings (file:line, referent, what, fix direction) to a fresh implementer with the same contract as step 2, scoped to those findings; then re-run **only the reviewer(s) whose findings were fixed**, scoped to the fix.
     - **Round 1**: implementer on `model: sonnet` (the section's tier).
     - **Round 2**: implementer on `model: opus`, given the findings **and the round-1 implementer's report** — what it changed and, if it disagreed, why. The stronger model is bought for the case where the first fix missed the point, not for typing faster.
     - **After round 2, read what persists before doing anything.** *Persistence* (the same finding, same referent, same location, with the implementer stating the finding is wrong) is a disagreement between reviewer and implementer: stop and present **both** positions to the user — the finding with its referent quoted, the implementer's reasoning, the diff — as a `decision` (shared rule 5). *Churn* (the reviewer raises new findings each round in the same area) is a steering rule or a D# too vague to converge on: stop, name the pattern and the rule, and hand it to the user as a `decision` too. Two rounds is the cap in both cases; a third round of edits fixes neither.
     - The panel gate is unchanged: a reviewer's `FAIL` is a `FAIL`, whatever the severity of what remains. Accepting residual findings as debt is the user's call at the gate, never the orchestrator's (`docs/adr/0006-decisions-three-levels.md`, D4).
   - A `DESIGN-CONFLICT` finding from the architect is not a code fix — it goes through the deviation rule (step 4).
   - If a reviewer cannot be resolved, spawned, waited on, or collected, record an explicit unavailable result. The shared reviewer-panel gate fails closed; do not substitute an inline reviewer for a missing mandatory or applicable reviewer.
   - **A reviewer cut by its turn limit is relaunched alone** — a new `Agent` call, not a `SendMessage` to the old one (a resumed reviewer hands back twice and the gate refuses the ambiguity) — with the same prompt plus "resume from what you already established", never the whole panel. Re-run the gate with the new `agentId` in that reviewer's slot and the others unchanged.
   - **Tests run in the foreground, with a time budget, and never as something to "wait for".** Implementers and reviewers run the project's test commands as ordinary foreground calls with an explicit timeout (`--timeout`/`timeout` of the runner, or the Bash call's own), scoped to what the section touches; the full suite runs once, by the coordinator, through `sdd_run_verification.py` (step 6). On a host under contention (the run above: six stacks on one Docker VM, a QA pass of 80 minutes, two implementers of one section ending their turn to "wait for the background pytest") the rule is: shrink the scope to the change's own tests, record `command · sha · result` in `## Implementation Notes`, and move on. Ending a turn to wait for a background test is how a subagent ends for good.
   - **The verdict is persisted by the gate, not by you.** On PASS, `reviewer_panel.py --section N` writes `<!-- panel: PASS <date> receipt:<id> -->` on the section heading (keeping `<!-- hard -->`) and the receipt next to the feature's in `<git common dir>/sdd/receipts/`. Never write that marker yourself. A section you skip on purpose — pure scaffolding, docs or config — gets `<!-- panel: skipped — <reason> -->` written by you, so the skip is a decision on record and not an omission. **No section N+1 starts while section N's heading carries neither marker**: an unannotated completed section is a panel that did not happen (the first dense auto run skipped section 1's panel with "84 tests passing" as the whole justification).
4. **On deviation:** if implementation reveals the design or a requirement is wrong, STOP. Explain the conflict, agree the fix with the user, update `proposal.md`/`design.md`/`tasks.md` to match reality, then continue. Never silently diverge from the spec — the documents must stay true.
5. **On blockers** (failing environment, missing credentials, ambiguous requirement): stop and ask rather than guessing around it. Whatever remains unresolved when the turn ends — including a panel that couldn't run or complete (usage limits, unavailable agents) — goes to `BLOCKED.md` per shared rule 5 through `sdd_lifecycle.py block` (never by hand), with the exact resume command (an interrupted section panel is best resumed as `/sdd:review <feature>`, which covers everything at feature scale). Type it honestly: a question for the user is a `decision`; an interrupted panel or a task the environment prevents is `deferred`.
6. **Finish.** When every task that is not `<!-- manual -->` is checked, run the Verification section **once, yourself, through the single executor** — `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_run_verification.py" --root . --feature <feature> --all` for a full run (`--section N` / `--task N.M` when the user explicitly selected Verification; a partial selection of a functional section or task runs no global command). It executes each literal `project.md` command once, in the foreground, under a timeout, ticks only the tasks whose commands passed, and leaves `command · sha · tree digest · result` evidence under the git common dir; read that JSON, never re-run the suite (a failure, timeout or `CHANGED` result is reported honestly and left unchecked; `<!-- manual -->` tasks stay yours to record), then run `bash "${CLAUDE_PLUGIN_ROOT}/scripts/usage-phase.sh" <feature> run` (run it unconditionally — the script itself no-ops when tracking is off; NEVER skip it based on your own assessment of whether metrics are enabled). For each `<!-- manual -->` task still open, record it — `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/sdd_lifecycle.py" --root . block <feature> --phase run --type deferred --title "<task>" --why "<why it cannot be done from here>" --resume "/sdd:run <feature> <N.M>" --task <N.M>` — so `mark-local-verified` lets it travel with the PR (the archive will still require it done); the user does it at the PR. Suggest `/sdd:review <feature>` to establish local approval and `READY_FOR_PR`; never suggest archive before PR merge. Review runs forked (shared rule 11), so it will not inherit this context — but the conversation that calls it keeps paying for whatever accumulated here, on every later turn. **Recommend `/clear` first** when the user is going to keep working in this session.

Scope discipline: implement only what tasks describe. If an implementer or you spot valuable extra work, note it as a candidate for a future change instead of doing it.
