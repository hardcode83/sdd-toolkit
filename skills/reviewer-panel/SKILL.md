---
name: reviewer-panel
description: Shared logical reviewer planning, Claude compatibility dispatch, native Codex panel dispatch, and fail-closed result validation.
---

# SDD reviewer panel

The panel has one logical source of truth: `reviewer_plan.py` and the three
definitions in `reviewers/`. Build one `ReviewerPlan` before choosing a
runtime. The mandatory core is always `sdd-architect`, `sdd-security`, and
`sdd-qa`; project `.claude/agents/sdd-review-*.md` files are additive.

## Dispatch contract

`build_reviewer_plan(root, phase, scope)` is the only selector. `MATCH` and
`UNKNOWN` project reviewers run; only definitive `NO MATCH` may be recorded as
`skipped`. Core reviewers never go through applicability filtering. Every
request carries the feature, exact `scope_id`, scope, lens, criteria,
requirements/design/tasks referents, and the read-only boundary.

`dispatch_claude_panel()` is the compatibility boundary. Launch every planned
item in one parallel assistant message using the existing Claude agent names,
**in the foreground** — never as background agents — wait for every response
in the same turn, and normalize exactly one result per planned item. Inside a
forked phase ending the turn ends the phase (shared rule 11), so a panel
launched in the background is a panel whose results nobody collects.
MiniMax-through-Claude uses this same boundary. An unavailable or malformed
response is synthesized as an explicit unavailable result and cannot pass.
The same trusted-binding rule as the Codex boundary applies here too: a
result's identity is `planned_reviewer_id` — which `Agent` call (subagent
type) produced it — never the `reviewer_id` the reviewer's own JSON declares.
`scripts/reviewer_panel.py --collect` enforces this at the shell boundary
without the orchestrator ever writing a verdict: given
`--invocations '{"<planned reviewer id>":"<agentId of its Agent call>"}'`, it
reads Claude Code's record of each call (`subagents/agent-<id>.meta.json`, the
parent transcript's `Agent` tool_use and tool_result, the reviewer's
`SubagentHandback`), requires the launched type to be the planned reviewer
(`<id>` or `sdd:<id>`) and the prompt to carry the exact `scope_id`, and
extracts the single JSON result object of the delivered report. A record that
is missing, duplicated, contradictory, still running (`--wait S` polls), an
error or interruption, or a report without exactly one contract object is an
`unavailable` result (ADR 0009). The legacy `--results` envelope list applies
the same rule to harnesses that hand the gate the JSON themselves; inside
Claude Code it is never used, because an orchestrator typing a PASS verdict
is indistinguishable from one fabricating it. Two reviewers self-reporting the
same or swapped identity must fail closed, attributed per reviewer, not merge
into one another's slot.

`build_codex_handoff()` is the native boundary. It emits one request per
planned item and the exact capability contract for the top-level Codex
harness. The harness must spawn all requests in one parallel batch, bind each
returned handle to its planned reviewer identity, wait on every handle, and
return exactly one raw structured response per handle. The plugin then calls
`validate_codex_handoff()`; it never owns native spawning, waiting, or
collection. Self-reported identity never overrides the trusted binding, and
capability or worktree mutation failures are unavailable results.
Do not use `.codex/agents`, `~/.codex/agents`, copied prompts, symlinks, or
project Codex configuration.

`scripts/reviewer_panel.py --plan` prints the planned reviewers and the exact
`--collect` command for a scope, so no caller reads the gate's source to learn
its shapes; its legacy `example_results` carries a placeholder verdict the gate
refuses, never a ready-made `PASS`. With `--phase run --section N` the gate writes the section's receipt
(`<feature>-run-<N>.json`) and, on PASS, the `panel: PASS … receipt:<id>` marker
on the section heading — it is the only writer of that marker (ADR 0008).
`scripts/reviewer_panel.py` persists every feature-scale evaluation (`review`,
`auto`) as a **receipt** in `<git common dir>/sdd/receipts/<feature>.json`:
gate, HEAD, one row per reviewer with its verdict and, for a PASS, the payload.
`mark-local-verified` and `mark-recertified` refuse without a PASS receipt at
HEAD; `--carry` reuses the recorded PASS verdicts for reviewers not relaunched
when only non-code changed since the receipt (ADR 0007). A section's receipt
(`<feature>-run-<N>.json`) also records per PASS slot an input identity and its
native provenance: `--plan --carry` lists the exactly-reusable slots under
`carried` and `launch` holds only the pending ones; `--collect --carry` applies
the same predicate, re-authenticates each carried PASS against the runtime's
records and still requires every planned reviewer's valid result. A pending FAIL
keeps the panel failing; a receipt without identity, a changed tree, HEAD, scope
or definition, or a missing session carries nothing.

Interactive `--plan` also writes the **pre-launch record** (`<git common
dir>/sdd/plans/<plan_id>.json`: per-slot input identity and canonical-prompt
digest) and prints `plan_id`, the risk profile and, per slot in `launch`, the
canonical `prompt` to pass **verbatim** to its Agent call, plus the advised
`model` and `budget` (turns, tokens, seconds). Collect with `--plan-id <plan_id>`
(`--carry` requires it): the gate compares each authenticated Agent call with
that prompt and refuses the whole collection if the inputs changed since the
plan (a PASS earned on tree A never certifies tree B). A collection without
`--plan-id` still gates as before but records no identity, so nothing carries
from it. Deterministic work runs before any inference: a failing `preflight`
(unresolvable reviewer, unsafe scope, missing referent) returns an empty
`launch` and exit 1. The prompt hands each lens only the referents it needs
(digests, not bodies); the mandatory core reviewers always run. Budgets are
effective: a reviewer whose measured turns, tokens or time exceed its budget is
an unavailable slot, never a PASS. `--collect` prints `metrics` (measured
consumption, duplicate findings merged with `also_reported_by`, unique findings
per 100k tokens) and stores them per reviewer row in the receipt.

The executable lifecycle boundary is `execute_lifecycle_panel()` (with the
thin `run_panel()`, `review_panel()`, and `auto_panel()` entry points). Each
entry point builds the plan, invokes the selected adapter, re-evaluates the
returned results through the shared gate, and returns a non-passing result on
any malformed adapter output. Lifecycle skills must call this boundary before
section PASS annotation or certification; this module itself never writes
`STATE.md`.

For shell lifecycle entry points, `scripts/reviewer_panel.py` is the same
closed-world gate: pass the exact phase scope and the invocation ids
(`--collect`), or a harness's collected transport JSON (`--results`);
continue to annotation/certification only on exit 0. A non-zero exit is a
visible fail-closed result.

## Result gate

Use `normalize_reviewer_result()` and `evaluate_panel_gate()` before annotating
`tasks.md` or invoking any lifecycle certification command. A PASS requires a
valid mandatory-core registry, one complete in-scope PASS for every required
plan item, and only definitive NO MATCH skips. Missing, duplicate, unknown,
spoofed, mismatched, timed-out, interrupted, malformed, out-of-scope, or
unavailable results fail closed. This module never writes `STATE.md`.
