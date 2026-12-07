#!/usr/bin/env python3
"""Single executor of a change's Verification section (D3 / R3).

`/sdd:run` used to hand Verification to the implementer and then run it again at
the close, and QA ran the same suites a third time. This script is the one owner:
the coordinator runs it once per applicable selection and reads its evidence.

    sdd_run_verification.py --root . --feature F --all            # end of a full run: pending tasks
    sdd_run_verification.py --root . --feature F --section N      # explicit Verification section
    sdd_run_verification.py --root . --feature F --task N.M       # explicit Verification task

A selection that is not Verification (a functional section or task) executes
nothing: its own specific tests belong to its implementer and panel. Every
command is the literal one of `sdd/project.md` (one optional
`PYTHONDONTWRITEBYTECODE=1` prefix), runs in the foreground from the worktree
root as an argv (no shell) under a timeout, and a command shared by several
tasks runs once. Each command's evidence — command, output tail, SHA, worktree
digest before/after, scope, result — is written outside the tree, under
`<git common dir>/sdd/verification/<feature>.json`. A failure, a timeout or a
worktree that changed while the command ran never marks a task; a task is marked
`[x]` (unless `--no-mark`) only when every one of its commands passed. Evidence
is never reused across executions.

Exit 0: everything selected passed (or nothing was selected); 1: a command
failed; 2: the specification cannot be executed (no command, ambiguous, not in
`project.md`). Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worktree_fingerprint  # noqa: E402

DEFAULT_TIMEOUT = 1800
PREFIX = "PYTHONDONTWRITEBYTECODE=1"
SECTION_RE = re.compile(r"^##\s+(\d+)\.\s+(.*?)\s*$")
TASK_RE = re.compile(r"^(\s*)- \[([ xX])\]\s+(\d+\.\d+)\s+(.*)$")
SPAN_RE = re.compile(r"`([^`]+)`")
UNITTEST_RAN_RE = re.compile(r"^Ran (\d+) tests? in ", re.MULTILINE)


class SpecError(Exception):
    """The Verification section cannot be executed as written."""


def normalize(command: str) -> str:
    command = command.strip()
    return command[len(PREFIX):].strip() if command.startswith(PREFIX + " ") else command


def project_commands(root: Path) -> set[str]:
    path = root / "sdd" / "project.md"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SpecError(f"cannot read sdd/project.md: {error}") from error
    block = re.search(r"^##\s+Commands\s*$(.*?)(?=^##\s|\Z)", text, re.MULTILINE | re.DOTALL)
    if not block:
        raise SpecError("sdd/project.md has no '## Commands' section")
    commands = {normalize(span) for line in block.group(1).splitlines() if line.lstrip().startswith("- ")
                for span in SPAN_RE.findall(line)}
    if not commands:
        raise SpecError("sdd/project.md lists no commands")
    return commands


def parse_tasks(text: str) -> list[dict]:
    """Sections with their tasks; a task keeps its line index, state, manual flag and text."""
    sections: list[dict] = []
    current = None
    for index, line in enumerate(text.splitlines()):
        heading = SECTION_RE.match(line)
        if heading:
            title = re.sub(r"<!--.*?-->", "", heading.group(2)).strip()
            current = {"number": int(heading.group(1)), "title": title, "tasks": []}
            sections.append(current)
            continue
        task = TASK_RE.match(line)
        if task and current is not None:
            current["tasks"].append({"id": task.group(3), "line": index, "done": task.group(2) != " ",
                                     "manual": "<!-- manual -->" in line, "text": task.group(4)})
    return sections


def is_verification(section: dict) -> bool:
    return section["title"].strip().lower() == "verification"


def select(sections: list[dict], *, section: int | None, task: str | None, everything: bool) -> list[tuple[dict, dict]]:
    chosen = []
    for sec in sections:
        if not is_verification(sec):
            continue
        for item in sec["tasks"]:
            if item["manual"]:
                continue
            if everything and not item["done"]:
                chosen.append((sec, item))
            elif section is not None and sec["number"] == section:
                chosen.append((sec, item))
            elif task is not None and item["id"] == task:
                chosen.append((sec, item))
    return chosen


def task_command(item: dict, allowed: set[str]) -> str:
    spans = [span for span in SPAN_RE.findall(item["text"]) if normalize(span) in allowed]
    if len(spans) != 1:
        raise SpecError(f"task {item['id']} must name exactly one command listed in sdd/project.md "
                        f"(found {len(spans)}); correct the task before running Verification")
    return normalize(spans[0])


def tree_digest(root: Path) -> str:
    snap = worktree_fingerprint.snapshot(root)
    return hashlib.sha256(json.dumps([snap["head"], snap["entries"]], sort_keys=True).encode()).hexdigest()


def output_tail(text: str, limit: int = 40) -> str:
    lines = text.strip().splitlines()
    return "\n".join(lines[-limit:])


def execute(root: Path, command: str, timeout: int, scope: str) -> dict:
    argv = shlex.split(command)
    started = time.monotonic()
    before = tree_digest(root)
    record = {"command": command, "scope": scope, "sha": subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip(), "tree_before": before}
    try:
        done = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        output = (done.stdout or "") + (done.stderr or "")
        result = "PASS" if done.returncode == 0 else "FAIL"
        record["exit"] = done.returncode
        if result == "PASS" and "unittest" in argv:
            ran = UNITTEST_RAN_RE.search(output)
            if not ran or int(ran.group(1)) == 0:
                result, record["reason"] = "FAIL", "unittest ran zero tests"
    except subprocess.TimeoutExpired as error:
        output = ((error.stdout or b"").decode(errors="replace") if isinstance(error.stdout, bytes) else error.stdout or "")
        result, record["exit"] = "TIMEOUT", None
    except OSError as error:
        output, result, record["exit"], record["reason"] = str(error), "FAIL", None, "command could not start"
    after = tree_digest(root)
    record.update(tree_after=after, seconds=round(time.monotonic() - started, 2), output_tail=output_tail(output))
    if result == "PASS" and after != before:
        result, record["reason"] = "CHANGED", "the worktree changed while the command ran"
    record["result"] = result
    return record


def evidence_path(root: Path, feature: str) -> Path:
    common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=root, capture_output=True, text=True).stdout.strip()
    return (root / common).resolve() / "sdd" / "verification" / f"{feature}.json"


def write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            handle.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def mark_tasks(tasks_path: Path, ids: list[str]) -> None:
    lines = tasks_path.read_text(encoding="utf-8").splitlines(keepends=True)
    for index, line in enumerate(lines):
        task = TASK_RE.match(line.rstrip("\r\n"))
        if task and task.group(3) in ids and task.group(2) == " ":
            lines[index] = line.replace("- [ ]", "- [x]", 1)
    tasks_path.write_text("".join(lines), encoding="utf-8")


def run(root: Path, feature: str, *, section: int | None, task: str | None, everything: bool,
        timeout: int, mark: bool) -> tuple[int, dict]:
    tasks_path = root / "sdd" / "changes" / feature / "tasks.md"
    sections = parse_tasks(tasks_path.read_text(encoding="utf-8"))
    chosen = select(sections, section=section, task=task, everything=everything)
    scope = "all" if everything else (f"section:{section}" if section is not None else f"task:{task}")
    report: dict = {"feature": feature, "scope": scope, "selected": [item["id"] for _, item in chosen],
                    "executed": [], "results": [], "ok": True}
    if not chosen:
        report["reason"] = "nothing selected: the selection is not a pending or explicit Verification task"
        return 0, report
    allowed = project_commands(root)
    plan = [(item, task_command(item, allowed)) for _, item in chosen]
    results: dict[str, dict] = {}
    for _, command in plan:
        if command not in results:  # one execution per distinct command and selection
            results[command] = execute(root, command, timeout, scope)
            report["executed"].append(command)
    report["results"] = [results[command] for command in report["executed"]]
    report["tasks"] = {item["id"]: results[command]["result"] for item, command in plan}
    report["ok"] = all(r["result"] == "PASS" for r in results.values())
    passed = [item["id"] for item, command in plan if results[command]["result"] == "PASS"]
    if mark and passed:
        mark_tasks(tasks_path, passed)
        report["marked"] = passed
    write_atomic(evidence_path(root, feature), report)
    return (0 if report["ok"] else 1), report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--feature", required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--all", action="store_true", help="end of a full run: every pending Verification task")
    group.add_argument("--section", type=int, help="explicit section number")
    group.add_argument("--task", help="explicit task number (N.M)")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--no-mark", action="store_true", help="do not tick passing tasks in tasks.md")
    args = parser.parse_args(argv)
    try:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", args.feature):
            raise SpecError("invalid feature name")
        if args.timeout <= 0:
            raise SpecError("--timeout must be positive")
        code, report = run(args.root.resolve(), args.feature, section=args.section, task=args.task,
                           everything=args.all, timeout=args.timeout, mark=not args.no_mark)
    except (SpecError, OSError, worktree_fingerprint.GuardError) as error:
        print(json.dumps({"ok": False, "error": str(error)}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
