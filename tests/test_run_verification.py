"""R3 / D3: one executor of Verification, measured with an instrumented runner."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import sdd_run_verification as verification  # noqa: E402

SCRIPT = ROOT / "scripts" / "sdd_run_verification.py"
PROJECT = """# Project

## Commands

- Test: `PYTHONDONTWRITEBYTECODE=1 python3 tools/probe.py suite`
- Lint: `python3 tools/probe.py lint`
- Slow: `python3 tools/probe.py slow`
- Dirty: `python3 tools/probe.py dirty`
- Revert: `python3 tools/probe.py revert`
- Fail: `python3 tools/probe.py fail`
- Empty: `python3 -m unittest discover -s empty_tests`
"""
PROBE = """import os, sys, time
from pathlib import Path
with open(os.environ["PROBE_LOG"], "a") as log:
    log.write(sys.argv[1] + "\\n")
mode = sys.argv[1]
if mode == "slow":
    time.sleep(30)
if mode == "dirty":
    Path("leftover.txt").write_text("x")
if mode == "revert":
    Path("scratch.txt").write_text("x"); Path("scratch.txt").unlink()
sys.exit(1 if mode == "fail" else 0)
"""


def tasks(verification_body: str) -> str:
    return ("# Tasks\n\n## 1. Domain\n\n- [x] 1.1 Done [R1]\n\n## 2. API\n\n- [ ] 2.1 Pending [R1]\n\n"
            "## 3. Verification\n\n" + verification_body)


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.log = Path(tempfile.mkdtemp()) / "probe.log"
        self.addCleanup(shutil.rmtree, self.log.parent, True)
        (self.root / "sdd" / "changes" / "demo").mkdir(parents=True)
        (self.root / "tools").mkdir()
        (self.root / "empty_tests").mkdir()
        (self.root / "sdd" / "project.md").write_text(PROJECT, encoding="utf-8")
        (self.root / "tools" / "probe.py").write_text(PROBE, encoding="utf-8")
        self.git("init", "-q", "-b", "sdd/demo")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def write_tasks(self, body: str) -> Path:
        path = self.root / "sdd" / "changes" / "demo" / "tasks.md"
        path.write_text(tasks(body), encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "fixture")
        return path

    def run_verification(self, *args: str) -> tuple[int, dict]:
        env = {**os.environ, "PROBE_LOG": str(self.log)}
        done = subprocess.run([sys.executable, str(SCRIPT), "--root", str(self.root), "--feature", "demo", *args],
                              capture_output=True, text=True, env=env)
        return done.returncode, json.loads(done.stdout)

    def executions(self) -> list[str]:
        return self.log.read_text().split() if self.log.exists() else []


BODY = ("- [ ] 3.1 Suite `PYTHONDONTWRITEBYTECODE=1 python3 tools/probe.py suite` [R1]\n"
        "- [ ] 3.2 Lint `python3 tools/probe.py lint` [R1]\n")


class ExecutorTests(Fixture):
    def test_full_run_executes_each_global_command_once_and_marks_the_tasks(self) -> None:
        path = self.write_tasks(BODY)
        code, report = self.run_verification("--all")
        self.assertEqual(0, code, report)
        self.assertEqual(["suite", "lint"], self.executions())
        self.assertEqual({"3.1": "PASS", "3.2": "PASS"}, report["tasks"])
        self.assertEqual(["3.1", "3.2"], report["marked"])
        self.assertEqual(2, path.read_text().count("- [x] 3."))
        self.assertTrue(all(r["sha"] and r["tree_before"] == r["tree_after"] for r in report["results"]))
        # The functional tasks and the section markers are untouched.
        self.assertIn("- [ ] 2.1 Pending", path.read_text())

    def test_a_command_shared_by_two_tasks_runs_once(self) -> None:
        self.write_tasks(BODY + "- [ ] 3.3 Suite again `python3 tools/probe.py suite` [R1]\n")
        code, report = self.run_verification("--all")
        self.assertEqual(0, code, report)
        self.assertEqual(["suite", "lint"], self.executions())
        self.assertEqual({"3.1": "PASS", "3.2": "PASS", "3.3": "PASS"}, report["tasks"])

    def test_a_partial_selection_outside_verification_executes_nothing(self) -> None:
        self.write_tasks(BODY)
        for args in (("--section", "2"), ("--task", "2.1"), ("--section", "1")):
            with self.subTest(args=args):
                code, report = self.run_verification(*args)
                self.assertEqual(0, code)
                self.assertEqual([], report["executed"])
        self.assertEqual([], self.executions())

    def test_an_explicit_verification_selection_runs_what_was_asked_even_if_checked(self) -> None:
        self.write_tasks(BODY.replace("- [ ] 3.1", "- [x] 3.1"))
        self.assertEqual(0, self.run_verification("--all")[0])
        self.assertEqual(["lint"], self.executions())  # --all: pending only
        code, report = self.run_verification("--task", "3.1")
        self.assertEqual((0, ["3.1"]), (code, report["selected"]))
        self.assertEqual(["lint", "suite"], self.executions())
        code, report = self.run_verification("--section", "3")
        self.assertEqual(["3.1", "3.2"], report["selected"])
        self.assertEqual(["lint", "suite", "suite", "lint"], self.executions())

    def test_failure_and_timeout_never_mark_and_keep_the_other_results(self) -> None:
        path = self.write_tasks(BODY + "- [ ] 3.3 Fail `python3 tools/probe.py fail` [R1]\n"
                                "- [ ] 3.4 Slow `python3 tools/probe.py slow` [R1]\n")
        code, report = self.run_verification("--all", "--timeout", "1")
        self.assertEqual(1, code)
        self.assertEqual({"3.1": "PASS", "3.2": "PASS", "3.3": "FAIL", "3.4": "TIMEOUT"}, report["tasks"])
        text = path.read_text()
        self.assertIn("- [ ] 3.3", text)
        self.assertIn("- [ ] 3.4", text)
        self.assertEqual(2, text.count("- [x] 3."))

    def test_a_worktree_that_changes_during_the_command_is_not_verified(self) -> None:
        path = self.write_tasks("- [ ] 3.1 Dirty `python3 tools/probe.py dirty` [R1]\n")
        code, report = self.run_verification("--all")
        self.assertEqual(1, code)
        self.assertEqual("CHANGED", report["tasks"]["3.1"])
        self.assertIn("- [ ] 3.1", path.read_text())

    def test_a_change_reverted_inside_the_command_leaves_the_same_digest(self) -> None:
        self.write_tasks("- [ ] 3.1 Revert `python3 tools/probe.py revert` [R1]\n")
        code, report = self.run_verification("--all")
        self.assertEqual(0, code, report)
        self.assertEqual("PASS", report["tasks"]["3.1"])

    def test_zero_unittest_tests_is_a_failure(self) -> None:
        self.write_tasks("- [ ] 3.1 Empty `python3 -m unittest discover -s empty_tests` [R1]\n")
        code, report = self.run_verification("--all")
        self.assertEqual(1, code)
        self.assertEqual("FAIL", report["tasks"]["3.1"])

    def test_manual_tasks_are_left_to_the_user(self) -> None:
        path = self.write_tasks(BODY + "- [ ] 3.3 Browser pass `python3 tools/probe.py suite` <!-- manual --> [R1]\n")
        code, report = self.run_verification("--all")
        self.assertEqual(["3.1", "3.2"], report["selected"])
        self.assertIn("- [ ] 3.3", path.read_text())

    def test_unexecutable_specifications_stop_before_running_anything(self) -> None:
        for name, body in (("no command", "- [ ] 3.1 Run the suite [R1]\n"),
                           ("not in project.md", "- [ ] 3.1 Rogue `rm -rf /` [R1]\n"),
                           ("ambiguous", "- [ ] 3.1 Both `python3 tools/probe.py suite` and `python3 tools/probe.py lint`\n")):
            with self.subTest(name):
                self.write_tasks(body)
                code, report = self.run_verification("--all")
                self.assertEqual(2, code, report)
                self.assertEqual([], self.executions())

    def test_a_specific_extra_qa_command_is_not_this_scripts_business(self) -> None:
        self.write_tasks(BODY)
        self.run_verification("--all")
        # QA's own extra test command is free: running it does not touch the evidence or the log of this executor.
        done = subprocess.run([sys.executable, "-c", "print('qa specific')"], capture_output=True, text=True)
        self.assertEqual(0, done.returncode)
        self.assertEqual(["suite", "lint"], self.executions())

    def test_evidence_lives_outside_the_tree(self) -> None:
        self.write_tasks(BODY)
        self.run_verification("--all")
        evidence = self.root / ".git" / "sdd" / "verification" / "demo.json"
        self.assertTrue(evidence.is_file())
        self.assertEqual(["3.1", "3.2"], json.loads(evidence.read_text())["selected"])
        self.assertEqual(["M sdd/changes/demo/tasks.md"], self.git("status", "--porcelain").splitlines())


class ToolkitContractTests(unittest.TestCase):
    def test_the_real_verification_section_parses_to_project_commands(self) -> None:
        """The external runner selects by task number; this change's own section must stay executable."""
        text = (ROOT / "sdd" / "changes" / "optimization-panel-recovery-and-verification" / "tasks.md")
        if not text.is_file():
            self.skipTest("change archived")
        sections = verification.parse_tasks(text.read_text(encoding="utf-8"))
        allowed = verification.project_commands(ROOT)
        chosen = verification.select(sections, section=4, task=None, everything=False)
        commands = [verification.task_command(item, allowed) for _, item in chosen]
        self.assertEqual(["python3 -m unittest discover -v", "python3 scripts/validate_toolkit.py all"], commands)


if __name__ == "__main__":
    unittest.main()
