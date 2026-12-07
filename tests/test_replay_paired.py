"""Task 3.4: the paired replay against the audited revision keeps its invariants."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import replay_paired  # noqa: E402

BASE = "b368609"


@unittest.skipUnless(subprocess.run(["git", "cat-file", "-e", f"{BASE}^{{commit}}"], cwd=ROOT,
                                    capture_output=True).returncode == 0, "audited revision not available")
class PairedReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.report = replay_paired.measure(BASE)

    def test_operational_failures_start_no_implementer_and_keep_every_real_finding(self) -> None:
        cases = self.report["r1_operational_vs_findings"]
        for name in ("c209ff9d (3 unavailable)", "fc9dd688 (3 PASS, 2 unavailable)"):
            with self.subTest(name):
                self.assertEqual(2, cases[name]["baseline"]["implementer_launches"])
                self.assertEqual(0, cases[name]["new"]["implementer_launches"])
                self.assertEqual(0, cases[name]["new"]["milestones"])
                self.assertEqual("repeated operational failure", cases[name]["new"]["blocked_by"])
        mixed = cases["c6004c66 (4 complete with findings, 1 unavailable)"]
        self.assertEqual(4, mixed["new"]["findings_kept"])      # the valid findings survive ...
        self.assertEqual(1, mixed["new"]["operational_slots"])  # ... and the unavailable slot is not a finding
        semantic = cases["d9f420f9 (3 complete FAIL)"]
        self.assertEqual(semantic["baseline"]["implementer_launches"], semantic["new"]["implementer_launches"])
        self.assertEqual("block_findings", semantic["new"]["blocked_by"])  # the two-round cap is intact

    def test_partial_panels_launch_only_pending_slots_with_constant_gate_coverage(self) -> None:
        partial = self.report["r2_slots_for_partial_panels"]["dc2550b5/92e47f7d shape: 3 PASS + 1 unavailable"]
        self.assertEqual((4, 1, 3, 4), (partial["baseline_slots_launched"], partial["new_slots_launched"],
                                        partial["new_slots_carried"], partial["required_results_at_the_gate"]))
        none = self.report["r2_slots_for_partial_panels"]["all four unavailable"]
        self.assertEqual((4, 4, 0), (none["baseline_slots_launched"], none["new_slots_launched"], none["new_slots_carried"]))

    def test_verification_runs_each_global_command_once_and_a_partial_selection_none(self) -> None:
        verification = self.report["r3_verification"]
        self.assertEqual(2, verification["new_global_executions"])
        self.assertEqual(0, verification["partial_selection_adds_executions"])
        self.assertLess(verification["new_global_executions"], verification["baseline_modeled_global_executions"])

    def test_review_optimization_cuts_context_and_blocks_hopeless_launches_without_changing_coverage(self) -> None:
        opt = self.report["r4_review_optimization"]
        self.assertEqual(3, opt["required_reviewers"])
        self.assertLess(opt["prompt_bytes_prepared"], opt["prompt_bytes_baseline_full_referents"])
        self.assertGreater(opt["prompt_bytes_saved"], 0)
        self.assertEqual({"docs_only": "low", "small_code": "standard", "lifecycle": "high"}, opt["risk_levels"])
        self.assertEqual({"baseline": 3, "new": 0}, opt["launches_with_unresolvable_referent"])
        self.assertEqual((1, 2), (opt["findings_after_dedupe"], opt["findings_reported"]))
        self.assertFalse(opt["budget_exhaustion_is_pass"])


if __name__ == "__main__":
    unittest.main()
