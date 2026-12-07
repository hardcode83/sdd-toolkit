#!/usr/bin/env python3
"""Executable lifecycle gate for the shared reviewer panel.

Runtime skills perform spawning; this command is the deterministic boundary
that plans the expected set and validates collected JSON before lifecycle
annotation or certification commands are allowed to run.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import UUID, uuid4

# Phases whose gate certifies a whole change: their verdict is persisted as a
# receipt the lifecycle reads (ADR 0007). `run` certifies one section and keeps
# a section-specific receipt linked from tasks.md.
RECEIPT_PHASES = {"review", "auto"}
# A section's receipt sits next to the feature's: <feature>-run-<section>.json.
SECTION_HEADING_RE = re.compile(r"^(## (\d+)\.[^\n]*?)(\s*<!--\s*panel:[^>]*-->)?\s*$")
EPILOG = """
Shapes the gate accepts (build them from `--plan`, never by reading this file):

  --collect --invocations '{"sdd-architect": "<agentId>", "sdd-security": "<agentId>", ...}'
            THE way to feed a Claude Code panel (0.55.0, ADR 0009). One entry per
            planned reviewer: the `agentId` printed by the result of the `Agent`
            call you made for that slot (or that call's `toolu_` id). You write no
            verdict: the gate reads the harness's own records of each call
            (~/.claude/projects/.../subagents/), checks the launched agent type
            against the plan, and extracts the reviewer's JSON from the report it
            delivered. `--wait S` blocks up to S seconds for reviewers still
            running. Anything missing, ambiguous or malformed is `unavailable`.

  --scope   '{"feature": "<f>", "scope_id": "run:<f>:<N>", "files": ["src/a.py", ...]}'
            (`scope_id` is free text; use run:<feature>:<section> per section and
             review:<feature> at feature scale; `files` is the diff's file list)
  --results '[{"invocation_id": "<Agent tool_use id>", "planned_reviewer_id": "sdd-qa",
               "reviewer_id": "sdd-qa",
               "payload": {"reviewer_id": "sdd-qa", "scope_id": "run:<f>:<N>", "lens": "qa",
                           "verdict": "PASS", "findings": [], "evidence": ["src/a.py"],
                           "status": "complete"}}, ...]'
            LEGACY / diagnostic shape (tests, harnesses that hand the gate the
             reviewers' JSON themselves). Inside Claude Code use --collect: a
             verdict typed into this argument by the orchestrator is exactly what
             a permission classifier must refuse.
            (one envelope per planned reviewer; `payload` is the reviewer's final JSON.
             `planned_reviewer_id` is the TRUSTED identity: set it to which reviewer you
             launched (the `subagent_type`/agent name of that `Agent` call), never by
             reading a `reviewer_id` field out of the JSON the reviewer returned. The
             top-level `reviewer_id` and the one inside `payload` are both self-declared
             by the reviewer and are validated against the plan, but never used to decide
             which planned slot a result fills — a reviewer that mislabels its own output
             must not be able to swap places with another reviewer.)

  --plan    prints the planned reviewers for the scope, the --collect command to
            run once they report, and exits without evaluating anything.
  --section N   (phase run) writes the section's receipt and, on PASS, annotates
            the `## N.` heading of tasks.md itself — the orchestrator never does.
"""
# Paths whose change never invalidates a reviewer's PASS on the code: the
# review documents themselves, docs, and images. Anything else is code.
NON_CODE_RE = re.compile(r"^(sdd/|docs/)|\.(md|txt|svg|png|jpg|jpeg|gif)$", re.IGNORECASE)

MODULE = Path(__file__).resolve().parents[1] / "skills" / "reviewer-panel" / "reviewer_plan.py"
import importlib.util
sys.path.insert(0, str(Path(__file__).resolve().parent))
import panel_collect  # noqa: E402
import worktree_fingerprint  # noqa: E402
import sdd_lifecycle  # noqa: E402
spec = importlib.util.spec_from_file_location("sdd_reviewer_plan_cli", MODULE)
assert spec and spec.loader
reviewer_plan = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = reviewer_plan
spec.loader.exec_module(reviewer_plan)


def git_out(args: list[str], cwd: Path, *, strip: bool = True) -> str | None:
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    if done.returncode:
        return None
    return done.stdout.strip() if strip else done.stdout


def receipt_path(root: Path, feature: str, section: int | None = None) -> Path | None:
    """`<git common dir>/sdd/receipts/<feature>.json` (or `<feature>-run-<N>.json`).

    Machine-local state next to the session registry: every worktree of the
    clone sees it, `git status` never does — a file inside `sdd/changes/` would
    dirty the tree the STATE-only lifecycle commit demands clean.
    """
    common = git_out(["rev-parse", "--git-common-dir"], root)
    if common is None:
        return None
    name = f"{feature}.json" if section is None else f"{feature}-run-{section}.json"
    return (root / common).resolve() / "sdd" / "receipts" / name


def section_headings(tasks: str, section: int) -> list[int]:
    """Line indexes of the `## N.` headings for one section."""
    return [index for index, line in enumerate(tasks.splitlines())
            if (match := SECTION_HEADING_RE.fullmatch(line)) and int(match.group(2)) == section]


def section_annotation(tasks: str, section: int, marker: str) -> str | None:
    """Replace the panel marker on the section's only heading and keep the rest of the document.

    A missing or repeated heading returns None: the gate cannot tell which
    section its verdict belongs to.
    """
    lines = tasks.splitlines(keepends=True)
    found = [index for index, line in enumerate(lines)
             if (match := SECTION_HEADING_RE.fullmatch(line.rstrip("\r\n"))) and int(match.group(2)) == section]
    if len(found) != 1:
        return None
    index = found[0]
    line = lines[index]
    match = SECTION_HEADING_RE.fullmatch(line.rstrip("\r\n"))
    ending = line[len(line.rstrip("\r\n")):]
    lines[index] = f"{match.group(1).rstrip()} {marker}{ending}"
    return "".join(lines)


def annotate_section(tasks: Path, section: int, marker: str) -> bool:
    if not tasks.is_file():
        return False
    annotated = section_annotation(tasks.read_bytes().decode("utf-8"), section, marker)
    if annotated is None:
        return False
    tasks.write_bytes(annotated.encode("utf-8"))
    return True


def receipt_content_id(receipt: dict) -> str:
    payload = {key: value for key, value in receipt.items() if key != "id"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:8]


def expected_scope(
    root: Path, feature: str, scope_id: str, sha: str, base_branch: str,
    review_anchor: str | None = None,
) -> dict | None:
    """Get the full review input from the selected git range and steering."""
    base_ref = review_anchor or sdd_lifecycle.resolve_base_ref(root, base_branch, subprocess.run)
    base = git_out(["merge-base", sha, base_ref], root)
    if base is None or (review_anchor is not None and base != review_anchor):
        return None
    files = git_out(["diff", "--name-only", "--no-renames", "-z", base, sha], root, strip=False)
    refs = git_out(["ls-tree", "-r", "--name-only", "-z", sha, "--",
                    f"sdd/changes/{feature}/proposal.md", f"sdd/changes/{feature}/design.md",
                    f"sdd/changes/{feature}/tasks.md", "sdd/project.md", "sdd/steering"], root, strip=False)
    if files is None or refs is None:
        return None
    return {"feature": feature, "scope_id": scope_id, "range": [base, sha],
            "files": sorted(filter(None, files.split("\0"))),
            "referents": sorted(filter(None, refs.split("\0")))}


def attempt_path(root: Path, attempt: str) -> Path | None:
    if not isinstance(attempt, str) or not re.fullmatch(r"[a-f0-9]{32}", attempt):
        return None
    common = git_out(["rev-parse", "--git-common-dir"], root)
    return (root / common).resolve() / "sdd" / "attempts" / f"{attempt}.json" if common else None


# The launcher keeps the attempt binding in memory and hands its digest to the
# delegated session (env) and to `recover-review` (argv). The file under
# <git-common-dir>/sdd/attempts/ only carries the content; the digest decides
# whether that content is the launcher's (decision 1 of D1).
ATTEMPT_DIGEST_ENV = "SDD_AUTO_ATTEMPT_DIGEST"
DIGEST_RE = re.compile(r"[a-f0-9]{64}")


def binding_digest(binding: dict) -> str:
    return hashlib.sha256(json.dumps(binding, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def bind_attempt(
    root: Path, *, attempt: str, feature: str, phase: str, scope_id: str,
    section: int | None, sha: str, branch: str, base_branch: str, projects: Path,
    review_anchor: str | None = None,
) -> dict | None:
    """Fix the launcher's expected input before starting the native session.

    A review binds its whole scope at the pre-launch HEAD. A run section binds
    only the base (pre-launch HEAD), feature and section: the section commits its
    implementation, so the end of its range is known only after it returns.
    """
    path = attempt_path(root, attempt)
    if path is None or phase not in {"review", "run"}:
        return None
    binding = {"phase": phase, "section": section, "feature": feature, "scope_id": scope_id,
               "base": sha, "worktree": str(root.resolve()), "branch": branch,
               "base_branch": base_branch, "projects": str(projects.resolve())}
    if phase == "review":
        scope = expected_scope(root, feature, scope_id, sha, base_branch, review_anchor)
        if scope is None:
            return None
        binding["scope"] = scope
    elif type(section) is not int or section <= 0:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as handle:
        json.dump(binding, handle)
    return binding


def valid_binding(binding: object, root: Path) -> bool:
    if (not isinstance(binding, dict) or binding.get("worktree") != str(root.resolve())
            or binding.get("phase") not in {"review", "run"} or "section" not in binding
            or not isinstance(binding.get("feature"), str) or not isinstance(binding.get("scope_id"), str)
            or not isinstance(binding.get("base"), str) or not sdd_lifecycle.SHA_RE.fullmatch(binding["base"])
            or not isinstance(binding.get("projects"), str) or not Path(binding["projects"]).is_absolute()
            or not isinstance(binding.get("branch"), str) or not isinstance(binding.get("base_branch"), str)):
        return False
    if binding["phase"] == "run":
        return "scope" not in binding and type(binding["section"]) is int and binding["section"] > 0
    scope = binding.get("scope")
    if binding["section"] is not None or not isinstance(scope, dict):
        return False
    review_range = scope.get("range")
    return (isinstance(review_range, list) and len(review_range) == 2
            and all(isinstance(sha, str) and sdd_lifecycle.SHA_RE.fullmatch(sha) for sha in review_range)
            and review_range[-1] == binding["base"]
            and scope.get("feature") == binding["feature"] and scope.get("scope_id") == binding["scope_id"]
            and reviewer_plan.valid_scope_paths(scope))


def attempt_binding(root: Path, attempt: str, *, digest: str | None) -> dict | None:
    """The binding file's content, only when it is exactly what the launcher bound."""
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        return None
    path = attempt_path(root, attempt)
    if path is None:
        return None
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not valid_binding(binding, root) or binding_digest(binding) != digest:
        return None
    return binding


def bound_scope(root: Path, binding: dict, head: str | None) -> dict | None:
    """The review input a bound attempt may judge at `head`.

    Review: the scope fixed at launch, only at the launched HEAD. Run section:
    `base..head`, where head descends from the pre-launch base with at least one
    implementation commit; any other HEAD leaves the attempt unrecoverable.
    """
    if not isinstance(head, str) or not sdd_lifecycle.SHA_RE.fullmatch(head):
        return None
    if binding["phase"] == "review":
        return binding["scope"] if binding["scope"]["range"][-1] == head else None
    if head == binding["base"]:
        return None
    return expected_scope(root, binding["feature"], binding["scope_id"], head,
                          binding["base_branch"], review_anchor=binding["base"])


def scope_prompt(scope: dict) -> str:
    return "Review scope: " + json.dumps(scope, sort_keys=True, separators=(",", ":"))


def verified_attempt_panel(
    receipt: dict, root: Path, *, feature: str, phase: str, scope_id: str,
    section: int | None, attempt: str, sha: str, binding: dict | None,
    projects: Path | None = None,
):
    """Rebuild the plan from the launcher's binding and verify native reviewer deliveries."""
    if binding is None or not valid_binding(binding, root):
        return None
    scope = bound_scope(root, binding, sha)
    if (scope is None or binding["phase"] != phase or binding["section"] != section
            or binding["branch"] != git_out(["symbolic-ref", "--short", "HEAD"], root)
            or binding["feature"] != feature or binding["scope_id"] != scope_id
            or receipt.get("binding_digest") != binding_digest(binding)
            or receipt.get("schema") != 1 or receipt.get("feature") != feature
            or receipt.get("phase") != phase or receipt.get("scope_id") != scope_id
            or "section" not in receipt or receipt["section"] != section
            or receipt.get("attempt") != attempt
            or not isinstance(sha, str) or not sdd_lifecycle.SHA_RE.fullmatch(sha)
            or not isinstance(receipt.get("at"), str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", receipt["at"])
            or not isinstance(receipt.get("errors"), list)
            or not all(isinstance(error, str) for error in receipt["errors"])
            or receipt.get("worktree") != str(root.resolve()) or receipt.get("sha") != sha
            or receipt.get("id") != receipt_content_id(receipt)
            or receipt.get("collection_source") != "claude"
            or receipt.get("scope") != scope):
        return None
    rows = receipt.get("reviewers")
    if (not isinstance(scope, dict) or scope.get("feature") != feature
            or scope.get("scope_id") != scope_id
            or not reviewer_plan.valid_scope_paths(scope)
            or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)):
        return None
    try:
        plan = reviewer_plan.build_reviewer_plan(root, phase, scope)
    except (OSError, ValueError):
        return None
    if receipt.get("plan") != [item.to_dict() for item in plan]:
        return None
    required = {item.reviewer_id: item for item in plan if item.required}
    row_ids = [row.get("reviewer_id") for row in rows]
    if (any(not isinstance(identity, str) for identity in row_ids)
            or len(row_ids) != len(required) or set(row_ids) != set(required)):
        return None
    invocations = receipt.get("invocations")
    if (not isinstance(invocations, dict) or set(invocations) - set(required)
            or not all(isinstance(invocation, str) for invocation in invocations.values())):
        return None
    try:
        collection = panel_collect.collect(
            invocations, {identity: item.scope_id for identity, item in required.items()},
            root=projects if projects is not None else Path(binding["projects"]),
            session_id=str(UUID(hex=attempt)),
            native_scope=scope_prompt(scope),
        )
    except (OSError, ValueError):
        return None
    results = []
    by_id = {}
    for identity, collected in collection.items():
        if collected.state == panel_collect.COMPLETE:
            try:
                by_id[identity] = reviewer_plan.normalize_reviewer_result(collected.payload, required[identity])
            except (TypeError, ValueError):
                continue
    for row in rows:
        identity = row["reviewer_id"]
        result = by_id.get(identity)
        unavailable = row.get("status") == row.get("collection_status") == "unavailable"
        if (result is None or row.get("status") != "complete" or row.get("collection_status") != "collected"
                or (row.get("verdict"), row.get("lens"), row.get("findings"), row.get("findings_count"))
                   != (result.verdict, result.lens, result.findings, len(result.findings))
                or result.verdict == "PASS" and row.get("payload") != collection[identity].payload):
            reason = row.get("reason") if unavailable else None
            result = reviewer_plan.synthesize_unavailable_result(
                required[identity], reason or f"invalid or unavailable native result for {identity}",
            )
        results.append(result)
    gate = reviewer_plan.evaluate_panel_gate(plan, results)
    if receipt.get("gate") != gate.gate or (gate.passed and receipt.get("errors") != []):
        return None
    return gate


def write_receipt(root: Path, feature: str, phase: str, scope: dict, panel, head: str | None,
                  section: int | None = None, *, worktree: Path | None = None,
                  invocations: dict | None = None,
                  binding: dict | None = None, identities: dict | None = None,
                  provenance: dict | None = None, usage: dict | None = None) -> tuple[Path | None, str | None, bool]:
    """Persist the gate's verdict next to the change, one reviewer per row.

    A fresh fork cannot remember which reviewers already passed; the receipt
    can. It carries the PASS payloads so `--carry` can reuse them when only
    non-code changed, and the HEAD they were evaluated at so `mark-local-verified`
    can refuse a certification that does not describe the current commit.
    """
    # The reviewed worktree owns the change documents: with --worktree, the
    # annotation and receipt belong to the bound worktree, never to --root.
    git_root = (worktree or root).resolve()
    change = git_root / "sdd" / "changes" / feature
    path = receipt_path(git_root, feature, section if phase == "run" else None)
    if not change.is_dir() or path is None or (phase == "run" and section is None):
        return None, None, False
    attempt = os.environ.get("SDD_AUTO_ATTEMPT")
    tasks = change / "tasks.md"
    annotate = phase == "run" and section is not None and panel.gate == "PASS"
    if annotate and (not tasks.is_file()
                     or len(section_headings(tasks.read_bytes().decode("utf-8"), section)) != 1):
        raise ValueError(f"tasks.md must contain exactly one '## {section}.' heading for the section PASS")
    reviewers = []
    for result in panel.results:
        row = {
            "reviewer_id": result.reviewer_id, "lens": result.lens, "verdict": result.verdict,
            "status": result.status, "collection_status": result.collection_status,
            "findings_count": len(result.findings) if isinstance(result.findings, list) else None,
            # The findings themselves travel in the receipt: when the headless
            # session ends without its outcome object, the fix ladder starts from
            # disk (ADR 0008, adenda).
            "findings": list(result.findings) if isinstance(result.findings, list) and result.verdict != "PASS" else [],
        }
        if result.reason:
            row["reason"] = result.reason
        if usage and usage.get(result.reviewer_id):
            row["metrics"] = dict(usage[result.reviewer_id])
        if result.verdict == "PASS" and result.status == "complete":
            row["payload"] = {"reviewer_id": result.reviewer_id, "scope_id": result.scope_id,
                              "lens": result.lens, "verdict": "PASS",
                              "findings": [],
                              "evidence": list(result.evidence), "status": "complete"}
            # Exact-carry evidence (D2): what the reviewer judged and the native
            # record that proves it; the original provenance survives re-carries.
            if identities and provenance and result.reviewer_id in identities and result.reviewer_id in provenance:
                row["identity"] = identities[result.reviewer_id]
                row["provenance"] = provenance[result.reviewer_id]
        reviewers.append(row)
    receipt = {"schema": 1, "phase": phase, "feature": feature, "scope_id": scope.get("scope_id"),
               "section": section, "sha": head,
               "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "gate": panel.gate, "errors": list(panel.errors), "reviewers": reviewers}
    if attempt:
        if binding is None:
            raise ValueError("a delegated attempt needs the launcher's binding to write its receipt")
        receipt.update(attempt=attempt, worktree=str(git_root), scope=scope, binding_digest=binding_digest(binding),
                       plan=[item.to_dict() for item in panel.plan],
                       collection_source="claude" if invocations is not None else "legacy",
                       invocations=invocations)
    receipt_id = receipt_content_id(receipt)
    receipt["id"] = receipt_id
    annotated = False
    with sdd_lifecycle.review_lock(git_root, feature):
        if git_out(["rev-parse", "HEAD"], git_root) != head:
            raise ValueError("HEAD changed before the panel receipt could be written")
        if attempt:
            current = attempt_binding(git_root, attempt, digest=os.environ.get(ATTEMPT_DIGEST_ENV))
            if (current != binding or bound_scope(git_root, binding, head) != scope
                    or binding["branch"] != git_out(["symbolic-ref", "--short", "HEAD"], git_root)):
                raise ValueError("The reviewed worktree or scope changed before the panel receipt could be written")
            permitted = sdd_lifecycle.metrics_paths(feature)
            if phase == "run":
                permitted = permitted | {f"sdd/changes/{feature}/tasks.md"}
            if panel.passed and any(path not in permitted for _, path in sdd_lifecycle.status_paths(git_root)):
                raise ValueError("The reviewed worktree has edits outside the permitted tasks and metrics paths")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as pending:
            temporary = Path(pending.name)
            try:
                pending.write(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
                pending.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        if annotate:
            marker = f"<!-- panel: PASS {receipt['at'][:10]} receipt:{receipt_id} -->"
            annotated = annotate_section(tasks, section, marker)
    return path, receipt_id, annotated


def _file_digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "missing"


def canonical_prompts(root: Path, plan, scope: dict) -> dict[str, str] | None:
    """The exact prompt each required slot must be launched with: a pure function of plan, scope and tree.

    The plan hands these out, the identity digests them and `--collect` compares the
    authenticated Agent call with them, so a PASS is attributable to the inputs the
    plan recorded. None when a slot cannot be prompted (an ambiguous plan never carries).
    """
    feature = scope.get("feature")
    if not isinstance(feature, str):
        return None
    prompts = {}
    try:
        for item in plan:
            if item.required:
                prompts[item.reviewer_id] = reviewer_plan.build_reviewer_prompt(
                    item, feature, reviewer_plan.prepared_referents(root, item, feature, scope))
    except (OSError, ValueError):
        return None
    return prompts


PLAN_ID_RE = re.compile(r"[a-f0-9]{32}")


def plan_record_path(root: Path, plan_id: str) -> Path | None:
    if not isinstance(plan_id, str) or not PLAN_ID_RE.fullmatch(plan_id):
        return None
    common = git_out(["rev-parse", "--git-common-dir"], root)
    return (root / common).resolve() / "sdd" / "plans" / f"{plan_id}.json" if common else None


def write_plan_record(root: Path, record: dict) -> Path | None:
    """Persist the pre-launch record (D2) atomically; it names this plan's identities and prompts."""
    path = plan_record_path(root, record["plan_id"])
    if path is None:
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    for old in path.parent.glob("*.json"):  # one live plan per feature/phase/section
        try:
            previous = json.loads(old.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(previous, dict) and all(previous.get(k) == record[k] for k in ("feature", "phase", "section")):
            old.unlink(missing_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            pending.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
            pending.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def load_plan_record(root: Path, plan_id: str, feature: str, phase: str, section: int | None, scope: dict) -> dict:
    """The record `--plan` wrote for this very feature/phase/section/scope, or a ValueError."""
    path = plan_record_path(root, plan_id)
    if path is None or not path.is_file():
        raise ValueError("--plan-id names no pre-launch plan record: run --plan first and launch with its prompts")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ValueError("the pre-launch plan record is unreadable") from None
    if (not isinstance(record, dict) or record.get("schema") != 1 or record.get("plan_id") != plan_id
            or (record.get("feature"), record.get("phase"), record.get("section"), record.get("scope_id"))
            != (feature, phase, section, scope.get("scope_id"))
            or not isinstance(record.get("identities"), dict) or not isinstance(record.get("prompts"), dict)):
        raise ValueError("the pre-launch plan record belongs to another feature, phase, section or scope")
    return record


def input_identity(git_cwd: Path, phase: str, section: int | None, scope: dict, plan) -> dict[str, str] | None:
    """One digest per required slot over everything its reviewer judged.

    Repo/worktree, HEAD, a digest of the whole worktree (tracked + untracked
    content, so uncommitted edits count), phase, section, the scope (files, range,
    referents), the slot's effective definition (plan row, definition file, agent
    instructions) and the toolkit version. Any failure to establish one of them
    returns None: an ambiguous identity never carries (decision D2).
    """
    try:
        snap = worktree_fingerprint.snapshot(Path(git_cwd).resolve())
    except worktree_fingerprint.GuardError:
        return None
    tree = hashlib.sha256(json.dumps(snap["entries"], sort_keys=True).encode()).hexdigest()
    plugin = Path(__file__).resolve().parents[1]
    try:
        version = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        return None
    common = {"worktree": str(Path(git_cwd).resolve()), "head": snap["head"], "tree": tree,
              "phase": phase, "section": section, "scope": scope, "toolkit": version}
    prompts = canonical_prompts(Path(git_cwd).resolve(), plan, scope)
    if prompts is None:
        return None
    risk = reviewer_plan.risk_profile(scope)
    identities = {}
    for item in plan:
        if not item.required:
            continue
        row = item.to_dict()
        definition = {
            "row": row,
            "prompt": hashlib.sha256(prompts[item.reviewer_id].encode("utf-8")).hexdigest(),
            "route": reviewer_plan.route_reviewer(item, risk),
            "definition": _file_digest(Path(row["definition"]["path"])) if row.get("definition") else None,
            "agent": _file_digest(plugin / "agents" / f"{item.reviewer_id}.md"),
        }
        identities[item.reviewer_id] = hashlib.sha256(
            json.dumps({**common, "slot": definition}, sort_keys=True).encode()).hexdigest()
    return identities


def previous_receipt(root: Path, feature: str, phase: str, section: int | None) -> dict | None:
    path = receipt_path(root, feature, section if phase == "run" else None)
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def exact_carry(root: Path, git_cwd: Path, feature: str, phase: str, section: int | None,
                scope: dict, plan, identities: dict[str, str] | None,
                prompts: dict[str, str] | None = None) -> dict[str, dict]:
    """PASS slots a previous receipt of this very phase/section lets this run reuse.

    The same predicate serves `--plan --carry` and `--collect --carry`. A slot
    carries only when its recorded identity equals the current one AND its PASS
    is authenticated again against Claude Code's own record of the Agent call
    (agent type, scope id, one JSON payload equal to the stored one). Receipts
    without per-slot identity, rows without a session or invocation, and any
    mismatch carry nothing.
    """
    receipt = previous_receipt(root, feature, phase, section)
    if (not identities or not prompts or receipt is None or receipt.get("feature") != feature or receipt.get("phase") != phase
            or receipt.get("section") != section or receipt.get("scope_id") != scope.get("scope_id")
            or not isinstance(receipt.get("reviewers"), list)):
        return {}
    carried: dict[str, dict] = {}
    for item in plan:
        if not item.required or item.reviewer_id not in identities:
            continue
        row = next((r for r in receipt["reviewers"] if isinstance(r, dict) and r.get("reviewer_id") == item.reviewer_id), None)
        provenance = row.get("provenance") if row else None
        if (item.reviewer_id not in prompts or not row or row.get("verdict") != "PASS" or row.get("status") != "complete"
                or row.get("identity") != identities[item.reviewer_id] or not isinstance(row.get("payload"), dict)
                or not isinstance(provenance, dict) or provenance.get("source") != "claude"
                or not isinstance(provenance.get("invocation_id"), str)
                or not isinstance(provenance.get("session"), str) or not provenance["session"]):
            continue
        try:
            again = panel_collect.collect(
                {item.reviewer_id: provenance["invocation_id"]}, {item.reviewer_id: item.scope_id},
                root=panel_collect.projects_dir(), session_id=provenance["session"], wait=0,
                prompts={item.reviewer_id: prompts[item.reviewer_id]},
            )[item.reviewer_id]
            normalized = reviewer_plan.normalize_reviewer_result(again.payload, item) \
                if again.state == panel_collect.COMPLETE else None
        except (OSError, TypeError, ValueError):
            continue
        if normalized is None or normalized.verdict != "PASS" or again.payload != row["payload"]:
            continue
        carried[item.reviewer_id] = {
            "invocation_id": f"carried:{provenance['invocation_id']}", "planned_reviewer_id": item.reviewer_id,
            "reviewer_id": item.reviewer_id, "payload": row["payload"],
            "carried_from": receipt.get("id"), "identity": identities[item.reviewer_id],
            "provenance": provenance,
        }
    return carried


def carried_envelopes(receipt: dict, plan, present: set[str], feature: str, phase: str,
                      head: str | None, git_cwd: Path) -> list[dict]:
    """PASS results a previous receipt lets this run reuse, or a ValueError.

    Reuse is legitimate only when the code the reviewer passed is the code being
    certified: the receipt's commit must be an ancestor of HEAD and the diff
    since it must touch no code path. Otherwise every reviewer runs again.
    """
    if receipt.get("feature") != feature or receipt.get("phase") not in RECEIPT_PHASES:
        raise ValueError("carry refused: the receipt belongs to another feature or phase")
    base = receipt.get("sha")
    if not base or not head:
        raise ValueError("carry refused: the receipt or HEAD has no commit to compare")
    if base != head:
        if git_out(["merge-base", "--is-ancestor", base, head], git_cwd) is None:
            raise ValueError(f"carry refused: receipt commit {base[:12]} is not an ancestor of HEAD")
        changed = (git_out(["diff", "--name-only", base, head], git_cwd) or "").splitlines()
        code = [path for path in changed if not NON_CODE_RE.search(path)]
        if code:
            raise ValueError(
                "carry refused: code changed since the receipt (" + ", ".join(code[:5])
                + ("…" if len(code) > 5 else "") + "); relaunch every reviewer"
            )
    carried = []
    for item in plan:
        if not item.required or item.reviewer_id in present:
            continue
        row = next((r for r in receipt.get("reviewers", []) if r.get("reviewer_id") == item.reviewer_id), None)
        if row and "identity" not in row and row.get("verdict") == "PASS" and isinstance(row.get("payload"), dict):
            carried.append({"invocation_id": f"carried:{base}", "planned_reviewer_id": item.reviewer_id,
                            "reviewer_id": item.reviewer_id,
                            "payload": row["payload"], "carried_from": base})
    return carried


PLACEHOLDER_VERDICT = "<copy the reviewer's verdict; legacy --results only>"
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,128}$")


def collect_command(args, required, plan_id: str | None = None) -> str:
    """The gate command --plan hands back: one static invocation, ids only."""
    section = f" --section {args.section}" if args.section is not None else ""
    worktree = f" --worktree {args.worktree}" if args.worktree else ""
    invocations = json.dumps({item.reviewer_id: "<agentId>" for item in required}, separators=(",", ":"))
    carry = " --carry" if args.carry else ""
    tail = f" --plan-id {plan_id}" if plan_id else ""
    return (f"python3 {Path(__file__).resolve()} --root {args.root} --phase {args.phase} "
            f"--feature {args.feature}{section}{worktree} --scope '<same scope>' "
            f"--collect{carry} --invocations '{invocations}' --wait 540{tail}")


def review_metrics(output: dict, collection, carried: dict) -> dict:
    """Consumption, duplicates and productivity per reviewer; measured from the transcripts, not estimated."""
    raw = [f for f in output.get("findings", []) if isinstance(f, dict)]
    unique = reviewer_plan.dedupe_findings(raw)
    owned: dict[str, int] = {}
    for finding in unique:
        owned[finding.get("reviewer")] = owned.get(finding.get("reviewer"), 0) + 1
    reviewers = {}
    for rid, collected in (collection or {}).items():
        usage = collected.usage or {}
        tokens = usage.get("tokens", 0)
        reviewers[rid] = {**usage, "findings": sum(1 for f in raw if f.get("reviewer") == rid),
                          "unique_findings": owned.get(rid, 0),
                          "unique_findings_per_100k_tokens": round(owned.get(rid, 0) * 100_000 / tokens, 2) if tokens else None}
    return {"reviewers": reviewers, "carried_slots": sorted(carried),
            "duplicate_findings": len(raw) - len(unique),
            "totals": {key: sum(r.get(key, 0) for r in reviewers.values()) for key in ("turns", "tokens", "seconds")}}


def collected_envelope(collected) -> dict:
    envelope = {"invocation_id": collected.invocation_id, "planned_reviewer_id": collected.reviewer_id,
                "payload": collected.payload if collected.payload is not None else {}}
    if collected.state != panel_collect.COMPLETE:
        envelope["collection_error"] = collected.reason or f"{collected.reviewer_id} was not collected"
    return envelope


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--phase", choices=sorted(reviewer_plan.VALID_PHASES), required=True)
    parser.add_argument("--feature", required=True)
    parser.add_argument("--scope", required=True, help="JSON scope object (see epilog)")
    parser.add_argument("--results", help="LEGACY: JSON list of result envelopes (see epilog); inside Claude Code use --collect")
    parser.add_argument("--collect", action="store_true",
                        help="read each reviewer's verdict from Claude Code's own records of the Agent calls named by --invocations")
    parser.add_argument("--invocations", help='(with --collect) JSON object {"<planned reviewer id>": "<agentId of its Agent call>", ...}')
    parser.add_argument("--wait", type=int, default=0,
                        help="(with --collect) seconds to keep polling for reviewers that have not delivered yet (max 3600)")
    parser.add_argument("--transcripts", type=Path,
                        help="(with --collect) Claude Code projects directory; default $CLAUDE_CONFIG_DIR/projects or ~/.claude/projects")
    parser.add_argument("--plan", action="store_true", help="print the planned reviewers and the --collect command, then exit")
    parser.add_argument("--section", type=int, help="(phase run) section number: writes its receipt and annotates tasks.md on PASS")
    parser.add_argument("--codex-handoff", help="JSON top-level Codex harness handoff")
    parser.add_argument("--worktree", type=Path, help="feature worktree for a Codex handoff")
    parser.add_argument("--referents", default="{}", help="JSON referent mapping for a Codex handoff")
    parser.add_argument("--baseline", help="optional harness pre-collection snapshot")
    parser.add_argument("--final-snapshot", help="optional harness post-collection snapshot")
    parser.add_argument("--solo", action="store_true")
    parser.add_argument("--plan-id", help="(with --collect) the plan_id --plan printed: ties the collection to the "
                                          "pre-launch record of identities and canonical prompts; --carry requires it")
    parser.add_argument(
        "--carry",
        action="store_true",
        help="reuse PASS verdicts from the change's previous receipt for reviewers not "
             "in --results/--invocations, when only non-code changed since (a re-review after doc fixes)",
    )
    args = parser.parse_args(argv)
    try:
        sdd_lifecycle.validate_feature_slug(args.feature)
        scope = json.loads(args.scope)
        if not isinstance(scope, dict):
            raise ValueError("scope must be an object")
        git_cwd = args.worktree or args.root
        attempt = os.environ.get("SDD_AUTO_ATTEMPT")
        if attempt and args.carry:
            raise ValueError("legacy carry cannot supply reviewer evidence for a delegated attempt")
        if attempt and not args.plan and (not args.collect or args.transcripts is not None):
            raise ValueError("a delegated attempt requires collection from the runtime's reviewer records")
        before_collection = git_out(["rev-parse", "HEAD"], git_cwd) if attempt else None
        binding = None
        if attempt:
            binding = attempt_binding(git_cwd, attempt, digest=os.environ.get(ATTEMPT_DIGEST_ENV))
            if (binding is None or binding["phase"] != args.phase or binding["section"] != args.section
                    or binding["feature"] != args.feature):
                raise ValueError("the panel does not match the launched attempt")
            expected = bound_scope(git_cwd, binding, before_collection)
            if expected is None:
                raise ValueError("HEAD is not a reviewable revision of the launched attempt "
                                 "(a section must commit its implementation on top of the launch base)")
            if not args.plan and scope != expected:
                raise ValueError("the panel scope differs from the launcher's expected scope")
            scope = expected
        plan = reviewer_plan.build_reviewer_plan(git_cwd, args.phase, scope, solo=args.solo)
        plan_carried: dict[str, dict] = {}
        interactive = not binding and not args.solo and not args.codex_handoff
        if args.plan and args.carry and interactive:
            plan_identities = input_identity(git_cwd, args.phase, args.section, scope, plan)
            plan_carried = exact_carry(args.root, git_cwd, args.feature, args.phase, args.section, scope, plan,
                                       plan_identities, canonical_prompts(git_cwd.resolve(), plan, scope))
        if args.plan:
            required = [item for item in plan if item.required and item.reviewer_id not in plan_carried]
            # Deterministic checks first: when the gate cannot pass, launch nothing.
            problems = [] if args.solo or args.codex_handoff else reviewer_plan.preflight(git_cwd.resolve(), scope, plan)
            if problems:
                print(json.dumps({"gate": "FAIL", "errors": problems, "preflight": {"ok": False, "errors": problems},
                                  "launch": []}, sort_keys=True))
                return 1
            risk = reviewer_plan.risk_profile(scope)
            routes = {item.reviewer_id: reviewer_plan.route_reviewer(item, risk) for item in plan if item.required}
            prompts = canonical_prompts(git_cwd.resolve(), plan, scope) if interactive else None
            plan_id = None
            if interactive and prompts is not None:
                identities_now = input_identity(git_cwd, args.phase, args.section, scope, plan)
                plan_id = uuid4().hex
                recorded = write_plan_record(git_cwd, {
                    "schema": 1, "plan_id": plan_id, "feature": args.feature, "phase": args.phase,
                    "section": args.section, "scope_id": scope.get("scope_id"),
                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "identities": identities_now or {}, "carried": sorted(plan_carried),
                    "prompts": {rid: hashlib.sha256(text.encode("utf-8")).hexdigest() for rid, text in prompts.items()},
                })
                if recorded is None:
                    plan_id = None
            print(json.dumps({
                "carried": [{"reviewer_id": rid, "from_receipt": c["carried_from"]} for rid, c in sorted(plan_carried.items())],
                "phase": args.phase, "feature": args.feature, "scope_id": scope.get("scope_id"),
                "reviewers": [item.to_dict() for item in plan],
                "preflight": {"ok": True, "errors": []}, "risk": risk, "plan_id": plan_id,
                **({"scope": scope, "prompt_scope": scope_prompt(scope)} if binding else {}),
                "launch": [{"agent": item.reviewer_id, "lens": item.lens, "scope_id": item.scope_id,
                            "model": routes[item.reviewer_id]["model"], "budget": routes[item.reviewer_id],
                            **({"prompt": prompts[item.reviewer_id]} if prompts and plan_id else {})}
                           for item in required],
                # The next command, verbatim: ids only, no verdict anywhere in it.
                "collect": {
                    "invocations": {item.reviewer_id: f"<agentId printed by the {item.reviewer_id} Agent call's result>"
                                    for item in required},
                    "command": collect_command(args, required, plan_id),
                },
                # Legacy --results shape, kept for harnesses that hand the gate the
                # reviewers' JSON themselves. The verdict is a placeholder the gate
                # refuses: a pre-filled PASS is an invitation to fabricate one.
                "example_results": [{
                    "invocation_id": f"<tool_use id of the {item.reviewer_id} Agent call>",
                    "planned_reviewer_id": item.reviewer_id,
                    "payload": {"reviewer_id": item.reviewer_id, "scope_id": item.scope_id, "lens": item.lens,
                                "verdict": PLACEHOLDER_VERDICT, "findings": [],
                                "evidence": list(scope.get("files", []))[:1], "status": "complete"},
                } for item in required],
            }, indent=2, sort_keys=True))
            return 0
        collection = None
        identities = None
        record = None
        exact: dict[str, dict] = {}
        session_id = None
        if args.collect:
            if args.results is not None or args.codex_handoff or args.solo:
                raise ValueError("--collect excludes --results, --codex-handoff and --solo")
            if args.invocations is None:
                raise ValueError("--collect needs --invocations '{\"<reviewer id>\": \"<agentId>\", ...}' (see --plan)")
            invocations = json.loads(args.invocations)
            if not isinstance(invocations, dict) or any(not isinstance(k, str) or not isinstance(v, str)
                                                        for k, v in invocations.items()):
                raise ValueError("--invocations must be a JSON object of reviewer id -> agentId strings")
            required_ids = {item.reviewer_id for item in plan if item.required}
            unexpected = sorted(set(invocations) - required_ids)
            if unexpected:
                raise ValueError("--invocations names reviewers the plan does not: " + ", ".join(unexpected))
            if not 0 <= args.wait <= 3600:
                raise ValueError("--wait must be between 0 and 3600 seconds")
            if args.carry and not args.plan_id and not binding:
                raise ValueError("--carry needs the --plan-id printed by --plan: a PASS carries only "
                                 "when its identity was recorded before launch")
        elif args.results is None:
            raise ValueError("--results is required (use --plan to see the expected shape)")
        if args.phase == "run" and args.section is None:
            raise ValueError("--section N is required for phase run: the gate writes the section's receipt and annotation")
        if args.collect:
            session_id = str(UUID(hex=attempt)) if binding else os.environ.get("CLAUDE_CODE_SESSION_ID") or None
            if session_id is not None and not SESSION_ID_RE.match(session_id):
                raise ValueError("CLAUDE_CODE_SESSION_ID is not a session id")
            record = None
            prompts = None
            risk = reviewer_plan.risk_profile(scope)
            routes = {item.reviewer_id: reviewer_plan.route_reviewer(item, risk) for item in plan if item.required}
            if not binding:
                identities = input_identity(git_cwd, args.phase, args.section, scope, plan)
                prompts = canonical_prompts(git_cwd.resolve(), plan, scope)
                if args.plan_id:
                    record = load_plan_record(git_cwd, args.plan_id, args.feature, args.phase, args.section, scope)
                    if (identities is None or prompts is None or record["identities"] != identities
                            or record["prompts"] != {rid: hashlib.sha256(t.encode("utf-8")).hexdigest()
                                                     for rid, t in prompts.items()}):
                        raise ValueError("the reviewed inputs changed between --plan and --collect: the reviewers "
                                         "judged other inputs than the ones being certified; plan and launch again")
                if args.carry and not args.solo and not args.codex_handoff:
                    exact = {rid: c for rid, c in exact_carry(args.root, git_cwd, args.feature, args.phase,
                                                              args.section, scope, plan, identities, prompts).items()
                             if rid not in invocations}
            scopes = {item.reviewer_id: item.scope_id for item in plan}
            # Time budget: never wait longer than the slowest slot's own allowance.
            wait = min(args.wait, max((r["max_seconds"] for r in routes.values()), default=args.wait)) if not binding else args.wait
            collection = panel_collect.collect(
                invocations, scopes,
                root=Path(binding["projects"]) if binding else (args.transcripts or panel_collect.projects_dir()),
                session_id=session_id, wait=wait, native_scope=scope_prompt(scope) if binding else None,
                prompts=prompts if record is not None else None,
            )
            if not binding:
                # Token/turn/time budgets are effective: a spent budget is an unavailable slot, never an approval.
                for rid, collected in collection.items():
                    over = reviewer_plan.budget_violation(routes[rid], collected.usage) if rid in routes else None
                    if over and collected.state == panel_collect.COMPLETE:
                        collected.state, collected.payload, collected.reason = panel_collect.FAILED, None, over
            raw_results = [collected_envelope(c) for c in collection.values()]
            if not binding and input_identity(git_cwd, args.phase, args.section, scope, plan) != identities:
                raise ValueError("the reviewed worktree changed during panel collection")
        else:
            raw_results = json.loads(args.results)
            if not isinstance(raw_results, list):
                raise ValueError("results must be a list")
        head = git_out(["rev-parse", "HEAD"], git_cwd)
        if attempt and (not before_collection or head != before_collection):
            raise ValueError("HEAD changed during panel collection")
        if args.carry and not args.solo and not args.codex_handoff:
            # The trusted key decides presence too: an envelope without the
            # self-declared top-level reviewer_id (the minimal --plan shape) must
            # not be mistaken for an absent reviewer and doubled by a carry.
            present = {e.get("planned_reviewer_id") or e.get("reviewer_id")
                       for e in raw_results if isinstance(e, dict)}
            raw_results = raw_results + [c for rid, c in exact.items() if rid not in present]
            present |= set(exact)
            previous = previous_receipt(args.root, args.feature, args.phase, args.section)
            if previous is None:
                raise ValueError("carry refused: no previous receipt for this change")
            if args.phase != "run" and not exact:
                raw_results = raw_results + carried_envelopes(
                    previous, plan, present, args.feature, args.phase, head, git_cwd,
                )
        if args.collect:
            # A planned reviewer neither collected nor carried is a missing
            # result, attributed to it — not a malformed command.
            present = {e["planned_reviewer_id"] for e in raw_results}
            raw_results += [{"invocation_id": "none", "planned_reviewer_id": item.reviewer_id, "payload": {},
                             "collection_error": f"no invocation id was passed for {item.reviewer_id}"}
                            for item in plan if item.required and item.reviewer_id not in present]
        if args.solo:
            panel = reviewer_plan.PanelResult(plan, [], "FAIL", ["solo bypass cannot produce panel PASS"])
        elif args.codex_handoff:
            if not args.worktree:
                raise ValueError("--worktree is required with --codex-handoff")
            handoff = json.loads(args.codex_handoff)
            panel = reviewer_plan.dispatch_codex_panel(plan, handoff, args.feature, args.worktree,
                                                       json.loads(args.referents),
                                                       baseline=args.baseline,
                                                       final_snapshot=args.final_snapshot)
        else:
            required_items = [p for p in plan if p.required]
            if len(raw_results) != len(required_items):
                raise ValueError("result collection is incomplete or contains extra results")
            results = []
            by_identity = {}
            for envelope in raw_results:
                if not isinstance(envelope, dict) or not isinstance(envelope.get("payload"), dict):
                    raise ValueError("result envelope is not {invocation_id, planned_reviewer_id, payload}: build it from --plan")
                if not envelope.get("invocation_id"):
                    raise ValueError("result envelope lacks invocation_id (the Agent tool_use id)")
                if not isinstance(envelope.get("planned_reviewer_id"), str):
                    if isinstance(envelope.get("reviewer_id"), str):
                        raise ValueError(
                            f"result envelope for {envelope['reviewer_id']!r} carries reviewer_id but no "
                            "planned_reviewer_id: the trusted identity is the agent type you launched "
                            "for that slot (pre-0.54.1 shape; see --plan)"
                        )
                    raise ValueError("result collection lacks trusted Claude invocation identity (planned_reviewer_id)")
                # Trusted binding is which Agent call this is (`planned_reviewer_id`,
                # set by the caller from the subagent it launched) — never the
                # reviewer's own self-declared `reviewer_id`, which two reviewers
                # can report identically or swapped without either being malicious.
                identity = envelope["planned_reviewer_id"]
                if identity in by_identity:
                    raise ValueError("duplicate reviewer identity")
                by_identity[identity] = envelope
            if set(by_identity) != {item.reviewer_id for item in required_items}:
                raise ValueError("result collection contains an unexpected or missing reviewer")
            for item in required_items:
                envelope = by_identity[item.reviewer_id]
                if envelope.get("collection_error"):
                    results.append(reviewer_plan.synthesize_unavailable_result(item, str(envelope["collection_error"])))
                    continue
                try:
                    results.append(reviewer_plan.normalize_reviewer_result(envelope["payload"], item))
                except (TypeError, ValueError) as exc:
                    results.append(reviewer_plan.synthesize_unavailable_result(item, str(exc)))
            panel = reviewer_plan.evaluate_panel_gate(plan, results)
        receipt, receipt_id, annotated = write_receipt(
            args.root, args.feature, args.phase, scope, panel, head, section=args.section, worktree=git_cwd,
            invocations=invocations if binding and collection is not None else None, binding=binding,
            identities=identities if collection is not None and not binding and args.transcripts is None
            and record is not None else None,
            usage={rid: c.usage for rid, c in collection.items() if c.usage} if collection is not None else None,
            provenance=({**{rid: {"source": "claude", "invocation_id": inv, "session": session_id}
                            for rid, inv in invocations.items()},
                         **{rid: c["provenance"] for rid, c in exact.items()}}
                        if collection is not None and not binding else None),
        )
        output = panel.to_dict(root=git_cwd, feature=args.feature)
        output["metrics"] = review_metrics(output, collection, exact)
        output["findings"] = reviewer_plan.dedupe_findings(output.get("findings", []))
        if args.phase == "run" and panel.passed and receipt is not None and not annotated:
            # A recorded section PASS exists only with its annotation on the bound worktree's heading.
            output["gate"] = "FAIL"
            output["errors"] = [*output["errors"], f"the '## {args.section}.' heading could not be annotated"]
        output["receipt"] = str(receipt) if receipt else None
        output["receipt_id"] = receipt_id
        output["annotated"] = annotated
        output["sha"] = head
        output["carried"] = sorted(exact)
        if collection is not None:
            output["collection"] = [c.to_dict() for c in collection.values()]
        print(json.dumps(output, sort_keys=True))
        return 0 if output["gate"] == "PASS" else 1
    except (OSError, TypeError, ValueError, sdd_lifecycle.LifecycleError) as exc:
        print(json.dumps({"gate": "FAIL", "errors": [str(exc)]}, sort_keys=True))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
