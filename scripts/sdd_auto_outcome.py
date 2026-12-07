#!/usr/bin/env python3
"""Headless delegation for `/sdd:auto`: one recipe, one way to read what came back.

`/sdd:auto` runs the phases it delegates in a fresh `claude -p` session so the
orchestrating conversation never inherits their context (shared rule 11). Until
v0.46 the skill spelled that command out in prose, with `--permission-mode
acceptEdits` — and every real run died in under two minutes on a permission
prompt for `python3 …/sdd_roadmap.py`, because `acceptEdits` approves file
edits, not shell commands. Measured on Claude Code 2.1.261 (ADR 0005):

  * `acceptEdits` and `dontAsk` deny any Bash that is not in an allow rule;
  * `--permission-mode auto` with **Haiku** silently starts in `default` and
    denies everything; with Sonnet or Opus it starts in `auto` and the
    classifier approves the toolkit's scripts, git and the project's tests;
  * `--permission-prompts none` removes `AskUserQuestion` from the session and
    denies, without waiting, anything that would have prompted;
  * `--json-schema` returns a validated `structured_output` object.

This module is the single home for that recipe (`run`), for the outcome object a
delegated phase must end with (`schema`), and for turning the JSON `claude -p`
prints into one verdict the skill can act on (`read`). The verdict is the LAST
line of stdout, `AUTO_OUTCOME: <kind>`, so a caller obeys the last line the way
it already does with `sdd_session.py check`:

  PASS         the phase finished and reports success; confirm it on disk
  BLOCKED      the phase wrote BLOCKED.md and stopped — adopt it, move on
  FAILED       the phase reports a failed verdict — block the feature
  DENIED       permission denials: nothing to decide, a rule is missing —
               `deferred` entry with the exact command(s), never retry blind
  ERROR        the session ended abnormally (API error, budget, max turns) —
               retry once, then `deferred`
  INCOMPLETE   the session ended but produced no outcome object — treat as
               FAILED unless evidence verifies the current attempt
  UNAVAILABLE  no `claude` on PATH or it could not start — run the phase
               inline and say so in the report (never abort the run)

Evidence still lives on disk: `STATE.md`, `BLOCKED.md` and the checkboxes in
`tasks.md` are the facts; the outcome object is the sub-session's summary of
them, and the skill re-reads the disk before believing a PASS.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4
from typing import Any

import panel_collect
import provider_profile
import sdd_lifecycle
import sdd_session
from reviewer_panel import (
    ATTEMPT_DIGEST_ENV, SECTION_HEADING_RE, bind_attempt, binding_digest, reviewer_plan, section_annotation,
    verified_attempt_panel,
)

OUTCOMES = ("PASS", "BLOCKED", "FAILED")
KINDS = ("PASS", "BLOCKED", "FAILED", "DENIED", "ERROR", "INCOMPLETE", "UNAVAILABLE")

# Auto mode is not available for Haiku: the session falls back to Manual without
# a warning and, headless, denies every command. Measured, not assumed.
FORBIDDEN_SESSION_MODELS = ("haiku",)
DEFAULT_MODEL = "sonnet"

PROVIDER_QUOTA = re.compile(
    r"usage_limit_reached|hit your (?:weekly |daily |\d+[- ]hour )?limit|rate.limit|"
    r"out of (?:credits|quota)|credit balance",
    re.IGNORECASE,
)

DELEGATED_ENV = "SDD_AUTO_DELEGATED"
AUTO_ENV = "SDD_AUTO"
# Identifies a whole-feature `/sdd:auto` attempt in the BLOCKED entries it writes.
# Kept apart from SDD_AUTO_ATTEMPT, which binds a panel and its lifecycle writes.
FEATURE_ATTEMPT_ENV = "SDD_AUTO_FEATURE_ATTEMPT"

AUTO_SYSTEM_PROMPT = (
    "This session was launched by /sdd:auto and runs unattended. Apply the gate "
    "conversions of the auto skill: never ask anything (there is nobody to "
    "answer), treat an existing proposal/design/tasks document as approved input, "
    "persist every pending item in BLOCKED.md per shared rule 5, and finish your "
    "final message with the outcome object the caller requested (outcome, "
    "next_command, decisions, summary, and the gate's findings and panel_diagnostic when present)."
)

PHASE_OUTCOME_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["outcome", "next_command", "decisions", "summary"],
    "properties": {
        "outcome": {
            "type": "string",
            "enum": list(OUTCOMES),
            "description": (
                "PASS: the phase completed and its evidence is on disk. BLOCKED: "
                "a BLOCKED.md entry was written and the phase stopped. FAILED: "
                "the phase ran and its verdict is negative."
            ),
        },
        "next_command": {
            "type": "string",
            "description": "The exact command the caller should run next, or an empty string.",
        },
        "decisions": {
            "type": "array",
            "description": "Questions a human must answer; one per BLOCKED.md `decision` entry.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["question", "options", "recommendation"],
                "properties": {
                    "question": {"type": "string"},
                    "options": {"type": "array", "items": {"type": "string"}},
                    "recommendation": {"type": "string"},
                },
            },
        },
        "summary": {
            "type": "string",
            "description": "At most ~10 lines for the human; no diffs, no logs.",
        },
        "panel_diagnostic": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["class", "slots"],
            "properties": {
                "class": {"type": "string", "enum": [reviewer_plan.PANEL_INCOMPLETE]},
                "slots": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["reviewer_id", "reason"],
                        "properties": {"reviewer_id": {"type": "string"}, "reason": {"type": "string"}},
                    },
                },
                "reason": {"type": "string"},
            },
        },
        "findings": {
            "type": "array",
            "description": (
                "On a FAILED review: the panel's surviving findings, one per item, so the "
                "caller can run the fix ladder without re-reading any prose."
            ),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["reviewer", "severity", "file", "referent", "what", "fix"],
                "properties": {
                    "reviewer": {"type": "string"},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "file": {"type": "string", "description": "file:line when known"},
                    "referent": {"type": "string", "description": "R#, D# or the quoted steering rule"},
                    "what": {"type": "string"},
                    "fix": {"type": "string", "description": "fix direction, one sentence"},
                },
            },
        },
    },
}


class RecipeError(Exception):
    """A recipe that would launch a session known not to work."""


def build_command(
    prompt: str,
    *,
    model: str = DEFAULT_MODEL,
    effort: str | None = None,
    max_budget_usd: float | None = None,
    max_turns: int | None = None,
    fallback_model: str | None = None,
    executable: str = "claude",
) -> list[str]:
    """The headless recipe, as an argv list (no shell quoting to get wrong)."""
    if not prompt.strip():
        raise RecipeError("the prompt is empty")
    for forbidden in FORBIDDEN_SESSION_MODELS:
        if forbidden in model.lower():
            raise RecipeError(
                f"{model!r} cannot be the session model of a headless auto run: "
                "auto permission mode is unavailable for it, the session silently "
                "starts in Manual and every command is denied. Use sonnet or opus."
            )
    command = [
        executable,
        "-p",
        prompt,
        "--permission-mode",
        "auto",
        "--permission-prompts",
        "none",
        "--model",
        model,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(PHASE_OUTCOME_SCHEMA, separators=(",", ":")),
        "--append-system-prompt",
        AUTO_SYSTEM_PROMPT,
    ]
    if effort:
        command += ["--effort", effort]
    if max_budget_usd is not None:
        command += ["--max-budget-usd", f"{max_budget_usd:g}"]
    if max_turns is not None:
        command += ["--max-turns", str(max_turns)]
    if fallback_model:
        command += ["--fallback-model", fallback_model]
    return command


def provider_warnings(model: str, env: dict[str, str] | None = None) -> list[str]:
    """The toolkit names models by alias so the environment can remap them.

    Behind `ANTHROPIC_BASE_URL` (MiniMax, a gateway, Bedrock) an alias resolves
    to whatever `ANTHROPIC_DEFAULT_<ALIAS>_MODEL` says; unset, it resolves to the
    Anthropic model ID, which the provider will not serve. Say so before the
    session fails on its first request (`references/models.md`).

    One shared check lives in `provider_profile.py` (the Claude Code profile
    source); this is the thin wrapper the recipe and the tests call, passing
    the single session model as the alias list (D3). `provider_profile` is
    imported at module top: if the import ever breaks, this module must fail
    loudly at import time, not fall back to a silent duplicate of the check.
    """
    return provider_profile.alias_warnings([model], env)


def delegated_environment(base: dict[str, str] | None = None) -> dict[str, str]:
    """The environment a delegated session runs with.

    `SDD_AUTO_DELEGATED` is what stops a delegated run from delegating again;
    `SDD_AUTO` is what lets any phase skill know it runs unattended even though
    it was started as `/sdd:<phase>` and not as `/sdd:auto`.
    """
    env = dict(os.environ if base is None else base)
    env[DELEGATED_ENV] = "1"
    env[AUTO_ENV] = "1"
    return env


def classify(result: Any) -> dict[str, Any]:
    """Turn the JSON `claude -p --output-format json` prints into one verdict."""
    verdict: dict[str, Any] = {
        "kind": "INCOMPLETE",
        "outcome": None,
        "next_command": "",
        "decisions": [],
        "summary": "",
        "findings": [],
        "panel_diagnostic": None,
        "denied_commands": [],
        "session_id": None,
        "cost_usd": None,
        "num_turns": None,
        "reason": "",
    }
    if not isinstance(result, dict):
        verdict["reason"] = "the session printed no JSON result"
        return verdict

    verdict["session_id"] = result.get("session_id")
    verdict["cost_usd"] = result.get("total_cost_usd")
    verdict["num_turns"] = result.get("num_turns")

    denials = result.get("permission_denials") or []
    denied: list[str] = []
    for denial in denials:
        if not isinstance(denial, dict):
            continue
        tool = denial.get("tool_name") or "?"
        tool_input = denial.get("tool_input") or {}
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        denied.append(f"{tool}: {command}" if command else f"{tool}: {json.dumps(tool_input, sort_keys=True)}")
    verdict["denied_commands"] = denied

    structured = result.get("structured_output")
    if isinstance(structured, dict) and structured.get("outcome") in OUTCOMES:
        verdict["outcome"] = structured["outcome"]
        verdict["next_command"] = str(structured.get("next_command") or "")
        decisions = structured.get("decisions")
        verdict["decisions"] = decisions if isinstance(decisions, list) else []
        verdict["summary"] = str(structured.get("summary") or "")
        findings = structured.get("findings")
        if isinstance(findings, list):
            verdict["findings"] = [valid for f in findings
                                   if (valid := reviewer_plan.actionable_finding(f)) is not None]
        diagnostic = structured.get("panel_diagnostic")
        if isinstance(diagnostic, dict):
            slots = diagnostic.get("slots")
            slots = [slot for slot in slots if isinstance(slot, dict)
                     and isinstance(slot.get("reviewer_id"), str)
                     and isinstance(slot.get("reason"), str)] if isinstance(slots, list) else []
            verdict["panel_diagnostic"] = {"class": reviewer_plan.PANEL_INCOMPLETE, "slots": slots}
            if isinstance(diagnostic.get("reason"), str):
                verdict["panel_diagnostic"]["reason"] = diagnostic["reason"]

    # Denials come first: a phase that was refused a command and still reports
    # PASS is describing work it could not have verified.
    if denied:
        verdict["kind"] = "DENIED"
        verdict["reason"] = (
            f"{len(denied)} permission denial(s): the session has no approval "
            "surface, so this is a missing allow rule, not a decision"
        )
        return verdict

    terminal = result.get("terminal_reason")
    subtype = result.get("subtype")
    detail = result.get("result")
    if (result.get("is_error") or terminal not in (None, "completed")
            or isinstance(subtype, str) and subtype.startswith("error")
            or verdict["outcome"] is None and isinstance(detail, str) and PROVIDER_QUOTA.search(detail)):
        verdict["kind"] = "ERROR"
        verdict["reason"] = f"terminal_reason={terminal!r}, is_error={bool(result.get('is_error'))}"
        messages = ([detail] if isinstance(detail, str) else [])
        if isinstance(result.get("errors"), list):
            messages.extend(message for message in result["errors"] if isinstance(message, str))
        if messages:
            verdict["reason"] += ": " + " ".join(message.strip() for message in messages)[:360]
        return verdict

    if verdict["outcome"] is None:
        verdict["reason"] = "the session ended without the outcome object"
        return verdict

    verdict["kind"] = verdict["outcome"]
    return verdict


def format_verdict(verdict: dict[str, Any]) -> str:
    lines = []
    kind = verdict["kind"]
    if verdict.get("session_id"):
        lines.append(f"session: {verdict['session_id']}")
    if verdict.get("cost_usd") is not None:
        lines.append(f"cost_usd: {verdict['cost_usd']:.4f}  turns: {verdict.get('num_turns')}")
    if verdict.get("reason"):
        lines.append(f"reason: {verdict['reason']}")
    if verdict.get("next_command"):
        lines.append(f"next_command: {verdict['next_command']}")
    for decision in verdict.get("decisions") or []:
        if isinstance(decision, dict):
            lines.append(f"decision: {decision.get('question', '')}")
            for option in decision.get("options") or []:
                lines.append(f"  - {option}")
            if decision.get("recommendation"):
                lines.append(f"  recommended: {decision['recommendation']}")
    diagnostic = verdict.get("panel_diagnostic")
    if diagnostic:
        lines.append(f"panel_diagnostic: {diagnostic['class']}")
        if diagnostic.get("reason"):
            lines.append(f"  {diagnostic['reason']}")
        for slot in diagnostic["slots"]:
            lines.append(f"  {slot['reviewer_id']}: {slot['reason']}")
    if verdict.get("recovery"):
        lines.append(f"recovery: {verdict['recovery']['command']}")
    if verdict.get("historical_evidence"):
        lines.append(f"historical receipt: {verdict['historical_evidence']['receipt_id']} (resume only)")
    for finding in verdict.get("findings") or []:
        lines.append(
            f"finding: [{finding.get('reviewer', '?')}/{finding.get('severity', '?')}] "
            f"{finding.get('file', '?')} — {finding.get('what', '')} → {finding.get('fix', '')} "
            f"({finding.get('referent', '')})"
        )
    for command in verdict.get("denied_commands") or []:
        lines.append(f"denied: {command}")
    if verdict.get("summary"):
        lines.append("summary:")
        lines.extend(f"  {line}" for line in verdict["summary"].splitlines()[:12])
    lines.append(f"AUTO_OUTCOME: {kind}")
    return "\n".join(lines)


def exit_code(kind: str) -> int:
    return {
        "PASS": 0,
        "BLOCKED": 2,
        "FAILED": 2,
        "DENIED": 3,
        "ERROR": 4,
        "INCOMPLETE": 4,
        "UNAVAILABLE": 5,
    }[kind]


def parse_result(text: str) -> Any:
    """`claude -p --output-format json` prints one JSON object; be lenient about
    anything a hook printed before it."""
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return None


@dataclass(frozen=True)
class ReviewScope:
    feature: str
    phase: str
    scope_id: str
    section: int | None


@dataclass(frozen=True)
class DiskEvidence:
    head: str
    branch: str
    state: dict | None
    blocked: tuple[sdd_lifecycle.BlockedEntry, ...]
    receipt: dict | None
    dirty: frozenset[str]
    tasks: str | None


def resolve_scope(prompt: str, feature: str | None, phase: str | None, scope_id: str | None,
                  section: int | None) -> ReviewScope | None:
    command = re.match(r"^\s*/sdd:([\w-]+)\s+([A-Za-z0-9][A-Za-z0-9._-]*)(?=$|\s)(?:[ \t]+(\d+(?:\.\d+)*)(?=$|\s))?",
                       prompt)
    if not command and prompt.lstrip().startswith("/sdd:"):
        return None
    if command:
        inferred_phase, inferred_feature, task = command.groups()
        if inferred_feature != feature:
            inferred_feature = inferred_feature.removesuffix(".")
        if (phase and phase != inferred_phase) or (feature and feature != inferred_feature):
            return None
        phase, feature = inferred_phase, inferred_feature
        if phase == "run" and task:
            inferred_section = int(task.split(".")[0])
            if section is not None and section != inferred_section:
                return None
            section = inferred_section
    if not feature or phase not in {"new", "design", "tasks", "run", "review", "auto"}:
        return None
    try:
        sdd_lifecycle.validate_feature_slug(feature)
    except sdd_lifecycle.LifecycleError:
        return None
    if phase == "run":
        if type(section) is not int or section <= 0:
            return None
    elif section is not None:
        return None
    expected = f"{phase}:{feature}" if section is None else f"{phase}:{feature}:{section}"
    return ReviewScope(feature, phase, scope_id or expected, section)


def observe_disk(root: Path, scope: ReviewScope) -> DiskEvidence | None:
    """Snapshot evidence for the requested worktree and scope."""
    head = sdd_lifecycle.git_text(["rev-parse", "HEAD"], root)
    branch = sdd_lifecycle.git_text(["symbolic-ref", "--short", "HEAD"], root)
    if not head or not branch:
        return None
    change = root / "sdd" / "changes" / scope.feature
    try:
        state = sdd_lifecycle.read_state(change)
        blocked = tuple(sdd_lifecycle.blocked_entries(change))
        receipt = sdd_lifecycle.panel_receipt(root, scope.feature, section=scope.section)
        dirty = frozenset(path for _, path in sdd_lifecycle.status_paths(root))
        path = change / "tasks.md"
        tasks = path.read_bytes().decode("utf-8") if scope.section is not None and path.is_file() else None
    except (OSError, ValueError, sdd_lifecycle.LifecycleError):
        return None
    return DiskEvidence(head, branch, state, blocked, receipt, dirty, tasks)


def receipt_matches(receipt: dict, scope: ReviewScope, root: Path) -> bool:
    return (
        receipt.get("feature") == scope.feature and receipt.get("phase") == scope.phase
        and receipt.get("scope_id") == scope.scope_id and receipt.get("section") == scope.section
        and receipt.get("worktree", str(root)) == str(root)
        and receipt.get("schema") == 1
        and isinstance(receipt.get("sha"), str)
        and isinstance(receipt.get("id"), str) and bool(re.fullmatch(r"[a-f0-9]{8}", receipt["id"]))
        and receipt.get("gate") in ("PASS", "FAIL")
        and isinstance(receipt.get("reviewers"), list)
        and all(isinstance(row, dict) for row in receipt["reviewers"])
        and isinstance(receipt.get("errors", []), list)
        and all(isinstance(error, str) for error in receipt.get("errors", []))
    )


NOTES_HEADING = "## Implementation Notes"
RESUME_FIELD = "- **exact resume command**: "


def _without_notes(lines: list[str]) -> list[str]:
    """Drop the free-form `## Implementation Notes` section; every other line is compared."""
    kept, skipping = [], False
    for line in lines:
        if line.startswith("## "):
            skipping = line.rstrip() == NOTES_HEADING
        if not skipping:
            kept.append(line)
    return kept


def section_pass(before: DiskEvidence, after: DiskEvidence, section: int, receipt: dict) -> bool:
    """The section's gate wrote its PASS and the rest of tasks.md changed only as the section may.

    Allowed: the annotation on the section's only heading, the section's own
    checkboxes going from `[ ]` to `[x]`, and the Implementation Notes.
    """
    if before.tasks is None or after.tasks is None:
        return False
    marker = f"<!-- panel: PASS {receipt['at'][:10]} receipt:{receipt['id']} -->"
    expected = section_annotation(before.tasks, section, marker)
    if expected is None:
        return False
    expected_lines = _without_notes(expected.splitlines())
    lines = _without_notes(after.tasks.splitlines())
    if len(expected_lines) != len(lines):
        return False
    headings = [(i, match) for i, line in enumerate(lines) if (match := SECTION_HEADING_RE.fullmatch(line))]
    selected = [index for index, (_, match) in enumerate(headings) if int(match[2]) == section]
    if len(selected) != 1:
        return False
    index = selected[0]
    start = headings[index][0]
    following = [i for i, line in enumerate(lines) if i > start and line.startswith("## ")]
    end = following[0] if following else len(lines)
    for number, (old, new) in enumerate(zip(expected_lines, lines)):
        if old == new:
            continue
        box = sdd_lifecycle.TASK_RE.match(old)
        if not (start < number < end and box and box[1] == " "
                and new == old[:box.start(1)] + "x" + old[box.end(1):]):
            return False
    tasks = sdd_lifecycle.task_blocks(lines[start + 1:end])
    return bool(tasks) and all(
        sdd_lifecycle.TASK_RE.match(line)[1].lower() == "x"
        and (task := sdd_lifecycle.TASK_ID_RE.match(line)) is not None
        and task["id"].partition(".")[0] == str(section)
        for _, line, _ in tasks
    )


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return sdd_lifecycle.try_command(["git", "merge-base", "--is-ancestor", ancestor, descendant], root) is not None


def _changed_paths(root: Path, first: str, second: str) -> set[str] | None:
    names = sdd_lifecycle.git_text(["diff", "--name-only", "--no-renames", first, second], root)
    return None if names is None else set(filter(None, names.splitlines()))


def resume_command(scope: ReviewScope) -> str:
    """The canonical resume command of a resolved scope (run section => `/sdd:run <feature> <N>`)."""
    if scope.phase == "run" and scope.section is not None:
        return f"/sdd:run {scope.feature} {scope.section}"
    return f"/sdd:{scope.phase} {scope.feature}"


def attempt_blocks(
    before: DiskEvidence, after: DiskEvidence, scope: ReviewScope, attempt: str,
) -> list[tuple[sdd_lifecycle.BlockedEntry, str]] | None:
    """New entries this attempt wrote, each with exactly one canonical resume field.

    The resume command must name the bound feature (and, for a phase scope, its
    phase and section). An entry claiming this attempt that fails any of that is
    not data the launcher can act on: the whole result stays unresolved (None).
    """
    blocks = []
    for entry in after.blocked:
        if entry in before.blocked:
            continue
        lines = entry.body.splitlines()
        attempts = [line for line in lines if line.startswith("- **attempt**: ")]
        if attempts != [f"- **attempt**: {attempt}"]:
            continue
        resumes = [line[len(RESUME_FIELD):] for line in lines if line.startswith(RESUME_FIELD)]
        phases = [line for line in lines if line.startswith("- **phase**: ")]
        target = resolve_scope(resumes[0], None, None, None, None) if len(resumes) == 1 else None
        if (not (entry.blocks_locally or entry.kind == "deferred") or len(phases) != 1 or target is None
                or target.feature != scope.feature or resumes[0] != resume_command(target)
                or scope.phase != "auto" and (phases[0] != f"- **phase**: {scope.phase}"
                                              or target.phase != scope.phase or target.section != scope.section)):
            return None
        blocks.append((entry, resumes[0]))
    return blocks


def verdict_from_disk(
    cwd: Path, feature: str, *, scope: ReviewScope | None = None,
    before: DiskEvidence | None = None, attempt: str | None = None, binding: dict | None = None,
) -> dict[str, Any] | None:
    """Attribute current evidence to a delegated attempt, without writing lifecycle state.

    `binding` is the launcher's in-memory attempt binding; the binding file on
    disk is never consulted as authority.
    """
    root = cwd.resolve()
    scope = scope or resolve_scope("", feature, "review", None, None)
    if not scope or scope.feature != feature:
        return None
    after = observe_disk(root, scope)
    if after is None or (before is not None and before.branch != after.branch):
        return None

    receipt = after.receipt
    matching = receipt is not None and receipt_matches(receipt, scope, root)
    historical = None
    if (matching and receipt["sha"] == after.head
            and (before is None or receipt == before.receipt)):
        historical = {"historical_evidence": {
            "source": "historical_receipt", "receipt_id": receipt["id"],
            "sha": receipt["sha"], "scope_id": scope.scope_id, "gate": receipt["gate"],
            **reviewer_plan.panel_channels(receipt["reviewers"], receipt["gate"], receipt.get("errors", [])),
        }}
    if before is None or not attempt:
        return historical

    state = after.state or {}
    run_section = scope.section is not None
    transitioned = before.head != after.head
    metrics = sdd_lifecycle.metrics_paths(feature)
    blocked_path = f"sdd/changes/{feature}/BLOCKED.md"
    tasks_path = f"sdd/changes/{feature}/tasks.md"
    if run_section:
        # Decision 2: only base, feature and section were fixed at launch. The
        # section may commit; HEAD must descend from the base.
        if (transitioned and not _is_ancestor(root, before.head, after.head)
                or after.state != before.state
                or before.dirty - metrics - {blocked_path}
                or after.dirty - metrics - {blocked_path, tasks_path}):
            return None
    elif (before.dirty - metrics - {blocked_path} or after.dirty - metrics - {blocked_path}
            or not transitioned and after.state != before.state):
        return None

    blocks = attempt_blocks(before, after, scope, attempt)
    if blocks is None:
        return None

    panel = None
    if matching and receipt != before.receipt and binding is not None:
        reviewed = receipt["sha"]
        if run_section:
            tail = _changed_paths(root, reviewed, after.head) if _is_ancestor(root, reviewed, after.head) else None
            if (reviewed == before.head or not _is_ancestor(root, before.head, reviewed)
                    or tail is None or tail - metrics - {tasks_path}):
                reviewed = None
        else:
            reviewed = before.head
        if reviewed:
            panel = verified_attempt_panel(
                receipt, root, feature=feature, phase=scope.phase, scope_id=scope.scope_id,
                section=scope.section, attempt=attempt, sha=reviewed, binding=binding,
            )
    channels = {}
    if panel:
        channels = panel.to_dict(root=root, feature=feature)
        channels = {key: channels[key] for key in ("findings", "panel_diagnostic")}
    if observe_disk(root, scope) != after:
        return None
    if blocks and (not transitioned or run_section):
        return {"findings": [], "panel_diagnostic": None,
                **(channels if panel and receipt["gate"] == "FAIL" else {}),
                "outcome": "BLOCKED", "next_command": blocks[-1][1],
                "decisions": [{"question": entry.title, "options": [], "recommendation": ""}
                              for entry, _ in blocks],
                "summary": "The delegated attempt recorded a blocking entry.",
                "evidence_source": "attempt_block"}

    if not panel:
        return historical
    if (after.blocked != before.blocked or blocked_path in after.dirty
            or transitioned and not run_section
            and not sdd_lifecycle.verified_review_transition(root, feature, before.head, state)):
        return None

    verdict = {**channels, "evidence_source": "attempt_receipt"}
    if receipt["gate"] == "FAIL":
        if not run_section and (transitioned or before.tasks != after.tasks):
            return None
        return {**verdict, "outcome": "FAILED", "next_command": "", "decisions": [],
                "summary": "The delegated attempt's panel gate failed."}
    if run_section:
        if not section_pass(before, after, scope.section, receipt):
            return None
        return {**verdict, "outcome": "PASS", "next_command": "",
                "summary": "The section gate recorded its PASS annotation."}

    change = root / "sdd" / "changes" / feature
    try:
        if sdd_lifecycle.ensure_panel_receipt(change, root, binding=binding) != receipt:
            return None
        current = state.get("state")
        certified = current == "READY_FOR_PR" or (
            current == "PR_OPEN" and (transitioned or state.get("implementation_sha") == after.head)
        )
        if certified:
            if state.get("local_review") != "APPROVED" or state.get("head_branch") != after.branch:
                return None
            sdd_lifecycle.validate_ship_suffix(root, feature, allow_pending_metrics=bool(after.dirty))
            if observe_disk(root, scope) != after:
                return None
            if not after.dirty:
                next_command = f"/sdd:ship {feature}" if current == "READY_FOR_PR" else "merge the PR"
                return {**verdict, "outcome": "PASS", "next_command": next_command,
                        "summary": f"The attempt's panel passed and {current} validates."}
        if current not in {"ACTIVE", "LOCAL_VERIFIED", "READY_FOR_PR", "PR_OPEN"} or observe_disk(root, scope) != after:
            return None
        command = shlex.join([
            sys.executable, str(Path(sdd_lifecycle.__file__).resolve()), "--root", str(root),
            "recover-review", feature, "--receipt-id", receipt["id"], "--head", after.head,
            "--branch", after.branch, "--attempt", attempt, "--phase", scope.phase,
            "--scope-id", scope.scope_id, "--reviewed-sha", before.head,
            "--binding-digest", binding_digest(binding),
        ])
        return {**verdict, "summary": "The attempt's panel passed. Complete lifecycle recovery.",
                "recovery": {"command": command, "receipt_id": receipt["id"], "head": after.head}}
    except (OSError, ValueError, sdd_lifecycle.LifecycleError):
        return None


@dataclass(frozen=True)
class FeatureSnapshot:
    """Whole-feature auto: where the feature lived and what it held before launch."""
    worktree: str
    evidence: DiskEvidence | None


def observe_feature(root: Path, scope: ReviewScope) -> FeatureSnapshot | None:
    try:
        worktree = sdd_session.resolve(root, scope.feature)
    except (OSError, ValueError, sdd_session.SessionError):
        return None
    if not worktree:
        return FeatureSnapshot("", None)
    path = Path(worktree).resolve()
    evidence = observe_disk(path, scope)
    return None if evidence is None else FeatureSnapshot(str(path), evidence)


def verify_feature_pipeline(root: Path, scope: ReviewScope, worktree: Path | None = None) -> bool:
    """Verify whole-feature auto in the feature worktree, independently of its panel fork."""
    try:
        worktree = (worktree or Path(sdd_session.resolve(root, scope.feature) or root)).resolve()
        evidence = observe_disk(worktree, scope)
        state = (evidence.state or {}) if evidence else {}
        if (evidence is None or evidence.dirty or state.get("local_review") != "APPROVED"
                or state.get("head_branch") != evidence.branch
                or state.get("state") not in {"READY_FOR_PR", "PR_OPEN", "MERGED"}):
            return False
        receipt = sdd_lifecycle.ensure_panel_receipt(worktree / "sdd" / "changes" / scope.feature, worktree)
        if receipt != evidence.receipt or receipt.get("feature") != scope.feature:
            return False
        sdd_lifecycle.validate_ship_suffix(worktree, scope.feature)
        return observe_disk(worktree, scope) == evidence
    except (OSError, ValueError, sdd_lifecycle.LifecycleError, sdd_session.SessionError):
        return False


def feature_from_disk(root: Path, scope: ReviewScope, before: FeatureSnapshot | None,
                      attempt: str) -> dict[str, Any] | None:
    """Whole-feature evidence the attempt left: a verified transition, its own block, or history."""
    if before is None:
        return None
    after = observe_feature(root, scope)
    if after is None or after.evidence is None or (before.worktree and before.worktree != after.worktree):
        return None
    worktree = Path(after.worktree)
    previous = before.evidence
    if previous is not None:
        if previous.branch != after.evidence.branch:
            return None
        blocks = attempt_blocks(previous, after.evidence, scope, attempt)
        if blocks is None:
            return None
    else:
        empty = DiskEvidence("", after.evidence.branch, None, (), None, frozenset(), None)
        blocks = attempt_blocks(empty, after.evidence, scope, attempt)
        if blocks is None:
            return None
    if blocks:
        return {"outcome": "BLOCKED", "next_command": blocks[-1][1],
                "decisions": [{"question": entry.title, "options": [], "recommendation": ""}
                              for entry, _ in blocks],
                "summary": "The delegated feature attempt recorded a blocking entry.",
                "evidence_source": "attempt_block"}
    if not verify_feature_pipeline(root, scope, worktree):
        return None
    changed = previous is None or (previous.head, previous.state) != (after.evidence.head, after.evidence.state)
    if observe_feature(root, scope) != after:
        return None
    if changed:
        return {"outcome": "PASS", "evidence_source": "feature_lifecycle"}
    state = after.evidence.state or {}
    return {"historical_evidence": {"source": "historical_lifecycle", "worktree": after.worktree,
                                    "sha": after.evidence.head, "state": state.get("state")}}


NEGATIVE = {"BLOCKED", "FAILED"}


def merge_disk(verdict: dict[str, Any], disk: dict[str, Any] | None) -> dict[str, Any]:
    """Combine the envelope with verified disk evidence.

    Negative evidence beats a claimed PASS. An explicit negative outcome is
    never promoted: disk evidence of a PASS or a recovery against it leaves the
    result unresolved.
    """
    claimed = verdict["kind"] if verdict["kind"] in NEGATIVE else None
    outcome = (disk or {}).get("outcome")
    if claimed and (outcome == "PASS" or (disk or {}).get("recovery")):
        return {**verdict, "kind": "INCOMPLETE", "outcome": None, "next_command": "", "findings": [],
                "panel_diagnostic": None,
                "reason": f"the fork reported {claimed} but the attempt's evidence says otherwise: unresolved"}
    if disk and outcome:
        merged = {**verdict, **disk}
        merged["kind"] = claimed if claimed == "BLOCKED" and outcome == "FAILED" else outcome
        merged["outcome"] = merged["kind"]
        if merged["kind"] == "BLOCKED" and claimed == "BLOCKED" and outcome == "FAILED":
            merged["next_command"] = verdict["next_command"]
            merged["decisions"] = verdict["decisions"]
        merged["reason"] = "verified evidence from the delegated attempt"
        return merged
    if disk:
        verdict = {**verdict, **disk}
    return verdict


def run(
    prompt: str,
    *,
    cwd: Path | None = None,
    feature: str | None = None,
    phase: str | None = None,
    scope_id: str | None = None,
    section: int | None = None,
    model: str = DEFAULT_MODEL,
    effort: str | None = None,
    max_budget_usd: float | None = None,
    max_turns: int | None = None,
    fallback_model: str | None = None,
    timeout: float | None = None,
    executable: str = "claude",
) -> dict[str, Any]:
    """Launch the delegated session and classify its terminal result."""
    if shutil.which(executable) is None:
        return {**classify(None), "kind": "UNAVAILABLE", "reason": f"{executable!r} is not on PATH",
                "next_command": prompt}
    command = build_command(
        prompt,
        model=model,
        effort=effort,
        max_budget_usd=max_budget_usd,
        max_turns=max_turns,
        fallback_model=fallback_model,
        executable=executable,
    )
    for warning in provider_warnings(model):
        print(f"warning: {warning}", file=sys.stderr)
    root = (cwd or Path.cwd()).resolve()
    scope = resolve_scope(prompt, feature, phase, scope_id, section)
    panel_scope = scope is not None and scope.phase in {"review", "run"}
    before = observe_disk(root, scope) if scope and scope.phase != "auto" else None
    feature_before = observe_feature(root, scope) if scope and scope.phase == "auto" else None
    env = delegated_environment()
    for name in ("SDD_AUTO_ATTEMPT", ATTEMPT_DIGEST_ENV, FEATURE_ATTEMPT_ENV):
        env.pop(name, None)
    attempt = None
    binding = None
    if panel_scope and before is None:
        return {**classify(None), "reason": "the worktree cannot be observed before the delegated panel"}
    if panel_scope:
        session_id = uuid4()
        base_match = re.search(r"\bThe base branch is ([\w./-]+)\.(?:\s|$)", prompt)
        state = before.state or {}
        base = base_match[1] if base_match else sdd_lifecycle.default_base(root, state)
        anchor = state.get("implementation_sha") if state.get("state") == "PR_OPEN" else None
        try:
            binding = bind_attempt(
                root, attempt=session_id.hex, feature=scope.feature, phase=scope.phase,
                scope_id=scope.scope_id, section=scope.section, sha=before.head, branch=before.branch, base_branch=base,
                projects=panel_collect.projects_dir(env), review_anchor=anchor,
            )
        except (OSError, ValueError, sdd_lifecycle.LifecycleError) as exc:
            return {**classify(None), "reason": f"could not bind delegated panel scope: {exc}"}
        if binding is None:
            return {**classify(None), "reason": "could not derive the delegated panel scope"}
        attempt = session_id.hex
        env[ATTEMPT_DIGEST_ENV] = binding_digest(binding)
        command += ["--session-id", str(session_id)]
    elif before:
        attempt = uuid4().hex
    if attempt:
        env["SDD_AUTO_ATTEMPT"] = attempt
    if scope and scope.phase == "auto":
        attempt = uuid4().hex
        env[FEATURE_ATTEMPT_ENV] = attempt
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {**classify(None), "kind": "ERROR", "reason": f"delegated session timed out: {exc.timeout}s"}
    except OSError as exc:
        return {**classify(None), "kind": "UNAVAILABLE", "reason": f"could not start {executable!r}: {exc}",
                "next_command": prompt}
    result = parse_result(completed.stdout)
    verdict = classify(result)
    stdout = completed.stdout.strip()
    stderr = completed.stderr.strip()
    raw_stdout = [line for line in stdout.splitlines() if not line.lstrip().startswith("{")]
    quota = next((line.strip() for line in stderr.splitlines() + raw_stdout if PROVIDER_QUOTA.search(line)), "")
    if verdict["kind"] != "DENIED" and quota:
        verdict["kind"] = "ERROR"
        verdict["reason"] = quota[:360]
    elif verdict["kind"] not in {"DENIED", "ERROR"} and completed.returncode:
        diagnostic = stderr or stdout
        verdict["kind"] = "ERROR"
        verdict["reason"] = f"exit {completed.returncode}" + (f": {diagnostic[:360]}" if diagnostic else "")
    if verdict["kind"] in {"DENIED", "ERROR"}:
        if stderr and stderr[:360] not in verdict["reason"]:
            # The structured details and the process's own failure (a timeout,
            # a crash) are both diagnostics: keep them side by side.
            verdict["stderr"] = stderr[:360]
            verdict["reason"] = f"{verdict['reason']} | stderr: {stderr[:360]}"
        return verdict

    if scope and scope.phase == "auto":
        disk = feature_from_disk(root, scope, feature_before, attempt)
        verdict = merge_disk(verdict, disk)
        if verdict["kind"] == "PASS" and verdict.get("evidence_source") != "feature_lifecycle":
            verdict.update(kind="INCOMPLETE", outcome=None, next_command="",
                           reason="the feature worktree has no verified lifecycle outcome from this attempt")
        elif verdict["kind"] == "INCOMPLETE" and not verdict["reason"]:
            verdict["reason"] = "the feature worktree has no verified lifecycle outcome from this attempt"
        return verdict

    disk = (verdict_from_disk(root, scope.feature, scope=scope, before=before, attempt=attempt, binding=binding)
            if scope and before else None)
    verdict = merge_disk(verdict, disk)
    if disk and disk.get("outcome") and verdict["kind"] != "INCOMPLETE":
        return verdict
    if (panel_scope and verdict["kind"] == "PASS") or (disk and disk.get("recovery")):
        verdict.update(kind="INCOMPLETE", outcome=None, next_command="", findings=[], panel_diagnostic=None,
                       reason="the delegated phase has no certified current-attempt outcome")
    if panel_scope:
        verdict["findings"] = []
    if panel_scope and verdict["kind"] == "FAILED":
        verdict["panel_diagnostic"] = verdict["panel_diagnostic"] or {
            "class": reviewer_plan.PANEL_INCOMPLETE, "slots": [],
            "reason": "The phase has no verified complete panel failure.",
        }

    return verdict


def repetition_key(verdict: dict, root: Path) -> dict:
    """What makes two operational failures 'the same': class, slots, reason and HEAD."""
    diagnostic = verdict.get("panel_diagnostic") or {}
    slots = sorted([str(slot.get("reviewer_id")), str(slot.get("reason"))]
                   for slot in diagnostic.get("slots", []) if isinstance(slot, dict))
    return {"class": diagnostic.get("class") or reviewer_plan.PANEL_INCOMPLETE, "slots": slots,
            "reason": diagnostic.get("reason") or verdict.get("reason") or "",
            "head": sdd_lifecycle.git_text(["rev-parse", "HEAD"], root) or ""}


def repetition_path(root: Path, scope: ReviewScope) -> Path | None:
    """`<git-common-dir>/sdd/panel-retry/<feature>[-run-N].json`: outside the tree and its fingerprint."""
    common = sdd_lifecycle.git_text(["rev-parse", "--git-common-dir"], root)
    if not common:
        return None
    name = scope.feature if scope.section is None else f"{scope.feature}-run-{scope.section}"
    return (root / common).resolve() / "sdd" / "panel-retry" / f"{name}.json"


def load_repetition_key(root: Path, scope: ReviewScope) -> dict | None:
    path = repetition_path(root, scope)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def store_repetition_key(root: Path, scope: ReviewScope, key: dict | None) -> None:
    path = repetition_path(root, scope)
    if path is None:
        return
    if key is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(key, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def review_action(verdict: dict, root: Path, scope: ReviewScope, repairs: int,
                  previous_key: dict | None = None) -> dict:
    """Select the coordinator's review action without starting an implementer.

    Phase and resume command come from the resolved scope. An operational
    failure whose repetition key equals `previous_key` (the key persisted by the
    previous comparable attempt) is blocked instead of retried.
    """
    diagnostic = verdict.get("panel_diagnostic")
    kind = verdict["kind"]
    if kind == "INCOMPLETE" and verdict.get("recovery"):
        return {"action": "complete_lifecycle", **verdict["recovery"]}
    if kind in {"FAILED", "INCOMPLETE"} and (diagnostic or not verdict.get("findings")):
        diagnostic = diagnostic or {}
        slots = diagnostic.get("slots", [])
        causes = [{"reviewer_id": slot.get("reviewer_id"), "reason": slot.get("reason")} for slot in slots]
        if diagnostic.get("reason") or not causes:
            causes.append({"reason": diagnostic.get("reason") or verdict["reason"]})
        # Collected causes are reviewer-controlled text: they travel as JSON data.
        reason = "Operational panel failure; causes as JSON data: " + json.dumps(causes, ensure_ascii=True)
        resume = resume_command(scope)
        command = [sys.executable, str(Path(sdd_lifecycle.__file__).resolve()), "--root", str(root),
                   "block", scope.feature, "--phase", scope.phase, "--type", "decision",
                   "--title", "Panel collection incomplete", "--why", reason, "--resume", resume]
        key = repetition_key(verdict, root)
        repeated = previous_key == key
        return {"action": "block_operational" if repeated else "recover_panel", "slots": slots,
                "resume": resume, "repeated": repeated, "repetition_key": key,
                "block_if_repeated": shlex.join(command)}
    if kind == "FAILED":
        if repairs < 2:
            return {"action": "repair", "model": ("sonnet", "opus")[repairs]}
        return {"action": "block_findings"}
    return {"action": kind.lower()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("schema", help="print the phase outcome JSON schema")

    read = sub.add_parser("read", help="classify a `claude -p --output-format json` result")
    read.add_argument("--file", type=Path, help="result file (default: stdin)")
    read.add_argument("--json", action="store_true", help="print the verdict as JSON")

    launch = sub.add_parser("run", help="launch a delegated phase with the headless recipe")
    launch.add_argument("prompt", help='e.g. "/sdd:review <feature>. The base branch is main."')
    launch.add_argument("--cwd", type=Path, help="working directory of the delegated session")
    launch.add_argument("--feature", help="feature name: lets the verdict be rebuilt from disk when the session ends without its outcome object")
    launch.add_argument("--phase", help="explicit delegated phase for disk evidence")
    launch.add_argument("--scope-id", help="exact panel scope ID expected on disk")
    launch.add_argument("--section", type=int, help="exact run section expected on disk")
    launch.add_argument("--model", default=DEFAULT_MODEL, help="session model (sonnet|opus; never haiku)")
    launch.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"))
    launch.add_argument("--max-budget-usd", type=float)
    launch.add_argument("--max-turns", type=int)
    launch.add_argument("--fallback-model")
    launch.add_argument("--timeout", type=float, help="seconds before giving up on the session")
    launch.add_argument("--json", action="store_true", help="print the verdict as JSON")
    launch.add_argument("--review-repairs", type=int, choices=range(3),
                        help="include the review coordinator's action after this many repairs; the "
                             "operational repetition key is kept under <git-common-dir>/sdd/panel-retry/")
    launch.add_argument("--print-command", action="store_true", help="print the argv and exit")

    args = parser.parse_args(argv)

    if args.command == "schema":
        print(json.dumps(PHASE_OUTCOME_SCHEMA, indent=2))
        return 0

    if args.command == "read":
        text = args.file.read_text(encoding="utf-8") if args.file else sys.stdin.read()
        verdict = classify(parse_result(text))
        print(json.dumps(verdict, indent=2) if args.json else format_verdict(verdict))
        return exit_code(verdict["kind"])

    if args.review_repairs is not None:
        scope = resolve_scope(args.prompt, args.feature, args.phase, args.scope_id, args.section)
        if not (args.json and scope and scope.phase in {"review", "run"}):
            parser.error("--review-repairs requires a review or run-section scope and --json")

    try:
        if args.print_command:
            for part in build_command(
                args.prompt,
                model=args.model,
                effort=args.effort,
                max_budget_usd=args.max_budget_usd,
                max_turns=args.max_turns,
                fallback_model=args.fallback_model,
            ):
                print(part)
            return 0
        verdict = run(
            args.prompt,
            cwd=args.cwd,
            feature=args.feature,
            phase=args.phase,
            scope_id=args.scope_id,
            section=args.section,
            model=args.model,
            effort=args.effort,
            max_budget_usd=args.max_budget_usd,
            max_turns=args.max_turns,
            fallback_model=args.fallback_model,
            timeout=args.timeout,
        )
    except RecipeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.review_repairs is not None:
        root = (args.cwd or Path.cwd()).resolve()
        action = review_action(verdict, root, scope, args.review_repairs, load_repetition_key(root, scope))
        # Persist the key of an operational failure for the next comparable attempt;
        # any other outcome ends the streak.
        store_repetition_key(root, scope, action.get("repetition_key"))
        verdict["review_action"] = action
    print(json.dumps(verdict, indent=2) if args.json else format_verdict(verdict))
    return exit_code(verdict["kind"])


if __name__ == "__main__":
    raise SystemExit(main())
