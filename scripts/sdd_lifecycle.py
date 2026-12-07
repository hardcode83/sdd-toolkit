#!/usr/bin/env python3
"""Minimal lifecycle state and merge gate for SDD changes."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Callable


STATES = {
    "ACTIVE",
    "LOCAL_VERIFIED",
    "READY_FOR_PR",
    "PR_OPEN",
    "MERGED",
    "ARCHIVED",
    "CANCELLED",
}
STATE_FIELDS = (
    "schema",
    "state",
    "local_review",
    "repository",
    "base_branch",
    "head_branch",
    "implementation_sha",
    "pr_number",
    "pr_url",
    "pr_state",
    "merge_evidence",
    "merge_sha",
)
# How a merge was proven. All three are objective facts, never agent narrative:
#   pr         — GitHub reports the associated Pull Request as MERGED.
#   ancestor   — git proves the reviewed implementation SHA is contained in the
#                base branch (trunk-based, local merges, non-GitHub remotes).
#   equivalent — the base carries the same change under a different SHA, because
#                it was squashed or rebased in. `merge_sha` is the base commit
#                that matched; for the other kinds it is the merge commit /
#                base tip.
MERGE_EVIDENCE_KINDS = {"pr", "ancestor", "equivalent"}
PR_FIELDS = (
    "repository",
    "base_branch",
    "head_branch",
    "implementation_sha",
    "pr_number",
    "pr_url",
)
TASK_RE = re.compile(r"^\s*-\s+\[([ xX])\]")
# A task only a human (or an environment the flow cannot reach) can perform:
# `- [ ] 4.3 Manual browser check <!-- manual -->`. Left unchecked, it does not
# block READY_FOR_PR when a `deferred` BLOCKED entry names it; archive still
# requires it done (ADR 0006).
MANUAL_RE = re.compile(r"<!--\s*manual\s*-->", re.IGNORECASE)
TASK_ID_RE = re.compile(r"^\s*-\s+\[[ xX]\]\s+(?P<id>\d+(?:\.\d+)+)\b")
# The three entry types of shared rule 5. `decision` needs a human before the
# change can move; `deferred` (resumable work) and `assumed` (a choice auto took
# with a declared recommendation, vetoable at the PR) travel with the PR and are
# acknowledged by deleting them before archive. An entry whose type cannot be
# read is treated as a decision: the gate fails closed.
BLOCKED_TYPES = ("decision", "deferred", "assumed")
BLOCKED_TYPE_LINE_RE = re.compile(
    r"\b(?:type|tipo)\b[^A-Za-z]{0,12}(decision|deferred|assumed)\b", re.IGNORECASE
)
BLOCKED_TYPE_WORD_RE = re.compile(r"\b(decision|deferred|assumed)\b", re.IGNORECASE)
BLOCKED_RESOLVED_RE = re.compile(r"\b(DELETED|RESOLVED|RESUELT[OA])\b")
BLOCKED_TASK_REF_RE = re.compile(r"\b(\d+\.\d+)\b")
ROADMAP_ENTRY_RE = re.compile(r"^(?P<prefix>\s*-\s+)\[(?P<checked>[ xX])\](?P<body>.*)$")
CHANGE_POINTER_RE = re.compile(
    r"(?P<path>(?:sdd/)?changes/(?:archive/)?[A-Za-z0-9._-]+/?)"
)
PR_URL_RE = re.compile(
    r"^https://github\.com/(?P<repository>[^/]+/[^/]+)/pull/(?P<number>\d+)/?$"
)
# Fixed diff rendering so the same change fingerprints identically wherever it
# landed: no color/external drivers, no rename detection, and zero context so
# unrelated edits near the change cannot alter the result.
DIFF_OPTIONS = ("--no-color", "--no-ext-diff", "--no-renames", "--unified=0")
# A squash or rebase lands among the commits that reached the base after the
# branch point. Scanning all of history would be unbounded; this cap keeps the
# check cheap, and a miss says explicitly how far back it looked.
EQUIVALENCE_SCAN_LIMIT = 200
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
FEATURE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
LIFECYCLE_SUBJECT_RE = re.compile(
    r"^chore\(sdd\): lifecycle (?P<feature>[^ ]+) (?P<transition>[^ ]+)$"
)
# Bookkeeping the flow itself writes after the anchor: the usage ledgers. A
# review that synced its metrics after `mark-ready` used to produce a commit the
# suffix rejected, and the fix on record was `git reset --soft HEAD~1` (ADR 0008,
# adenda). A metrics-only commit — these two paths and nothing else — is
# authorized instead, whatever its subject says about metrics.
METRICS_SUBJECT_RE = re.compile(r"^(sdd|chore)\((?:sdd|(?P<feature>[^)]+))\):.*\bmetrics\b.*$", re.IGNORECASE)


def metrics_paths(feature: str) -> set[str]:
    return {f"sdd/changes/{feature}/metrics.md", "sdd/metrics.md"}


# The one commit on a feature branch that is neither implementation nor a
# lifecycle transition: the base branch merged in, so an open PR stays mergeable
# while other features land. Merge and never rebase — `implementation_sha` is the
# reviewed anchor every later gate reads, and a rebase would rewrite it out of
# existence.
SYNC_SUBJECT_RE = re.compile(
    r"^chore\(sdd\): sync (?P<feature>[^ ]+) (?P<base>[^ @]+)@(?P<sha>[0-9a-f]{7,40})$"
)
# Files whose merge is decidable without judgement: append-only bookkeeping where
# each side only ever adds its own line, which is exactly what ADR 0001 shaped
# the roadmap for. Everything else — code, specs, docs — is resolved by whoever
# ran the command, never here.
UNION_MERGE_PATHS = ("sdd/roadmap.md", "sdd/metrics.md")
# A rebase resolves one commit at a time, so the loop is bounded by commits, not
# by attempts. The cap is a runaway backstop, never a real limit.
MAX_INTEGRATION_ROUNDS = 50
LIFECYCLE_TRANSITIONS = {
    ("ACTIVE", "LOCAL_VERIFIED"),
    ("LOCAL_VERIFIED", "READY_FOR_PR"),
    ("READY_FOR_PR", "PR_OPEN"),
    # A PR that was already merged can be recorded before the local state has
    # observed it as OPEN. It is still a lifecycle-only transition.
    ("READY_FOR_PR", "MERGED"),
    # Recertification: re-anchor the reviewed `implementation_sha` on the same
    # open PR after a functional fix. The canonical state stays PR_OPEN; the
    # transition is a self-loop authorized only by the dedicated branch in
    # `classify_lifecycle_commit` (D5 of post-pr-recertification).
    ("PR_OPEN", "PR_OPEN"),
}
Runner = Callable[..., subprocess.CompletedProcess[str]]


class LifecycleError(RuntimeError):
    """Actionable lifecycle failure."""


def state_path(change: Path) -> Path:
    return change / "STATE.md"


def validate_feature_slug(feature: str) -> str:
    """Return a safe single-directory feature identifier."""
    if (
        not feature
        or feature in {".", ".."}
        or ".." in feature
        or "/" in feature
        or "\\" in feature
        or not FEATURE_RE.fullmatch(feature)
    ):
        raise LifecycleError(
            "Feature must be one safe directory name without traversal or aliases."
        )
    return feature


def repo_root(root: Path, runner: Runner = subprocess.run) -> Path:
    return Path(
        run_command(["git", "rev-parse", "--show-toplevel"], root, runner)
        .stdout.strip()
    )


def lifecycle_path(root: Path, feature: str, runner: Runner = subprocess.run) -> str:
    validate_feature_slug(feature)
    repository = repo_root(root, runner)
    expected = (repository / "sdd" / "changes" / feature / "STATE.md").resolve()
    return expected.relative_to(repository.resolve()).as_posix()


def status_paths(root: Path, runner: Runner = subprocess.run) -> list[tuple[str, str]]:
    result = run_command(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"], root, runner
    )
    paths: list[tuple[str, str]] = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        code = line[:2]
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        paths.append((code, path))
    return paths


def ensure_clean_or_only_expected_state(
    root: Path, expected_path: str, runner: Runner = subprocess.run
) -> None:
    """Reject user changes before the helper takes ownership of STATE.md."""
    for code, path in status_paths(root, runner):
        if path != expected_path:
            raise LifecycleError(
                "Worktree or index contains changes outside the lifecycle STATE.md "
                f"allowlist: {path}."
            )
        # A staged STATE change belongs to the user (or an earlier operation),
        # so never silently replace it. The helper may consume only its own
        # canonical, unstaged state written by the preceding lifecycle command.
        if code[0] != " " and code[0] != "?":
            raise LifecycleError(
                "STATE.md already has staged changes; refusing to overwrite them."
            )


def state_from_text(text: str, label: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise LifecycleError(f"{label} must start with YAML-style frontmatter.")
    data: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return data
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            raise LifecycleError(f"Invalid lifecycle metadata line in {label}: {line}")
        key, value = line.split(":", 1)
        key = key.strip()
        if key in data:
            raise LifecycleError(f"Duplicate lifecycle key '{key}' in {label}.")
        data[key] = value.strip()
    raise LifecycleError(f"{label} has no closing frontmatter delimiter.")


def commit_state_text(
    root: Path, commit: str, path: str, runner: Runner = subprocess.run
) -> str:
    return run_command(["git", "show", f"{commit}:{path}"], root, runner).stdout


def ensure_parent_state_matches(
    root: Path,
    change: Path,
    expected_before: str,
    runner: Runner = subprocess.run,
) -> None:
    """Require the working STATE and HEAD's STATE to share a transition source."""
    expected_path = lifecycle_path(root, change.name, runner)
    local = read_state(change)
    if not local:
        raise LifecycleError(f"{expected_path} is missing a readable local STATE.md.")
    local_state = local.get("state", "")
    try:
        parent = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
        parent_text = commit_state_text(root, parent, expected_path, runner)
        parent_state = state_from_text(parent_text, f"{parent}:{expected_path}")
        parent_state_name = parent_state.get("state", "")
    except Exception as error:
        raise LifecycleError(
            "Lifecycle state continuity mismatch before transition: "
            f"expected {expected_before}, local STATE.md={local_state or '(missing)'}, "
            "parent Git STATE.md=invalid or missing; refusing to continue. "
            f"Details: {error}"
        ) from error
    mismatches = [
        field
        for field in STATE_FIELDS
        if local.get(field, "") != parent_state.get(field, "")
    ]
    if local_state != expected_before or parent_state_name != expected_before or mismatches:
        detail = (
            ", differing fields: " + ", ".join(mismatches)
            if mismatches
            else ""
        )
        raise LifecycleError(
            "Lifecycle state continuity mismatch before transition: "
            f"expected {expected_before}, local STATE.md={local_state or '(missing)'}, "
            f"parent Git STATE.md={parent_state_name or '(missing)'}{detail}; "
            "refusing to continue."
        )


def restore_state_bytes(path: Path, original_exists: bool, original_bytes: bytes) -> None:
    """Restore the pre-commit STATE bytes without changing user-owned paths."""
    if original_exists:
        path.write_bytes(original_bytes)
    elif path.exists():
        path.unlink()


def lifecycle_commit(
    root: Path,
    feature: str,
    transition: str,
    data: dict[str, str],
    runner: Runner = subprocess.run,
    body_lines: list[str] | None = None,
) -> str:
    """Persist one lifecycle transition as one STATE-only commit.

    The helper owns only the canonical STATE bytes it is asked to write. It
    refuses unrelated dirty/staged paths, never rewrites history, and restores
    its temporary staging/bytes if the commit command fails.

    Optional `body_lines` are appended as additional `-m` paragraphs (e.g.
    `SDD-Prior-Implementation-SHA: <old>` for traceability); they are not
    classified by the lifecycle commit classifier — only the subject and the
    canonical `SDD-Lifecycle-Feature` trailer are.
    """
    expected_path = lifecycle_path(root, feature, runner)
    ensure_clean_or_only_expected_state(root, expected_path, runner)
    try:
        expected_before, _ = transition.split("->", 1)
    except ValueError as error:
        raise LifecycleError(f"Invalid lifecycle transition '{transition}'.") from error
    change = active_change(root, feature)
    ensure_parent_state_matches(root, change, expected_before, runner)
    path = repo_root(root, runner) / expected_path
    current_state = read_state(change)
    if not current_state or (change / "STATE.md").read_text(encoding="utf-8") != render_state(current_state):
        raise LifecycleError(
            "STATE.md has pre-existing edits; refusing to overwrite lifecycle metadata."
        )
    original_exists = path.exists()
    original_bytes = path.read_bytes() if original_exists else b""
    parent = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    try:
        write_state(path.parent, data)
        run_command(["git", "add", "--", expected_path], root, runner)
        subject = f"chore(sdd): lifecycle {feature} {transition}"
        commit_args: list[str] = [
            "git",
            "commit",
            "--only",
            "-m",
            subject,
            "-m",
            f"SDD-Lifecycle-Feature: {feature}",
        ]
        for line in body_lines or []:
            commit_args.extend(["-m", line])
        commit_args.append("--")
        commit_args.append(expected_path)
        result = runner(
            commit_args,
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()
            raise LifecycleError(
                f"git commit failed: {detail or 'unknown error'}"
            )
    except Exception as commit_error:
        rollback_errors: list[str] = []
        try:
            run_command(["git", "restore", "--staged", "--", expected_path], root, runner)
        except Exception as error:
            rollback_errors.append(f"staging restoration failed: {error}")
        try:
            restore_state_bytes(path, original_exists, original_bytes)
        except Exception as error:
            rollback_errors.append(f"STATE.md byte restoration failed: {error}")
        if rollback_errors:
            raise LifecycleError(
                "Lifecycle commit failed and rollback is incomplete: "
                + "; ".join(rollback_errors)
            ) from commit_error
        raise
    child = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    if child == parent:
        raise LifecycleError("Lifecycle commit did not advance HEAD.")
    return child


def read_state(change: Path) -> dict[str, str] | None:
    path = state_path(change)
    if not path.is_file():
        return None
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not lines or lines[0].strip() != "---":
        raise LifecycleError(f"{path} must start with YAML-style frontmatter.")
    data: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            raise LifecycleError(f"Invalid lifecycle metadata line in {path}: {line}")
        key, value = line.split(":", 1)
        key = key.strip()
        if key in data:
            raise LifecycleError(f"Duplicate lifecycle key '{key}' in {path}.")
        data[key] = value.strip()
    else:
        raise LifecycleError(f"{path} has no closing frontmatter delimiter.")
    return data


def render_state(data: dict[str, str]) -> str:
    normalized = {field: data.get(field, "") for field in STATE_FIELDS}
    normalized["schema"] = normalized["schema"] or "1"
    lines = ["---"]
    lines.extend(
        f"{field}: {normalized[field]}" if normalized[field] else f"{field}:"
        for field in STATE_FIELDS
    )
    lines.extend(
        [
            "---",
            "",
            "# Change lifecycle",
            "",
            "Managed by the SDD lifecycle commands. Do not infer remote state without",
            "checking the associated Pull Request.",
            "",
        ]
    )
    return "\n".join(lines)


def write_state(change: Path, data: dict[str, str]) -> bool:
    path = state_path(change)
    content = render_state(data)
    if path.is_file() and path.read_text(encoding="utf-8") == content:
        return False
    path.write_text(content, encoding="utf-8")
    return True


def active_change(root: Path, feature: str) -> Path:
    validate_feature_slug(feature)
    change = root / "sdd" / "changes" / feature
    if not change.is_dir():
        raise LifecycleError(
            f"Active change '{feature}' was not found at sdd/changes/{feature}/."
        )
    return change


def archived_change(root: Path, feature: str) -> Path | None:
    archive = root / "sdd" / "changes" / "archive"
    matches = sorted(archive.glob(f"????-??-??-{feature}")) if archive.is_dir() else []
    if len(matches) > 1:
        raise LifecycleError(f"Multiple archives found for change '{feature}'.")
    return matches[0] if matches else None


def task_blocks(lines: list[str]) -> list[tuple[int, str, str]]:
    """(line number, checkbox line, whole item) for every task in tasks.md.

    A task item is its `- [ ]` line plus the indented continuation lines under
    it — real tasks wrap over several lines, and a marker like `<!-- manual -->`
    at the end of the description is still the task's marker (a review fork had
    to move one onto the checkbox line for the gate to see it, ADR 0008).
    """
    blocks: list[tuple[int, str, str]] = []
    current: list[str] | None = None
    start = 0
    for line_number, line in enumerate(lines, start=1):
        if TASK_RE.match(line):
            if current is not None:
                blocks.append((start, current[0].strip(), "\n".join(current)))
            current, start = [line], line_number
        elif current is not None and line.strip() and line[:1].isspace() and not line.lstrip().startswith("#"):
            current.append(line)
        else:
            if current is not None:
                blocks.append((start, current[0].strip(), "\n".join(current)))
            current = None
    if current is not None:
        blocks.append((start, current[0].strip(), "\n".join(current)))
    return blocks


def incomplete_tasks(change: Path) -> list[tuple[int, str]]:
    """Open tasks as (line number, whole item text) — see `task_blocks`."""
    tasks = change / "tasks.md"
    if not tasks.is_file():
        raise LifecycleError(f"{tasks} is required before lifecycle verification.")
    pending: list[tuple[int, str]] = []
    lines = tasks.read_text(encoding="utf-8", errors="replace").splitlines()
    for line_number, first, block in task_blocks(lines):
        match = TASK_RE.match(first)
        if match and match.group(1) == " ":
            pending.append((line_number, block))
    return pending


@dataclass
class BlockedEntry:
    """One item of the change's pending queue (shared rule 5)."""

    title: str
    kind: str  # decision | deferred | assumed | unknown
    line: int
    body: str
    tasks: tuple[str, ...]

    @property
    def blocks_locally(self) -> bool:
        """Whether this entry stops READY_FOR_PR. An unreadable type does: the
        gate fails closed rather than guess that a human already decided."""
        return self.kind in {"decision", "unknown"}

    def to_dict(self) -> dict[str, object]:
        return {
            "title": self.title,
            "type": self.kind,
            "line": self.line,
            "tasks": list(self.tasks),
            "blocks_locally": self.blocks_locally,
        }


def _classify_blocked(text: str) -> str:
    explicit = BLOCKED_TYPE_LINE_RE.search(text)
    if explicit:
        return explicit.group(1).lower()
    words = {match.group(1).lower() for match in BLOCKED_TYPE_WORD_RE.finditer(text)}
    if len(words) == 1:
        return words.pop()
    return "unknown"


def blocked_entries(change: Path) -> list[BlockedEntry]:
    """Parse `BLOCKED.md` leniently, one entry per `## ` heading.

    Entries were written by hand for months in several shapes (`- **type**:
    deferred`, `**Type:** decision`, `· **Tipo**: deferred`, a heading like
    `## ops · run · decision — …`), so the parser reads the type from a
    type/tipo line first, then from the only type word the entry uses, and
    reports `unknown` otherwise. A heading marked DELETED/RESOLVED is a
    resolved item kept for the record and is skipped. `sdd_lifecycle.py block`
    writes the canonical shape so new entries never need the leniency.
    """
    path = change / "BLOCKED.md"
    if not path.is_file():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if not "".join(lines).strip():
        return []
    sections: list[tuple[int, str, list[str]]] = []
    current: tuple[int, str, list[str]] | None = None
    for number, line in enumerate(lines, start=1):
        if line.startswith("## "):
            current = (number, line[3:].strip(), [])
            sections.append(current)
        elif current is not None:
            current[2].append(line)
    if not sections:
        # No headings at all: the file is one entry (a top-level title does not count).
        body = [line for line in lines if not line.startswith("# ")]
        if not "".join(body).strip():
            return []
        title = next((line.strip() for line in body if line.strip()), "BLOCKED")
        text = "\n".join(body)
        return [
            BlockedEntry(
                title[:120],
                _classify_blocked(text),
                1,
                text,
                tuple(sorted(set(BLOCKED_TASK_REF_RE.findall(text)))),
            )
        ]
    entries: list[BlockedEntry] = []
    for number, title, body_lines in sections:
        if BLOCKED_RESOLVED_RE.search(title):
            continue
        body = "\n".join(body_lines)
        text = title + "\n" + body
        entries.append(
            BlockedEntry(
                title,
                _classify_blocked(text),
                number,
                body,
                tuple(sorted(set(BLOCKED_TASK_REF_RE.findall(text)))),
            )
        )
    return entries


def ensure_local_gates(change: Path, *, strict: bool = False) -> None:
    """The local gate every milestone shares.

    Non-strict (`mark-local-verified`, `mark-ready`, `mark-recertified`,
    `record-pr`): every task checked — except a `<!-- manual -->` task named by
    a `deferred` entry — and no `decision` (or unreadable) entry in
    `BLOCKED.md`. `deferred` and `assumed` entries travel with the PR.
    Strict (`verify-merge`, the archive path): every task checked and no entry
    at all — the archive is where the queue must be empty.
    """
    entries = blocked_entries(change)
    deferred = [entry for entry in entries if entry.kind == "deferred"]
    uncovered: list[tuple[int, str]] = []
    for line_number, text in incomplete_tasks(change):
        task = TASK_ID_RE.match(text.splitlines()[0] if text else text)
        covered = (
            not strict
            and MANUAL_RE.search(text) is not None
            and task is not None
            and any(task.group("id") in entry.tasks for entry in deferred)
        )
        if not covered:
            uncovered.append((line_number, text))
    if uncovered:
        lines = ", ".join(str(line) for line, _ in uncovered)
        hint = (
            " A task only a human can perform may stay open through the PR if it "
            "carries `<!-- manual -->` and a `deferred` BLOCKED entry names it "
            "(`sdd_lifecycle.py block <feature> --type deferred --task N.M …`)."
            if not strict
            else " The archive requires every task done, manual ones included."
        )
        raise LifecycleError(
            f"Change has {len(uncovered)} incomplete task(s) at tasks.md line(s) "
            f"{lines}. Complete and verify them before continuing.{hint}"
        )
    blocking = entries if strict else [entry for entry in entries if entry.blocks_locally]
    if blocking:
        listed = "; ".join(f"{entry.kind}: {entry.title}" for entry in blocking[:5])
        what = (
            "BLOCKED.md contains unresolved work. Resolve it before continuing."
            if strict
            else "BLOCKED.md contains unresolved work that needs a human "
            "(`decision`, or an entry whose type cannot be read). Resolve it "
            "before continuing."
        )
        raise LifecycleError(f"{what} Entries: {listed}")


PANEL_RECEIPT_PHASES = {"review", "auto"}


def panel_receipt_path(
    root: Path, feature: str, runner: Runner = subprocess.run, *, section: int | None = None,
) -> Path:
    """`<git common dir>/sdd/receipts/<feature>.json` — machine-local, shared by
    every worktree, invisible to `git status` (the same home as the session
    registry). `reviewer_panel.py` writes it; the lifecycle reads it."""
    validate_feature_slug(feature)
    if section is not None and (type(section) is not int or section <= 0):
        raise LifecycleError("Panel section must be a positive integer.")
    common = run_command(["git", "rev-parse", "--git-common-dir"], root, runner).stdout.strip()
    name = f"{feature}.json" if section is None else f"{feature}-run-{section}.json"
    return (root / common).resolve() / "sdd" / "receipts" / name


@contextmanager
def review_lock(root: Path, feature: str, runner: Runner = subprocess.run):
    """Serialize review milestones and publication of receipts for one feature."""
    try:
        import fcntl
    except ImportError as error:
        raise LifecycleError("Review writes require filesystem locking on this platform.") from error
    path = panel_receipt_path(root, feature, runner).with_suffix(".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a")
    except OSError as error:
        raise LifecycleError(f"Cannot open the review lock for {feature}: {error}") from error
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError as error:
            raise LifecycleError(f"Cannot acquire the review lock for {feature}: {error}") from error
        yield


def panel_receipt(
    root: Path, feature: str, runner: Runner = subprocess.run, *, section: int | None = None,
) -> dict | None:
    """The panel verdict `reviewer_panel.py` left for this change or section."""
    try:
        path = panel_receipt_path(root, feature, runner, section=section)
    except LifecycleError:
        return None
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def launcher_binding(root: Path, attempt: str, digest: str | None = None) -> dict | None:
    """The delegated attempt's binding, verified against the launcher's digest.

    The digest comes from the launcher: argv for `recover-review`, the
    environment inside the delegated session. The binding file itself is never
    authority: the delegated process can rewrite it.
    """
    from reviewer_panel import ATTEMPT_DIGEST_ENV, attempt_binding

    return attempt_binding(root, attempt, digest=digest or os.environ.get(ATTEMPT_DIGEST_ENV))


def recomputed_scope_matches(change: Path, root: Path, receipt: dict, binding: dict) -> bool:
    """Outside the launcher channel, the bound scope must equal what git yields.

    The base branch and the PR_OPEN anchor come from the lifecycle state (and
    `origin/HEAD` when published), never from the binding. An empty or narrowed
    scope, an unresolvable base or a base that is the attempt's own branch fails closed.
    """
    from reviewer_panel import expected_scope

    state = read_state(change) or {}
    try:
        base_branch = default_base(root, state)
    except (LifecycleError, OSError, ValueError):
        return False
    published = git_text(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root) or ""
    if published.startswith("origin/") and published[len("origin/"):] != base_branch:
        return False
    if (not isinstance(base_branch, str) or not base_branch or base_branch != binding.get("base_branch")
            or base_branch == binding.get("branch")):
        return False
    # Both candidates come from git and the lifecycle state, never from the binding:
    # the plain merge-base with the base branch, or (after PR_OPEN) the recorded anchor.
    anchors = [None]
    if state.get("state") == "PR_OPEN" and state.get("implementation_sha"):
        anchors.append(state["implementation_sha"])
    for anchor in anchors:
        scope = expected_scope(root, change.name, binding["scope_id"], receipt["sha"], base_branch, anchor)
        if scope and scope["files"] and binding.get("scope") == scope and receipt.get("scope") == scope:
            return True
    return False


# The binding `recover_review` verified against the launcher's digest. While it
# runs, the lifecycle calls it makes (`record_review`, `mark_recertified`) reach
# `ensure_panel_receipt` through the launcher channel, not the delegate-writable one.
_LAUNCHER_BINDING: dict | None = None


def ensure_panel_receipt(
    change: Path, root: Path, runner: Runner = subprocess.run, *, binding: dict | None = None,
) -> dict:
    """Certification needs the panel's verdict on disk, at this very commit.

    Measured (ADR 0007): eight feature-scale panels passed for one change and
    none reached `mark-local-verified`, because the verdict lived in a fork's
    prose. The receipt is the mechanical link — no receipt, no milestone.
    """
    receipt = panel_receipt(root, change.name, runner)
    if receipt is None:
        raise LifecycleError(
            f"No panel receipt for '{change.name}'. Run the feature-scale panel through "
            "`reviewer_panel.py --phase review` (it writes the receipt) before certifying; "
            "a verdict that is not on disk did not happen."
        )
    attempt = os.environ.get("SDD_AUTO_ATTEMPT")
    if attempt and receipt.get("attempt") != attempt:
        raise LifecycleError("The panel receipt belongs to a different attempt.")
    if receipt.get("phase") not in PANEL_RECEIPT_PHASES:
        raise LifecycleError(
            f"The panel receipt is from phase {receipt.get('phase')!r}; certification needs a "
            "review or auto panel."
        )
    if receipt.get("gate") != "PASS":
        errors = "; ".join(str(e) for e in (receipt.get("errors") or [])[:4])
        raise LifecycleError(
            f"The panel receipt records gate {receipt.get('gate')!r}"
            + (f" ({errors})" if errors else "")
            + ". Fix the findings and re-run the panel; the gate is what certifies."
        )
    if "attempt" in receipt:
        from reviewer_panel import ATTEMPT_DIGEST_ENV, attempt_binding, verified_attempt_panel

        # The transcripts root comes from the launcher, never from the
        # delegated process (design decision 1/3). Inside the attempt the
        # launcher's digest (its env) verifies the binding, whose `projects`
        # is what the launcher computed: that is the root, and the delegated
        # process's own CLAUDE_CONFIG_DIR is ignored. Outside a launcher
        # channel (ship, receipt) the binding file and the receipt are both
        # writable by a delegated process, so their agreement proves nothing:
        # the root is pinned to this (non-delegated) process's runtime record
        # and the binding's own `projects` is ignored.
        projects = None
        if binding is None:
            if attempt:
                binding = attempt_binding(root, attempt, digest=os.environ.get(ATTEMPT_DIGEST_ENV))
            elif _LAUNCHER_BINDING is not None and _LAUNCHER_BINDING.get("feature") == change.name:
                binding = _LAUNCHER_BINDING
            else:
                import panel_collect

                projects = panel_collect.projects_dir()
                binding = attempt_binding(root, receipt["attempt"], digest=receipt.get("binding_digest"))
                # Digest agreement between two delegate-writable files is not
                # provenance (decision A): the scope is recomputed from git.
                if binding is not None and not recomputed_scope_matches(change, root, receipt, binding):
                    raise LifecycleError(
                        "The delegated panel's scope cannot be recomputed from a verifiable git base; "
                        "refusing to certify on the binding file alone."
                    )
        if (binding is None or binding["phase"] not in PANEL_RECEIPT_PHASES or binding["section"] is not None
                or binding["feature"] != change.name):
            raise LifecycleError("No matching launcher binding for the delegated panel.")
        panel = verified_attempt_panel(
            receipt, root, feature=change.name, phase=binding["phase"], scope_id=binding["scope_id"],
            section=None, attempt=receipt["attempt"], sha=binding["base"], binding=binding,
            projects=projects,
        )
        if panel is None or not panel.passed:
            raise LifecycleError("The delegated panel's PASS evidence is incomplete or invalid.")
    head = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    if "attempt" in receipt and head != receipt["sha"]:
        state = read_state(change) or {}
        if (not attempt and state.get("state") in {"PR_OPEN", "MERGED"}
                and state.get("implementation_sha") == receipt["sha"]):
            validate_ship_suffix(root, change.name, runner, allow_pending_metrics=True)
        elif not verified_review_transition(root, change.name, receipt["sha"], state, runner):
            raise LifecycleError("The delegated receipt does not describe HEAD or its verified review suffix.")
    if not receipt_covers(root, receipt, head, runner):
        raise LifecycleError(
            f"The panel receipt certifies {str(receipt.get('sha'))[:12]} but HEAD is "
            f"{head[:12]} and code changed in between. Re-run the panel on HEAD"
            + ("." if "attempt" in receipt else
               " (`reviewer_panel.py --phase review --carry` reuses the PASS verdicts when only "
               "documents changed).")
        )
    return receipt


NON_CODE_PATH_RE = re.compile(r"^(sdd/|docs/)|\.(md|txt|svg|png|jpg|jpeg|gif)$", re.IGNORECASE)


def verified_review_transition(
    root: Path, feature: str, previous_head: str, state: dict[str, str], runner: Runner = subprocess.run,
) -> bool:
    """Check that the reviewed HEAD is followed only by the expected review commits."""
    try:
        suffix = validate_ship_suffix(root, feature, runner, allow_pending_metrics=True)
        if previous_head != state.get("implementation_sha") and previous_head not in suffix:
            return False
        head = git_text(["rev-parse", "HEAD"], root, runner)
        if head == previous_head:
            return False
        start = suffix.index(previous_head) + 1 if previous_head in suffix else 0
        transitions = [
            classify_lifecycle_commit(root, commit, feature, runner)[1]
            for commit in suffix[start:] if not is_metrics_commit(root, commit, feature, runner)
        ]
        return (state.get("state"), transitions) in (
            ("LOCAL_VERIFIED", ["ACTIVE->LOCAL_VERIFIED"]),
            ("READY_FOR_PR", ["ACTIVE->LOCAL_VERIFIED", "LOCAL_VERIFIED->READY_FOR_PR"]),
            ("READY_FOR_PR", ["LOCAL_VERIFIED->READY_FOR_PR"]),
            ("READY_FOR_PR", []),
            ("PR_OPEN", ["PR_OPEN->PR_OPEN"]),
            ("PR_OPEN", []),
        )
    except LifecycleError:
        return False


@contextmanager
def metrics_set_aside(root: Path, feature: str, runner: Runner = subprocess.run):
    """Hold this feature's pending metrics out of the tree, and restore them on every exit.

    Recertification demands a clean tree; a review's metrics written before it
    are committed afterwards by `record-review --metrics-only`.
    """
    dirty = {path for _, path in status_paths(root, runner)} & metrics_paths(feature)
    saved: dict[str, bytes | None] = {}
    try:
        for path in sorted(dirty):
            location = root / path
            saved[path] = location.read_bytes() if location.is_file() else None
            if try_command(["git", "cat-file", "-e", f"HEAD:{path}"], root, runner):
                run_command(["git", "restore", "--staged", "--worktree", "--source=HEAD", "--", path], root, runner)
            else:
                try_command(["git", "rm", "--cached", "-q", "--", path], root, runner)
                location.unlink(missing_ok=True)
        yield sorted(dirty)
    finally:
        for path, content in saved.items():
            location = root / path
            if content is None:
                location.unlink(missing_ok=True)
            else:
                location.parent.mkdir(parents=True, exist_ok=True)
                location.write_bytes(content)


def recover_review(
    root: Path, feature: str, *, receipt_id: str, head: str, branch: str, attempt: str,
    phase: str, scope_id: str, reviewed_sha: str, binding_digest: str, base_branch: str | None = None,
    runner: Runner = subprocess.run,
) -> str:
    """Complete a delegated PASS through the canonical review lifecycle."""
    global _LAUNCHER_BINDING
    try:
        return _recover_review(root, feature, receipt_id=receipt_id, head=head, branch=branch,
                               attempt=attempt, phase=phase, scope_id=scope_id, reviewed_sha=reviewed_sha,
                               binding_digest=binding_digest, base_branch=base_branch, runner=runner)
    finally:
        _LAUNCHER_BINDING = None


def _recover_review(
    root: Path, feature: str, *, receipt_id: str, head: str, branch: str, attempt: str,
    phase: str, scope_id: str, reviewed_sha: str, binding_digest: str, base_branch: str | None = None,
    runner: Runner = subprocess.run,
) -> str:
    """Complete a delegated PASS through the canonical review lifecycle."""
    with review_lock(root, feature, runner):
        change = active_change(root, feature)
        state = read_state(change) or {}
        current = state.get("state")
        binding = launcher_binding(root, attempt, binding_digest)
        if binding is None or binding_digest is None:
            raise LifecycleError("The launcher's binding for the delegated review does not verify.")
        global _LAUNCHER_BINDING
        _LAUNCHER_BINDING = binding
        receipt = ensure_panel_receipt(change, root, runner, binding=binding)
        if (receipt.get("id"), receipt.get("attempt"), receipt.get("scope_id"),
                receipt.get("phase"), receipt.get("sha")) != (receipt_id, attempt, scope_id, phase, reviewed_sha):
            raise LifecycleError("The delegated review receipt changed before recovery.")
        if head != reviewed_sha and not verified_review_transition(root, feature, reviewed_sha, state, runner):
            raise LifecycleError("The delegated review's committed suffix does not validate.")
        if current in {"LOCAL_VERIFIED", "READY_FOR_PR"}:
            validate_ship_suffix(root, feature, runner, allow_pending_metrics=True)
        if any(path not in metrics_paths(feature) for _, path in status_paths(root, runner)):
            raise LifecycleError("Only this review's pending metrics may be dirty during recovery.")
        expected_head = head
        recovery_paths = metrics_paths(feature) | {f"sdd/changes/{feature}/STATE.md"}

        def verify_binding():
            if (panel_receipt(root, feature, runner) != receipt
                    or git_text(["rev-parse", "HEAD"], root, runner) != expected_head
                    or git_text(["symbolic-ref", "--short", "HEAD"], root, runner) != branch):
                raise LifecycleError("The delegated review receipt, branch or HEAD changed during recovery.")

        def bound_runner(command, **kwargs):
            nonlocal expected_head
            is_commit = command[:2] == ["git", "commit"]
            if is_commit:
                verify_binding()
                if any(path not in recovery_paths for _, path in status_paths(root, runner)):
                    raise LifecycleError("The delegated review worktree changed during recovery.")
            completed = runner(command, **kwargs)
            if is_commit and completed.returncode == 0:
                child = git_text(["rev-parse", "HEAD"], root, runner)
                if child and git_text(["rev-parse", f"{child}^"], root, runner) == expected_head:
                    expected_head = child
                verify_binding()
            return completed

        verify_binding()
        if base_branch and base_branch != binding["base_branch"]:
            raise LifecycleError("The recovery base differs from the launched review.")
        if current == "PR_OPEN" and (head == reviewed_sha and state.get("implementation_sha") != head):
            with metrics_set_aside(root, feature, runner):
                mark_recertified(root, feature, bound_runner)
        if current in {"ACTIVE", "LOCAL_VERIFIED", "READY_FOR_PR", "PR_OPEN"}:
            result = record_review(root, feature, binding["base_branch"], bound_runner,
                                   metrics_only=current == "PR_OPEN")
        else:
            raise LifecycleError(f"Cannot recover a delegated review from lifecycle state {current!r}.")
        validate_ship_suffix(root, feature, runner)
        verify_binding()
        return result


def receipt_covers(root: Path, receipt: dict, head: str, runner: Runner = subprocess.run) -> bool:
    """Whether a receipt's verdict still describes HEAD.

    Exactly HEAD, or an ancestor of it with only non-code paths changed since
    (the review's own metrics commit, a documentation fix): the panel judged
    code, and code did not move. Anything else needs a new panel.
    """
    sha = str(receipt.get("sha") or "")
    if not sha:
        return False
    if sha == head:
        return True
    if try_command(["git", "merge-base", "--is-ancestor", sha, head], root, runner) is None:
        return False
    changed = run_command(["git", "diff", "--name-only", sha, head], root, runner).stdout.split()
    return all(NON_CODE_PATH_RE.search(path) for path in changed)


def git_text(args: list[str], root: Path, runner: Runner = subprocess.run) -> str | None:
    """`try_command`'s stdout, stripped, or None when the command failed."""
    result = try_command(["git", *args], root, runner)
    return None if result is None else result.stdout.strip()


def default_base(root: Path, data: dict | None, runner: Runner = subprocess.run) -> str:
    """The base branch: recorded in STATE.md, else the remote's default, else main."""
    if data and data.get("base_branch"):
        return str(data["base_branch"])
    remote_head = git_text(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], root, runner)
    if remote_head:
        return remote_head.removeprefix("origin/")
    return "main"


def preflight_archive(
    root: Path,
    feature: str,
    base: str | None = None,
    fetch: bool = True,
    runner: Runner = subprocess.run,
) -> dict:
    """Every precondition of `/sdd:archive`, checked before anything is written.

    Measured (ADR 0007, adenda): 31 of 64 archive sessions failed at least once
    before succeeding, on conditions that were all knowable up front — a stale
    local base, a dirty tree, the change not present where archive ran, a
    pending task or queue entry, a PR still open, no roadmap entry to tick.
    The agentic loop found the fix every time; this reports all of them at once,
    each with its exact command, and changes nothing.
    """
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, fix: str = "") -> None:
        checks.append({"check": name, "ok": ok, "detail": detail, "fix": fix})

    git_dir = git_text(["rev-parse", "--absolute-git-dir"], root, runner)
    if git_dir is None:
        add("repository", False, f"{root} is not inside a git repository.", "cd into the project's main worktree.")
        return {"feature": feature, "ready": False, "checks": checks}
    common = git_text(["rev-parse", "--git-common-dir"], root, runner) or ".git"
    common_path = (root / common).resolve()
    main_worktree = common_path.parent
    linked = Path(git_dir).resolve() != common_path
    add(
        "main-worktree", not linked,
        "this is the main worktree." if not linked else f"this is a linked worktree; the main one is {main_worktree}.",
        "" if not linked else f"run every command as `cd {main_worktree} && …` (or pass --root {main_worktree}).",
    )

    change_dir = root / "sdd" / "changes" / feature
    archived = archived_change(root, feature) if (root / "sdd" / "changes").is_dir() else None
    data: dict | None = None
    if change_dir.is_dir():
        try:
            data = read_state(change_dir)
        except LifecycleError as exc:
            add("state", False, str(exc), "Repair STATE.md before archiving.")
        add("change-present", True, f"sdd/changes/{feature}/ is here.")
    elif archived is not None:
        add("change-present", False, f"'{feature}' is already archived at {archived.relative_to(root)}.",
            "Nothing to archive; run `/sdd:status` if the roadmap or specs look stale.")
    else:
        add("change-present", False, f"sdd/changes/{feature}/ is not in this worktree.",
            f"The change lives on the base after the merge: `git pull --ff-only origin <base>` here, "
            f"or run archive from the worktree that holds it ({main_worktree}).")

    target_base = base or default_base(root, data, runner)
    branch = git_text(["branch", "--show-current"], root, runner) or ""
    add("base-branch", branch == target_base,
        f"HEAD is on '{branch or '(detached)'}'; the base is '{target_base}'.",
        "" if branch == target_base else f"`git switch {target_base}` in the main worktree (never in a feature worktree).")

    status = (git_text(["status", "--porcelain"], root, runner) or "").splitlines()
    add("clean-tree", not status,
        "working tree is clean." if not status else f"{len(status)} path(s) modified/untracked: " + ", ".join(l[3:] for l in status[:5]),
        "" if not status else "Commit or stash them; archive writes sdd/specs, roadmap and metrics and must start clean.")

    has_origin = git_text(["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{target_base}"], root, runner) is not None
    if has_origin:
        if fetch:
            git_text(["fetch", "--quiet", "origin", target_base], root, runner)
        integrated = git_text(["merge-base", "--is-ancestor", f"origin/{target_base}", target_base], root, runner) is not None
        add("remote-integrated", integrated,
            f"origin/{target_base} is contained in local {target_base}." if integrated
            else f"origin/{target_base} moved on and local {target_base} does not contain it.",
            "" if integrated else f"`git pull --ff-only origin {target_base}` (from a clean tree).")
    else:
        add("remote-integrated", True, "no origin/<base> to integrate (local workflow).")

    if data is not None:
        try:
            ensure_local_gates(change_dir, strict=True)
            add("tasks-and-queue", True, "every task checked, BLOCKED.md empty.")
        except LifecycleError as exc:
            add("tasks-and-queue", False, str(exc),
                "Finish or record the tasks; acknowledge every BLOCKED entry by deleting it.")
        if data.get("local_review") != "APPROVED":
            add("local-review", False, f"local_review is '{data.get('local_review', '')}'.",
                f"`/sdd:review {feature}` must have recorded READY_FOR_PR.")
        else:
            add("local-review", True, "local review approved.")
        try:
            _, evidence, _ = require_merge(root, feature, runner=runner, write=False)
            add("merge-evidence", True, f"merge proven by {evidence.get('evidence') or evidence.get('kind') or 'recorded PR'}.")
        except LifecycleError as exc:
            add("merge-evidence", False, str(exc), "Merge the PR (or integrate the branch into the base) and re-run.")

    roadmap = root / "sdd" / "roadmap.md"
    if roadmap.is_file():
        entry = None
        for line in roadmap.read_text(encoding="utf-8", errors="replace").splitlines():
            match = ROADMAP_ENTRY_RE.match(line)
            if match and roadmap_feature(match.group("body")) == feature:
                entry = match
                break
        if entry is None:
            add("roadmap-entry", False, f"no roadmap entry names '{feature}'.",
                "Add the entry (or accept that archive will report the tick as unmatched).")
        else:
            add("roadmap-entry", True,
                "roadmap entry found" + (" (already checked)." if entry.group("checked") != " " else " (open, will be ticked)."))
    else:
        add("roadmap-entry", True, "no roadmap in this project.")

    worktrees = []
    listing = git_text(["worktree", "list", "--porcelain"], root, runner) or ""
    path = br = None
    for line in listing.splitlines() + [""]:
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.startswith("branch "):
            br = line[len("branch "):].removeprefix("refs/heads/")
        elif not line.strip():
            if path and br and (br == f"sdd/{feature}" or br.rsplit("/", 1)[-1] == feature):
                worktrees.append({"path": path, "branch": br})
            path = br = None
    ready = all(check["ok"] for check in checks)
    return {"feature": feature, "base": target_base, "ready": ready, "checks": checks, "worktrees": worktrees}


def render_preflight(report: dict) -> str:
    lines = [f"preflight-archive {report['feature']} (base {report.get('base', '?')})"]
    for check in report["checks"]:
        mark = "ok " if check["ok"] else "FAIL"
        lines.append(f"  [{mark}] {check['check']}: {check['detail']}")
        if not check["ok"] and check.get("fix"):
            lines.append(f"         fix: {check['fix']}")
    for entry in report.get("worktrees") or []:
        lines.append(f"  · worktree to retire after the archive: {entry['path']} ({entry['branch']})")
    failed = sum(1 for check in report["checks"] if not check["ok"])
    lines.append("PREFLIGHT: READY" if report["ready"] else f"PREFLIGHT: BLOCKED ({failed})")
    return "\n".join(lines)


def block_change(
    root: Path,
    feature: str,
    *,
    phase: str,
    kind: str,
    title: str,
    why: str,
    resume: str,
    tasks: tuple[str, ...] = (),
) -> str:
    """Append one canonical entry to the change's `BLOCKED.md`.

    The file's path is derived from the change, never from the caller's working
    directory: a forked phase wrote `BLOCKED.md` at the worktree root in the
    first real auto run because `cd` does not persist there (ADR 0006).
    """
    if kind not in BLOCKED_TYPES:
        raise LifecycleError(
            f"Unknown BLOCKED type {kind!r}; use one of {', '.join(BLOCKED_TYPES)}."
        )
    if not title.strip() or not why.strip() or not resume.strip():
        raise LifecycleError("A BLOCKED entry needs --title, --why and --resume.")
    change = active_change(root, feature)
    path = change / "BLOCKED.md"
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    if not existing.strip():
        existing = (
            f"# BLOCKED — {feature}\n\n"
            "One entry per pending item (shared rule 5): `decision` needs a human "
            "before the change can move; `deferred` and `assumed` travel with the "
            "PR and are acknowledged by deleting them; `/sdd:archive` refuses to "
            "close while any entry remains.\n"
        )
    # Every value is data on one line: a newline in a caller's text (a collected
    # reviewer cause, say) would otherwise start a heading or a second field.
    title, why, resume = (" ".join(value.split()) for value in (title, why, resume))
    entry = [f"\n## {title}\n", f"- **phase**: {phase}", f"- **type**: {kind}"]
    attempt = os.environ.get("SDD_AUTO_ATTEMPT") or os.environ.get("SDD_AUTO_FEATURE_ATTEMPT")
    if attempt and re.fullmatch(r"[a-f0-9]{32}", attempt):
        entry.append(f"- **attempt**: {attempt}")
    if tasks:
        entry.append(f"- **tasks**: {', '.join(tasks)}")
    entry.append(f"- **what & why**: {why}")
    entry.append(f"- **exact resume command**: {resume}")
    path.write_text(existing.rstrip("\n") + "\n" + "\n".join(entry) + "\n", encoding="utf-8")
    return f"BLOCKED entry ({kind}) appended to {path.relative_to(root)}."


def run_command(
    args: list[str], root: Path, runner: Runner = subprocess.run
) -> subprocess.CompletedProcess[str]:
    try:
        result = runner(
            args,
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as error:
        raise LifecycleError(f"Could not execute '{args[0]}': {error}") from error
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise LifecycleError(f"{' '.join(args)} failed: {detail or 'unknown error'}")
    return result


def try_command(
    args: list[str], root: Path, runner: Runner = subprocess.run
) -> subprocess.CompletedProcess[str] | None:
    """Run a command, returning None instead of raising when it fails."""
    try:
        result = runner(args, cwd=root, check=False, capture_output=True, text=True)
    except OSError:
        return None
    return None if result.returncode else result


def resolve_base_ref(root: Path, base_branch: str, runner: Runner) -> str:
    """Prefer the published base branch: shared history is the real evidence."""
    for candidate in (f"origin/{base_branch}", base_branch):
        if try_command(
            ["git", "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
            root,
            runner,
        ):
            return candidate
    raise LifecycleError(
        f"Base branch '{base_branch}' does not exist locally or on origin. "
        "Fetch it or record the correct base with /sdd:review."
    )


def patch_fingerprint(diff: str) -> str:
    """Content identity of a diff, independent of where it landed.

    Mirrors what `git patch-id` does — drop blob hashes and hunk line numbers —
    so a squashed or rebased copy of the same change fingerprints identically.
    Done here instead of shelling out because `git patch-id` only reads stdin.
    """
    kept: list[str] = []
    for line in diff.splitlines():
        if line.startswith("index ") or line.startswith("similarity index "):
            continue
        kept.append("@@" if line.startswith("@@") else line)
    body = "\n".join(kept).strip()
    if not body:
        return ""
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def range_fingerprint(root: Path, first: str, second: str, runner: Runner) -> str:
    diff = run_command(
        ["git", "diff", *DIFF_OPTIONS, first, second], root, runner
    ).stdout
    return patch_fingerprint(diff)


def commit_fingerprint(root: Path, commit: str, runner: Runner) -> str:
    """Fingerprint of what a single commit introduced; empty for root commits."""
    if not try_command(["git", "rev-parse", "--verify", "--quiet", f"{commit}^"], root, runner):
        return ""
    return range_fingerprint(root, f"{commit}^", commit, runner)


def base_fingerprints(
    root: Path, merge_base: str, base_ref: str, runner: Runner
) -> tuple[dict[str, str], bool]:
    """Map fingerprint → base commit for the commits base gained since branching.

    Returns the map and whether the scan hit `EQUIVALENCE_SCAN_LIMIT` (newest
    first), so a failure can state how far back it actually looked.
    """
    listed = run_command(
        [
            "git",
            "rev-list",
            "--no-merges",
            f"--max-count={EQUIVALENCE_SCAN_LIMIT}",
            f"{merge_base}..{base_ref}",
        ],
        root,
        runner,
    ).stdout.split()
    fingerprints: dict[str, str] = {}
    for commit in listed:
        fingerprint = commit_fingerprint(root, commit, runner)
        # First writer wins: with duplicates, the oldest landing is the merge.
        if fingerprint and fingerprint not in fingerprints:
            fingerprints[fingerprint] = commit
    return fingerprints, len(listed) == EQUIVALENCE_SCAN_LIMIT


def verify_equivalent_merge(
    root: Path,
    state: dict[str, str],
    base_ref: str,
    runner: Runner = subprocess.run,
) -> str:
    """Find the base commit carrying the reviewed change under a different SHA.

    Squash and rebase merges rewrite history, so the reviewed commit is never an
    ancestor of the base even though its content is fully merged. Returns the
    matching base commit SHA, or "" when the base carries no such change.
    """
    implementation_sha = state["implementation_sha"]
    branch_tip = implementation_sha
    if try_command(
        ["git", "rev-parse", "--verify", f"{state['head_branch']}^{{commit}}"],
        root,
        runner,
    ):
        branch_tip = run_command(
            ["git", "rev-parse", f"{state['head_branch']}^{{commit}}"], root, runner
        ).stdout.strip()
    # Two possible boundaries for "what this branch introduces", and which one
    # holds depends on how the branch met the base:
    #   * against the branch TIP — correct once the base was merged INTO the
    #     branch (sync-base), where the old branch point would carry every base
    #     commit the sync brought in and match no squash of this change;
    #   * against the reviewed COMMIT — correct when the branch was rebased and
    #     the base fast-forwarded onto it, where the tip is already contained in
    #     the base and the diff from there is empty.
    # With neither, they are the same commit. Take the first that describes
    # anything; only if both are empty does the branch really introduce nothing.
    merge_base = ""
    branch_total = ""
    for candidate in dict.fromkeys(
        (
            run_command(
                ["git", "merge-base", base_ref, branch_tip], root, runner
            ).stdout.strip(),
            run_command(
                ["git", "merge-base", base_ref, implementation_sha], root, runner
            ).stdout.strip(),
        )
    ):
        if not candidate:
            continue
        fingerprint = range_fingerprint(root, candidate, branch_tip, runner)
        if fingerprint:
            merge_base, branch_total = candidate, fingerprint
            break
    if not branch_total:
        raise LifecycleError(
            f"Reviewed commit {implementation_sha[:12]} changes nothing relative to "
            f"'{base_ref}', so nothing can be proven merged. Record the correct "
            "implementation SHA with /sdd:review."
        )
    candidates, truncated = base_fingerprints(root, merge_base, base_ref, runner)
    # A squash collapses the branch into one commit: its diff is the whole branch.
    if branch_total in candidates:
        return candidates[branch_total]
    # A rebase copies each commit: every one of them must be present in the base.
    branch_commits = run_command(
        ["git", "rev-list", "--no-merges", f"{merge_base}..{branch_tip}"],
        root,
        runner,
    ).stdout.split()
    matches = [
        candidates.get(commit_fingerprint(root, commit, runner), "")
        for commit in branch_commits
    ]
    if branch_commits and all(matches):
        return matches[0]
    if truncated:
        raise LifecycleError(
            f"Reviewed commit {implementation_sha[:12]} is not in '{base_ref}', and "
            f"the newest {EQUIVALENCE_SCAN_LIMIT} commits there carry no equivalent "
            "change. If it was merged further back, archive it through its PR "
            "(/sdd:review to record one) rather than local evidence."
        )
    return ""


def verify_local_merge(
    root: Path, state: dict[str, str], runner: Runner = subprocess.run
) -> tuple[str, str, str]:
    """Prove the reviewed implementation reached the base branch, without a PR.

    Returns (evidence_kind, base_ref, merge_sha): `ancestor` when the reviewed
    commit itself is contained in the base, `equivalent` when the base carries
    the same change squashed or rebased under another SHA. Raises when neither
    holds — that means the work is not merged, whatever anyone claims.
    """
    for field in ("base_branch", "head_branch", "implementation_sha"):
        if not state.get(field):
            raise LifecycleError(
                f"Incomplete local evidence in STATE.md: missing {field}. "
                "Run /sdd:review to record it."
            )
    implementation_sha = state["implementation_sha"]
    if not SHA_RE.match(implementation_sha):
        raise LifecycleError("Recorded implementation_sha is not a valid Git SHA.")
    if not try_command(
        ["git", "cat-file", "-e", f"{implementation_sha}^{{commit}}"], root, runner
    ):
        raise LifecycleError(
            f"Reviewed commit {implementation_sha[:12]} is unknown to this repository. "
            "Fetch the branch that contains it and retry."
        )
    base_ref = resolve_base_ref(root, state["base_branch"], runner)
    if try_command(
        ["git", "merge-base", "--is-ancestor", implementation_sha, base_ref],
        root,
        runner,
    ):
        base_sha = run_command(
            ["git", "rev-parse", f"{base_ref}^{{commit}}"], root, runner
        ).stdout.strip()
        return "ancestor", base_ref, base_sha
    equivalent_sha = verify_equivalent_merge(root, state, base_ref, runner)
    if equivalent_sha:
        return "equivalent", base_ref, equivalent_sha
    raise LifecycleError(
        f"Reviewed commit {implementation_sha[:12]} is not contained in "
        f"'{base_ref}', and no commit there carries the same change (squash or "
        "rebase). Merge the change into its base branch (or open and record a "
        "PR), then rerun /sdd:archive."
    )


def normalize_repository(remote: str) -> str:
    value = remote.strip().removesuffix(".git").rstrip("/")
    if value.startswith("git@github.com:"):
        return value.split(":", 1)[1]
    marker = "github.com/"
    if marker in value:
        return value.split(marker, 1)[1]
    raise LifecycleError(
        "origin must be a GitHub repository to use the merge-gated PR workflow."
    )


def git_context(root: Path, base_branch: str, runner: Runner = subprocess.run) -> dict[str, str]:
    head_branch = run_command(
        ["git", "branch", "--show-current"], root, runner
    ).stdout.strip()
    if not head_branch:
        raise LifecycleError("Cannot mark READY_FOR_PR from a detached HEAD.")
    implementation_sha = run_command(
        ["git", "rev-parse", "HEAD"], root, runner
    ).stdout.strip()
    # A GitHub remote is what makes PR evidence possible, but its absence is a
    # legitimate workflow (no remote, trunk-based, GitLab...), not an error:
    # those changes prove their merge through git ancestry instead.
    remote = try_command(["git", "remote", "get-url", "origin"], root, runner)
    try:
        repository = normalize_repository(remote.stdout) if remote else ""
    except LifecycleError:
        repository = ""
    if not base_branch.strip():
        raise LifecycleError("The target base branch must be explicit.")
    return {
        "repository": repository,
        "base_branch": base_branch.strip(),
        "head_branch": head_branch,
        "implementation_sha": implementation_sha,
    }


def classify_lifecycle_commit(
    root: Path,
    commit: str,
    feature: str,
    runner: Runner = subprocess.run,
) -> tuple[str, str]:
    """Validate one post-anchor commit and return (feature, transition)."""
    expected_path = lifecycle_path(root, feature, runner)
    parents = run_command(
        ["git", "show", "-s", "--format=%P", commit], root, runner
    ).stdout.split()
    if len(parents) != 1:
        raise LifecycleError(f"Commit {commit[:12]} is not a single-parent lifecycle commit.")
    parent = parents[0]
    subject = run_command(
        ["git", "show", "-s", "--format=%s", commit], root, runner
    ).stdout.strip()
    match = LIFECYCLE_SUBJECT_RE.fullmatch(subject)
    if not match:
        raise LifecycleError(f"Commit {commit[:12]} has an unauthorized lifecycle subject.")
    commit_feature = validate_feature_slug(match.group("feature"))
    if commit_feature != feature:
        raise LifecycleError(
            f"Commit {commit[:12]} targets lifecycle feature '{commit_feature}', "
            f"not '{feature}'."
        )
    transition = match.group("transition")
    try:
        before, after = transition.split("->", 1)
    except ValueError as error:
        raise LifecycleError(f"Commit {commit[:12]} has an invalid lifecycle transition.") from error
    if (before, after) not in LIFECYCLE_TRANSITIONS:
        raise LifecycleError(f"Commit {commit[:12]} has an invalid lifecycle transition.")
    body = run_command(["git", "show", "-s", "--format=%B", commit], root, runner).stdout
    trailer = f"SDD-Lifecycle-Feature: {feature}"
    if sum(line.strip() == trailer for line in body.splitlines()) != 1:
        raise LifecycleError(f"Commit {commit[:12]} is missing its exact lifecycle trailer.")
    paths = run_command(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", commit],
        root,
        runner,
    ).stdout.splitlines()
    if paths != [expected_path]:
        raise LifecycleError(
            f"Commit {commit[:12]} modifies paths outside the lifecycle allowlist: "
            f"{', '.join(paths) or '(none)'}."
        )
    parent_has_state = try_command(
        ["git", "cat-file", "-e", f"{parent}:{expected_path}"], root, runner
    )
    if not parent_has_state:
        raise LifecycleError(
            f"Commit {commit[:12]} has no valid parent STATE.md at {expected_path}."
        )
    parent_text = commit_state_text(root, parent, expected_path, runner)
    child_text = commit_state_text(root, commit, expected_path, runner)
    parent_state = state_from_text(parent_text, f"{parent}:{expected_path}")
    child_state = state_from_text(child_text, f"{commit}:{expected_path}")
    if commit in child_text:
        raise LifecycleError(f"Commit {commit[:12]} self-references its own SHA in STATE.md.")
    if (
        parent_state.get("state") != before
        or child_state.get("state") != after
    ):
        raise LifecycleError(
            f"Commit {commit[:12]} does not encode {before} -> {after} in STATE.md."
        )
    if after == "READY_FOR_PR":
        if child_state.get("implementation_sha") != parent_state.get("implementation_sha"):
            raise LifecycleError(
                "READY_FOR_PR lifecycle commit must preserve the stable implementation_sha anchor."
            )
    elif after == "LOCAL_VERIFIED":
        if child_state.get("implementation_sha") != parent:
            raise LifecycleError(
                "LOCAL_VERIFIED lifecycle commit must preserve its implementation parent."
            )
    elif before == "PR_OPEN" and after == "PR_OPEN":
        # Recertification: child.implementation_sha must equal the parent SHA
        # (the new reviewed HEAD, never the recertify commit's own SHA — see
        # the `commit in child_text` guard above), and the parent's recorded
        # anchor must differ (a real re-anchor happened).
        if child_state.get("implementation_sha") != parent:
            raise LifecycleError(
                "Recertification must record the reviewed HEAD (the parent of "
                "the recertify commit) as the new implementation_sha anchor."
            )
        if parent_state.get("implementation_sha") == parent:
            raise LifecycleError(
                "Recertification requires a new implementation_sha anchor; the "
                "parent STATE.md already points at the reviewed HEAD."
            )
    elif child_state.get("implementation_sha") != parent_state.get("implementation_sha"):
        raise LifecycleError("Lifecycle commit changed the stable implementation_sha anchor.")
    return commit_feature, transition


def is_metrics_commit(root: Path, commit: str, feature: str, runner: Runner = subprocess.run) -> bool:
    """A single-parent commit that only touches the feature's metrics ledgers."""
    subject = run_command(["git", "show", "-s", "--format=%s", commit], root, runner).stdout.strip()
    if not METRICS_SUBJECT_RE.fullmatch(subject):
        return False
    paths = run_command(
        ["git", "diff-tree", "--no-commit-id", "--name-only", "-r", commit], root, runner
    ).stdout.split()
    return bool(paths) and set(paths) <= metrics_paths(feature)


def validate_ship_suffix(
    root: Path,
    feature: str,
    runner: Runner = subprocess.run,
    *,
    allow_pending_metrics: bool = False,
) -> list[str]:
    """Validate every commit after implementation_sha before ship pushes.

    The lifecycle allowlist is exactly ``sdd/changes/<feature>/STATE.md``;
    generic observability such as ``sdd/metrics.md`` is deliberately excluded.

    Two shapes are authorized, and nothing else: a STATE-only lifecycle commit,
    and the base-sync merge `sync-base` records. The walk follows `--first-parent`
    for exactly that reason — a sync merge brings the base's whole history onto
    the branch, and validating those commits as if the flow had made them would
    fail every one of them.
    """
    change = active_change(root, feature)
    data = read_state(change)
    if not data or not data.get("implementation_sha"):
        raise LifecycleError("STATE.md has no implementation_sha anchor.")
    implementation_sha = data["implementation_sha"]
    if not SHA_RE.fullmatch(implementation_sha):
        raise LifecycleError("Recorded implementation_sha is not a valid Git SHA.")
    if not try_command(
        ["git", "cat-file", "-e", f"{implementation_sha}^{{commit}}"], root, runner
    ):
        raise LifecycleError("Recorded implementation_sha is unknown to this repository.")
    head = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    if not try_command(
        ["git", "merge-base", "--is-ancestor", implementation_sha, head], root, runner
    ):
        raise LifecycleError("implementation_sha must be an ancestor of HEAD before ship.")
    permitted = metrics_paths(feature) if allow_pending_metrics else set()
    if any(path not in permitted for _, path in status_paths(root, runner)):
        raise LifecycleError("Worktree must be clean before ship.")
    commits = run_command(
        ["git", "rev-list", "--reverse", "--first-parent", f"{implementation_sha}..{head}"],
        root,
        runner,
    ).stdout.split()
    for commit in commits:
        parents = run_command(
            ["git", "show", "-s", "--format=%P", commit], root, runner
        ).stdout.split()
        if len(parents) == 2:
            validate_sync_commit(root, commit, feature, data.get("base_branch", ""), runner)
        elif is_metrics_commit(root, commit, feature, runner):
            continue
        else:
            classify_lifecycle_commit(root, commit, feature, runner)
    return commits


def unmerged_paths(root: Path, runner: Runner = subprocess.run) -> list[str]:
    """The paths git itself reports as unresolved — the only authority on that."""
    return sorted(
        {
            line.strip()
            for line in run_command(
                ["git", "diff", "--name-only", "--diff-filter=U"], root, runner
            ).stdout.splitlines()
            if line.strip()
        }
    )


def merge_in_progress(root: Path, runner: Runner = subprocess.run) -> bool:
    return (
        try_command(
            ["git", "rev-parse", "--verify", "--quiet", "MERGE_HEAD"], root, runner
        )
        is not None
    )


def leftover_conflict_markers(
    root: Path, runner: Runner = subprocess.run
) -> list[str]:
    """Staged paths that still carry conflict markers.

    `git diff --cached --check` is git's own detector, which is the point: a
    resolution is not judged by whether it looks tidy, and "I resolved it" is a
    claim until git stops finding markers in it.
    """
    try:
        result = runner(
            ["git", "diff", "--cached", "--check"],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as error:  # pragma: no cover - git is present everywhere here
        raise LifecycleError(f"Could not execute 'git': {error}") from error
    if not result.returncode:
        return []
    found = {
        line.split(":", 1)[0].strip()
        for line in (result.stdout or "").splitlines()
        if "conflict marker" in line and ":" in line
    }
    return sorted(found)


def recorded_conflicts(root: Path, runner: Runner = subprocess.run) -> list[str]:
    """The files git listed as conflicted in MERGE_MSG.

    Read from git's own message instead of remembered by the caller: the
    resolution spans two commands — one starts the merge, another records it —
    and what the caller remembers in between is not evidence.
    """
    located = try_command(["git", "rev-parse", "--git-path", "MERGE_MSG"], root, runner)
    if located is None:
        return []
    path = Path(located.stdout.strip())
    if not path.is_absolute():
        path = root / path
    if not path.is_file():
        return []
    listed: list[str] = []
    collecting = False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.lstrip("#").strip()
        if stripped.lower().startswith("conflicts:"):
            collecting = True
            continue
        if collecting and stripped:
            listed.append(stripped)
        elif collecting:
            break
    return listed


def duplicate_bookkeeping_keys(path: str, text: str) -> list[str]:
    """Keys a union merge duplicated, which is where a union stops being safe.

    Union keeps both sides' lines, and that is exactly right while each side only
    adds its own. If both sides touched the SAME entry — a roadmap tick against
    an edit of the same line, two rows for one feature in the metrics table — the
    result holds two copies of it, and two copies is not a resolution. Detecting
    it is what keeps the automatic path honest rather than merely quiet.
    """
    seen: dict[str, int] = {}
    name = path.rsplit("/", 1)[-1]
    for line in text.splitlines():
        key = ""
        if name == "roadmap.md":
            entry = ROADMAP_ENTRY_RE.match(line)
            if entry:
                body = entry.group("body")
                key = roadmap_feature(body) or body.strip()
        elif name == "metrics.md" and line.startswith("|"):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            candidate = cells[0] if cells else ""
            # A table separator (|---|---|) is not a row.
            if candidate and set(candidate) - set("-: "):
                key = candidate
        if key:
            seen[key] = seen.get(key, 0) + 1
    return sorted(key for key, count in seen.items() if count > 1)


def union_resolve(
    root: Path, path: str, runner: Runner = subprocess.run
) -> tuple[bool, str]:
    """Resolve one append-only bookkeeping file by keeping both sides' lines.

    `git merge-file --union` is the same union git applies to a `merge=union`
    attribute, so this adds no merge semantics of its own. What it adds is the
    check afterwards, and the refusal to touch anything else: returns
    ``(False, why)`` without staging anything, so the caller reports the file
    instead of pretending it was handled.
    """
    if path not in UNION_MERGE_PATHS:
        return False, "not an append-only bookkeeping file"
    ours = try_command(["git", "show", f":2:{path}"], root, runner)
    theirs = try_command(["git", "show", f":3:{path}"], root, runner)
    if ours is None or theirs is None:
        # One side deleted it. Which side wins is a decision, not a union.
        return False, "one side deleted it"
    ancestor = try_command(["git", "show", f":1:{path}"], root, runner)
    with tempfile.TemporaryDirectory() as scratch:
        stages: dict[int, str] = {}
        for stage, blob in ((1, ancestor), (2, ours), (3, theirs)):
            handle = Path(scratch) / f"stage{stage}"
            handle.write_text(blob.stdout if blob else "", encoding="utf-8")
            stages[stage] = str(handle)
        merged = try_command(
            ["git", "merge-file", "--union", "-p", stages[2], stages[1], stages[3]],
            root,
            runner,
        )
        content = merged.stdout if merged else ""
    if merged is None:
        return False, "git merge-file could not union it"
    duplicates = duplicate_bookkeeping_keys(path, content)
    if duplicates:
        return False, f"a union would duplicate {', '.join(duplicates)}"
    (repo_root(root, runner) / path).write_text(content, encoding="utf-8")
    run_command(["git", "add", "--", path], root, runner)
    return True, ""


def resolve_bookkeeping(
    root: Path, runner: Runner = subprocess.run
) -> tuple[list[str], list[str]]:
    """Union-resolve every conflicted bookkeeping file. Returns (resolved, why).

    Everything it cannot decide is left conflicted on purpose: an unresolved path
    is visible to git, to the caller and to the next command, while a guessed one
    is visible to nobody.
    """
    resolved: list[str] = []
    notes: list[str] = []
    for path in unmerged_paths(root, runner):
        if path not in UNION_MERGE_PATHS:
            continue
        ok, why = union_resolve(root, path, runner)
        if ok:
            resolved.append(path)
        else:
            notes.append(f"{path}: {why}")
    return resolved, notes


def validate_sync_commit(
    root: Path,
    commit: str,
    feature: str,
    base_branch: str,
    runner: Runner = subprocess.run,
) -> str:
    """Authorize one base-sync merge on the feature branch.

    A merge commit is the one two-parent commit the flow makes, and it is
    authorized by facts rather than by its message alone: its second parent must
    be contained in the base branch (so what came in is the base and nothing
    else), and it must not touch STATE.md — a sync integrates code, it never
    rewrites the lifecycle anchor the merge gate reads.
    """
    parents = run_command(
        ["git", "show", "-s", "--format=%P", commit], root, runner
    ).stdout.split()
    if len(parents) != 2:
        raise LifecycleError(
            f"Commit {commit[:12]} is a merge with {len(parents)} parents; only a "
            "two-parent base sync is authorized."
        )
    subject = run_command(
        ["git", "show", "-s", "--format=%s", commit], root, runner
    ).stdout.strip()
    match = SYNC_SUBJECT_RE.fullmatch(subject)
    if not match:
        raise LifecycleError(
            f"Commit {commit[:12]} is a merge with an unauthorized subject "
            f"('{subject}'). Only `sync-base` may merge into a feature branch."
        )
    if validate_feature_slug(match.group("feature")) != feature:
        raise LifecycleError(
            f"Merge {commit[:12]} targets sync feature '{match.group('feature')}', "
            f"not '{feature}'."
        )
    body = run_command(["git", "show", "-s", "--format=%B", commit], root, runner).stdout
    trailer = f"SDD-Lifecycle-Feature: {feature}"
    if sum(line.strip() == trailer for line in body.splitlines()) != 1:
        raise LifecycleError(f"Merge {commit[:12]} is missing its exact lifecycle trailer.")
    if not base_branch:
        raise LifecycleError(
            f"Merge {commit[:12]} cannot be authorized: STATE.md records no "
            "base_branch to check its second parent against."
        )
    base_ref = resolve_base_ref(root, base_branch, runner)
    if not try_command(
        ["git", "merge-base", "--is-ancestor", parents[1], base_ref], root, runner
    ):
        raise LifecycleError(
            f"Merge {commit[:12]} brought in {parents[1][:12]}, which is not "
            f"contained in '{base_ref}': that is not a base sync."
        )
    expected_path = lifecycle_path(root, feature, runner)
    touched = run_command(
        ["git", "diff", "--name-only", f"{commit}^1", commit, "--", expected_path],
        root,
        runner,
    ).stdout.strip()
    if touched:
        raise LifecycleError(
            f"Merge {commit[:12]} modifies {expected_path}. A base sync integrates "
            "code; the lifecycle anchor is written only by lifecycle commits."
        )
    return "sync"


def commit_sync(
    root: Path,
    feature: str,
    verification: str = "",
    failed: bool = False,
    runner: Runner = subprocess.run,
) -> tuple[str, list[str]]:
    """Record the merge in progress as the branch's authorized sync commit."""
    change = active_change(root, feature)
    data = read_state(change)
    if not data:
        raise LifecycleError(f"'{feature}' has no STATE.md to sync against.")
    base = data.get("base_branch", "").strip()
    if not base:
        raise LifecycleError("STATE.md records no base_branch, so there is no base to sync from.")
    if not merge_in_progress(root, runner):
        raise LifecycleError(
            "No merge is in progress, so there is nothing to record. Start one with "
            f"sync-base {feature}."
        )
    pending = unmerged_paths(root, runner)
    if pending:
        raise LifecycleError(
            "These paths are still unresolved, so the sync cannot be recorded: "
            + ", ".join(pending)
        )
    markers = leftover_conflict_markers(root, runner)
    if markers:
        raise LifecycleError(
            "git still finds conflict markers in the resolution: "
            + ", ".join(markers)
            + ". Fix them before recording the sync."
        )
    merged_sha = run_command(
        ["git", "rev-parse", "MERGE_HEAD"], root, runner
    ).stdout.strip()
    base_ref = resolve_base_ref(root, base, runner)
    if not try_command(
        ["git", "merge-base", "--is-ancestor", merged_sha, base_ref], root, runner
    ):
        raise LifecycleError(
            f"The merge in progress brings in {merged_sha[:12]}, which is not "
            f"contained in '{base_ref}'. Only the base branch may be synced in."
        )
    conflicts = recorded_conflicts(root, runner)
    subject = f"chore(sdd): sync {feature} {base}@{merged_sha[:12]}"
    verified = "not run"
    if verification:
        verified = f"{verification} -> {'FAILED' if failed else 'ok'}"
    body = "\n".join(
        [
            f"SDD-Sync-Base: {base_ref}@{merged_sha}",
            f"SDD-Sync-Resolved: {', '.join(conflicts) if conflicts else 'none'}",
            f"SDD-Sync-Verified: {verified}",
            f"SDD-Lifecycle-Feature: {feature}",
        ]
    )
    result = runner(
        ["git", "commit", "-m", subject, "-m", body],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise LifecycleError(f"Recording the sync commit failed: {detail or 'unknown error'}")
    commit = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    # Fail here rather than at ship's next gate: a sync the ship validator would
    # reject is worse than no sync, because it blocks the branch permanently.
    validate_sync_commit(root, commit, feature, base, runner)
    return commit, conflicts


def sync_base(
    root: Path,
    feature: str,
    runner: Runner = subprocess.run,
) -> dict[str, object]:
    """Bring the base branch into the feature branch, before the PR is judged.

    Why this exists: with several features in flight the base moves under every
    open PR, and "the PR has conflicts" was the one stretch of the flow nothing
    owned — review stops at READY_FOR_PR, ship published, archive refuses to
    start before the merge, so the integration happened by hand in between and
    left no record.

    Why merge and never rebase: `implementation_sha` is the reviewed anchor every
    later gate reads, and a rebase rewrites it out of existence — the merge gate
    would have nothing left to prove. A merge keeps it an ancestor of HEAD, which
    is exactly what validate-ship asserts.

    Bookkeeping conflicts are resolved here because their merge is decidable;
    everything else is left conflicted, in the working tree, for whoever ran the
    command to resolve and then record with `record-sync`. It never pushes.
    """
    change = active_change(root, feature)
    data = read_state(change)
    if not data:
        raise LifecycleError(f"'{feature}' has no STATE.md.")
    state = data.get("state")
    if state not in {"READY_FOR_PR", "PR_OPEN"}:
        raise LifecycleError(
            f"Syncing the base applies to a change being published, and '{feature}' "
            f"is {state}. Nothing was touched."
        )
    for field in ("base_branch", "head_branch", "implementation_sha"):
        if not data.get(field):
            raise LifecycleError(f"STATE.md is missing {field}; run /sdd:review to record it.")
    base = data["base_branch"]
    head = data["head_branch"]
    current = run_command(["git", "branch", "--show-current"], root, runner).stdout.strip()
    if current != head:
        raise LifecycleError(
            f"The base is synced into the feature branch '{head}', and HEAD is on "
            f"'{current or '(detached)'}'."
        )
    if merge_in_progress(root, runner):
        raise LifecycleError(
            "A merge is already in progress here. Finish it (resolve the paths and "
            f"run record-sync {feature}) or abandon it (git merge --abort)."
        )
    dirty = status_paths(root, runner)
    if dirty:
        raise LifecycleError(
            "The worktree must be clean before merging the base into it: "
            + ", ".join(path for _, path in dirty[:5])
        )
    if try_command(["git", "remote", "get-url", "origin"], root, runner):
        if not try_command(["git", "fetch", "origin", base], root, runner):
            raise LifecycleError(
                f"`git fetch origin {base}` failed, so what the base holds is "
                "unknown. Nothing was merged."
            )
    base_ref = resolve_base_ref(root, base, runner)
    base_sha = run_command(
        ["git", "rev-parse", f"{base_ref}^{{commit}}"], root, runner
    ).stdout.strip()
    report: dict[str, object] = {
        "feature": feature,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "synced": False,
        "commit": "",
        "resolved": [],
        "pending": [],
        "notes": [],
        "behind": 0,
    }
    if try_command(
        ["git", "merge-base", "--is-ancestor", base_ref, "HEAD"], root, runner
    ):
        report["reason"] = f"'{head}' already contains {base_ref} ({base_sha[:8]})."
        return report
    report["behind"] = len(
        run_command(
            ["git", "rev-list", f"HEAD..{base_ref}"], root, runner
        ).stdout.split()
    )
    merge = runner(
        ["git", "merge", "--no-ff", "--no-commit", base_ref],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    pending = unmerged_paths(root, runner)
    if merge.returncode and not pending:
        try_command(["git", "merge", "--abort"], root, runner)
        detail = (merge.stderr or merge.stdout).strip()
        raise LifecycleError(
            f"`git merge {base_ref}` failed without leaving conflicts to resolve, "
            f"so nothing was changed: {detail or 'unknown error'}"
        )
    resolved, notes = resolve_bookkeeping(root, runner)
    report["resolved"] = resolved
    report["notes"] = notes
    pending = unmerged_paths(root, runner)
    if pending:
        # Deliberately left in progress: the resolution is the caller's, and an
        # aborted merge would throw away the part already done.
        report["pending"] = pending
        report["reason"] = (
            f"{len(pending)} path(s) need a decision. Resolve them, then run "
            f"record-sync {feature}."
        )
        return report
    commit, conflicts = commit_sync(root, feature, runner=runner)
    report["synced"] = True
    report["commit"] = commit
    report["resolved"] = conflicts or resolved
    report["reason"] = f"Merged {base_ref} ({base_sha[:8]}) into '{head}'."
    return report


def render_sync(report: dict[str, object]) -> str:
    lines = [f"sync {report['feature']} <- {report['base_ref']}@{str(report['base_sha'])[:12]}"]
    if report.get("commit"):
        lines.append(f"  merged:   {str(report['commit'])[:12]}")
    resolved = report.get("resolved") or []
    if resolved:
        lines.append(f"  resolved: {', '.join(resolved)}")
    for note in report.get("notes") or []:
        lines.append(f"  ! {note}")
    pending = report.get("pending") or []
    if pending:
        lines.append(f"  PENDING:  {', '.join(pending)}")
    lines.append(f"  {report.get('reason', '')}")
    return "\n".join(lines)


def unpushed_bookkeeping(
    root: Path, range_spec: str, runner: Runner = subprocess.run
) -> tuple[list[str], list[str]]:
    """The commits in a range and whatever they touch outside `sdd/`.

    Asked before pushing AND before integrating, because both answer the same
    question — what exactly is in these commits — and unrelated local work on the
    base is not archive's to move either way.
    """
    commits = [
        line
        for line in run_command(
            ["git", "log", "--format=%h %s", range_spec], root, runner
        ).stdout.splitlines()
        if line.strip()
    ]
    touched = [
        path
        for path in run_command(
            ["git", "diff", "--name-only", range_spec], root, runner
        ).stdout.splitlines()
        if path.strip()
    ]
    outside = sorted({path for path in touched if not path.startswith("sdd/")})
    return commits, outside


def integrate_base(
    root: Path,
    base: str,
    remote_ref: str,
    runner: Runner = subprocess.run,
) -> list[str]:
    """Rebase the local bookkeeping commits onto a base that moved on.

    The archive commit is the only commit the flow makes directly on the base, so
    two archives running in parallel diverge from origin by construction — and
    the files they collide on (`sdd/metrics.md`, `sdd/roadmap.md`) are append-only
    by design (ADR 0001). Integrating them is decidable; anything else is not, and
    then this restores the branch and refuses exactly as before.

    Returns the paths it resolved. Never force-pushes, never drops a commit.
    """
    dirty = status_paths(root, runner)
    if dirty:
        raise LifecycleError(
            f"'{remote_ref}' moved on and integrating it needs a clean tree, but "
            "these paths are not committed: "
            + ", ".join(path for _, path in dirty[:5])
        )
    resolved: list[str] = []
    attempt = runner(
        ["git", "-c", "core.editor=true", "rebase", remote_ref],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    rounds = 0
    while attempt.returncode:
        rounds += 1
        pending = unmerged_paths(root, runner)
        detail = (attempt.stderr or attempt.stdout).strip()
        if not pending and rounds <= MAX_INTEGRATION_ROUNDS and "--skip" in detail:
            # The commit became empty: the base already carries what it did — two
            # archives ticking the same roadmap entry, typically. Dropping it is
            # what `git rebase` itself proposes, and it loses nothing.
            attempt = runner(
                ["git", "-c", "core.editor=true", "rebase", "--skip"],
                cwd=root,
                check=False,
                capture_output=True,
                text=True,
            )
            continue
        if not pending or rounds > MAX_INTEGRATION_ROUNDS:
            try_command(["git", "rebase", "--abort"], root, runner)
            raise LifecycleError(
                f"Integrating '{remote_ref}' failed and the branch was restored "
                f"unchanged: {detail or 'unknown error'}"
            )
        done, notes = resolve_bookkeeping(root, runner)
        resolved.extend(done)
        left = unmerged_paths(root, runner)
        if left:
            try_command(["git", "rebase", "--abort"], root, runner)
            listed = ", ".join(left)
            because = ("; ".join(notes) + ". ") if notes else ""
            raise LifecycleError(
                f"'{remote_ref}' moved on and these paths need a decision: "
                f"{listed}. {because}The branch was restored unchanged — integrate "
                f"it yourself (git pull --rebase origin {base}) and re-run. Never "
                "force-push a shared base."
            )
        attempt = runner(
            ["git", "-c", "core.editor=true", "rebase", "--continue"],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
    if not try_command(
        ["git", "merge-base", "--is-ancestor", remote_ref, base], root, runner
    ):
        raise LifecycleError(
            f"After integrating, '{base}' still does not contain '{remote_ref}'. "
            "Stopping rather than pushing an unknown state."
        )
    return sorted(set(resolved))


def query_pr(url: str, root: Path, runner: Runner = subprocess.run) -> dict[str, object]:
    result = run_command(
        [
            "gh",
            "pr",
            "view",
            url,
            "--json",
            (
                "number,url,state,mergedAt,mergeCommit,baseRefName,headRefName,"
                "headRefOid,commits"
            ),
        ],
        root,
        runner,
    )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise LifecycleError("gh returned invalid JSON for the Pull Request.") from error
    if not isinstance(payload, dict):
        raise LifecycleError("gh returned an unexpected Pull Request payload.")
    return payload


def pr_identity(url: str) -> tuple[str, str]:
    match = PR_URL_RE.match(url)
    if not match:
        raise LifecycleError(
            "Pull Request URL must use https://github.com/<owner>/<repo>/pull/<number>."
        )
    return match.group("repository"), match.group("number")


def commit_oids(payload: dict[str, object]) -> set[str]:
    commits = payload.get("commits")
    if not isinstance(commits, list):
        return set()
    return {
        str(item.get("oid", ""))
        for item in commits
        if isinstance(item, dict) and item.get("oid")
    }


def validate_pr_metadata(state: dict[str, str]) -> None:
    missing = [field for field in PR_FIELDS if not state.get(field)]
    if missing:
        raise LifecycleError(
            f"Incomplete PR evidence in STATE.md: missing {', '.join(missing)}."
        )
    repository, number = pr_identity(state["pr_url"])
    if repository.lower() != state["repository"].lower():
        raise LifecycleError("PR URL repository does not match STATE.md repository.")
    if number != state["pr_number"]:
        raise LifecycleError("PR URL number does not match STATE.md pr_number.")


def validate_pr_identity(state: dict[str, str], payload: dict[str, object]) -> None:
    validate_pr_metadata(state)
    checks = {
        "url": state["pr_url"].rstrip("/"),
        "number": int(state["pr_number"]),
        "baseRefName": state["base_branch"],
        "headRefName": state["head_branch"],
    }
    for field, expected in checks.items():
        actual = payload.get(field)
        normalized = actual.rstrip("/") if field == "url" and isinstance(actual, str) else actual
        if normalized != expected:
            raise LifecycleError(
                f"PR {field} mismatch: expected '{expected}', got '{actual}'."
            )
    if state["implementation_sha"] not in commit_oids(payload):
        raise LifecycleError(
            "The recorded implementation SHA is not present in the Pull Request commits."
        )


def initial_state() -> dict[str, str]:
    return {
        "schema": "1",
        "state": "ACTIVE",
        "local_review": "PENDING",
    }


def start_change(root: Path, feature: str) -> str:
    change = active_change(root, feature)
    data = read_state(change)
    if data:
        return f"Lifecycle already initialized at state {data.get('state', 'UNKNOWN')}."
    write_state(change, initial_state())
    return "ACTIVE recorded."


def mark_local_verified(
    root: Path, feature: str, runner: Runner = subprocess.run
) -> str:
    change = active_change(root, feature)
    ensure_local_gates(change)
    ensure_panel_receipt(change, root, runner)
    data = read_state(change) or initial_state()
    current = data.get("state", "ACTIVE")
    if (
        current in {"READY_FOR_PR", "PR_OPEN", "MERGED"}
        and data.get("local_review") == "APPROVED"
    ):
        ensure_parent_state_matches(root, change, current, runner)
        return f"Local verification already recorded; lifecycle is {current}."
    if current not in {"ACTIVE", "LOCAL_VERIFIED"}:
        raise LifecycleError(
            f"Cannot mark local verification from lifecycle state '{current}'."
        )
    data["state"] = "LOCAL_VERIFIED"
    data["local_review"] = "APPROVED"
    if current == "LOCAL_VERIFIED":
        ensure_parent_state_matches(root, change, current, runner)
        return "LOCAL_VERIFIED already recorded."
    data["implementation_sha"] = run_command(
        ["git", "rev-parse", "HEAD"], root, runner
    ).stdout.strip()
    lifecycle = lifecycle_commit(root, feature, "ACTIVE->LOCAL_VERIFIED", data, runner)
    classify_lifecycle_commit(root, lifecycle, feature, runner)
    return "LOCAL_VERIFIED recorded."


def mark_ready(
    root: Path, feature: str, base_branch: str, runner: Runner = subprocess.run
) -> str:
    change = active_change(root, feature)
    ensure_local_gates(change)
    attempt = os.environ.get("SDD_AUTO_ATTEMPT")
    if attempt:
        binding = launcher_binding(root, attempt)
        if binding is None or binding["base_branch"] != base_branch:
            raise LifecycleError("The target base differs from the launched review.")
        ensure_panel_receipt(change, root, runner)
    data = read_state(change)
    if not data or data.get("local_review") != "APPROVED":
        raise LifecycleError(
            "Local review is not approved. Run /sdd:review before READY_FOR_PR."
        )
    current = data.get("state")
    if current in {"PR_OPEN", "MERGED"}:
        return f"READY_FOR_PR already passed; lifecycle is {current}."
    if current == "READY_FOR_PR":
        validate_ship_suffix(root, feature, runner)
        return "READY_FOR_PR already recorded."
    if current != "LOCAL_VERIFIED":
        raise LifecycleError(f"Cannot mark READY_FOR_PR from lifecycle state '{current}'.")
    expected_path = lifecycle_path(root, feature, runner)
    ensure_clean_or_only_expected_state(root, expected_path, runner)
    ensure_parent_state_matches(root, change, "LOCAL_VERIFIED", runner)
    if (change / "STATE.md").read_text(encoding="utf-8") != render_state(data):
        raise LifecycleError(
            "STATE.md has pre-existing edits; refusing to overwrite lifecycle metadata."
        )
    context = git_context(root, base_branch, runner)
    if not data.get("implementation_sha"):
        raise LifecycleError("LOCAL_VERIFIED metadata has no stable implementation_sha anchor.")
    context["implementation_sha"] = data["implementation_sha"]
    data.update(context)
    data["state"] = "READY_FOR_PR"
    for field in ("pr_number", "pr_url", "pr_state", "merge_sha"):
        data[field] = ""
    lifecycle = lifecycle_commit(
        root, feature, "LOCAL_VERIFIED->READY_FOR_PR", data, runner
    )
    classify_lifecycle_commit(root, lifecycle, feature, runner)
    return "READY_FOR_PR recorded."


def mark_recertified(
    root: Path,
    feature: str,
    runner: Runner = subprocess.run,
) -> str:
    """Re-anchor `implementation_sha` on the same open PR after a functional fix.

    The canonical state stays `PR_OPEN`; the transition is the self-loop
    `PR_OPEN -> PR_OPEN` whose new commit's `implementation_sha` equals the
    parent SHA (the new reviewed HEAD) — never the commit's own SHA. The
    previous helpers `ensure_clean_or_only_expected_state` and
    `ensure_local_gates` cover the working tree, BLOCKED.md, incomplete
    tasks and staged STATE.md; this function only adds the recertification-
    specific preconditions (state, branch, local_review) and the
    `gh pr view` validation that the same PR still exists and that the new
    HEAD is among its commits (i.e. the user has pushed the fix). It does
    not push.
    """
    change = active_change(root, feature)
    expected_path = lifecycle_path(root, feature, runner)
    ensure_clean_or_only_expected_state(root, expected_path, runner)
    ensure_local_gates(change)
    ensure_panel_receipt(change, root, runner)
    data = read_state(change)
    if not data:
        raise LifecycleError(
            f"'{feature}' has no STATE.md to recertify against."
        )
    current = data.get("state", "")
    if current != "PR_OPEN":
        raise LifecycleError(
            f"mark-recertified requires state PR_OPEN; found '{current}'. "
            "Walk the change through /sdd:review and /sdd:ship first."
        )
    if data.get("local_review") != "APPROVED":
        raise LifecycleError("Local review is not approved in STATE.md.")
    head_branch = data.get("head_branch", "")
    current_branch = run_command(
        ["git", "branch", "--show-current"], root, runner
    ).stdout.strip()
    if current_branch != head_branch:
        raise LifecycleError(
            f"Recertification must run on '{head_branch}'; HEAD is on "
            f"'{current_branch or '(detached)'}'. Switch first."
        )
    head = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    recorded_anchor = data.get("implementation_sha", "")
    if head == recorded_anchor:
        return "Recertification is current; nothing to do."
    # Detect a re-invocation after a successful recertify: HEAD is the most
    # recent `PR_OPEN->PR_OPEN` lifecycle commit whose parent equals the
    # recorded anchor. The recertify commit is local-only (`mark_recertified`
    # never pushes), so the subsequent `gh pr view` HEAD-in-commits check
    # would otherwise surface a misleading "push first" error. Returning the
    # no-op here preserves R4.1's idempotency spirit.
    if recorded_anchor:
        head_subject = run_command(
            ["git", "log", "-1", "--format=%s", head], root, runner
        ).stdout.strip()
        head_parents = run_command(
            ["git", "log", "-1", "--format=%P", head], root, runner
        ).stdout.strip().split()
        if (
            head_subject == f"chore(sdd): lifecycle {feature} PR_OPEN->PR_OPEN"
            and recorded_anchor in head_parents
        ):
            return "Recertification is current; nothing to do."
    pr_url = data.get("pr_url", "").strip()
    if not pr_url:
        raise LifecycleError(
            f"STATE.md has no recorded pr_url; record the PR with "
            f"/sdd:ship {feature} first."
        )
    payload = query_pr(pr_url, root, runner)
    prospective = dict(data)
    prospective["pr_url"] = pr_url.rstrip("/")
    validate_pr_identity(prospective, payload)
    github_state = payload.get("state")
    if github_state == "MERGED":
        raise LifecycleError(
            f"PR #{prospective.get('pr_number')} is MERGED on GitHub; "
            f"run /sdd:archive {feature} instead."
        )
    if github_state == "CLOSED":
        raise LifecycleError(
            f"PR #{prospective.get('pr_number')} was CLOSED without merge. "
            f"Reopen it or open a new PR with /sdd:ship {feature}."
        )
    if github_state != "OPEN":
        raise LifecycleError(f"Unsupported GitHub PR state '{github_state}'.")
    commits = commit_oids(payload)
    if head not in commits:
        raise LifecycleError(
            f"HEAD {head[:12]} is not in the Pull Request commits; "
            f"the user must `git push origin {head_branch}` before "
            f"recertifying."
        )
    new_data = dict(data)
    new_data["implementation_sha"] = head  # parent SHA, never the commit's own
    old_anchor = data.get("implementation_sha", "")
    lifecycle = lifecycle_commit(
        root,
        feature,
        "PR_OPEN->PR_OPEN",
        new_data,
        body_lines=[f"SDD-Prior-Implementation-SHA: {old_anchor}"],
        runner=runner,
    )
    classify_lifecycle_commit(root, lifecycle, feature, runner)
    return f"PR_OPEN re-anchored at {head[:12]}."


# The metrics files this feature owns; both must remain measurable but non-lifecycle.
REVIEW_METRICS_SUBJECT = "sdd({feature}): review metrics"


def _commit_review_metrics(
    root: Path,
    feature: str,
    runner: Runner = subprocess.run,
    *,
    state: str = "READY_FOR_PR",
) -> str:
    """Commit any dirty metrics ledger rows for this feature as a metrics commit.

    The commit, when made, has subject `sdd(<feature>): review metrics` and
    touches ONLY files inside ``metrics_paths(feature)``. STATE.md is never
    in scope: bundling it would create a commit shape ``validate_ship_suffix``
    rejects, leaving the change stuck at READY_FOR_PR (ADR 0008, adenda — the
    historic fix was a forbidden ``git reset --soft HEAD~1``).

    Idempotent: if no metrics file is dirty, no commit is made. The lifecycle
    milestones already in place are exactly what ``validate_ship_suffix``
    accepts, so no recovery is needed; this function just adds the optional
    metrics commit on top.
    """
    expected = sorted(metrics_paths(feature))
    dirty: list[str] = []
    for path in expected:
        status = run_command(
            ["git", "status", "--porcelain=v1", "--untracked-files=all", "--", path],
            root,
            runner,
        ).stdout
        if status.strip():
            dirty.append(path)
    if not dirty:
        return f"{state} recorded (no pending metrics to commit)."
    subject = REVIEW_METRICS_SUBJECT.format(feature=feature)
    # Stage ONLY the dirty metrics paths (a non-metrics dirty file would be
    # inherited as a typo — ``--only`` plus an explicit pathspec refuses it).
    run_command(["git", "add", "--"] + dirty, root, runner)
    result = runner(
        [
            "git",
            "commit",
            "--only",
            "-m",
            subject,
            "--",
        ]
        + dirty,
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        # Roll the partial staging back so the worktree is never half-prepared.
        try:
            run_command(["git", "restore", "--staged", "--"] + dirty, root, runner)
        except LifecycleError:
            pass
        detail = (result.stderr or result.stdout).strip()
        raise LifecycleError(
            f"metrics commit failed: {detail or 'unknown error'}"
        )
    commit = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    return f"metrics committed as {commit[:12]}."


def record_review(
    root: Path,
    feature: str,
    base_branch: str,
    runner: Runner = subprocess.run,
    *,
    metrics_only: bool = False,
) -> str:
    """End-to-end review milestone: certify + advance lifecycle + commit metrics.

    The review skill's happy path used to be a four-step hand dance —
    ``mark-local-verified``, ``mark-ready``, ``usage-sync.py sync``, then a
    hand-written ``git commit`` for the metrics files. Step 4 is the step
    where the agents mis-shape the suffix: bundling ``STATE.md`` (unchanged
    since the lifecycle commits) into a single ``metrics + STATE`` commit.
    ``validate_ship_suffix`` correctly rejects that shape (it is none of
    metrics-only, lifecycle STATE-only, or sync-merge), the change is stuck
    at READY_FOR_PR with no canonical recovery, and the documented fix was a
    ``git reset --soft HEAD~1`` that the ship skill now explicitly forbids.

    This helper is the single home for the milestone + metrics combination:

      - temporarily moves any dirty metrics files out of the worktree so
        the lifecycle helpers — which refuse dirty worktrees outside
        STATE.md — can run;
      - calls ``mark-local-verified`` (canonical ``ACTIVE->LOCAL_VERIFIED``)
        with HEAD still pointing at the implementation anchor (so the
        recorded ``implementation_sha`` is the implementation commit, not
        anything else);
      - calls ``mark-ready --base <base>`` (canonical
        ``LOCAL_VERIFIED->READY_FOR_PR``);
      - restores the metrics files and commits them as a metrics-only
        commit whose subject matches the canonical
        ``sdd(<feature>): review metrics`` shape. STATE.md is never added
        here; even a workspace that accidentally left it dirty never
        lands in the metrics commit's paths.

    Idempotent on re-entry: when state is already ``READY_FOR_PR`` with
    ``local_review: APPROVED`` (a re-run after a previous invocation), it
    only emits a metrics commit if one is pending.
    """
    change = active_change(root, feature)
    data = read_state(change)
    if not data:
        raise LifecycleError(f"'{feature}' has no STATE.md; run /sdd:new first.")
    state = data.get("state")
    attempt = os.environ.get("SDD_AUTO_ATTEMPT")
    if attempt:
        binding = launcher_binding(root, attempt)
        if binding is None or binding["base_branch"] != base_branch:
            raise LifecycleError("The target base differs from the launched review.")
    if metrics_only:
        if state != "PR_OPEN":
            raise LifecycleError("The metrics-only option requires a recertified PR_OPEN change.")
        ensure_panel_receipt(change, root, runner)
        validate_ship_suffix(root, feature, runner, allow_pending_metrics=True)
        return _commit_review_metrics(root, feature, runner, state=state)
    if state in {"PR_OPEN", "MERGED", "ARCHIVED", "CANCELLED"}:
        raise LifecycleError(
            f"record-review applies to changes that have not been published "
            f"(state {state} is past READY_FOR_PR). Use `mark-recertified` for "
            f"PR_OPEN and /sdd:archive for MERGED."
        )
    if state == "READY_FOR_PR":
        if data.get("local_review") != "APPROVED":
            raise LifecycleError(
                "READY_FOR_PR is set but local_review is not APPROVED; the "
                "lifecycle is inconsistent. Re-run /sdd:review <feature> from "
                "the beginning."
            )
        if os.environ.get("SDD_AUTO_ATTEMPT"):
            ensure_panel_receipt(change, root, runner)
        # Idempotent re-entry: the lifecycle commits are already in place.
        return _commit_review_metrics(root, feature, runner)
    if state not in {"ACTIVE", "LOCAL_VERIFIED"}:
        raise LifecycleError(
            f"record-review requires state ACTIVE or LOCAL_VERIFIED; found "
            f"'{state}'. Re-run /sdd:review <feature>."
        )
    # Drain metrics files out of the worktree so the lifecycle helpers
    # see a strictly-STATE.md dirty (or clean) tree. We back them up to
    # a private temp dir so the user's data is never lost — even on the
    # failure paths.
    backup_dir = Path(tempfile.mkdtemp(prefix="sdd-record-"))
    backups: dict[str, Path] = {}
    try:
        for path in metrics_paths(feature):
            target = root / path
            if target.exists():
                backup = backup_dir / path.replace("/", "_")
                target.parent.mkdir(parents=True, exist_ok=True)
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, backup)
                backups[path] = backup
                target.unlink()
        # Walking the canonical sequence: ACTIVE -> LOCAL_VERIFIED -> READY_FOR_PR.
        # Both helpers are strict about dirty worktrees, BLOCKED.md, the panel
        # receipt and the STATE continuity contract; whatever they refuse is
        # surfaced here verbatim.
        mark_local_verified(root, feature, runner=runner)
        mark_ready(root, feature, base_branch, runner=runner)
    finally:
        # Always restore, even on the failure paths above.
        for path, backup in backups.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, target)
        shutil.rmtree(backup_dir, ignore_errors=True)
    # With the lifecycle in place, drain whatever the metrics files contain
    # into a metrics-only commit. STATE.md is never on its path list.
    return _commit_review_metrics(root, feature, runner)


def repair_review_suffix(
    root: Path,
    feature: str,
    runner: Runner = subprocess.run,
) -> str:
    """Split a STATE+metrics bundle in the suffix back into canonical shapes.

    When an agent bypasses ``record-review`` and bundles ``STATE.md`` into a
    single commit with the metrics files, ``validate_ship_suffix`` rejects the
    suffix and the change is stuck at READY_FOR_PR with no canonical
    recovery. This command rewinds the suffix to ``implementation_sha`` and
    replays the canonical milestone sequence using the STATE.md content the
    agent intended: one ``ACTIVE->LOCAL_VERIFIED`` lifecycle commit, one
    ``LOCAL_VERIFIED->READY_FOR_PR`` lifecycle commit, and the metrics files
    re-committed as a metrics-only commit.

    Refuses when:

      - the branch has already been pushed (state is ``PR_OPEN`` /
        ``MERGED`` / ``ARCHIVED`` — the reset would rewrite published
        history);
      - any suffix commit touches a functional path (code, specs, evidence,
        archive); it is then genuine drift the panel did not certify, and
        ``/sdd:review <feature>`` must absorb the fix;
      - the offending commit is a sync-merge (``sync-base`` already
        authorizes its shape, including the second-parent-in-base rule).
    """
    change = active_change(root, feature)
    data = read_state(change)
    if not data:
        raise LifecycleError(f"'{feature}' has no STATE.md.")
    state = data.get("state")
    if state in {"PR_OPEN", "MERGED", "ARCHIVED"}:
        raise LifecycleError(
            f"repair-review-suffix only operates on unpushed branches "
            f"(state {state} is past READY_FOR_PR and the suffix may be "
            f"published). Re-run /sdd:review <feature> instead."
        )
    if state == "CANCELLED":
        raise LifecycleError("Change is CANCELLED; nothing to repair.")
    implementation_sha = data.get("implementation_sha")
    if not SHA_RE.fullmatch(implementation_sha or ""):
        raise LifecycleError("STATE.md has no stable implementation_sha anchor.")
    head = run_command(["git", "rev-parse", "HEAD"], root, runner).stdout.strip()
    if not try_command(
        ["git", "merge-base", "--is-ancestor", implementation_sha, head], root, runner
    ):
        raise LifecycleError("implementation_sha must be an ancestor of HEAD.")
    expected_path = lifecycle_path(root, feature, runner)
    candidates = run_command(
        [
            "git",
            "rev-list",
            "--reverse",
            "--first-parent",
            f"{implementation_sha}..{head}",
        ],
        root,
        runner,
    ).stdout.split()
    bad: list[str] = []
    for commit in candidates:
        parents = run_command(
            ["git", "show", "-s", "--format=%P", commit], root, runner
        ).stdout.split()
        if len(parents) != 1:
            raise LifecycleError(
                f"Repair only covers single-parent suffix commits; {commit[:12]} is "
                f"a merge that the canonical sync-base / lifecycle paths already own."
            )
        paths = run_command(
            [
                "git",
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                commit,
            ],
            root,
            runner,
        ).stdout.split()
        touches_state = expected_path in paths
        touches_metrics = bool(set(paths) & metrics_paths(feature))
        functional = [path for path in paths if not NON_CODE_PATH_RE.search(path)]
        if touches_state and functional:
            raise LifecycleError(
                f"Commit {commit[:12]} also touches a functional path "
                f"({', '.join(functional)}); it is genuine drift past "
                f"implementation_sha, not a metrics bundling error. Run "
                f"/sdd:review <feature> to absorb it."
            )
        if touches_state and not touches_metrics:
            continue
        if touches_state and touches_metrics:
            bad.append(commit)
    if not bad:
        return (
            "No mixed STATE+metrics commits in the suffix; the canonical "
            "shape is already ship-ready."
        )
    # Capture the agent's intended STATE.md content (post-bad-commit): it
    # carries the full READY_FOR_PR metadata they wrote.
    intended_state = (change / "STATE.md").read_text(encoding="utf-8")
    intended = state_from_text(intended_state, f"{change / 'STATE.md'}")
    # Capture the consolidated metrics content: union of paths across the bad
    # commits, with the latest content the agent left on each.
    metrics_content: dict[str, str] = {}
    for commit in bad:
        paths = run_command(
            [
                "git",
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                commit,
            ],
            root,
            runner,
        ).stdout.split()
        for path in set(paths) & metrics_paths(feature):
            if path not in metrics_content:
                metrics_content[path] = run_command(
                    ["git", "show", f"{commit}:{path}"], root, runner
                ).stdout
    # Rewind the suffix. ``--mixed`` resets HEAD and the index to the
    # implementation anchor while leaving the working tree untouched — that
    # way the agent's STATE.md content and metrics content are still on disk
    # to be replayed through the canonical lifecycle shape.
    try:
        run_command(
            ["git", "reset", "--mixed", implementation_sha], root, runner
        )
    except LifecycleError as error:
        raise LifecycleError(
            f"Could not rewind the suffix to implementation_sha; the branch "
            f"may have been pushed. Details: {error}"
        ) from error
    # At this point: HEAD=implementation_sha, index=implementation_sha,
    # worktree=STATE.md at READY_FOR_PR (modified, allowed) plus metrics files
    # (modified, NOT allowed by ``ensure_clean_or_only_expected_state``).
    # Back the metrics files out of the worktree so the lifecycle helpers can
    # stage STATE.md cleanly.
    backup_dir = Path(tempfile.mkdtemp(prefix="sdd-repair-"))
    backups: dict[str, Path] = {}
    try:
        for path in metrics_content:
            source = root / path
            if source.exists():
                backup = backup_dir / path.replace("/", "_")
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, backup)
                backups[path] = backup
                source.unlink()
        # ``git reset --mixed`` left the worktree untouched. STATE.md on
        # disk is still the agent's intended READY_FOR_PR content — the
        # ``lifecycle_commit`` helper insists on a continuous parent STATE
        # at the expected source state, so restore STATE.md from the
        # implementation anchor's tree (which is ACTIVE) before walking it
        # forward.
        run_command(
            ["git", "checkout", implementation_sha, "--", expected_path],
            root,
            runner,
        )
        # Reconstruct the intermediate LOCAL_VERIFIED state. Only the state
        # name, local_review and implementation_sha change here — the rest of
        # the metadata travels unchanged in the second lifecycle commit.
        intermediate = {field: intended.get(field, "") for field in STATE_FIELDS}
        intermediate["schema"] = intermediate["schema"] or "1"
        intermediate["state"] = "LOCAL_VERIFIED"
        intermediate["local_review"] = "APPROVED"
        intermediate["implementation_sha"] = implementation_sha
        # ``lifecycle_commit`` writes its own STATE bytes (it does the strict
        # pre-write on the parent's continuity). Do NOT pre-write here: the
        # expected_before check inside the helper would see LOCAL_VERIFIED on
        # disk and refuse, since the implementation anchor's STATE.md is
        # ACTIVE.
        active_to_local = lifecycle_commit(
            root,
            feature,
            "ACTIVE->LOCAL_VERIFIED",
            intermediate,
            runner,
        )
        classify_lifecycle_commit(root, active_to_local, feature, runner)
        # Restore the agent's intended target content and replay the second
        # lifecycle transition.
        ready = lifecycle_commit(
            root,
            feature,
            "LOCAL_VERIFIED->READY_FOR_PR",
            intended,
            runner,
        )
        classify_lifecycle_commit(root, ready, feature, runner)
        # Re-emit the metrics files as a metrics-only commit. The content we
        # captured was the agent's last-known authoritative version; writing
        # it now is the same data the bad commit carried, only shaped right.
        if metrics_content:
            for path, content in metrics_content.items():
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            metrics_paths_sorted = sorted(metrics_content)
            run_command(
                ["git", "add", "--"] + metrics_paths_sorted, root, runner
            )
            subject = REVIEW_METRICS_SUBJECT.format(feature=feature)
            result = runner(
                [
                    "git",
                    "commit",
                    "--only",
                    "-m",
                    subject,
                    "--",
                ]
                + metrics_paths_sorted,
                cwd=root,
                check=False,
                capture_output=True,
                text=True,
            )
            if result.returncode:
                try:
                    run_command(
                        ["git", "restore", "--staged", "--"] + metrics_paths_sorted,
                        root,
                        runner,
                    )
                except LifecycleError:
                    pass
                detail = (result.stderr or result.stdout).strip()
                raise LifecycleError(
                    f"metrics commit failed during repair: {detail or 'unknown error'}"
                )
    finally:
        # Whatever happened, bring every backed-up file back so the user's
        # working tree never loses data — even on the failure paths above.
        for path, backup in backups.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(backup, target)
        shutil.rmtree(backup_dir, ignore_errors=True)
    # Final guard: the suffix must now be a ship-ready shape; ``validate-ship``
    # is also the deterministic check the ship skill runs.
    validate_ship_suffix(root, feature, runner=runner)
    return (
        f"Repaired {len(bad)} mixed commit(s); the suffix is now lifecycle-only."
    )


def record_pr(
    root: Path,
    feature: str,
    url: str,
    runner: Runner = subprocess.run,
) -> str:
    change = active_change(root, feature)
    ensure_local_gates(change)
    data = read_state(change)
    if not data or data.get("state") not in {"READY_FOR_PR", "PR_OPEN", "MERGED"}:
        raise LifecycleError("Change must be READY_FOR_PR before recording a PR.")
    repository, number = pr_identity(url)
    if repository.lower() != data.get("repository", "").lower():
        raise LifecycleError("PR repository does not match READY_FOR_PR metadata.")
    payload = query_pr(url, root, runner)
    prospective = dict(data)
    prospective.update({"pr_url": url.rstrip("/"), "pr_number": number})
    validate_pr_identity(prospective, payload)
    github_state = payload.get("state")
    if github_state == "CLOSED" and not payload.get("mergedAt"):
        raise LifecycleError(
            "Associated PR was CLOSED without merge. Reopen it or use the correct PR."
        )
    if github_state == "MERGED":
        merge_commit = payload.get("mergeCommit")
        merge_sha = (
            str(merge_commit.get("oid", ""))
            if isinstance(merge_commit, dict)
            else ""
        )
        if not payload.get("mergedAt") or not SHA_RE.match(merge_sha):
            raise LifecycleError("Merged PR has incomplete merge evidence.")
        prospective["state"] = "MERGED"
        prospective["pr_state"] = "MERGED"
        prospective["merge_evidence"] = "pr"
        prospective["merge_sha"] = merge_sha
    elif github_state == "OPEN":
        prospective["state"] = "PR_OPEN"
        prospective["pr_state"] = "OPEN"
        prospective["merge_sha"] = ""
    else:
        raise LifecycleError(f"Unsupported GitHub PR state '{github_state}'.")
    if data.get("state") in {"PR_OPEN", "MERGED"}:
        return f"{data['state']} already recorded."
    expected_path = lifecycle_path(root, feature, runner)
    ensure_clean_or_only_expected_state(root, expected_path, runner)
    if (change / "STATE.md").read_text(encoding="utf-8") != render_state(data):
        raise LifecycleError(
            "STATE.md has pre-existing edits; refusing to overwrite lifecycle metadata."
        )
    transition = "READY_FOR_PR->MERGED" if prospective["state"] == "MERGED" else "READY_FOR_PR->PR_OPEN"
    lifecycle = lifecycle_commit(root, feature, transition, prospective, runner)
    classify_lifecycle_commit(root, lifecycle, feature, runner)
    recorded = prospective["state"]
    return f"{recorded} recorded."


def require_merge(
    root: Path,
    feature: str,
    runner: Runner = subprocess.run,
    write: bool = True,
) -> tuple[dict[str, str], dict[str, object], bool]:
    change = active_change(root, feature)
    ensure_local_gates(change, strict=True)
    data = read_state(change)
    if not data:
        raise LifecycleError(
            "Legacy active change has no STATE.md. Run /sdd:review, associate its "
            "real PR, and retry; merge evidence is never inferred."
        )
    if data.get("local_review") != "APPROVED":
        raise LifecycleError("Local review is not approved in STATE.md.")

    # Two evidence paths, both objective. A recorded PR is the authority when it
    # exists; otherwise git itself proves the merge — the reviewed commit
    # contained in the base, or the base carrying the same change squashed or
    # rebased — so workflows without GitHub PRs (no remote, trunk-based, GitLab,
    # local merges) can still close the loop instead of being stuck at
    # READY_FOR_PR forever.
    # PR_OPEN asserts a Pull Request exists, so it is always judged on PR
    # evidence — missing metadata there is an error, not a fallback.
    use_local_evidence = (
        not data.get("pr_url")
        and data.get("state") in {"READY_FOR_PR", "MERGED"}
        and data.get("merge_evidence", "") in {"", "ancestor", "equivalent"}
    )
    if use_local_evidence:
        kind, base_ref, merge_sha = verify_local_merge(root, data, runner)
        data["state"] = "MERGED"
        data["pr_state"] = ""
        data["merge_evidence"] = kind
        data["merge_sha"] = merge_sha
        changed = write_state(change, data) if write else False
        return data, {"evidence": kind, "base_ref": base_ref}, changed

    if data.get("state") not in {"PR_OPEN", "MERGED"}:
        raise LifecycleError(
            f"Change must be PR_OPEN or MERGED before archive; found '{data.get('state')}'."
        )
    validate_pr_metadata(data)
    payload = query_pr(data["pr_url"], root, runner)
    validate_pr_identity(data, payload)
    github_state = payload.get("state")
    merged_at = payload.get("mergedAt")
    merge_commit = payload.get("mergeCommit")
    merge_sha = (
        str(merge_commit.get("oid", ""))
        if isinstance(merge_commit, dict)
        else ""
    )
    if github_state == "OPEN":
        raise LifecycleError(
            f"PR #{data.get('pr_number')} is still OPEN. Merge it, then rerun /sdd:archive."
        )
    if github_state == "CLOSED" and not merged_at:
        raise LifecycleError(
            f"PR #{data.get('pr_number')} was CLOSED without merge. Reopen or replace it."
        )
    if github_state != "MERGED" or not merged_at or not SHA_RE.match(merge_sha):
        raise LifecycleError(
            "GitHub did not provide complete MERGED evidence and a merge commit SHA."
        )
    data["state"] = "MERGED"
    data["pr_state"] = "MERGED"
    data["merge_evidence"] = "pr"
    data["merge_sha"] = merge_sha
    changed = write_state(change, data) if write else False
    return data, payload, changed


def roadmap_feature(body: str) -> str:
    text = body.split("→", 1)[0]
    text = re.split(r"\s+—\s+|\s+-\s+", text, maxsplit=1)[0]
    return text.strip().strip("`")


def update_roadmap(root: Path, feature: str, archive_relative: str) -> str:
    """Tick the feature's roadmap entry.

    Returns `ticked` (updated), `current` (matched, already correct), `unmatched`
    (no entry names this feature) or `absent` (no roadmap at all). The caller
    reports `unmatched`: a silent no-op would let archive claim a roadmap tick
    that never happened.
    """
    roadmap = root / "sdd" / "roadmap.md"
    if not roadmap.is_file():
        return "absent"
    original = roadmap.read_text(encoding="utf-8")
    output: list[str] = []
    changed = False
    matched = False
    for line in original.splitlines(keepends=True):
        match = ROADMAP_ENTRY_RE.match(line.rstrip("\n"))
        if not match or roadmap_feature(match.group("body")) != feature:
            output.append(line)
            continue
        matched = True
        body = match.group("body")
        pointer = CHANGE_POINTER_RE.search(body)
        if pointer:
            body = (
                body[: pointer.start("path")]
                + archive_relative
                + body[pointer.end("path") :]
            )
        else:
            # No pointer to rewrite: /sdd:new stopped annotating in-flight changes
            # (ADR 0001, D5), because that annotation was derived state duplicated
            # into a shared file and it conflicted on merge between adjacent
            # entries. Archive is post-merge and serialized, so it is the right
            # place to record where the change ended up — append it here, or the
            # roadmap would tick without leaving any trace of the archive.
            body = f"{body.rstrip()} → {archive_relative}"
        newline = "\n" if line.endswith("\n") else ""
        updated = f"{match.group('prefix')}[x]{body}{newline}"
        output.append(updated)
        changed = changed or updated != line
    if changed:
        roadmap.write_text("".join(output), encoding="utf-8")
    if not matched:
        return "unmatched"
    return "ticked" if changed else "current"


def stage_archive_move(
    root: Path,
    change: Path,
    destination: Path,
    runner: Runner = subprocess.run,
) -> None:
    """Reflect the archive move in the git index.

    `shutil.move` is a filesystem move, invisible to git: the deletion of the
    active change is left unstaged. A commit that stages explicit paths — rather
    than `git add -A sdd/` — then keeps the old directory in HEAD, and the next
    checkout materializes it again as an orphan that `sdd-doctor` reads as an
    active change (SDD003 + SDD009 + SDD012 + SDD016, all four from that single
    dropped deletion). Staging both sides here makes the move atomic for whatever
    the caller commits afterwards.

    Deliberately scoped to the two paths of the move: living specs, the roadmap
    and the metrics stay unstaged, because those are the files the human is
    supposed to read before committing. Each side is staged on its own so a
    never-tracked source (nothing to delete, an unmatched pathspec for `git add`)
    cannot stop the destination from being staged. Nothing here is fatal — the
    archive already succeeded on disk, and a repository this fails in is one
    where the caller stages by hand anyway.
    """
    inside = try_command(
        ["git", "rev-parse", "--is-inside-work-tree"], root, runner
    )
    if not inside or inside.stdout.strip() != "true":
        return
    for path in (change, destination):
        try_command(["git", "add", "-A", "--", str(path)], root, runner)


def stale_change_links(
    root: Path, feature: str, runner: Runner = subprocess.run
) -> list[str]:
    """Files still pointing at the pre-archive path of a change.

    The move to `sdd/changes/archive/<date>-<feature>/` breaks every link that
    anchored to `sdd/changes/<feature>/` — docs deliverables routinely carry
    them ("full detail in the proposal") and nothing else in the flow reads
    those files again, so the rot only surfaces when a reader clicks. Measured
    on a real project: two capability docs shipped with dead links and were
    fixed in a separate session days later.

    `--untracked` matters: the docs pages archive itself creates are usually
    not committed yet when this runs. The archive directory is excluded — the
    moved change referring to its own old path is history, not rot.
    """
    matches = try_command(
        [
            "git",
            "grep",
            "-I",
            "-l",
            "--untracked",
            "-E",
            "-e",
            f"sdd/changes/{re.escape(feature)}($|[^A-Za-z0-9_-])",
            "--",
            ".",
            ":(exclude)sdd/changes/archive",
        ],
        root,
        runner,
    )
    if not matches:
        return []
    return [line for line in matches.stdout.splitlines() if line.strip()]


def finalize_archive(
    root: Path,
    feature: str,
    specs_confirmed: bool,
    runner: Runner = subprocess.run,
    today: date | None = None,
) -> str:
    existing_archive = archived_change(root, feature)
    if existing_archive:
        data = read_state(existing_archive)
        if data and data.get("state") == "ARCHIVED":
            return f"Already archived at {existing_archive.relative_to(root)}."
        raise LifecycleError(
            f"Archive already exists at {existing_archive.relative_to(root)} "
            "without valid ARCHIVED metadata."
        )
    if not specs_confirmed:
        raise LifecycleError(
            "Refusing final archive until living specs have been updated after merge."
        )
    change = active_change(root, feature)
    data, _, _ = require_merge(root, feature, runner, write=False)
    if data.get("state") != "MERGED":
        raise LifecycleError("Merge evidence was not recorded before final archive.")
    archive_date = (today or date.today()).isoformat()
    destination = change.parent / "archive" / f"{archive_date}-{feature}"
    if destination.exists():
        raise LifecycleError(f"Archive destination already exists: {destination}")
    data["state"] = "ARCHIVED"
    write_state(change, data)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(change), str(destination))
    stage_archive_move(root, change, destination, runner)
    archive_relative = f"changes/archive/{destination.name}/"
    roadmap_result = update_roadmap(root, feature, archive_relative)
    message = f"Archived at {destination.relative_to(root)}."
    if roadmap_result == "unmatched":
        message += (
            f" WARNING: no roadmap entry names '{feature}', so nothing was ticked "
            "— check sdd/roadmap.md by hand."
        )
    stale = stale_change_links(root, feature, runner)
    if stale:
        listed = ", ".join(stale)
        message += (
            f" WARNING: these files still link to 'sdd/changes/{feature}/', a "
            f"path this archive just moved — repoint them to "
            f"'sdd/{archive_relative}' before committing: {listed}"
        )
    return message


def publish_archive(
    root: Path,
    feature: str,
    dry_run: bool = False,
    runner: Runner = subprocess.run,
) -> str:
    """Publish the archive's bookkeeping commit on the base branch.

    Why archive publishes at all, when ship owns publishing feature branches:
    the archive commit is the *only* commit the flow creates directly on the base,
    and leaving it local makes the base diverge from origin permanently. Every
    later feature branches from `origin/<base>` (EnterWorktree's `fresh` default),
    so it branches from a base that does not contain the archive — the check
    reports "N local commit(s) NOT in origin" on every feature from then on, the
    roadmap tick is invisible to every other clone, and a colleague's `/sdd:doctor`
    still sees the change as active. The bookkeeping is not closed until it is
    shared.

    Every guard here answers "what exactly am I about to push?", because that is
    the question that makes pushing to a shared branch safe:

    - the change must be ARCHIVED, and HEAD must be on its recorded base;
    - `sdd/` must be committed, or the push would publish half an archive;
    - the local base must end up a fast-forward of `origin/<base>`. When the
      remote moved on — the normal case with features closing in parallel — the
      local archive commits are rebased onto it, resolving only the append-only
      bookkeeping files (`sdd/metrics.md`, `sdd/roadmap.md`) whose merge is
      decidable. Anything else restores the branch untouched and refuses: it is
      the user's to integrate, and never a force-push;
    - every commit about to be pushed must touch `sdd/` only. Unrelated local work
      on the base is not archive's to publish, and stopping is the answer.
    """
    archive = archived_change(root, feature)
    if archive is None:
        raise LifecycleError(
            f"'{feature}' has no archive yet — run finalize-archive first."
        )
    data = read_state(archive)
    if not data or data.get("state") != "ARCHIVED":
        raise LifecycleError(
            f"{archive.relative_to(root)} is not recorded as ARCHIVED, so there is "
            "nothing to publish."
        )
    base = data.get("base_branch", "").strip()
    if not base:
        raise LifecycleError(
            f"{archive.relative_to(root)} records no base_branch, so where to "
            "publish is unknown. Fix STATE.md rather than guessing a branch."
        )
    current = run_command(["git", "branch", "--show-current"], root, runner).stdout.strip()
    if current != base:
        raise LifecycleError(
            f"Publishing the archive must happen on '{base}' (shared rule 10), and "
            f"HEAD is on '{current or '(detached)'}'."
        )
    pending = run_command(
        ["git", "status", "--porcelain", "--", "sdd"], root, runner
    ).stdout.strip()
    if pending:
        raise LifecycleError(
            "sdd/ has uncommitted changes, so the archive commit is not complete "
            f"yet — commit it before publishing:\n{pending}"
        )
    if not try_command(["git", "rev-parse", "--verify", "--quiet", "origin"], root, runner) \
            and not try_command(["git", "remote", "get-url", "origin"], root, runner):
        return (
            "No 'origin' remote: the archive stays local, which is a supported "
            "workflow (the merge gate proves merges without a remote too). Nothing "
            "to publish."
        )
    if not try_command(["git", "fetch", "origin", base], root, runner):
        raise LifecycleError(
            f"`git fetch origin {base}` failed, so what the remote holds is "
            "unknown. Nothing was pushed."
        )
    remote_ref = f"origin/{base}"
    if not try_command(
        ["git", "rev-parse", "--verify", "--quiet", f"{remote_ref}^{{commit}}"],
        root,
        runner,
    ):
        raise LifecycleError(
            f"'{remote_ref}' does not exist after fetching. Publish the base branch "
            f"first: git push -u origin {base}."
        )
    integrated: list[str] = []
    diverged = False
    if not try_command(
        ["git", "merge-base", "--is-ancestor", remote_ref, base], root, runner
    ):
        # The remote moved on. With features closing in parallel this is the
        # normal case, not an exception: the archive commit is the only commit the
        # flow makes on the base, so two archives diverge by construction — and
        # they collide on files that are append-only by design.
        fork = run_command(
            ["git", "merge-base", remote_ref, base], root, runner
        ).stdout.strip()
        local, outside = unpushed_bookkeeping(root, f"{fork}..{base}", runner)
        if outside:
            listed = ", ".join(outside[:5]) + (" …" if len(outside) > 5 else "")
            raise LifecycleError(
                f"'{remote_ref}' moved on, and your local '{base}' carries "
                f"{len(local)} commit(s) touching files outside sdd/ ({listed}). "
                "Integrating them is not archive's call — rebase them deliberately, "
                "then re-run."
            )
        if dry_run:
            return (
                f"Would integrate {remote_ref} under {len(local)} local archive "
                f"commit(s), then push: {'; '.join(local)}"
            )
        integrated = integrate_base(root, base, remote_ref, runner)
        diverged = True
    range_spec = f"{remote_ref}..{base}"
    commits, outside = unpushed_bookkeeping(root, range_spec, runner)
    if not commits:
        return f"'{base}' already matches {remote_ref}: the archive is published."
    if outside:
        listed = ", ".join(outside[:5]) + (" …" if len(outside) > 5 else "")
        raise LifecycleError(
            f"'{base}' carries {len(commits)} unpushed commit(s) touching files "
            f"outside sdd/ ({listed}). Publishing them is not archive's call — push "
            "them deliberately, then re-run."
        )
    listed = "; ".join(commits)
    prefix = ""
    if diverged:
        detail = f", resolving {', '.join(integrated)}" if integrated else ""
        prefix = f"Integrated {remote_ref} under the local archive commit(s){detail}. "
    if dry_run:
        return f"Would push {len(commits)} archive commit(s) to {remote_ref}: {listed}"
    if not try_command(["git", "push", "origin", base], root, runner):
        raise LifecycleError(
            f"`git push origin {base}` was refused (a protected branch, or no "
            "permission). The archive is committed locally and correct; publish it "
            "the way this repository requires — e.g. a bookkeeping branch and PR: "
            f"git switch -c sdd/archive-{feature} && git push -u origin "
            f"sdd/archive-{feature}."
        )
    local_sha = run_command(["git", "rev-parse", base], root, runner).stdout.strip()
    run_command(["git", "fetch", "origin", base], root, runner)
    remote_sha = run_command(["git", "rev-parse", remote_ref], root, runner).stdout.strip()
    if local_sha != remote_sha:
        raise LifecycleError(
            f"The push reported success but {remote_ref} is at {remote_sha[:8]} "
            f"instead of {local_sha[:8]}. Check the remote before reporting a "
            "closed loop."
        )
    return (
        f"{prefix}Published {len(commits)} archive commit(s) to {remote_ref} "
        f"({local_sha[:8]}): {listed}"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("start", "mark-local-verified", "verify-merge"):
        command = subparsers.add_parser(name)
        command.add_argument("feature")
    ship = subparsers.add_parser("validate-ship")
    ship.add_argument("feature")
    ready = subparsers.add_parser("mark-ready")
    ready.add_argument("feature")
    ready.add_argument("--base", required=True)
    record_review_cmd = subparsers.add_parser(
        "record-review",
        help="review milestone: certify + advance lifecycle + commit pending metrics atomically",
    )
    record_review_cmd.add_argument("--metrics-only", action="store_true",
                                      help="commit pending metrics from a recertified PR_OPEN change")
    record_review_cmd.add_argument("feature")
    record_review_cmd.add_argument("--base", required=True)
    recover = subparsers.add_parser(
        "recover-review", help="complete a delegated review using its exact receipt and HEAD",
    )
    recover.add_argument("feature")
    recover.add_argument("--receipt-id", required=True)
    recover.add_argument("--head", required=True)
    recover.add_argument("--branch", required=True)
    recover.add_argument("--attempt", required=True)
    recover.add_argument("--phase", choices=sorted(PANEL_RECEIPT_PHASES), required=True)
    recover.add_argument("--scope-id", required=True)
    recover.add_argument("--reviewed-sha", required=True)
    recover.add_argument("--binding-digest", required=True,
                         help="digest of the launcher's attempt binding (the file alone is not authority)")
    recover.add_argument("--base")
    repair_suffix = subparsers.add_parser(
        "repair-review-suffix",
        help=(
            "rewind a suffix that bundles STATE.md into a metrics commit and replay "
            "the canonical milestone sequence (unpushed branches only)"
        ),
    )
    repair_suffix.add_argument("feature")
    recertify = subparsers.add_parser(
        "mark-recertified",
        help="re-anchor implementation_sha on the same open PR after a fix",
    )
    recertify.add_argument("feature")
    record = subparsers.add_parser("record-pr")
    record.add_argument("feature")
    record.add_argument("--url", required=True)
    sync = subparsers.add_parser(
        "sync-base",
        help="merge the base branch into the feature branch (exit 2 = conflicts left)",
    )
    sync.add_argument("feature")
    sync.add_argument("--json", action="store_true", help="machine-readable output")
    record_sync = subparsers.add_parser(
        "record-sync",
        help="record a resolved base sync as the branch's authorized merge commit",
    )
    record_sync.add_argument("feature")
    record_sync.add_argument(
        "--verification",
        default="",
        help="the project's verification command that was run on the resolution",
    )
    record_sync.add_argument(
        "--failed",
        action="store_true",
        help="record that the verification command failed (nothing is hidden)",
    )
    finalize = subparsers.add_parser("finalize-archive")
    finalize.add_argument("feature")
    finalize.add_argument("--specs-confirmed", action="store_true")
    block = subparsers.add_parser(
        "block",
        help="append a canonical entry to the change's BLOCKED.md (shared rule 5)",
    )
    block.add_argument("feature")
    block.add_argument("--phase", required=True, help="new|design|tasks|run|review|ship|archive")
    block.add_argument("--type", required=True, choices=BLOCKED_TYPES, dest="kind")
    block.add_argument("--title", required=True)
    block.add_argument("--why", required=True, help="what & why, one paragraph")
    block.add_argument("--resume", required=True, help="the exact resume command")
    block.add_argument(
        "--task",
        action="append",
        default=[],
        help="task id this entry covers (repeatable), e.g. --task 4.3",
    )
    preflight = subparsers.add_parser(
        "preflight-archive",
        help="check every archive precondition at once, with the fix for each; writes nothing",
    )
    preflight.add_argument("feature")
    preflight.add_argument("--base", help="base branch (default: STATE.md, then origin/HEAD, then main)")
    preflight.add_argument("--no-fetch", action="store_true", help="do not fetch origin before comparing")
    preflight.add_argument("--json", action="store_true")
    receipt = subparsers.add_parser(
        "receipt", help="show the feature-scale panel receipt and whether it certifies HEAD"
    )
    receipt.add_argument("feature")
    receipt.add_argument("--json", action="store_true")
    blocked = subparsers.add_parser("blocked", help="list the change's BLOCKED entries")
    blocked.add_argument("feature")
    blocked.add_argument("--json", action="store_true")
    publish = subparsers.add_parser(
        "publish-archive",
        help="push the archive's bookkeeping commit to the base branch",
    )
    publish.add_argument("feature")
    publish.add_argument(
        "--dry-run",
        action="store_true",
        help="run every guard and report what would be pushed, without pushing",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "start":
            message = start_change(root, args.feature)
        elif args.command == "mark-local-verified":
            with review_lock(root, args.feature):
                message = mark_local_verified(root, args.feature)
        elif args.command == "mark-ready":
            with review_lock(root, args.feature):
                message = mark_ready(root, args.feature, args.base)
        elif args.command == "record-review":
            with review_lock(root, args.feature):
                message = record_review(root, args.feature, args.base, metrics_only=args.metrics_only)
        elif args.command == "recover-review":
            message = recover_review(root, args.feature, receipt_id=args.receipt_id,
                                     head=args.head, branch=args.branch, attempt=args.attempt, phase=args.phase,
                                     scope_id=args.scope_id, reviewed_sha=args.reviewed_sha,
                                     binding_digest=args.binding_digest, base_branch=args.base)
        elif args.command == "repair-review-suffix":
            with review_lock(root, args.feature):
                message = repair_review_suffix(root, args.feature)
        elif args.command == "mark-recertified":
            with review_lock(root, args.feature):
                message = mark_recertified(root, args.feature)
        elif args.command == "record-pr":
            with review_lock(root, args.feature):
                message = record_pr(root, args.feature, args.url)
        elif args.command == "block":
            message = block_change(
                root,
                args.feature,
                phase=args.phase,
                kind=args.kind,
                title=args.title,
                why=args.why,
                resume=args.resume,
                tasks=tuple(args.task),
            )
        elif args.command == "preflight-archive":
            report = preflight_archive(root, args.feature, base=args.base, fetch=not args.no_fetch)
            print(json.dumps(report, indent=2) if args.json else render_preflight(report))
            return 0 if report["ready"] else 2
        elif args.command == "receipt":
            change = active_change(root, args.feature)
            data = panel_receipt(root, args.feature) or {}
            head = run_command(["git", "rev-parse", "HEAD"], root).stdout.strip()
            try:
                certifies = bool(data) and ensure_panel_receipt(change, root) == data
            except LifecycleError:
                certifies = False
            summary = {
                "feature": args.feature, "present": bool(data), "phase": data.get("phase"),
                "gate": data.get("gate"), "sha": data.get("sha"), "head": head, "at": data.get("at"),
                "certifies_head": certifies,
                "reviewers": [
                    {"reviewer_id": r.get("reviewer_id"), "verdict": r.get("verdict"), "status": r.get("status")}
                    for r in data.get("reviewers", [])
                ],
            }
            if args.json:
                print(json.dumps(summary, indent=2))
            else:
                if not data:
                    print(f"No panel receipt for '{args.feature}'.")
                else:
                    print(f"receipt: phase {data.get('phase')} · gate {data.get('gate')} · sha {str(data.get('sha'))[:12]} · at {data.get('at')}")
                    for r in summary["reviewers"]:
                        print(f"  {r['reviewer_id']}: {r['verdict']} ({r['status']})")
                    print(f"HEAD {head[:12]}")
                print("RECEIPT: CERTIFIES_HEAD" if certifies else "RECEIPT: STALE_OR_MISSING")
            return 0
        elif args.command == "blocked":
            entries = blocked_entries(active_change(root, args.feature))
            if args.json:
                print(json.dumps([entry.to_dict() for entry in entries], indent=2))
            elif not entries:
                print("No BLOCKED entries.")
            else:
                for entry in entries:
                    flag = "blocks READY_FOR_PR" if entry.blocks_locally else "travels with the PR"
                    print(f"[{entry.kind}] {entry.title} ({flag})")
            return 0
        elif args.command == "sync-base":
            report = sync_base(root, args.feature)
            print(json.dumps(report, indent=2) if args.json else render_sync(report))
            # Exit 2 is the actionable outcome, not a failure: the merge is in
            # progress and the paths it names need a decision. A distinct code is
            # what lets the caller branch on it without parsing prose.
            return 2 if report["pending"] else 0
        elif args.command == "record-sync":
            commit, conflicts = commit_sync(
                root, args.feature, args.verification, args.failed
            )
            listed = ", ".join(conflicts) if conflicts else "no conflicts"
            message = f"Sync recorded as {commit[:12]} ({listed})."
            if args.failed:
                message += (
                    " The verification FAILED and that is recorded in the commit: "
                    "do not publish this as verified."
                )
        elif args.command == "validate-ship":
            commits = validate_ship_suffix(root, args.feature)
            message = f"Ship lifecycle gates passed ({len(commits)} suffix commit(s))."
        elif args.command == "verify-merge":
            data, _, changed = require_merge(root, args.feature)
            state = "recorded" if changed else "already recorded"
            # Name the evidence kind: how a merge was proven is part of the
            # answer, not an implementation detail.
            message = f"MERGED evidence {state} ({data.get('merge_evidence')})."
        elif args.command == "publish-archive":
            message = publish_archive(root, args.feature, dry_run=args.dry_run)
        else:
            message = finalize_archive(
                root, args.feature, specs_confirmed=args.specs_confirmed
            )
    except LifecycleError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
