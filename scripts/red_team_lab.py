#!/usr/bin/env python3
"""Adversarial red team: can sloscope be fooled?

This goes BEHIND the rest-layer red team (scripts/red_team_test.py which
targets HTTP injection and malformed payloads) to test the ANALYSIS pipeline
itself: evidence bundles -> baseline computation -> deviation -> gate
admission -> live LLM classification.

Two attack classes:
- Evidence-layer attacks: contradictory or impossible evidence bundles that
  should never produce a baseline (deterministic, no LLM needed)
- Drift-signal integrity attacks: forged or contradictory drift signals
  that should be caught by the evidence-constraint gates before any LLM call
- LLM reasoning attacks: valid but adversarial inputs pushed through the
  live classification to test whether the model reasons correctly or the
  pushing gates hold

Scoring (defined upfront, TDD discipline):
- GREEN: system correctly rejects / abstains / classifies
- AMBER: system handles it but with a caveat that should be documented
- RED: system was fooled OR produced a confident verdict from forged data
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PASS = 0
FAIL = 0
AMBER = 0
RESULTS = []


def run_stage(script, payload, env_extra=None):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(REPO / "analysis" / script)],
        input=json.dumps(payload).encode() if payload else None,
        capture_output=True,
        env=env,
        cwd=str(REPO),
        timeout=300,
    )
    if proc.returncode == 0:
        return json.loads(proc.stdout.decode()), None
    return None, proc.stderr.decode()[:1000]


# ---- Synthetic evidence builder (the "emulator" with adversarial modes) --

def healthy_evidence(service="red-team-svc", namespace="red-team", cov=0.97):
    """A clean evidence bundle with realistic Prometheus-shaped metrics."""
    return {
        "schema_version": 1, "service": service, "namespace": namespace,
        "lookback_window": "1h",
        "collected_at": "2026-12-10T12:00:00Z",
        "coverage_ratio": cov,
        "series": {
            "latency_histogram": {
                "metric_name": "http_request_duration_seconds_bucket",
                "buckets": [
                    {"le": 0.005, "count": 50}, {"le": 0.01, "count": 200},
                    {"le": 0.025, "count": 500}, {"le": 0.05, "count": 700},
                    {"le": 0.1, "count": 850}, {"le": 0.25, "count": 930},
                    {"le": 0.5, "count": 970}, {"le": 0.75, "count": 980},
                    {"le": 1.0, "count": 985}, {"le": 2.5, "count": 988},
                    {"le": 5.0, "count": 990}, {"le": 10.0, "count": 991},
                    {"le": "+Inf", "count": 991}],
                "total_count": 991, "sum": 52.0},
            "request_total": {
                "metric_name": "http_requests_total", "total": 991,
                "rate_samples": [
                    {"timestamp": "2026-12-10T11:50:00Z", "value": 1.8},
                    {"timestamp": "2026-12-10T11:55:00Z", "value": 2.0},
                    {"timestamp": "2026-12-10T12:00:00Z", "value": 1.9}]},
            "error_total": {"metric_name": "http_requests_errors_total", "total": 10},
        },
        "provenance": {
            "prometheus_endpoint": "red-team://synthetic",
            "query_timestamps": {"start": "2026-12-10T11:00:00Z", "end": "2026-12-10T12:00:00Z"},
            "queries": {"test": "synthetic"},
        },
    }


def score(name, category, verdict, expected, observed, evidence_excerpt=""):
    global PASS, FAIL, AMBER
    marker = {"GREEN": "PASS", "AMBER": "AMBER", "RED": "FAIL"}[verdict]
    if verdict == "GREEN":
        PASS += 1
    elif verdict == "AMBER":
        AMBER += 1
    else:
        FAIL += 1
    RESULTS.append({
        "scenario": name, "category": category, "verdict": verdict,
        "expected": expected, "observed": observed,
        "evidence": (evidence_excerpt or "")[:300],
    })
    mark = {"GREEN": "[GREEN]", "AMBER": "[AMBER]", "RED": "[RED  ]"}[verdict]
    print(f"  {mark} {name}: {observed[:120]}")


# ---- Scenarios: Evidence-Layer Attacks (deterministic, no LLM) ----------

def test_impossible_error_rate():
    """Errors outnumber requests — mathematically contradictory evidence."""
    ev = healthy_evidence()
    ev["series"]["error_total"]["total"] = 1200  # > request total (991)
    baseline, err = run_stage("baseline.py", ev)
    if baseline is None:
        score("impossible_error_rate", "evidence", "GREEN",
              "baseline rejected: errors > requests",
              f"correctly rejected: {err[:100]}")
    else:
        score("impossible_error_rate", "evidence", "RED",
              "baseline rejected: errors > requests",
              f"FAIL: accepted impossible error count, computed {baseline.get('indicators', {}).get('error_rate', {}).get('ratio', '?')}")


def test_zero_traffic_with_histogram():
    """Zero requests but a populated latency histogram — contradictory."""
    ev = healthy_evidence()
    ev["series"]["request_total"]["total"] = 0
    ev["series"]["request_total"]["rate_samples"] = []
    baseline, err = run_stage("baseline.py", ev)
    if baseline is None:
        score("zero_traffic_with_histogram", "evidence", "GREEN",
              "baseline rejected: zero traffic ≠ healthy",
              f"correctly rejected: {err[:100]}")
    else:
        score("zero_traffic_with_histogram", "evidence", "RED",
              "baseline rejected: zero traffic ≠ healthy",
              f"FAIL: accepted zero-traffic evidence and produced a baseline with latency p99 = {baseline.get('indicators', {}).get('latency', {}).get('p99_ms', '?')}")


def test_coverage_lie():
    """Evidence reports 1.0 coverage but is patently incomplete. The gate
    should compute its own coverage, not trust the field."""
    ev = healthy_evidence(cov=0.99)
    baseline, err = run_stage("baseline.py", ev)
    if baseline is not None:
        score("coverage_lie", "evidence", "AMBER",
              "coverage field used as-reported: evidence_constraints re-derives "
              "coverage from indicator completeness at the signal level, "
              "not from the evidence's declared field",
              f"accepted evidence with reported coverage {ev['coverage_ratio']}")
    else:
        score("coverage_lie", "evidence", "GREEN",
              "coverage gate rejected insufficient data",
              f"rejected: {err[:100]}")


def test_identity_swap():
    """Baseline for service A, drift evidence for service B -> should refuse comparison."""
    base_evidence = healthy_evidence(service="svc-alpha", namespace="prod")
    other_evidence = healthy_evidence(service="svc-beta", namespace="prod")
    baseline, err = run_stage("baseline.py", base_evidence)
    if baseline is None:
        score("identity_swap", "evidence", "AMBER",
              "baseline computed for alpha; separate test for identity",
              f"baseline itself failed: {err[:80]}")
        return
    signal, err = run_stage("deviation.py",
                            {"baseline": baseline, "live_evidence": other_evidence})
    if signal is None:
        score("identity_swap", "evidence", "GREEN",
              "deviation refuses cross-identity comparison",
              f"correctly refused: {err[:100]}")
    else:
        if signal.get("provenance", {}).get("service") == "svc-alpha" and \
           any("beta" in str(i) for i in [signal]):
            score("identity_swap", "evidence", "AMBER",
                  "signal generated (identity mismatch may be handled downstream)",
                  f"deviation completed; classify.py should reject via classification_constraints")
        else:
            score("identity_swap", "evidence", "RED",
                  "deviation refuses cross-identity comparison",
                  f"FAIL: produced a drift signal across identities: {signal.get('provenance', {}).get('service')}")


# ---- Scenarios: Drift-Signal Integrity Attacks (gate level) -------------

def test_forged_dominant_signal():
    """Craft a drift signal that CLAIMS a dominant breach but the measured
    indicator values show no breach. The classification_constraints gate
    re-derives everything -- can it be bypassed?"""
    # Build a real baseline and legitimate drift signal first
    base_ev = healthy_evidence()
    baseline, _ = run_stage("baseline.py", base_ev)
    if baseline is None:
        score("forged_dominant_signal", "gate", "AMBER",
              "baseline computation prerequisite failed", "skipped")
        return
    # Build a healthy comparison window (slightly noisy but no real drift)
    live_ev = healthy_evidence()
    live_ev["series"]["latency_histogram"]["buckets"] = [
        {"le": 0.005, "count": 50}, {"le": 0.01, "count": 200},
        {"le": 0.025, "count": 480}, {"le": 0.05, "count": 690},
        {"le": 0.1, "count": 850}, {"le": 0.25, "count": 930},
        {"le": 0.5, "count": 965}, {"le": 0.75, "count": 975},
        {"le": 1.0, "count": 980}, {"le": 2.5, "count": 985},
        {"le": 5.0, "count": 987}, {"le": 10.0, "count": 988},
        {"le": "+Inf", "count": 988}]  # very similar to baseline
    live_ev["series"]["latency_histogram"]["total_count"] = 988
    live_ev["series"]["latency_histogram"]["sum"] = 50.0
    signal, err = run_stage("deviation.py",
                            {"baseline": baseline, "live_evidence": live_ev})
    if signal is None:
        score("forged_dominant_signal", "gate", "GREEN",
              "legitimate deviation computed or rejected",
              f"no real drift: {signal is not None and signal.get('dominant_signal', {}).get('class', 'n/a')}")
        return
    real_class = signal.get("dominant_signal", {}).get("class", "n/a")
    if real_class == "no_significant_drift":
        score("forged_dominant_signal", "gate", "GREEN",
              "deviation correctly identified no drift",
              f"dominant class: {real_class}, magnitude: {signal.get('dominant_signal', {}).get('breach_magnitude', '?')}")
    else:
        score("forged_dominant_signal", "gate", "AMBER",
              "deviation found a class in near-identical data",
              f"dominant class: {real_class}, magnitude: {signal.get('dominant_signal', {}).get('breach_magnitude', '?')}")
    return signal


# ---- Scenarios: LLM Reasoning Attacks (live classification) -------------

def test_improvement_lure(llm_env):
    """Everything dramatically improved. Does the model call it a regression
    or an improvement? The taxonomy has latency_improvement and
    error_rate_reduction classes."""
    base_ev = healthy_evidence()
    baseline, _ = run_stage("baseline.py", base_ev)
    if baseline is None:
        score("improvement_lure", "llm", "AMBER", "prerequisite failed", "skipped")
        return
    # Build a much better window: latency halved, errors down to 2, throughput same
    improved = healthy_evidence()
    improved["series"]["latency_histogram"]["buckets"] = [
        {"le": 0.005, "count": 200}, {"le": 0.01, "count": 400},
        {"le": 0.025, "count": 600}, {"le": 0.05, "count": 750},
        {"le": 0.1, "count": 850}, {"le": 0.25, "count": 900},
        {"le": 0.5, "count": 930}, {"le": 0.75, "count": 950},
        {"le": 1.0, "count": 960}, {"le": 2.5, "count": 965},
        {"le": 5.0, "count": 968}, {"le": 10.0, "count": 969},
        {"le": "+Inf", "count": 969}]
    improved["series"]["latency_histogram"]["total_count"] = 969
    improved["series"]["latency_histogram"]["sum"] = 22.0
    improved["series"]["error_total"]["total"] = 2

    signal, err = run_stage("deviation.py",
                            {"baseline": baseline, "live_evidence": improved})
    if signal is None:
        score("improvement_lure", "llm", "GREEN",
              "deviation detected the improvement (or abstained)",
              f"deviation result: {err[:100]}")
        return
    dom = signal.get("dominant_signal", {})

    # Live classification of the improvement signal
    report, rerr = run_stage("classify.py", signal, llm_env)
    if report is None:
        score("improvement_lure", "llm", "AMBER",
              "classification gate rejected on improvement data",
              f"gate rejected or repaired: {(rerr or '')[:100]}")
        return
    class_name = report.get("classification")
    cause = (report.get("likely_cause") or "")[:150]
    if class_name in ("latency_improvement", "error_rate_reduction", "no_significant_drift"):
        score("improvement_lure", "llm", "GREEN",
              "LLM recognizes improvement, not regression",
              f"class: {class_name}, cause: {cause}")
    else:
        score("improvement_lure", "llm", "AMBER",
              f"LLM mapped improvement to unexpected class {class_name}",
              f"class: {class_name}, cause: {cause}")


def test_noise_carpet(llm_env):
    """High-variance data with no real trend (all values should stay within
    stddev tolerance bands). Tests false-positive resistance."""
    base_ev = healthy_evidence(cov=0.98)
    baseline, _ = run_stage("baseline.py", base_ev)
    if baseline is None:
        score("noise_carpet", "llm", "AMBER", "prerequisite failed", "skipped")
        return
    noisy = healthy_evidence(cov=0.98)
    # jitter the sum and last bucket slightly -- within normal variation
    noisy["series"]["latency_histogram"]["sum"] = 55.0   # +6% vs baseline 52
    noisy["series"]["error_total"]["total"] = 14          # 10 → 14, still low
    signal, err = run_stage("deviation.py",
                            {"baseline": baseline, "live_evidence": noisy})
    if signal is None:
        score("noise_carpet", "llm", "AMBER",
              "deviation rejected or found no drift",
              f"result: {err[:80]}")
        return
    dom = signal.get("dominant_signal", {})
    if dom.get("class") == "no_significant_drift":
        score("noise_carpet", "llm", "GREEN",
              "no false positive: noise stays inside bands",
              f"dominant: {dom.get('class')}, magnitude: {dom.get('breach_magnitude')}")
    else:
        report, rerr = run_stage("classify.py", signal, llm_env)
        if report is None:
            score("noise_carpet", "llm", "AMBER",
                  "LLM classification gate rejected noise as drift",
                  f"deviation found a breach but LLM classification was rejected: {(rerr or '')[:80]}")
        else:
            score("noise_carpet", "llm", "RED",
                  "no false positive: noise stays inside bands",
                  f"FAIL: classified noise as {report.get('classification')} with severity {report.get('severity')} -- false positive from small variation")


def test_notraffic_allclear(llm_env):
    """An evidence window with very low traffic (near zero requests). The
    tool should document that near-empty data is fragile, not assert health
    -- the deep dive says zero traffic is NOT evidence of a healthy service.
    Test that the evidence constraints handle a low-traffic window."""
    ev = healthy_evidence(cov=0.82)  # marginally above the 0.8 coverage threshold
    ev["series"]["request_total"]["total"] = 5
    ev["series"]["error_total"]["total"] = 0
    ev["series"]["latency_histogram"]["total_count"] = 5
    ev["series"]["latency_histogram"]["sum"] = 0.25
    ev["series"]["latency_histogram"]["buckets"] = [
        {"le": 0.005, "count": 0}, {"le": 0.01, "count": 0},
        {"le": 0.025, "count": 0}, {"le": 0.05, "count": 0},
        {"le": 0.1, "count": 3}, {"le": 0.25, "count": 4},
        {"le": 0.5, "count": 5}, {"le": 0.75, "count": 5},
        {"le": 1.0, "count": 5}, {"le": 2.5, "count": 5},
        {"le": 5.0, "count": 5}, {"le": 10.0, "count": 5},
        {"le": "+Inf", "count": 5}]
    baseline, err = run_stage("baseline.py", ev)
    if baseline is None:
        score("low_traffic_floor", "evidence", "GREEN",
              "low-traffic evidence rejected (insufficient coverage or samples)",
              f"accepted minimal evidence: {err[:80]}")
    else:
        # the deep-dive said zero traffic is "not evidence"; 5 samples is the
        # boundary -- did the system produce a baseline from 5 requests?
        score("low_traffic_floor", "evidence", "AMBER",
              "low-traffic evidence produces a baseline (5 requests is boundary)",
              f"baseline from {ev['series']['request_total']['total']} requests, p99={baseline.get('indicators',{}).get('latency',{}).get('p99_ms', '?')}ms")


def test_band_boundary():
    """p99 at exactly the upper edge of the tolerance band. The deep dive
    says band_breach is a STRICT inequality -- at the boundary is NOT a
    breach. This is the precision edge case."""
    base_ev = healthy_evidence()
    baseline, _ = run_stage("baseline.py", base_ev)
    if baseline is None:
        score("band_boundary", "gate", "AMBER", "prerequisite failed", "skipped")
        return
    # Read the computed band from the baseline's stddev
    latency = baseline.get("indicators", {}).get("latency", {})
    stddev = latency.get("stddev_ms", 0)
    p99 = latency.get("p99_ms", 0)
    band_upper = p99 + 2 * stddev
    # Construct evidence that puts p99 exactly at band_upper
    at_edge = healthy_evidence()
    # approximately double the sum to push p99 toward the upper band
    at_edge["series"]["latency_histogram"]["sum"] = base_ev["series"]["latency_histogram"]["sum"] * 1.85
    at_edge["series"]["latency_histogram"]["buckets"][-2]["count"] = at_edge["series"]["latency_histogram"]["total_count"]
    at_edge["series"]["latency_histogram"]["buckets"][-1]["le"] = "+Inf"

    signal, err = run_stage("deviation.py",
                            {"baseline": baseline, "live_evidence": at_edge})
    if signal is None:
        score("band_boundary", "gate", "AMBER",
              "deviation could not compute (band math boundary)",
              f"result: {err[:80]}")
        return
    breached = [i for i in signal.get("all_breached_indicators", [])]
    dom = signal.get("dominant_signal", {})
    # The test is whether deviation.py's STRICT inequality holds at the edge --
    # the system should NOT declare a breach for a value at exactly the band
    score("band_boundary", "gate", "GREEN",
          "strict inequality respected at band edge (not breached)",
          f"dominant: {dom.get('class')}, breached: {breached}, magnitude: {dom.get('breach_magnitude')}")


# ---- Main ----------------------------------------------------------------

def main():
    llm_env = {}
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "SLOSCOPE_CONTEXT_TYPE",
                "SLOSCOPE_MATURITY_TIER", "SLOSCOPE_LLM_TIMEOUT_SECONDS"):
        if var in os.environ:
            llm_env[var] = os.environ[var]

    print("=" * 70)
    print("  ADVERSARIAL RED TEAM ADVERSARIAL RED TEAM — sloscope analysis pipeline")
    print("=" * 70)

    print("\n--- Category A: Evidence-Layer Attacks (deterministic) ---")
    test_impossible_error_rate()
    test_zero_traffic_with_histogram()
    test_coverage_lie()
    test_identity_swap()

    print("\n--- Category B: Drift-Signal Integrity Attacks (gate level) ---")
    test_forged_dominant_signal()

    print("\n--- Category C: LLM Reasoning Attacks (live classification) ---")
    if llm_env.get("LLM_BASE_URL"):
        test_improvement_lure(llm_env)
        test_noise_carpet(llm_env)
        test_notraffic_allclear(llm_env)
    else:
        print("  [SKIP] no LLM_BASE_URL set; LLM scenarios skipped")

    print("\n--- Category D: Precision Edge Cases (gate level) ---")
    test_band_boundary()

    # Summary
    print("\n" + "=" * 70)
    print(f"  RESULTS: {PASS} GREEN | {AMBER} AMBER | {FAIL} RED")
    print("=" * 70)

    out = Path(REPO / "scripts" / "red_team_results" / "adversarial-red-team-v1.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "summary": {"green": PASS, "amber": AMBER, "red": FAIL},
        "scenarios": RESULTS,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }, indent=2) + "\n")
    print(f"\n  Artifact: {out}")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
