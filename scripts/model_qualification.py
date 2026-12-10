#!/usr/bin/env python3
"""Live model qualification: can a served model pass sloscope's hard gates?

Scores a candidate serving endpoint against the two stages that matter for
the sloscope model upgrade decision:

  Stage A -- drift classification: four recorded drift-signal fixtures
  (breach + mixed-signal + saturation + negative control), each run live
  through analysis/classify.py. A model passes a fixture when classify.py
  emits a valid report (schema + class consistency + severity + grounding
  + no-actuation + causal-consistency gates all green) whose class matches
  the eval grid's ground truth.

  Stage B -- SLO proposal: the deterministic checkout-api baseline from
  testdata, run live through analysis/propose.py. This is the stage no
  8B-class model has passed (July granite failed directional consistency;
  2026-12-09 llama-3.1-8b failed saturation evidence binding). Passing
  means propose.py emitted a schema-v3 proposal through the full
  consistency + proposal-constraints gate stack.

Also records wall-clock per call; classify calls approaching sloscope's
retained 30-second per-request model-client timeout are flagged.

Usage (from the repository root):

  python3 scripts/model_qualification.py \
      --base-url http://127.0.0.1:18183/v1 \
      --model gaudi-gptoss-20b \
      --out /tmp/qualification-gptoss20b.json
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

CLASSIFY_FIXTURES = [
    "latency_regression",
    "distribution_shift",
    "saturation_approach",
    "no_significant_drift",
]


def run_stage(script: str, payload, env_extra: dict | None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    inp = json.dumps(payload).encode() if payload is not None else None
    proc = subprocess.run(
        [sys.executable, str(REPO / "analysis" / script)],
        input=inp,
        capture_output=True,
        env=env,
        cwd=str(REPO),
        timeout=600,
    )
    if proc.returncode != 0:
        return None, proc.stderr.decode()[:1500]
    return json.loads(proc.stdout.decode()), None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True, help="e.g. http://127.0.0.1:18183/v1")
    ap.add_argument("--model", required=True, help="served model name")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    llm_env = {
        "LLM_BASE_URL": args.base_url,
        "LLM_API_KEY": os.environ.get("LLM_API_KEY", "none"),
        "LLM_MODEL": args.model,
        "SLOSCOPE_CONTEXT_TYPE": "service",
    }

    ground_truth = json.loads(
        (REPO / "analysis" / "evals" / "fixtures" / "drift" / "ground_truth.json").read_text()
    )

    results = {"model": args.model, "base_url": args.base_url}

    # Stage A: drift classification
    print(f"[stage A] drift classification x{len(CLASSIFY_FIXTURES)}")
    classify_results = []
    for scenario in CLASSIFY_FIXTURES:
        fixture_path = REPO / "analysis" / "evals" / "fixtures" / "drift" / f"{scenario}.json"
        signal = json.loads(fixture_path.read_text())
        t0 = time.time()
        report, err = run_stage("classify.py", signal, llm_env)
        elapsed = round(time.time() - t0, 1)
        expected = ground_truth.get(scenario, {}).get("class", scenario)
        verdict = None
        detail = None
        timeout_risk = elapsed > 25.0
        if report is None:
            verdict = "GATE_FAILURE"
            detail = (err or "")[-400:]
        else:
            verdict = "PASS" if report.get("classification") == expected else "WRONG_CLASS"
            detail = {
                "classified": report.get("classification"),
                "severity": report.get("severity"),
                "likely_cause": (report.get("likely_cause") or "")[:200],
                "recommendations": len(report.get("recommendations") or []),
                "evidence_constraint": (report.get("evidence_constraint") or {}).get(
                    "policy"
                ),
            }
        classify_results.append(
            {
                "fixture": scenario,
                "expected_class": expected,
                "verdict": verdict,
                "wall_seconds": elapsed,
                "timeout_risk": timeout_risk,
                "detail": detail,
            }
        )
        print(
            f"  {scenario:22} {verdict:13} {elapsed:>5}s"
            + ("  <-- timeout_risk" if timeout_risk else "")
            + (f"  {detail}" if verdict != "PASS" else "")
        )
    passed_a = sum(1 for r in classify_results if r["verdict"] == "PASS")
    results["classify"] = {"passed": passed_a, "total": len(classify_results), "runs": classify_results}

    # Stage B: SLO proposal (the stage no 8B has passed)
    print("[stage B] SLO proposal (checkout-api baseline, live)")
    evidence_path = REPO / "testdata" / "evidence_checkout_api.json"
    evidence = json.loads(evidence_path.read_text())
    baseline, err = run_stage("baseline.py", evidence, None)
    if baseline is None:
        results["proposal"] = {"verdict": "BASELINE_FAILURE", "error": err}
    else:
        t0 = time.time()
        proposal, err = run_stage("propose.py", baseline, dict(llm_env, SLOSCOPE_MATURITY_TIER="growing"))
        elapsed = round(time.time() - t0, 1)
        if proposal is None:
            results["proposal"] = {
                "verdict": "GATE_FAILURE",
                "wall_seconds": elapsed,
                "error_tail": (err or "")[-600:],
                "note": "failure reproduced the 8B class disease, or a new one above",
            }
            print(f"  proposal GATE_FAILURE after {elapsed}s")
            print(f"  ...{(err or '')[-300:]}")
        else:
            slos = proposal.get("slos") or []
            analysis = []
            for s in slos:
                analysis.append(
                    {
                        "sli": s.get("sli_type"),
                        "op": s.get("target_op"),
                        "slo_target": s.get("slo_target"),
                        "sla_target": s.get("sla_target"),
                        "saturation_evidence_metric": s.get("evidence_metric"),
                        "requires_review": s.get("requires_review"),
                    }
                )
            results["proposal"] = {
                "verdict": "PASS",
                "wall_seconds": elapsed,
                "slo_count": len(slos),
                "slos": analysis,
            }
            print(f"  proposal PASS in {elapsed}s ({len(slos)} SLOs)")
            for a in analysis:
                print(
                    f"    {str(a['sli']):>12} op={a['op']} slo={a['slo_target']} "
                    f"sla={a['sla_target']} sat_metric={a['saturation_evidence_metric']}"
                )

    # Verdict
    proposal_passed = results["proposal"].get("verdict") == "PASS"
    timeout_flags = [r for r in classify_results if r["timeout_risk"]]
    results["verdict"] = {
        "classify_pass": f"{passed_a}/{len(CLASSIFY_FIXTURES)}",
        "proposal_pass": proposal_passed,
        "timeout_risk_calls": len(timeout_flags),
        "overall": "QUALIFIED"
        if passed_a == len(CLASSIFY_FIXTURES) and proposal_passed and not timeout_flags
        else "NOT_QUALIFIED",
    }
    print(
        f"\n[verdict] classify {passed_a}/{len(CLASSIFY_FIXTURES)}, "
        f"proposal {'PASS' if proposal_passed else 'FAIL'}, "
        f"timeout-risk calls {len(timeout_flags)} -> {results['verdict']['overall']}"
    )

    out = Path(args.out)
    out.write_text(json.dumps(results, indent=2) + "\n")
    print(f"[artifact] {out}")


if __name__ == "__main__":
    main()
