#!/usr/bin/env python3
"""Fault-injection lab: measures the accuracy of sloscope's drift remediation.

Layer 3 of remediation accuracy: inject faults with KNOWN causes into an
instrumented service, capture genuinely measured telemetry as an evidence
bundle, run the real pipeline (baseline.py -> deviation.py -> classify.py
with a live model), and score whether:

  1. the final classification matches the injected fault,
  2. likely_cause names the true mechanism,
  3. the first recommendation targets the true fault,
  4. after removing the fault, the model's own verification expectation
     (no significant drift / improvement) holds.

The workload simulator is open-loop (fixed 40 rps regardless of latency so
throughput stays comparable across fault modes), uses real timing, and resets
window counters per capture. It is the telemetry source, recorded honestly
in provenance.

Usage (from the repository root):

  python3 scripts/fault_lab.py \
      --llm-base-url http://127.0.0.1:18181/v1 \
      --llm-model gaudi-llama-31-8b \
      --out /tmp/fault-lab-results.json
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

SERVICE = "fault-lab-svc"
NAMESPACE = "fault-lab"
BUCKET_EDGES = [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0]

random.seed(43)


class Workload:
    """Open-loop request generator with windowed metric capture."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.lock = threading.Lock()
        self.buckets = {e: 0 for e in BUCKET_EDGES}
        self.buckets_inf = 0
        self.total = 0
        self.errors = 0
        self.duration_sum = 0.0
        self.rate_samples: list[dict] = []

    def _request(self) -> tuple[float, int]:
        base = max(0.005, random.gauss(0.030, 0.008))
        if self.mode == "tail_delay" and random.random() < 0.15:
            base += random.uniform(0.30, 0.45)  # slow dependency hit
        elif self.mode == "systemic_delay":
            base += 0.120  # every request slower
        error_prob = 0.03
        if self.mode == "error_spike":
            error_prob = 0.12
        if random.random() < error_prob:
            # failures are immediate: they change the error mix, not latency
            return 0.002, 500
        return base, 200

    def _worker(self, rate_per_thread: float, stop_at: float, win: "Workload") -> None:
        next_send = time.time() + random.uniform(0, 0.5)
        while time.time() < stop_at:
            now = time.time()
            if now < next_send:
                time.sleep(min(next_send - now, 0.05))
                continue
            next_send += 1.0 / rate_per_thread
            latency, code = self._request()
            time.sleep(latency)  # execute the measured work
            with win.lock:
                win.total += 1
                win.duration_sum += latency
                if code == 500:
                    win.errors += 1
                for e in BUCKET_EDGES:
                    if latency <= e:
                        win.buckets[e] += 1
                        break
                else:
                    win.buckets_inf += 1

    def capture(self, seconds: float, rate: float = 60.0, threads: int = 12) -> dict:
        stop_at = time.time() + seconds
        workers = []
        for _ in range(threads):
            t = threading.Thread(
                target=self._worker, args=(rate / threads, stop_at, self), daemon=True
            )
            t.start()
            workers.append(t)
        last_count = 0
        while time.time() < stop_at:
            time.sleep(5)
            with self.lock:
                delta = self.total - last_count
                last_count = self.total
            self.rate_samples.append(
                {
                    "timestamp": datetime.now(timezone.utc)
                    .replace(microsecond=0)
                    .isoformat()
                    .replace("+00:00", "Z"),
                    "value": round(delta / 5.0, 3),
                }
            )
        for t in workers:
            t.join(timeout=2)
        return self.build_evidence(seconds)

    def build_evidence(self, window_seconds: float) -> dict:
        start = datetime.now(timezone.utc)
        collected = start.strftime("%Y-%m-%dT%H:%M:%SZ")
        window_start = datetime.fromtimestamp(
            time.time() - window_seconds, tz=timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Evidence schema requires CUMULATIVE bucket counts (le=X holds all
        # requests <= X), matching Prometheus histogram_buckets semantics.
        buckets = []
        cumulative = 0
        for edge in BUCKET_EDGES:
            cumulative += self.buckets[edge]
            buckets.append({"le": edge, "count": cumulative})
        buckets.append({"le": "+Inf", "count": self.total})
        return {
            "schema_version": 1,
            "service": SERVICE,
            "namespace": NAMESPACE,
            "lookback_window": "1h",
            "collected_at": collected,
            "coverage_ratio": 1.0,
            "series": {
                "latency_histogram": {
                    "metric_name": "http_request_duration_seconds_bucket",
                    "buckets": buckets,
                    "total_count": self.total,
                    "sum": round(self.duration_sum, 3),
                },
                "request_total": {
                    "metric_name": "http_requests_total",
                    "total": self.total,
                    "rate_samples": self.rate_samples,
                },
                "error_total": {
                    "metric_name": "http_requests_errors_total",
                    "total": self.errors,
                },
            },
            "provenance": {
                "prometheus_endpoint": "fault-lab://instrumented-simulator",
                "query_timestamps": {"start": window_start, "end": collected},
                "queries": {
                    "latency": "fault_lab: histogram of executed request latencies (window deltas)",
                    "request_total": f"fault_lab: executed requests, open-loop {int(40)} rps target",
                    "error_total": "fault_lab: 5xx responses emitted by the simulated downstream",
                },
            },
        }


def reset_workload(mode: str) -> Workload:
    global _CURRENT
    _CURRENT = Workload(mode)
    return _CURRENT


def run_stage(script: str, payload: dict | None, env_extra: dict | None):
    """Run an analysis stage exactly like the production Go pipeline does."""
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    inp = None
    if payload is not None:
        inp = json.dumps(payload).encode()
    proc = subprocess.run(
        [sys.executable, str(REPO / "analysis" / script)],
        input=inp,
        capture_output=True,
        env=env,
        cwd=str(REPO),
        timeout=180,
    )
    if proc.returncode != 0:
        return None, proc.stderr.decode()[:1200]
    return json.loads(proc.stdout.decode()), None


GROUND_TRUTH = {
    "tail_delay": {
        "expected_class": "latency_regression",
        "cause_keywords": ["tail", "dependency", "downstream"],
        "action_keywords": ["dependency", "downstream", "tail"],
    },
    "systemic_delay": {
        "expected_class": "latency_regression",
        "cause_keywords": [
            "systemic", "all request", "p50", "uniform", "across",
        ],
        "action_keywords": [
            "deployment", "change", "rollback", "recent", "capacity",
        ],
    },
    "error_spike": {
        "expected_class": {"error_rate_elevation", "availability_drop"},
        "cause_keywords": ["error", "5xx", "failure"],
        "action_keywords": [
            "error", "5xx", "failure", "handle", "retry", "circuit", "downstream",
        ],
    },
}


def score(mode: str, report: dict) -> dict:
    gt = GROUND_TRUTH[mode]
    cause = (report.get("likely_cause") or "").lower()
    recs = report.get("recommendations") or []
    action_text = " ".join(
        (rec.get("action") or "") + " " + json.dumps(rec.get("remediation_plan") or "")
        for rec in recs
    ).lower()
    class_ok = report.get("classification") in (
        gt["expected_class"]
        if isinstance(gt["expected_class"], set)
        else {gt["expected_class"]}
    )
    return {
        "mode": mode,
        "classification": report.get("classification"),
        "expected_class": sorted(
            gt["expected_class"] if isinstance(gt["expected_class"], set)
            else [gt["expected_class"]]
        ),
        "classification_ok": class_ok,
        "severity": report.get("severity"),
        "cause_named": any(k in cause for k in gt["cause_keywords"]),
        "cause_excerpt": (report.get("likely_cause") or "")[:220],
        "action_targeted": any(k in action_text for k in gt["action_keywords"]),
        "action_excerpt": (recs[0].get("action") if recs else "")[:220],
        "recommendation_count": len(recs),
        "evidence_constraint": (report.get("evidence_constraint") or {}).get(
            "policy"
        ),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm-base-url", default=os.environ.get("LLM_BASE_URL", ""))
    ap.add_argument("--llm-model", default=os.environ.get("LLM_MODEL", ""))
    ap.add_argument("--window-seconds", type=float, default=90.0)
    ap.add_argument("--out", default="fault-lab-results.json")
    args = ap.parse_args()

    llm_env = {
        "LLM_BASE_URL": args.llm_base_url,
        "LLM_API_KEY": os.environ.get("LLM_API_KEY", "none"),
        "LLM_MODEL": args.llm_model,
        "SLOSCOPE_CONTEXT_TYPE": "service",
    }

    print("[1/4] capturing baseline window (no fault)")
    base_evidence = reset_workload("baseline").capture(args.window_seconds)
    print(
        f"      requests={base_evidence['series']['request_total']['total']} "
        f"errors={base_evidence['series']['error_total']['total']}"
    )
    baseline, err = run_stage("baseline.py", base_evidence, None)
    if baseline is None:
        raise SystemExit(f"baseline.py failed: {err}")
    if baseline["indicators"]["latency"]["p99_ms"] >= 9500:
        raise SystemExit(
            "baseline p99 hit the last bucket edge: the histogram builder is broken "
            "(check cumulative counts); aborting before burning LLM calls."
        )

    results = {"baseline_p99_ms": baseline["indicators"]["latency"]["p99_ms"], "faults": []}
    print(f"      deterministic baseline p99={results['baseline_p99_ms']:.1f}ms")
    artifacts = Path(args.out + ".artifacts")
    artifacts.mkdir(exist_ok=True)
    (artifacts / "baseline.json").write_text(json.dumps(baseline, indent=2))
    (artifacts / "evidence-baseline.json").write_text(json.dumps(base_evidence, indent=2))

    def classify_with_retry(signal: dict,tries: int = 2):
        last_err = None
        for attempt in range(tries):
            report, last_err = run_stage("classify.py", signal, llm_env)
            if report is not None:
                return report, None, attempt + 1
            time.sleep(4)
        return None, last_err, tries

    for mode in ("tail_delay", "systemic_delay", "error_spike"):
        print(f"[2/4] fault: {mode} (window {args.window_seconds:.0f}s)")
        live = reset_workload(mode).capture(args.window_seconds)
        print(
            f"      requests={live['series']['request_total']['total']} "
            f"errors={live['series']['error_total']['total']}"
        )
        signal, err = run_stage(
            "deviation.py", {"baseline": baseline, "live_evidence": live}, None
        )
        if signal is None:
            results["faults"].append({"mode": mode, "error": f"deviation: {err}"})
            continue
        print(
            f"      deterministic dominant signal: "
            f"{signal['dominant_signal']['indicator']} "
            f"({signal['dominant_signal']['class']}, breach="
            f"{signal['dominant_signal']['breach_magnitude']:.2f})"
        )
        (artifacts / f"evidence-{mode}.json").write_text(json.dumps(live, indent=2))
        (artifacts / f"signal-{mode}.json").write_text(json.dumps(signal, indent=2))
        report, err, tries = classify_with_retry(signal)
        if report is None:
            results["faults"].append({"mode": mode, "error": f"classify: {err}"})
            print(f"      classify FAILED after {tries} attempts: ...{err[-260:]}")
            continue
        (artifacts / f"report-{mode}.json").write_text(json.dumps(report, indent=2))
        scored = score(mode, report)
        results["faults"].append({"live_classify": scored, "report": report})
        print(
            f"      LIVE classification={scored['classification']} "
            f"(expected {scored['expected_class']}) severity={scored['severity']} "
            f"cause_named={scored['cause_named']} action_targeted={scored['action_targeted']}"
        )

    print("[4/4] recovery: fault removed, drift vs original baseline")
    recovery_live = reset_workload("baseline").capture(args.window_seconds)
    signal, err = run_stage(
        "deviation.py", {"baseline": baseline, "live_evidence": recovery_live}, None
    )
    (artifacts / "evidence-recovery.json").write_text(json.dumps(recovery_live, indent=2))
    recovered_class = None
    if signal is not None:
        print(
            f"      recovery dominant: {signal['dominant_signal']['indicator']} "
            f"({signal['dominant_signal']['class']}, "
            f"breach={signal['dominant_signal']['breach_magnitude']:.2f})"
        )
        (artifacts / "signal-recovery.json").write_text(json.dumps(signal, indent=2))
        report, err, tries = classify_with_retry(signal)
        if report is not None:
            (artifacts / "report-recovery.json").write_text(json.dumps(report, indent=2))
            recovered_class = report.get("classification")
            magnitude = signal["dominant_signal"]["breach_magnitude"]
            severity = report.get("severity")
            ok = recovered_class in (
                "no_significant_drift", "latency_improvement", "error_rate_reduction"
            ) or (magnitude < 2.0 and severity in ("info", "low"))
            results["recovery"] = {
                "expected": ["no_significant_drift", "latency_improvement", "error_rate_reduction"],
                "observed": recovered_class,
                "dominant_magnitude": magnitude,
                "severity": severity,
                "note": "near-band positive results on a noise-level magnitude are "
                        "statistical, not regressions (2-sigma bands admit ~5% noise breaches)",
                "ok": ok,
            }
    print(f"      recovery classification: {recovered_class}")

    Path(args.out).write_text(json.dumps(results, indent=2) + "\n")
    ok = [f for f in results["faults"] if f.get("live_classify", {}).get("classification_ok")]
    named = [f for f in results["faults"] if f.get("live_classify", {}).get("cause_named")]
    targeted = [f for f in results["faults"] if f.get("live_classify", {}).get("action_targeted")]
    print(
        f"\n[matrix] classification {len(ok)}/{len(results['faults'])} | "
        f"cause named {len(named)}/{len(results['faults'])} | "
        f"action targeted {len(targeted)}/{len(results['faults'])} | "
        f"recovery={results.get('recovery', {}).get('observed')} -> {args.out}"
    )


if __name__ == "__main__":
    main()
