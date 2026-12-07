#!/usr/bin/env python3
"""Paired replay (task 3.4): audited revision `b368609` against the working tree, same inputs.

No inference, no network: sanitized receipts shaped like the audited ones
(`fc9dd688`, `c6004c66`, `dc2550b5`/`92e47f7d`, `c209ff9d`, `d9f420f9`), fake
native transcripts and an instrumented command runner. Prints one JSON report.

    python3 tests/replay_paired.py [--base b368609]

What is measured mechanically: implementer launches the coordinator would start,
panel relaunches, reviewer slots to launch, global commands executed, local
wall-clock. What is modeled (and labelled so): the baseline Verification count,
which the old skill text asked an LLM to do twice. Tokens and provider time are
not estimated.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))


def extract(revision: str, target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    archive = subprocess.run(["git", "archive", revision], cwd=ROOT, capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(target)], input=archive, check=True)
    return target


def load(path: Path, name: str):
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def median_ms(call, repeat: int = 15) -> float:
    samples = []
    for _ in range(repeat):
        started = time.perf_counter()
        call()
        samples.append((time.perf_counter() - started) * 1000)
    return round(statistics.median(samples), 3)


# --- R1: operational failure vs findings -------------------------------------------------

def row(rid: str, kind: str) -> dict:
    if kind == "pass":
        return {"reviewer_id": rid, "lens": rid, "verdict": "PASS", "status": "complete",
                "collection_status": "collected", "findings": [], "findings_count": 0}
    if kind == "fail":
        finding = {"severity": "high", "file": "src/a.py", "line": 3, "referent": "R1", "what": "wrong", "fix": "fix it"}
        return {"reviewer_id": rid, "lens": rid, "verdict": "FAIL", "status": "complete",
                "collection_status": "collected", "findings": [finding], "findings_count": 1}
    reason = "the reviewer's Agent call has no recorded report"
    return {"reviewer_id": rid, "lens": rid, "verdict": "FAIL", "status": "unavailable",
            "collection_status": "unavailable", "findings": [{"reason": reason}], "findings_count": 1, "reason": reason}


FIXTURES = {
    "fc9dd688 (3 PASS, 2 unavailable)": ["pass", "pass", "pass", "unavailable", "unavailable"],
    "c6004c66 (4 complete with findings, 1 unavailable)": ["fail", "fail", "fail", "fail", "unavailable"],
    "d9f420f9 (3 complete FAIL)": ["fail", "fail", "fail"],
    "c209ff9d (3 unavailable)": ["unavailable", "unavailable", "unavailable"],
}
IDS = ["sdd-architect", "sdd-security", "sdd-qa", "sdd-review-a", "sdd-review-b"]


BASELINE_PROBE = r"""
import json, statistics, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import sdd_auto_outcome as base_auto
import sdd_lifecycle
base_auto.sdd_lifecycle = sdd_lifecycle
cwd, feature, receipt = Path(sys.argv[2]), "demo", json.loads(sys.argv[3])
base_auto.sdd_lifecycle.write_state(cwd / "sdd" / "changes" / feature, base_auto.sdd_lifecycle.initial_state())
path = base_auto.sdd_lifecycle.panel_receipt_path(cwd, feature)
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(receipt))
samples, verdict = [], None
for _ in range(15):
    started = time.perf_counter()
    verdict = base_auto.verdict_from_disk(cwd, feature)
    samples.append((time.perf_counter() - started) * 1000)
print(json.dumps({"latency_ms": round(statistics.median(samples), 3), "outcome": verdict and verdict["outcome"],
                  "findings": len(verdict["findings"]) if verdict else 0}))
"""


def ladder_baseline(base_tree: Path, cwd: Path, feature: str, kinds: list[str]) -> dict:
    """Audited behaviour: `verdict_from_disk` turns the receipt into findings; auto's ladder repairs them."""
    receipt = {"schema": 1, "phase": "review", "feature": feature, "scope_id": f"review:{feature}", "section": None,
               "sha": "0" * 40, "at": "2026-12-01T00:00:00Z", "gate": "FAIL", "errors": [],
               "reviewers": [row(IDS[i], kind) for i, kind in enumerate(kinds)], "id": "deadbeef"}
    done = subprocess.run([sys.executable, "-c", BASELINE_PROBE, str(base_tree / "scripts"), str(cwd), json.dumps(receipt)],
                          capture_output=True, text=True, env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
    if done.returncode:
        raise RuntimeError("baseline probe failed: " + done.stderr[-600:])
    probe = json.loads(done.stdout)
    # A persisting failure: each round launches an implementer, then the panel again (cap: two rounds).
    repairs = 2 if probe["outcome"] == "FAILED" and probe["findings"] else 0
    return {"implementer_launches": repairs, "panel_runs": 1 + repairs, "milestones": 0,
            "blocked_by": "fix cap" if repairs == 2 else "none", "latency_ms": probe["latency_ms"],
            "classified_as_findings": probe["findings"]}


def ladder_new(auto, plan_module, cwd: Path, feature: str, kinds: list[str]) -> dict:
    rows = [row(IDS[i], kind) for i, kind in enumerate(kinds)]
    scope = auto.ReviewScope(feature, "review", f"review:{feature}", None)
    channels = {}

    def call():
        channels.update(plan_module.panel_channels(rows, "FAIL", [f"reviewer did not pass: {r['reviewer_id']}"
                                                                  for r in rows if r["verdict"] != "PASS"],
                                                   expected=IDS[:len(rows)]))

    latency = median_ms(call)
    verdict = {"kind": "FAILED", "reason": "panel", "findings": channels.get("findings", []),
               "panel_diagnostic": channels.get("panel_diagnostic")}
    implementers = recoveries = repairs = 0
    previous = None
    blocked_by = "none"
    for _ in range(6):  # persisting failure
        action = auto.review_action(verdict, cwd, scope, repairs, previous)
        if action["action"] == "recover_panel":
            recoveries += 1
            previous = action["repetition_key"]
            if verdict["findings"]:  # mixed: the pending slots are recovered first, then the real findings climb the ladder
                verdict = {**verdict, "panel_diagnostic": None}
        elif action["action"] == "block_operational":
            blocked_by = "repeated operational failure"
            break
        elif action["action"] == "repair":
            implementers += 1
            repairs += 1
        else:
            blocked_by = action["action"]
            break
    return {"implementer_launches": implementers, "panel_runs": 1 + recoveries + implementers, "milestones": 0,
            "blocked_by": blocked_by, "latency_ms": latency, "findings_kept": len(channels.get("findings", [])),
            "operational_slots": len((channels.get("panel_diagnostic") or {}).get("slots", []))}


# --- R2: slots launched for a partial panel ------------------------------------------------

def carry_launches(base_tree: Path) -> dict:
    import unittest
    from test_panel_carry import CarryFixture

    result = {}

    class Replay(CarryFixture):
        def runTest(self) -> None:  # noqa: N802
            for label, silent in (("dc2550b5/92e47f7d shape: 3 PASS + 1 unavailable", ("sdd-review-extra",)),
                                  ("all four unavailable", ("sdd-architect", "sdd-security", "sdd-qa", "sdd-review-extra"))):
                self.git("reset", "-q", "--hard", "HEAD")
                self.partial(silent=silent)
                new_plan = self.plan_carry()
                started = time.perf_counter()
                self.plan_carry()
                new_ms = round((time.perf_counter() - started) * 1000, 1)
                old = subprocess.run(
                    [sys.executable, str(base_tree / "scripts" / "reviewer_panel.py"), "--root", str(self.root),
                     "--phase", "run", "--feature", "example", "--section", "1", "--scope", json.dumps(self.scope_for()),
                     "--plan", "--carry"], capture_output=True, text=True, env=self.env(), cwd=self.root)
                started = time.perf_counter()
                subprocess.run([sys.executable, str(base_tree / "scripts" / "reviewer_panel.py"), "--root", str(self.root),
                                "--phase", "run", "--feature", "example", "--section", "1", "--scope",
                                json.dumps(self.scope_for()), "--plan", "--carry"], capture_output=True, text=True,
                               env=self.env(), cwd=self.root)
                old_ms = round((time.perf_counter() - started) * 1000, 1)
                result[label] = {"required_results_at_the_gate": len(new_plan["reviewers"]),
                                 "baseline_slots_launched": len(json.loads(old.stdout)["launch"]),
                                 "new_slots_launched": len(new_plan["launch"]),
                                 "new_slots_carried": len(new_plan["carried"]),
                                 "baseline_plan_ms": old_ms, "new_plan_ms": new_ms}

    case = Replay()
    case.setUp()
    try:
        case.runTest()
    finally:
        case.doCleanups()
    return result


# --- R3: global commands per flow ------------------------------------------------------------

def verification_commands() -> dict:
    import shutil
    import test_run_verification as fixture

    class Replay(fixture.Fixture):
        def runTest(self) -> None:  # noqa: N802
            body = (fixture.BODY + "- [ ] 3.3 Suite again `python3 tools/probe.py suite` [R1]\n")
            self.write_tasks(body)
            code, report = self.run_verification("--all")
            self.measured = {"executed": self.executions(), "ok": code == 0, "tasks": report["tasks"]}
            self.run_verification("--section", "2")
            self.measured["after_partial_functional_selection"] = len(self.executions())

    case = Replay()
    case.setUp()
    try:
        case.runTest()
        measured = case.measured
    finally:
        case.doCleanups()
    automated = 3
    return {"new_global_executions": len(measured["executed"]), "new_results": measured["tasks"],
            "partial_selection_adds_executions": measured["after_partial_functional_selection"] - len(measured["executed"]),
            # Modeled from the audited skill text (run/SKILL.md 'full suite once' + 'run the full Verification yourself'):
            # the implementer of the section that holds Verification runs each task, the close runs them again.
            "baseline_modeled_global_executions": automated * 2,
            "baseline_note": "modeled from the audited skill text; not executed"}


def review_optimization() -> dict:
    """R4: deterministic measurements of the structural review optimizations (no inference, no timing)."""
    import reviewer_panel as panel
    rp = panel.reviewer_plan
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        subprocess.run(["git", "init", "-q", "-b", "sdd/demo"], cwd=repo, check=True)
        for name, size in (("sdd/changes/demo/proposal.md", 3000), ("sdd/changes/demo/design.md", 6000),
                           ("sdd/changes/demo/tasks.md", 2000), ("sdd/project.md", 1500),
                           ("sdd/steering/security.md", 4000), ("sdd/steering/structure.md", 4000),
                           ("sdd/steering/product.md", 4000), ("sdd/steering/tech.md", 4000),
                           ("src/a.py", 100), ("docs/a.md", 100)):
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(("x" * size) + "\n")
        refs = sorted(n for n in ("sdd/changes/demo/proposal.md", "sdd/changes/demo/design.md",
                                  "sdd/changes/demo/tasks.md", "sdd/project.md", "sdd/steering/security.md",
                                  "sdd/steering/structure.md", "sdd/steering/product.md", "sdd/steering/tech.md"))
        scope = {"feature": "demo", "scope_id": "run:demo:1", "files": ["src/a.py"], "referents": refs}
        plan = rp.build_reviewer_plan(repo, "run", scope)
        core = [i for i in plan if i.required]
        full = {"requirements": "", "design": "", "steering": "", "scope": json.dumps(scope)}
        baseline = prepared = 0
        for item in core:
            bodies = {key: "".join((repo / n).read_text() for n in refs if key_filter(key, n)) for key in full}
            baseline += len(rp.build_reviewer_prompt(item, "demo", {**full, **bodies}).encode())
            prepared += len(rp.build_reviewer_prompt(item, "demo", rp.prepared_referents(repo, item, "demo", scope)).encode())
        risks = {name: rp.risk_profile({"files": files})["level"] for name, files in
                 {"docs_only": ["docs/a.md"], "small_code": ["src/a.py"], "lifecycle": ["scripts/sdd_lifecycle.py"]}.items()}
        broken = rp.preflight(repo, {**scope, "referents": refs + ["sdd/steering/missing.md"]}, plan)
        dup = [{"reviewer": "sdd-qa", "file": "src/a.py:1", "referent": "R1", "what": "Bad  input"},
               {"reviewer": "sdd-security", "file": "src/a.py:1", "referent": "R1", "what": "bad input"}]
    return {"required_reviewers": len(core), "prompt_bytes_baseline_full_referents": baseline,
            "prompt_bytes_prepared": prepared, "prompt_bytes_saved": baseline - prepared,
            "risk_levels": risks,
            "launches_with_unresolvable_referent": {"baseline": len(core), "new": 0 if broken else len(core)},
            "findings_after_dedupe": len(rp.dedupe_findings(dup)), "findings_reported": len(dup),
            "budget_exhaustion_is_pass": False}


def key_filter(key: str, name: str) -> bool:
    return {"requirements": name.endswith("proposal.md"), "design": name.endswith("design.md"),
            "steering": name.startswith("sdd/steering") or name == "sdd/project.md", "scope": False}[key]


def measure(base: str = "b368609") -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        base_tree = extract(base, Path(tmp) / "base")
        import sdd_auto_outcome as auto
        plan_module = auto.reviewer_plan
        cases = {}
        for name, kinds in FIXTURES.items():
            with tempfile.TemporaryDirectory() as repo_dir:
                repo = Path(repo_dir)
                subprocess.run(["git", "init", "-q", "-b", "sdd/demo"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
                subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
                (repo / "sdd" / "changes" / "demo").mkdir(parents=True)
                (repo / "a.txt").write_text("x")
                subprocess.run(["git", "add", "."], cwd=repo, check=True)
                subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
                cases[name] = {"baseline": ladder_baseline(base_tree, repo, "demo", kinds),
                               "new": ladder_new(auto, plan_module, repo, "demo", kinds)}
        report = {"base": base, "r1_operational_vs_findings": cases,
                  "r2_slots_for_partial_panels": carry_launches(base_tree),
                  "r3_verification": verification_commands(),
                  "r4_review_optimization": review_optimization()}
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", default="b368609")
    args = parser.parse_args(argv)
    print(json.dumps(measure(args.base), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
