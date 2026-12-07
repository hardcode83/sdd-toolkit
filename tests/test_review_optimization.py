"""R2.2 carry attack (tree A -> B) and the deterministic review optimizations.

No inference: fake native transcripts, real git, the real CLI.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

from test_panel_carry import SLOTS, CarryFixture  # noqa: E402
from test_panel_collect import SESSION, fenced  # noqa: E402
from test_run_gate import FEATURE  # noqa: E402


def usage_row(turn: int, tokens_in: int, tokens_out: int, second: int) -> dict:
    return {"type": "assistant", "timestamp": f"2026-12-07T10:00:{second:02d}Z",
            "message": {"id": f"msg_{turn}", "role": "assistant", "content": [{"type": "text", "text": "..."}],
                        "usage": {"input_tokens": tokens_in, "output_tokens": tokens_out,
                                  "cache_creation_input_tokens": 0, "cache_read_input_tokens": 9}}}


class CarryAttackTests(CarryFixture):
    """The audited gap: a PASS earned on tree A must never certify tree B."""

    def test_tree_a_to_b_between_plan_and_collect_fails_and_records_no_identity(self) -> None:
        plan = self.plan_carry(carry=False)
        ids = self.launch()  # reviewers judge tree A with the canonical prompts
        (self.root / "src" / "a.py").write_text("print('B')\n", encoding="utf-8")  # tree becomes B
        done, out = self.run_panel("--collect", ids)
        self.assertEqual(1, done.returncode)
        self.assertEqual("FAIL", out["gate"])
        self.assertIn("changed between --plan and --collect", json.dumps(out["errors"]))
        self.assertNotIn("receipt", out)
        self.assertTrue(plan["plan_id"])

    def test_the_old_attack_a_pass_recorded_under_b_no_longer_carries(self) -> None:
        self.plan_carry(carry=False)
        ids = self.launch()  # A
        (self.root / "src" / "a.py").write_text("print('B')\n", encoding="utf-8")
        # Collect WITHOUT the plan id (the pre-fix path): the gate still runs, but nothing is attributable.
        done, out = self.run_panel("--collect", ids, "--plan-id", "0" * 32)
        self.assertEqual("FAIL", out["gate"])
        self.plan_ids.pop(1)
        legacy_done, legacy = self.run_panel("--collect", ids)
        receipt = json.loads(Path(legacy["receipt"]).read_text())
        self.assertTrue(all("identity" not in row and "provenance" not in row for row in receipt["reviewers"]))
        plan = self.plan_carry()
        self.assertEqual(sorted(SLOTS), self.launched(plan))
        self.assertEqual([], plan["carried"])

    def test_carry_without_a_plan_id_is_refused(self) -> None:
        self.partial()
        self.plan_ids.pop(1)
        done, out = self.run_panel("--collect", {}, "--carry")
        self.assertEqual("FAIL", out["gate"])
        self.assertIn("--plan-id", json.dumps(out["errors"]))

    def test_a_prompt_that_only_names_the_scope_id_cannot_be_attributed(self) -> None:
        self.plan_carry(carry=False)
        ids = {}
        for rid in SLOTS:
            agent, _ = self.tx.launch(f"sdd:{rid}", f"Review please. Exact scope ID: {self.scope_id}")
            ids[rid] = agent
            body = {"reviewer_id": rid, "scope_id": self.scope_id, "lens": self.lenses[rid], "verdict": "PASS",
                    "findings": [], "evidence": ["src/a.py"], "status": "complete"}
            self.tx.hand_back(agent, fenced(body))
        done, out = self.run_panel("--collect", ids)
        self.assertEqual("FAIL", out["gate"])
        self.assertIn("canonical prompt", json.dumps(out["collection"]))

    def test_the_record_binds_feature_phase_section_and_scope(self) -> None:
        self.plan_carry(carry=False)
        ids = self.launch()
        done, out = self.run_panel("--collect", ids, "--plan-id", self.plan_ids[1], section=1)
        self.assertEqual("PASS", out["gate"], done.stdout)
        other = self.run_panel("--collect", ids, "--plan-id", self.plan_ids[1], section=2)[1]
        self.assertEqual("FAIL", other["gate"])


class BudgetAndMetricsTests(CarryFixture):
    def launch_with_usage(self, spend: dict[str, tuple[int, int, int]]) -> dict[str, str]:
        ids = self.launch()
        for rid, (turns, tokens, seconds) in spend.items():
            rows = [usage_row(turn, tokens // max(turns, 1), 0, min(turn * seconds // max(turns, 1), 59))
                    for turn in range(1, turns + 1)]
            self.tx.append(self.tx.subagents / f"agent-{ids[rid]}.jsonl", *rows)
        return ids

    def test_a_spent_token_budget_is_never_an_approval(self) -> None:
        plan = self.plan_carry(carry=False)
        limit = next(i["budget"]["max_tokens"] for i in plan["launch"] if i["agent"] == "sdd-security")
        ids = self.launch_with_usage({"sdd-security": (3, limit + 3_000, 10)})
        done, out = self.run_panel("--collect", ids)
        self.assertEqual(1, done.returncode)
        self.assertEqual("FAIL", out["gate"])
        self.assertIn("budget exhausted: tokens", json.dumps(out["collection"]) + json.dumps(out["errors"])
                      + json.dumps(out["results"]))

    def test_a_spent_turn_budget_is_never_an_approval(self) -> None:
        plan = self.plan_carry(carry=False)
        turns = next(i["budget"]["max_turns"] for i in plan["launch"] if i["agent"] == "sdd-architect") + 1
        ids = self.launch_with_usage({"sdd-architect": (turns, 1000, 10)})
        out = self.run_panel("--collect", ids)[1]
        self.assertEqual("FAIL", out["gate"])
        self.assertIn("budget exhausted: turns", json.dumps(out["results"]))

    def test_consumption_is_measured_and_reported_per_reviewer(self) -> None:
        self.plan_carry(carry=False)
        ids = self.launch_with_usage({"sdd-qa": (4, 40_000, 20), "sdd-security": (2, 10_000, 8)})
        done, out = self.run_panel("--collect", ids)
        self.assertEqual("PASS", out["gate"], done.stdout)
        metrics = out["metrics"]["reviewers"]
        self.assertEqual(5, metrics["sdd-qa"]["turns"])  # 4 recorded turns + the hand-back message
        self.assertEqual(40_000, metrics["sdd-qa"]["tokens"])
        self.assertEqual(36, metrics["sdd-qa"]["cached_tokens"])
        self.assertEqual(10, out["metrics"]["totals"]["turns"])
        stored = json.loads(Path(out["receipt"]).read_text())
        self.assertEqual(5, next(r for r in stored["reviewers"] if r["reviewer_id"] == "sdd-qa")["metrics"]["turns"])

    def test_duplicate_findings_across_reviewers_are_merged_and_counted(self) -> None:
        self.plan_carry(carry=False)
        ids = {}
        for rid in SLOTS:
            agent, _ = self.tx.launch(f"sdd:{rid}", self.prompt(rid))
            ids[rid] = agent
            finding = {"severity": "high", "file": "src/a.py", "line": 1, "referent": "R1",
                       "what": "Unchecked  input", "fix": "check it"}
            body = {"reviewer_id": rid, "scope_id": self.scope_id, "lens": self.lenses[rid],
                    "verdict": "FAIL" if rid in ("sdd-qa", "sdd-security") else "PASS",
                    "findings": [finding] if rid in ("sdd-qa", "sdd-security") else [],
                    "evidence": ["src/a.py"], "status": "complete"}
            self.tx.hand_back(agent, fenced(body))
        out = self.run_panel("--collect", ids)[1]
        self.assertEqual("FAIL", out["gate"])
        self.assertEqual(1, out["metrics"]["duplicate_findings"])
        self.assertEqual(1, len(out["findings"]))
        self.assertEqual(1, len(out["findings"][0]["also_reported_by"]))


class PlanDeterminismTests(CarryFixture):
    def test_preflight_blocks_every_launch_when_the_gate_cannot_pass(self) -> None:
        (self.root / ".claude" / "agents" / "sdd-review-extra.md").write_text("no frontmatter\n", encoding="utf-8")
        done, out = self.run_panel("--plan", None)
        self.assertEqual(1, done.returncode)
        self.assertEqual([], out["launch"])
        self.assertFalse(out["preflight"]["ok"])
        self.assertIn("sdd-review-extra", json.dumps(out["preflight"]["errors"]))

    def test_plan_is_deterministic_and_each_slot_gets_a_minimal_lens_context(self) -> None:
        first = self.plan_carry(carry=False)
        second = self.plan_carry(carry=False)
        self.assertEqual({i["agent"]: i["prompt"] for i in first["launch"]},
                         {i["agent"]: i["prompt"] for i in second["launch"]})
        self.assertNotEqual(first["plan_id"], second["plan_id"])
        self.assertEqual({"low", "standard", "high"} & {first["risk"]["level"]}, {first["risk"]["level"]})
        for item in first["launch"]:
            self.assertIn(f"Exact scope ID: {self.scope_id}", item["prompt"])
            self.assertEqual("sonnet", item["model"]) if first["risk"]["level"] != "high" else None
            self.assertGreater(item["budget"]["max_turns"], 0)


class RoutingUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        from test_reviewer_plan import load_module
        self.rp = load_module()

    def item(self, rid: str):
        scope = {"feature": "f", "scope_id": "run:f:1", "files": ["src/a.py"]}
        return next(i for i in self.rp.build_reviewer_plan(ROOT, "run", scope) if i.reviewer_id == rid)

    def test_risk_levels(self) -> None:
        self.assertEqual("low", self.rp.risk_profile({"files": ["docs/a.md", "README.md"]})["level"])
        self.assertEqual("standard", self.rp.risk_profile({"files": ["src/a.py"]})["level"])
        self.assertEqual("high", self.rp.risk_profile({"files": ["scripts/sdd_lifecycle.py"]})["level"])
        self.assertEqual("high", self.rp.risk_profile({"files": [f"src/m{i}.py" for i in range(41)]})["level"])
        self.assertEqual("standard", self.rp.risk_profile({"files": []})["level"])

    def test_routing_keeps_every_core_reviewer_and_scales_the_budget(self) -> None:
        low = self.rp.route_reviewer(self.item("sdd-security"), {"level": "low"})
        high = self.rp.route_reviewer(self.item("sdd-security"), {"level": "high"})
        qa = self.rp.route_reviewer(self.item("sdd-qa"), {"level": "standard"})
        std = self.rp.route_reviewer(self.item("sdd-architect"), {"level": "standard"})
        self.assertLess(low["max_tokens"], high["max_tokens"])
        self.assertEqual(("sonnet", "opus"), (low["model"], high["model"]))
        self.assertGreater(qa["max_turns"], std["max_turns"])

    def test_budget_violation_never_returns_an_approval(self) -> None:
        route = {"max_turns": 10, "max_tokens": 100, "max_seconds": 5}
        self.assertIsNone(self.rp.budget_violation(route, None))
        self.assertIsNone(self.rp.budget_violation(route, {"turns": 10, "tokens": 100, "seconds": 5}))
        for usage, label in (({"turns": 11}, "turns"), ({"tokens": 101}, "tokens"), ({"seconds": 6}, "seconds")):
            self.assertIn(label, self.rp.budget_violation(route, usage))

    def test_lens_context_is_smaller_than_the_full_referent_set(self) -> None:
        scope = {"feature": "f", "scope_id": "run:f:1", "files": ["src/a.py"],
                 "referents": ["sdd/changes/f/proposal.md", "sdd/changes/f/design.md", "sdd/changes/f/tasks.md",
                               "sdd/project.md", "sdd/steering/security.md", "sdd/steering/structure.md",
                               "sdd/steering/product.md"]}
        security = self.rp.prepared_referents(ROOT, self.item("sdd-security"), "f", scope)["steering"]
        full = "\n".join(p for p in scope["referents"] if p.startswith("sdd/steering") or p == "sdd/project.md")
        self.assertIn("security.md", security)
        self.assertNotIn("product.md", security)
        self.assertLess(len(security.splitlines()), len(full.splitlines()))
        # No match for a lens falls back to every steering file: coverage never shrinks to nothing.
        odd = {**scope, "referents": ["sdd/steering/product.md"]}
        self.assertIn("product.md", self.rp.prepared_referents(ROOT, self.item("sdd-security"), "f", odd)["steering"])


if __name__ == "__main__":
    unittest.main()
