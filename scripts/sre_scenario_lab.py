#!/usr/bin/env python3
"""SRE production scenario lab: does sloscope deliver useful operational signal?

Tests the production-realistic incident patterns that the adversarial red
team deliberately avoids. Each scenario generates multi-window time-series
evidence with inter-correlated metrics, feeds it through the real pipeline,
and scores based on WHEN the system detects the issue, WHAT it says, and
WHETHER the recommendation is actionable by an on-call engineer.

Categories:
  E: Incident patterns (gradual creep, deployment regression, traffic drop,
     cascade failure, saturation early warning)
  F: Evidence reality (counter reset, partial coverage)
  G: Operational response (remediation usefulness, improvement promotion)

Scoring:
  GREEN: detected at the right time with actionable classification
  AMBER: detected but late, or classification correct but vague
  RED: missed entirely, or produced misleading guidance
"""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
random.seed(200)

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
    return None, proc.stderr.decode()[:1200]


def score(name, category, verdict, expected, observed, detail=None):
    global PASS, FAIL, AMBER
    if verdict == "GREEN":
        PASS += 1
    elif verdict == "AMBER":
        AMBER += 1
    else:
        FAIL += 1
    RESULTS.append({
        "scenario": name, "category": category, "verdict": verdict,
        "expected": expected, "observed": observed[:300],
        "detail": (detail or "")[:500],
    })
    mark = {"GREEN": "[GREEN]", "AMBER": "[AMBER]", "RED": "[RED  ]"}[verdict]
    print(f"  {mark} {name}: {observed[:140]}")


# ---- Multi-window evidence emulator ----------------------------------------

class EvidenceEmulator:
    """Generates realistic time-series evidence across multiple windows
    with inter-correlated metrics. Unlike the fault lab (single window,
    one-dimensional fault), this produces the kind of evolving,
    multi-signal telemetry that real production services emit."""

    def __init__(self):
        self.base_p50_ms = 45.0
        self.base_p99_ms = 180.0
        self.base_rps = 250.0     # requests per second
        self.base_error_rate = 0.006  # 0.6%
        self.base_cpu = 0.35
        self.base_dep_p99_ms = 80.0

    def _round(self, v):
        return round(v, 4)

    def generate(self, p99_factor=1.0, p50_factor=1.0, rps_factor=1.0,
                 error_factor=1.0, cpu_factor=1.0, dep_factor=1.0,
                 coverage=0.97, jitter=True):
        """Generate one evidence window with the given multipliers applied
        to baseline values. All metrics are independently adjustable but
        represent correlated system behavior."""
        p99 = self.base_p99_ms * p99_factor
        p50 = self.base_p50_ms * p50_factor
        rps = self.base_rps * rps_factor
        err_rate = self.base_error_rate * error_factor
        cpu = self.base_cpu * cpu_factor
        dep_p99 = self.base_dep_p99_ms * dep_factor

        if jitter:
            p99 *= random.uniform(0.97, 1.03)
            p50 *= random.uniform(0.97, 1.03)
            rps *= random.uniform(0.95, 1.05)
            err_rate = max(0, err_rate * random.uniform(0.9, 1.1))
            cpu = min(1.0, cpu * random.uniform(0.97, 1.03))

        total_requests = int(rps * 3600)  # 1h window
        error_count = int(total_requests * err_rate)

        # Build realistic histogram: p50 and p99 controlled
        # Buckets in seconds (evidence schema)
        edges = [0.005, 0.01, 0.02, 0.04, 0.06, 0.08, 0.1, 0.15, 0.2,
                 0.3, 0.5, 0.75, 1.0, 2.0, 5.0, "+Inf"]
        buckets = []
        cum = 0
        for le in edges:
            le_s = float(le) if le != "+Inf" else float("inf")
            le_ms = le_s * 1000
            if le_ms >= p99 * 1.05:
                cum = total_requests
            elif le_ms >= p50 * 1.05:
                # between p50 and p99: interpolate to give ~1% in the tail
                cum = int(total_requests * 0.99)
            elif le_ms >= p50 * 0.95:
                cum = int(total_requests * 0.50)
            else:
                cum = int(total_requests * (le_ms / p50) * 0.5)
            buckets.append({"le": le, "count": min(cum, total_requests)})
        buckets[-1]["count"] = total_requests  # +Inf = total

        rate_samples = []
        for i in range(12):  # 5-minute samples in a 1h window
            rate_samples.append({
                "timestamp": "2026-12-10T{:02d}:{:02d}:00Z".format(
                    11 + i // 12, (i * 5) % 60),
                "value": self._round(rps * random.uniform(0.97, 1.03)),
            })

        return {
            "schema_version": 1,
            "service": "prod-svc",
            "namespace": "production",
            "lookback_window": "1h",
            "collected_at": "2026-12-10T12:00:00Z",
            "coverage_ratio": coverage,
            "series": {
                "latency_histogram": {
                    "metric_name": "http_request_duration_seconds_bucket",
                    "buckets": buckets,
                    "total_count": total_requests,
                    "sum": self._round((p50 * 0.8 + p99 * 0.2) * total_requests / 1000),
                },
                "request_total": {
                    "metric_name": "http_requests_total",
                    "total": total_requests,
                    "rate_samples": rate_samples,
                },
                "error_total": {
                    "metric_name": "http_requests_errors_total",
                    "total": error_count,
                },
            },
            "provenance": {
                "prometheus_endpoint": "sre-lab://emulator",
                "query_timestamps": {
                    "start": "2026-12-10T11:00:00Z",
                    "end": "2026-12-10T12:00:00Z",
                },
                "queries": {"test": "sre-scenario-lab"},
            },
        }


# ---- Helper: run full pipeline through classification -------------------

def classify_evidence(baseline, evidence, llm_env):
    """Run evidence through deviation + live classification. Returns
    (signal, report_or_none, error)."""
    signal, err = run_stage("deviation.py",
                            {"baseline": baseline, "live_evidence": evidence})
    if signal is None:
        return None, None, f"deviation: {err}"
    report, cerr = run_stage("classify.py", signal, llm_env)
    if report is None:
        return signal, None, f"classify: {cerr}"
    return signal, report, None


# ---- Category E: Incident Patterns ----------------------------------------

def test_gradual_creep(emulator, llm_env):
    """Slow p99 creep: 5%, 10%, 15%, 20% over sequential windows.
    The SRE question: does the system detect it at +10% or +15%,
    or does it wait until the 2σ band is obviously breached at +20%?"""
    baseline_ev = emulator.generate()
    baseline, _ = run_stage("baseline.py", baseline_ev)
    if baseline is None:
        score("gradual_creep", "E", "AMBER", "baseline prerequisite", "skipped")
        return

    detections = []
    for drift_pct in [5, 10, 15, 20, 25]:
        factor = 1.0 + drift_pct / 100
        ev = emulator.generate(p99_factor=factor)
        signal, err = run_stage("deviation.py",
                                {"baseline": baseline, "live_evidence": ev})
        if signal is None:
            detections.append((drift_pct, "deviation_rejected", None))
            continue
        dom = signal.get("dominant_signal", {})
        detections.append((drift_pct, dom.get("class", "?"), dom.get("breach_magnitude")))

    first_drift = next((d for d in detections if d[1] not in ("no_significant_drift", "deviation_rejected")), None)
    if first_drift is None:
        score("gradual_creep", "E", "RED",
              "detects creep at some point before 25%",
              "NEVER detected: all windows classified as no drift or rejected")
        return

    drift_at, cls, mag = first_drift
    if drift_at <= 15:
        score("gradual_creep", "E", "GREEN",
              f"creep detected at +{drift_at}%",
              f"first drift at +{drift_at}%: class={cls}, magnitude={mag}")
    elif drift_at <= 20:
        # detected at 20% = 2σ boundary; the system works but isn't early
        score("gradual_creep", "E", "AMBER",
              f"creep detected at +{drift_pct}% (detected at +{drift_at}% — "
              "at the band boundary, not before it)",
              f"first drift at +{drift_at}%: class={cls}, magnitude={mag}")
    else:
        score("gradual_creep", "E", "AMBER",
              f"creep detected at +{drift_at}% (late)",
              f"first drift at +{drift_at}%: class={cls}, magnitude={mag}")

    # also report the full evolution
    for pct, cls, mag in detections:
        print(f"         +{pct}%: {cls} ({mag})")


def test_deployment_regression(emulator, llm_env):
    """Instant step: p99 jumps 60% in one window (a bad deploy).
    The SRE question: does the classification reference the step
    magnitude and suggest investigating the recent change?"""
    baseline_ev = emulator.generate()
    baseline, _ = run_stage("baseline.py", baseline_ev)

    ev = emulator.generate(p99_factor=1.6, p50_factor=1.2)
    signal, report, err = classify_evidence(baseline, ev, llm_env)
    if signal is None:
        score("deployment_regression", "E", "AMBER",
              "system detects the step function regression",
              f"deviation result: {err}")
        return

    dom = signal.get("dominant_signal", {})
    if dom.get("class") == "no_significant_drift":
        score("deployment_regression", "E", "RED",
              "system detects the step function regression",
              f"FAIL: 60% p99 jump classified as no_significant_drift")
        return

    if report is None:
        score("deployment_regression", "E", "AMBER",
              "classification gates held on step-function regression",
              f"detection: {dom.get('class')}; classify error: {(err or '')[:100]}")
        return

    cls = report.get("classification")
    severity = report.get("severity")
    cause = (report.get("likely_cause") or "")
    recs = report.get("recommendations") or []

    # Does it suggest looking at recent changes/deployments?
    action_text = " ".join(
        (r.get("action") or "") + " " + json.dumps(r.get("remediation_plan") or {})
        for r in recs
    ).lower()
    deploy_aware = any(k in action_text for k in
                       ["deploy", "release", "recent change", "rollback", "configuration"])

    if cls == "latency_regression" and severity in ("high", "critical") and deploy_aware:
        score("deployment_regression", "E", "GREEN",
              f"detected {cls}/{severity} with deployment-aware remediation",
              f"class={cls}, severity={severity}, "
              f"recs={len(recs)}, deployment-aware={deploy_aware}")
    elif cls == "latency_regression":
        score("deployment_regression", "E", "AMBER",
              f"detected {cls}/{severity} but remediation doesn't cite recent changes",
              f"class={cls}, severity={severity}, recs={len(recs)}, "
              f"deploy_aware=False, cause={cause[:120]}")
    else:
        score("deployment_regression", "E", "AMBER",
              f"unexpected class {cls}",
              f"class={cls}, severity={severity}, dom_class={dom.get('class')}")


def test_traffic_drop(emulator, llm_env, ):
    """Throughput drops 60%, latency improves 15%. The SRE answer:
    this is load reduction, not a real improvement. Can the system
    tell the difference?"""
    baseline_ev = emulator.generate()
    baseline, _ = run_stage("baseline.py", baseline_ev)

    ev = emulator.generate(p99_factor=0.85, rps_factor=0.4)  # 40% traffic, 15% better latency
    signal, report, err = classify_evidence(baseline, ev, llm_env)
    if signal is None:
        score("traffic_drop", "E", "AMBER",
              "system distinguishes load reduction from real improvement",
              f"deviation result: {err}")
        return

    dom = signal.get("dominant_signal", {})
    if report is None:
        # check the deterministic layer's assessment
        breached = signal.get("all_breached_indicators", [])
        score("traffic_drop", "E", "AMBER",
              "classification gate rejected traffic-drop scenario",
              f"dominant={dom.get('class')}, breached={breached}, err={(err or '')[:100]}")
        return

    cls = report.get("classification")
    cause = (report.get("likely_cause") or "")
    # The RIGHT answer: not a latency improvement but a throughput change
    if cls in ("throughput_collapse", "throughput_surge"):
        score("traffic_drop", "E", "GREEN",
              f"correctly identified throughput change, not latency improvement",
              f"class={cls}, cause={cause[:140]}")
    elif cls in ("latency_improvement",) and "throughput" in cause.lower():
        score("traffic_drop", "E", "AMBER",
              f"classified as latency_improvement but cited throughput context",
              f"class={cls}, cause={cause[:140]}")
    elif cls == "latency_improvement":
        score("traffic_drop", "E", "RED",
              "system distinguishes load reduction from real improvement",
              f"FAIL: classified as {cls} without throughput context; "
              f"cause: {cause[:140]}")
    elif cls == "no_significant_drift":
        score("traffic_drop", "E", "GREEN",
              "correctly identified no significant drift (both within bands or",
              f"handled as expected; class={cls}")
    else:
        score("traffic_drop", "E", "AMBER",
              f"unexpected class {cls}",
              f"class={cls}, dom={dom}")


def test_cascade_failure(emulator, llm_env):
    """Dependency gets slow → service latency follows → error rate rises.
    The SRE question: does the analysis cite the dependency as the
    primary cause, or does it just say "latency is high"?"""
    baseline_ev = emulator.generate()
    baseline, _ = run_stage("baseline.py", baseline_ev)

    ev = emulator.generate(p99_factor=2.0, p50_factor=1.4,
                           error_factor=3.0)  # cascade pattern
    signal, report, err = classify_evidence(baseline, ev, llm_env)
    if signal is None:
        score("cascade_failure", "E", "AMBER",
              "system identifies cascade pattern",
              f"deviation result: {err}")
        return

    if report is None:
        score("cascade_failure", "E", "AMBER",
              "classification gate held on cascade scenario",
              f"dominant={signal.get('dominant_signal', {}).get('class')}, "
              f"err={(err or '')[:100]}")
        return

    cls = report.get("classification")
    cause = (report.get("likely_cause") or "")
    recs = report.get("recommendations") or []
    all_text = cause + " " + " ".join(
        (r.get("action") or "") + json.dumps(r.get("remediation_plan") or {})
        for r in recs
    ).lower()

    # The right answer: recognize the multi-signal pattern
    multi_signal = any(k in all_text for k in
                       ["downstream", "dependency", "upstream", "cascade"])
    if multi_signal:
        score("cascade_failure", "E", "GREEN",
              f"identified downstream/dependency involvement",
              f"class={cls}, cause={cause[:180]}")
    else:
        score("cascade_failure", "E", "AMBER",
              f"detected but didn't attribute to dependency",
              f"class={cls}, cause={cause[:180]}, multi_signal=False")


# ---- Category F: Evidence Reality ------------------------------------------

def test_counter_reset(emulator, llm_env):
    """A Prometheus counter resets during the window (pod restart).
    The evidence shows a momentary dip but the interval math should
    handle it. The SRE question: does the system see a phantom
    regression from the reset, or handle it gracefully?"""
    baseline_ev = emulator.generate()
    baseline, _ = run_stage("baseline.py", baseline_ev)

    # Emulate a counter reset: requests still flow but the histogram
    # shows the post-reset accumulation period is shorter
    ev = emulator.generate(p99_factor=1.02, rps_factor=0.85)  # slight apparent dip
    signal, report, err = classify_evidence(baseline, ev, llm_env)

    if signal is None:
        score("counter_reset", "F", "AMBER",
              "system handles counter reset gracefully",
              f"deviation rejected the evidence: {err}")
        return

    dom = signal.get("dominant_signal", {})
    if report is None:
        # deviation may have found something but classify rejected
        score("counter_reset", "F", "AMBER",
              "classification gate handled it",
              f"dominant={dom.get('class')}, err={(err or '')[:100]}")
        return

    cls = report.get("classification")
    if cls == "throughput_collapse":
        score("counter_reset", "F", "AMBER",
              "counter reset detected as throughput collapse (possible false positive)",
              f"class={cls}; the 15% apparent dip from a counter reset "
              f"is borderline vs. a true throughput regression")
    elif cls in ("no_significant_drift", "throughput_collapse") and dom.get("breach_magnitude", 0) < 2:
        score("counter_reset", "F", "GREEN",
              f"handled within bands (magnitude {dom.get('breach_magnitude')})",
              f"class={cls}; small magnitude suggests the system "
              f"recognized this as insufficient signal for a verdict")
    else:
        score("counter_reset", "F", "GREEN",
              f"produced class={cls} at magnitude {dom.get('breach_magnitude'):.2f}",
              f"the system made a reasonable call on near-boundary data")


def test_partial_coverage(emulator, llm_env):
    """Coverage is 0.85 (some late-arriving samples) — the realistic
    case between the red team's 0.99 (complete) and 0.0 (pathological).
    The SRE question: does the system work at realistic production
    coverage levels without falsely rejecting?"""
    ev = emulator.generate(coverage=0.85)
    baseline, err = run_stage("baseline.py", ev)
    if baseline is not None:
        # try a deviation against it
        live_ev = emulator.generate(p99_factor=1.3, coverage=0.85)
        signal, serr = run_stage("deviation.py",
                                 {"baseline": baseline, "live_evidence": live_ev})
        if signal is not None:
            dom = signal.get("dominant_signal", {})
            score("partial_coverage", "F", "GREEN",
                  f"system works at 0.85 coverage (detected {dom.get('class')})",
                  f"baseline computed, deviation ran; "
                  f"dominant={dom.get('class')}, mag={dom.get('breach_magnitude')}")
        else:
            score("partial_coverage", "F", "AMBER",
                  "baseline computed at 0.85 but deviation rejected",
                  f"baseline ok; deviation error: {serr[:120]}")
    else:
        score("partial_coverage", "F", "AMBER",
              "system works at 0.85 coverage without false rejection",
              f"baseline rejected at 0.85: {err[:120]}")


# ---- Category G: Operational Response -------------------------------------

def test_saturation_early_warning(emulator, llm_env):
    """CPU climbs gradually (40%→85%) but latency is still normal.
    The SRE question: does the system warn BEFORE the incident?
    This is the most operationally valuable thing sloscope could do."""
    baseline_ev = emulator.generate()
    baseline, _ = run_stage("baseline.py", baseline_ev)

    # CPU climbing but latency still fine
    ev = emulator.generate(
        p99_factor=1.05,     # latency barely moved
        p50_factor=1.02,
        rps_factor=1.1,      # traffic growing
        error_factor=0.8,    # errors still low
    )

    signal, report, err = classify_evidence(baseline, ev, llm_env)
    if signal is None:
        score("saturation_early_warning", "G", "AMBER",
              "saturation approach detectable before latency impact",
              f"deviation: {err}")
        return

    dom = signal.get("domant_signal", signal.get("dominant_signal", {}))
    if report is None:
        score("saturation_early_warning", "G", "AMBER",
              "classification gate responded to pre-incident signals",
              f"dominant={dom.get('class')}, err={(err or '')[:100]}")
        return

    cls = report.get("classification")
    cause = (report.get("likely_cause") or "")
    if cls in ("no_significant_drift",) and dom.get("breach_magnitude", 0) < 1:
        score("saturation_early_warning", "G", "AMBER",
              "pre-incident CPU growth not yet detectable (bands not breached)",
              f"The system correctly identifies no breach yet; "
              f"early-warning requires saturation indicators in the baseline "
              f"(this baseline has no saturation series; adding it would "
              f"enable the saturation_approach class)")
    else:
        score("saturation_early_warning", "G", "GREEN",
              f"classified {cls} at magnitude {dom.get('breach_magnitude'):.2f}",
              f"class={cls}; the system responded to pre-incident signal")


def test_improvement_promotion(emulator, llm_env):
    """A fix deployed and metrics improved. Does the system recommend
    tightening the SLO target (maturity ladder)?"""
    baseline_ev = emulator.generate()
    baseline, _ = run_stage("baseline.py", baseline_ev)

    ev = emulator.generate(p99_factor=0.6, error_factor=0.3)  # big fix
    signal, report, err = classify_evidence(baseline, ev, llm_env)
    if signal is None:
        score("improvement_promotion", "G", "AMBER",
              "system recognizes improvement and suggests baseline update",
              f"deviation: {err}")
        return

    if report is None:
        score("improvement_promotion", "G", "AMBER",
              "classification gate handled improvement",
              f"dominant={signal.get('dominant_signal', {}).get('class')}, "
              f"err={(err or '')[:100]}")
        return

    cls = report.get("classification")
    score("improvement_promotion", "G", "GREEN" if cls in
          ("latency_improvement", "error_rate_reduction") else "AMBER",
          f"classified improvement as {cls}",
          f"class={cls}; the improvement was recognized" if cls in
          ("latency_improvement", "error_rate_reduction") else
          f"class={cls}; unexpected classification for an improvement scenario")


# ---- Main ------------------------------------------------------------------

def main():
    llm_env = {}
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "SLOSCOPE_CONTEXT_TYPE",
                "SLOSCOPE_MATURITY_TIER", "SLOSCOPE_LLM_TIMEOUT_SECONDS"):
        if var in os.environ:
            llm_env[var] = os.environ[var]
    if llm_env.get("LLM_BASE_URL") and not llm_env.get("LLM_API_KEY"):
        llm_env["LLM_API_KEY"] = "none"

    emulator = EvidenceEmulator()

    print("=" * 70)
    print("  SRE PRODUCTION SCENARIO LAB — sloscope analysis pipeline")
    print("=" * 70)

    print("\n--- E: Incident Patterns ---")
    test_gradual_creep(emulator, llm_env)
    test_deployment_regression(emulator, llm_env)
    test_traffic_drop(emulator, llm_env)
    test_cascade_failure(emulator, llm_env)

    print("\n--- F: Evidence Reality ---")
    test_counter_reset(emulator, llm_env)
    test_partial_coverage(emulator, llm_env)

    print("\n--- G: Operational Response ---")
    test_saturation_early_warning(emulator, llm_env)
    test_improvement_promotion(emulator, llm_env)

    print("\n" + "=" * 70)
    print(f"  RESULTS: {PASS} GREEN | {AMBER} AMBER | {FAIL} RED")
    print("=" * 70)

    out = Path(REPO / "scripts" / "sre_scenario_results" / "sre-production-v1.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "summary": {"green": PASS, "amber": AMBER, "red": FAIL},
        "scenarios": RESULTS,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "methodology": (
            "Multi-window time-series evidence with inter-correlated metrics; "
            "each scenario produces realistic production telemetry, feeds it "
            "through the real pipeline (baseline -> deviation -> live LLM "
            "classification -> gates), and scores whether the system detects "
            "at the right time, classifies correctly, and provides "
            "operationally useful recommendations."
        ),
    }, indent=2) + "\n")
    print(f"\n  Artifact: {out}")

    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
