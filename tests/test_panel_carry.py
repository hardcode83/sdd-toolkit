"""D2 / R2: exact carry of PASS slots by section — one launch for three authenticated PASSes.

Replays the shape of the audited partial panels (`dc2550b5`: 3 PASS + 1 unusable,
`92e47f7d`: 3 PASS + 1 unavailable) with fake native transcripts.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from test_panel_collect import SESSION, Transcripts, fenced  # noqa: E402
from test_run_gate import FEATURE, PANEL, GateFixture  # noqa: E402

PROJECT_AGENT = (
    "---\nname: sdd-review-extra\ndescription: Extra project lens.\nmodel: sonnet\n"
    "tools: Read, Grep, Glob\nphases: [run, review, auto]\napplies_to: [\"**/*\"]\n---\nYou review the extra lens.\n"
)
SLOTS = ("sdd-architect", "sdd-security", "sdd-qa", "sdd-review-extra")


class CarryFixture(GateFixture):
    def setUp(self) -> None:
        super().setUp()
        agents = self.root / ".claude" / "agents"
        agents.mkdir(parents=True)
        (agents / "sdd-review-extra.md").write_text(PROJECT_AGENT, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "project reviewer")
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        self.tx = Transcripts(self.home)
        self.scope_id = f"run:{FEATURE}:1"
        self.lenses = {item.reviewer_id: item.lens
                       for item in self.rp.build_reviewer_plan(self.root, "run", self.scope()) if item.required}
        self.assertEqual(set(SLOTS), set(self.lenses))
        self.plan_ids: dict[int, str] = {}
        self.canon: dict[str, str] = {}

    def env(self, session: str | None = SESSION) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CONFIG_DIR")}
        env["CLAUDE_CONFIG_DIR"] = str(self.home)
        if session:
            env["CLAUDE_CODE_SESSION_ID"] = session
        return env

    def scope_for(self, section: int = 1) -> dict:
        return {**self.scope(section), "scope_id": f"run:{FEATURE}:{section}"}

    def prompt(self, rid: str) -> str:
        """The canonical prompt the latest --plan handed out for this slot (D2)."""
        if rid not in self.canon:
            self.plan_carry(carry=False)
        return self.canon[rid]

    def launch(self, slots=SLOTS, *, verdicts=None, silent=()) -> dict[str, str]:
        ids = {}
        for rid in slots:
            agent, _ = self.tx.launch(f"sdd:{rid}", self.prompt(rid))
            ids[rid] = agent
            if rid in silent:
                continue
            verdict = (verdicts or {}).get(rid, "PASS")
            body = {"reviewer_id": rid, "scope_id": self.scope_id, "lens": self.lenses[rid], "verdict": verdict,
                    "findings": [] if verdict == "PASS" else [{"severity": "high", "file": "src/a.py", "line": 1,
                                                                "referent": "R1", "what": "bad", "fix": "fix"}],
                    "evidence": ["src/a.py"], "status": "complete"}
            self.tx.hand_back(agent, fenced(body))
        return ids

    def run_panel(self, mode: str, ids: dict | None = None, *extra: str, section: int = 1, session: str | None = SESSION):
        args = PANEL + ["--root", str(self.root), "--phase", "run", "--feature", FEATURE, "--section", str(section),
                        "--scope", json.dumps(self.scope_for(section)), mode, *extra]
        if ids is not None:
            args += ["--invocations", json.dumps(ids)]
        if mode == "--collect" and section in self.plan_ids and "--plan-id" not in extra:
            args += ["--plan-id", self.plan_ids[section]]
        done = subprocess.run(args, capture_output=True, text=True, env=self.env(session), cwd=self.root)
        return done, json.loads(done.stdout)

    def plan_carry(self, *, carry: bool = True, **kwargs) -> dict:
        done, out = self.run_panel("--plan", None, *(("--carry",) if carry else ()), **kwargs)
        self.assertEqual(0, done.returncode, done.stdout)
        self.plan_ids[kwargs.get("section", 1)] = out["plan_id"]
        for item in out["launch"]:
            self.canon[item["agent"]] = item["prompt"]
        return out

    def partial(self, silent=("sdd-review-extra",)) -> Path:
        """Three PASS and one unavailable slot; returns the section receipt path."""
        self.plan_carry(carry=False)
        done, out = self.run_panel("--collect", self.launch(silent=silent))
        self.assertEqual("FAIL", out["gate"], done.stdout)
        return Path(out["receipt"])

    def launched(self, plan: dict) -> list[str]:
        return sorted(item["agent"] for item in plan["launch"])


class ExactCarryTests(CarryFixture):
    def test_three_authenticated_passes_ask_for_one_launch_and_the_gate_still_needs_four(self) -> None:
        receipt = self.partial()
        stored = json.loads(receipt.read_text())
        passes = [row for row in stored["reviewers"] if row["verdict"] == "PASS"]
        self.assertEqual(3, len(passes))
        self.assertTrue(all(row["identity"] and row["provenance"]["session"] == SESSION for row in passes))

        plan = self.plan_carry()
        self.assertEqual(["sdd-review-extra"], self.launched(plan))
        self.assertEqual({"sdd-architect", "sdd-security", "sdd-qa"}, {c["reviewer_id"] for c in plan["carried"]})
        self.assertEqual(4, len(plan["reviewers"]))
        self.assertIn("--carry", plan["collect"]["command"])
        self.assertEqual(["sdd-review-extra"], list(plan["collect"]["invocations"]))

        pending = self.launch(("sdd-review-extra",))
        self.assertIn(f"--plan-id {plan['plan_id']}", plan["collect"]["command"])
        done, out = self.run_panel("--collect", pending, "--carry")
        self.assertEqual(0, done.returncode, done.stdout)
        self.assertEqual("PASS", out["gate"])
        self.assertEqual(["sdd-architect", "sdd-qa", "sdd-security"], out["carried"])
        self.assertTrue(out["annotated"])
        final = json.loads(Path(out["receipt"]).read_text())
        self.assertEqual(set(SLOTS), {row["reviewer_id"] for row in final["reviewers"]})
        original = {row["reviewer_id"]: row["provenance"] for row in passes}
        for row in final["reviewers"]:
            if row["reviewer_id"] in original:  # the original native id and session survive the carry
                self.assertEqual(original[row["reviewer_id"]], row["provenance"])

    def test_successive_resumptions_keep_the_original_provenance(self) -> None:
        receipt = self.partial(silent=("sdd-review-extra", "sdd-qa"))
        original = {r["reviewer_id"]: r["provenance"] for r in json.loads(receipt.read_text())["reviewers"]
                    if r["verdict"] == "PASS"}
        self.assertEqual(2, len(original))
        self.plan_carry()
        ids = self.launch(("sdd-qa", "sdd-review-extra"), silent=("sdd-review-extra",))
        done, out = self.run_panel("--collect", ids, "--carry")
        self.assertEqual("FAIL", out["gate"])
        self.assertEqual(["sdd-architect", "sdd-security"], out["carried"])
        plan = self.plan_carry()
        self.assertEqual(["sdd-review-extra"], self.launched(plan))
        self.assertEqual({"sdd-architect", "sdd-security", "sdd-qa"}, {c["reviewer_id"] for c in plan["carried"]})
        stored = {r["reviewer_id"]: r.get("provenance") for r in json.loads(Path(out["receipt"]).read_text())["reviewers"]}
        for rid, provenance in original.items():
            self.assertEqual(provenance, stored[rid])

    def test_all_unavailable_launch_all_four(self) -> None:
        self.partial(silent=SLOTS)
        plan = self.plan_carry()
        self.assertEqual(sorted(SLOTS), self.launched(plan))
        self.assertEqual([], plan["carried"])

    def test_a_pending_fail_keeps_the_panel_failing(self) -> None:
        self.partial()
        self.plan_carry()
        ids = self.launch(("sdd-review-extra",), verdicts={"sdd-review-extra": "FAIL"})
        done, out = self.run_panel("--collect", ids, "--carry")
        self.assertEqual(1, done.returncode)
        self.assertEqual("FAIL", out["gate"])
        self.assertFalse(out["annotated"])

    def test_a_missing_launch_stays_pending_and_fails_the_gate(self) -> None:
        self.partial()
        done, out = self.run_panel("--collect", {}, "--carry")
        self.assertEqual("FAIL", out["gate"])
        self.assertIn("sdd-review-extra", json.dumps(out["errors"]))


class InvalidationTests(CarryFixture):
    def assert_nothing_carries(self, label: str, **kwargs) -> None:
        plan = self.plan_carry(**kwargs)
        self.assertEqual(sorted(SLOTS), self.launched(plan), label)
        self.assertEqual([], plan["carried"], label)

    def test_a_changed_input_denies_the_carry(self) -> None:
        self.partial()
        self.base_head = self.git("rev-parse", "HEAD").stdout.strip()

        def dirty():
            (self.root / "src" / "b.py").write_text("print('b')\n", encoding="utf-8")

        def edit_tracked():
            (self.root / "src" / "a.py").write_text("print('changed')\n", encoding="utf-8")

        def requirement():
            path = self.change / "proposal.md"
            path.write_text(path.read_text() + "\n### R2 — New\n", encoding="utf-8")

        def new_commit():
            (self.root / "src" / "c.py").write_text("c\n", encoding="utf-8")
            self.git("add", ".")
            self.git("commit", "-q", "-m", "more")

        def definition():
            path = self.root / ".claude" / "agents" / "sdd-review-extra.md"
            path.write_text(path.read_text() + "More criteria.\n", encoding="utf-8")

        for name, mutate in (("untracked", dirty), ("tracked edit", edit_tracked), ("R#", requirement),
                             ("HEAD", new_commit), ("definition", definition)):
            with self.subTest(name):
                self.git("reset", "-q", "--hard", "HEAD")
                self.git("clean", "-qfd", "--", "src", "sdd")
                head = self.git("rev-parse", "HEAD").stdout.strip()
                mutate()
                self.assert_nothing_carries(name)
                self.git("reset", "-q", "--hard", head)
                self.git("clean", "-qfd", "--", "src", "sdd")
                self.git("reset", "-q", "--hard", self.base_head)

    def test_other_section_scope_and_session_never_carry(self) -> None:
        self.partial()
        self.assertEqual(sorted(SLOTS), self.launched(self.plan_carry(section=2)))
        done, out = self.run_panel("--plan", None, "--carry", session=None)
        self.assertEqual(0, done.returncode)
        self.assertEqual(["sdd-review-extra"], self.launched(out))  # session of the receipt is what is verified

    def test_tampered_or_unprovable_evidence_denies_the_carry(self) -> None:
        receipt = self.partial()
        original = receipt.read_text()

        def edit(mutate):
            data = json.loads(original)
            mutate(data)
            receipt.write_text(json.dumps(data))

        def drop_provenance(data):
            for row in data["reviewers"]:
                row.pop("provenance", None)

        def other_payload(data):
            for row in data["reviewers"]:
                if row.get("payload"):
                    row["payload"]["evidence"] = ["elsewhere.py"]

        def other_identity(data):
            for row in data["reviewers"]:
                row["identity"] = "0" * 64

        def no_session(data):
            for row in data["reviewers"]:
                if row.get("provenance"):
                    row["provenance"]["session"] = None

        def old_receipt(data):  # a pre-D2 receipt: no per-slot identity at all
            for row in data["reviewers"]:
                row.pop("identity", None)
                row.pop("provenance", None)

        for name, mutate in (("no provenance", drop_provenance), ("payload", other_payload),
                             ("identity", other_identity), ("no session", no_session), ("legacy", old_receipt)):
            with self.subTest(name):
                edit(mutate)
                self.assert_nothing_carries(name)
        receipt.write_text(original)
        self.assertEqual(["sdd-review-extra"], self.launched(self.plan_carry()))

    def test_a_transcript_that_no_longer_proves_the_pass_denies_the_carry(self) -> None:
        self.partial()
        shutil.rmtree(self.tx.projects)
        self.assert_nothing_carries("no native record")

    def test_duplicate_invocation_ids_are_refused(self) -> None:
        self.partial()
        self.plan_carry()
        ids = self.launch(("sdd-review-extra",))
        done, out = self.run_panel("--collect", {**ids, "sdd-qa": ids["sdd-review-extra"]}, "--carry")
        self.assertEqual("FAIL", out["gate"])
        self.assertNotIn("PASS", out["gate"])

    def test_the_worktree_changing_during_collection_fails_closed(self) -> None:
        self.partial()
        self.plan_carry()
        ids = self.launch(("sdd-review-extra",))
        import reviewer_panel

        calls = {"n": 0}
        original = reviewer_panel.input_identity

        def moving(*args, **kwargs):
            calls["n"] += 1
            result = original(*args, **kwargs)
            return None if calls["n"] > 1 else result

        # The same predicate runs before and after collection: a moved identity fails the run.
        reviewer_panel.input_identity = moving
        try:
            with unittest.mock.patch.dict(os.environ, self.env()):
                code = reviewer_panel.main(["--root", str(self.root), "--phase", "run", "--feature", FEATURE,
                                            "--section", "1", "--scope", json.dumps(self.scope_for()),
                                            "--collect", "--carry", "--plan-id", self.plan_ids[1],
                                            "--invocations", json.dumps(ids)])
        finally:
            reviewer_panel.input_identity = original
        self.assertEqual(1, code)

    def test_delegated_attempts_still_refuse_carry(self) -> None:
        self.partial()
        env = {**self.env(), "SDD_AUTO_ATTEMPT": "a" * 32}
        done = subprocess.run(PANEL + ["--root", str(self.root), "--phase", "run", "--feature", FEATURE,
                                       "--section", "1", "--scope", json.dumps(self.scope_for()),
                                       "--plan", "--carry"], capture_output=True, text=True, env=env, cwd=self.root)
        self.assertEqual(1, done.returncode)
        self.assertIn("legacy carry", done.stdout)


if __name__ == "__main__":
    unittest.main()
