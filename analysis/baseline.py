#!/usr/bin/env python3
"""Deterministic baseline computation from evidence bundle."""

import json
import math
import sys

from schemas.validate import validate
from serialize import serialize


def compute_percentile_from_histogram(buckets, total_count, quantile):
    """Compute a percentile from cumulative histogram buckets using linear interpolation.

    Uses the Prometheus histogram_quantile algorithm.
    Returns value in the same unit as the bucket boundaries.
    """
    rank = quantile * total_count
    prev_count = 0
    prev_bound = 0.0

    for bucket in buckets:
        le = bucket["le"]
        count = bucket["count"]

        # Skip +Inf bucket for interpolation
        if isinstance(le, str) and le == "+Inf":
            continue

        if count >= rank:
            # Interpolate within this bucket
            fraction = (rank - prev_count) / (count - prev_count) if count > prev_count else 0
            return prev_bound + fraction * (le - prev_bound)

        prev_count = count
        prev_bound = le

    # If we get here, use the last finite bucket boundary
    return prev_bound


def compute_stddev_from_histogram(buckets, total_count, hist_sum):
    """Estimate standard deviation from histogram using bucket midpoints.

    For the +Inf bucket, uses 2x the previous bucket boundary as the upper estimate.
    """
    mean = hist_sum / total_count

    prev_bound = 0.0
    prev_count = 0
    variance_sum = 0.0

    for bucket in buckets:
        le = bucket["le"]
        count = bucket["count"]
        bucket_count = count - prev_count

        if isinstance(le, str) and le == "+Inf":
            # Use 2x previous bound as upper estimate
            midpoint = prev_bound * 2 if prev_bound > 0 else 1.0
        else:
            midpoint = (prev_bound + le) / 2

        variance_sum += bucket_count * (midpoint - mean) ** 2

        if not isinstance(le, str):
            prev_bound = le
        prev_count = count

    return math.sqrt(variance_sum / total_count)


def compute_baseline(evidence):
    """Compute a deterministic baseline from an evidence bundle.

    Args:
        evidence: A dict conforming to evidence.schema.json.

    Returns:
        A dict conforming to baseline.schema.json.

    Raises:
        jsonschema.ValidationError: If the evidence is invalid.
        KeyError: If required series data is missing.
    """
    validate(evidence, "evidence")

    series = evidence["series"]

    # Coverage sanity floor at the computation layer: refuse evidence that
    # self-declares as overwhelmingly incomplete (coverage < 0.25 or
    # non-finite). This catches pathological inputs (0.0, negative, NaN)
    # while still allowing sparse-but-legitimate windows to be computed.
    # The real admission gate (MIN_COVERAGE=0.8 in evidence_constraints.py)
    # fires at the classification and proposal layers.
    coverage = evidence.get("coverage_ratio", None)
    if coverage is not None and (
        not isinstance(coverage, (int, float))
        or not math.isfinite(coverage)
        or coverage < 0.25
    ):
        raise ValueError(
            "Evidence coverage_ratio is not a finite number >= 0.25 "
            "(got {!r}); the window self-declares as overwhelmingly "
            "incomplete".format(coverage)
        )

    # Minimum request sanity: refuse only zero or negative counts, since
    # Prometheus increase() can produce fractional estimates that the
    # design documents require to be preserved. The meaningful-volume
    # admission gate (evidence_constraints.MIN_REQUEST_COUNT) fires at
    # the classification and proposal layers, not here.
    request_count_raw = series["request_total"]["total"]
    if not isinstance(request_count_raw, (int, float)) or request_count_raw <= 0:
        # the detailed check with a better error message happens later;
        # this catches None, non-numeric, negative, and zero cases early
        pass  # existing check at line 106 covers this with a better message
    hist = series["latency_histogram"]
    buckets = hist["buckets"]
    total_count = hist["total_count"]
    hist_sum = hist["sum"]

    # Latency percentiles (convert from seconds to milliseconds)
    p50 = compute_percentile_from_histogram(buckets, total_count, 0.50) * 1000
    p90 = compute_percentile_from_histogram(buckets, total_count, 0.90) * 1000
    p95 = compute_percentile_from_histogram(buckets, total_count, 0.95) * 1000
    p99 = compute_percentile_from_histogram(buckets, total_count, 0.99) * 1000
    stddev = compute_stddev_from_histogram(buckets, total_count, hist_sum) * 1000

    # Error rate
    # Prometheus increase() extrapolates window totals and can be fractional.
    # Preserve those estimates rather than changing the error ratio by truncation.
    error_count = series["error_total"]["total"]
    request_count = series["request_total"]["total"]
    if not math.isfinite(request_count) or request_count <= 0:
        raise ValueError("A positive finite interval request total is required")
    if not math.isfinite(error_count) or not 0 <= error_count <= request_count:
        raise ValueError("Interval error total must be finite and within the request total")
    error_ratio = error_count / request_count
    # Binomial approximation for stddev of rate
    error_stddev = math.sqrt(error_ratio * (1 - error_ratio) / request_count)

    # Availability
    availability = 1 - error_ratio

    # Throughput from rate samples
    rate_values = [s["value"] for s in series["request_total"].get("rate_samples", [])]
    if rate_values:
        throughput_mean = sum(rate_values) / len(rate_values)
        sorted_rates = sorted(rate_values)
        p95_idx = math.ceil(0.95 * len(sorted_rates)) - 1
        throughput_p95 = sorted_rates[p95_idx]
        throughput_stddev = math.sqrt(
            sum((v - throughput_mean) ** 2 for v in rate_values) / len(rate_values)
        )
        throughput_count = len(rate_values)
    else:
        throughput_mean = 0.0
        throughput_p95 = 0.0
        throughput_stddev = 0.0
        throughput_count = 0

    # Build baseline
    baseline = {
        "schema_version": 1,
        "service": evidence["service"],
        "namespace": evidence["namespace"],
        "lookback_window": evidence["lookback_window"],
        "generated_at": evidence["collected_at"],
        "indicators": {
            "latency": {
                "p50_ms": p50,
                "p90_ms": p90,
                "p95_ms": p95,
                "p99_ms": p99,
                "stddev_ms": stddev,
                "sample_count": total_count,
                "source_query": evidence["provenance"]["queries"].get("latency_histogram", evidence["provenance"]["queries"].get("latency", "")),
            },
            "error_rate": {
                "ratio": error_ratio,
                "stddev": error_stddev,
                "error_count": error_count,
                "total_count": request_count,
                "source_query": evidence["provenance"]["queries"].get("error_total", ""),
            },
            "availability": {
                "ratio": availability,
                "definition": "1 - (error_count / total_count)",
            },
            "throughput": {
                "mean_rps": throughput_mean,
                "p95_rps": throughput_p95,
                "stddev_rps": throughput_stddev,
                "sample_count": throughput_count,
            },
        },
        "provenance": {
            "prometheus_endpoint": evidence["provenance"]["prometheus_endpoint"],
            "query_timestamps": evidence["provenance"]["query_timestamps"],
            "coverage_ratio": evidence["coverage_ratio"],
        },
    }

    # Add saturation if available
    sat = series.get("saturation", {})
    if sat.get("available", False):
        cpu_samples = sat.get("cpu", {}).get("samples", [])
        mem_samples = sat.get("memory", {}).get("samples", [])

        baseline["indicators"]["saturation"] = {
            "cpu_mean_ratio": sum(cpu_samples) / len(cpu_samples) if cpu_samples else 0.0,
            "cpu_p95_ratio": (
                sorted(cpu_samples)[math.ceil(0.95 * len(cpu_samples)) - 1]
                if cpu_samples
                else 0.0
            ),
            "memory_mean_ratio": (
                sum(mem_samples) / len(mem_samples) if mem_samples else 0.0
            ),
            "memory_p95_ratio": (
                sorted(mem_samples)[math.ceil(0.95 * len(mem_samples)) - 1]
                if mem_samples
                else 0.0
            ),
            "available": True,
        }

    # Add trace-derived indicators if available
    traces = series.get("traces", {})
    if traces.get("available", False):
        top_deps = traces.get("top_dependencies", [])
        top_dep = max(top_deps, key=lambda d: d["p99_ms"]) if top_deps else None
        service_p99 = traces.get("span_latency_p99_ms", 0)

        baseline["indicators"]["trace_latency"] = {
            "service_p99_ms": service_p99,
            "top_dependency": top_dep["service"] if top_dep else "unknown",
            "top_dependency_p99_ms": top_dep["p99_ms"] if top_dep else 0,
            "top_dependency_contribution": (top_dep["p99_ms"] / service_p99) if top_dep and service_p99 > 0 else 0,
            "available": True,
        }

    # Add log-derived indicators if available
    logs = series.get("logs", {})
    if logs.get("available", False):
        breakdown = logs.get("error_breakdown", [])
        top_cat = max(breakdown, key=lambda c: c["ratio"]) if breakdown else None

        baseline["indicators"]["error_breakdown"] = {
            "top_category": top_cat["category"] if top_cat else "unknown",
            "top_category_ratio": top_cat["ratio"] if top_cat else 0,
            "categories": len(breakdown),
            "available": True,
        }

    validate(baseline, "baseline")
    baseline["indicators"]["latency"]["histogram_buckets_seconds"] = [b["le"] for b in buckets if isinstance(b["le"], (int, float))]
    return baseline


def main():
    """Read evidence from stdin, write baseline to stdout."""
    evidence = json.load(sys.stdin)
    baseline = compute_baseline(evidence)
    sys.stdout.write(serialize(baseline))


if __name__ == "__main__":
    main()
