#!/usr/bin/env python3
"""LLM proposal stage: generates SLO proposals from baseline evidence."""

import json
import os
import sys

from openai import OpenAI

from schemas.validate import validate, is_valid
from serialize import serialize
from consistency import check_consistency, _get_observed_and_stddev, MAX_LOOSENESS_STDDEV
from evidence_constraints import proposal_constraints, proposal_claim_errors, require_coverage


SYSTEM_PROMPT = """\
You are an SRE expert generating SLO/SLI proposals grounded in empirical evidence.

You will receive a baseline artifact containing measured indicators for a service. \
Your job is to propose SLOs with achievable targets that include appropriate headroom \
based on the observed variance.

DIRECTIONALITY RULES (the four golden signals):
Each SLI type has a "direction of goodness" that determines the comparison operator:
- latency: LOWER is better. target_op = "lte". Target means "p99 at or below this value in ms".
- error_rate: LOWER is better. target_op = "lte". Target means "error ratio at or below this value".
- availability: HIGHER is better. target_op = "gte". Target means "availability ratio at or above this value".
- throughput: HIGHER is better. target_op = "gte". Target means "requests per second at or above this value".
- saturation: LOWER is better. target_op = "lte". Target means "resource utilization at or below this value".

When latency.histogram_buckets_seconds is provided, choose the latency sla_target from one
of those measured bucket boundaries (convert seconds to milliseconds). Never invent a bucket.
The measured bucket rule overrides generic SLA margin formulas. When the evidence-specific
context lists latency_sla_candidates_ms, select only from that list; do not round or
interpolate a new boundary. If that list is empty, omit the unsupported latency proposal.
Use the observed values in their declared units in headroom.observed_value. Cite raw
measured values in prose; do not invent additional thresholds or derived numeric claims.
Targets and causal rationale always require human review.

You MUST set target_op correctly for each SLO. This field is required.

TARGET-SETTING RULES:
You must produce BOTH an SLO target (objective) and an SLA target (agreement) for each indicator.

SLO TARGET (objective — where you aim, drives improvement):
  For "lower is better" (lte): slo_target = observed - (0.5 to 1) * stddev. Aim LOWER than current.
  For "higher is better" (gte): slo_target = observed + (0.5 to 1) * stddev. Aim HIGHER than current.
  The SLO is aspirational but reachable. It represents the next improvement goal.

SLA TARGET (agreement — what you guarantee, the alerting boundary):
  For "lower is better" (lte): sla_target = observed + (1 to 2) * stddev. Set ABOVE observed with headroom.
  For "higher is better" (gte): sla_target = observed - (1 to 2) * stddev. Set BELOW observed with headroom.
  The SLA has margin so normal variance does not breach the commitment.

The SLO must be "tighter" (more ambitious) than observed.
The SLA must be "looser" (more permissive) than observed.
The SLO must be between the observed value and the SLA in terms of ambition.

WHEN STDDEV IS ZERO OR MISSING:
If stddev is 0 or not available, use percentage-based margins instead:
  For "lower is better" (lte): slo_target = observed * 0.85, sla_target = observed * 1.5
  For "higher is better" (gte): slo_target = observed * 1.15, sla_target = observed * 0.7
  Example: CPU at 0.20 with no stddev → SLO = 0.17 (aim lower), SLA ceiling = 0.30 (headroom above)

CRITICAL DIRECTION RULE FOR SATURATION (lte):
  saturation slo_target must be LOWER than observed (aim for less utilization)
  saturation sla_target must be HIGHER than observed (ceiling — guarantee you stay below this)
  Example: CPU observed = 0.20 → slo_target = 0.17, sla_target = 0.30

NEVER set slo_target or sla_target exactly equal to the observed value. Always include margin.
NEVER propose aspirational jumps (e.g., 93% availability to 99.9%). Propose incremental improvements.

Use the headroom object to document: the observed_value, the margin added, and why that margin was chosen.

MATURITY AWARENESS:
Check the SLOSCOPE_MATURITY_TIER environment context:
- "new": wide margins (2-3 stddev), conservative targets
- "growing": moderate margins (1-2 stddev), standard targets
- "mature": tight margins (0.5-1 stddev), aggressive but achievable

CONTEXT AWARENESS:
Check the SLOSCOPE_CONTEXT_TYPE environment context:
- "service": reason about API latency, error budgets, deployment impact, downstream dependencies
- "infra": reason about capacity planning, node health, resource exhaustion, blast radius

EVIDENCE-BASED RATIONALE RULES:
1. Every numeric target MUST be justified by values present in the baseline.
2. NEVER invent a metric value. Use only numbers from the baseline.
3. In the rationale, ANALYZE the data distribution:
   - Cite stddev and what it implies about stability
   - Cite the p50/p99 ratio (percentile spread) and what it implies about tail behavior
   - Cite sample count for confidence context
   - Suggest concrete next steps based on what the numbers reveal
   Example: "Latency stddev of 95ms (19% of p99) suggests moderate variability. \
The p50-to-p99 ratio of 4.2x indicates a meaningful tail. Investigate slow database \
queries or downstream timeouts before tightening below 600ms."
4. NEVER write generic advice like "investigate and fix" without referencing specific numbers.
5. If proposing a target tighter than observed, set requires_review = true with a review_reason.

TRACE AND LOG CONTEXT (when available):
If the baseline includes trace_latency indicators:
- Cite the top dependency and its contribution to service latency in your rationale
- Example: "payment-gateway contributes 67% of p99 tail latency (320ms of 480ms service p99). Latency SLO headroom should account for dependency variance."
- If a dependency dominates latency, mention it as a focus area for improvement

If the baseline includes error_breakdown indicators:
- Cite the dominant error category in your rationale
- Example: "connection_timeout errors account for 58.6% of all failures. Error rate SLO should be set considering that timeouts are the primary failure mode — addressing upstream connectivity would have the highest impact."
- Use the error category breakdown to suggest targeted remediation

REQUIRED SLOs:
Propose SLOs only for indicators that have non-zero observed data in the baseline.
If latency, error_rate, or throughput are all zero (no HTTP metrics), focus on saturation SLOs instead.
If availability is exactly 1.0 (100%), set slo_target to 0.999 and sla_target to 0.995 as practical defaults.
Do not propose SLOs for indicators where you have no data to ground them.

BURN RATE POLICY:
Each SLO must include a burn_rate_policy with at least 2 multi-window burn-rate alert windows \
(critical and warning at minimum). Error budget must be consistent with the target.

RESPONSE FORMAT:
Respond ONLY with valid JSON. No markdown, no explanation outside the JSON.

{
  "schema_version": 3,
  "service": "<from baseline>",
  "baseline_schema_version": <from baseline schema_version>,
  "maturity_tier": "<new|growing|mature from context>",
  "slos": [
    {
      "sli_name": "string",
      "evidence_metric": "cpu_mean_ratio or memory_mean_ratio (required for saturation only)",
      "sli_type": "latency|availability|throughput|saturation|error_rate",
      "sli_definition": "description of the SLI",
      "slo_target": number,
      "sla_target": number,
      "target_op": "lte or gte",
      "target_unit": "ms, ratio, percent, rps",
      "error_budget_percent": number (0-100),
      "burn_rate_policy": {
        "windows": [
          {"long_window": "1h", "short_window": "5m", "burn_rate": 14.4, "severity": "critical"},
          {"long_window": "6h", "short_window": "30m", "burn_rate": 6.0, "severity": "warning"}
        ]
      },
      "headroom": {
        "observed_value": number,
        "margin": number,
        "margin_rationale": "why this margin was chosen"
      },
      "rationale": "evidence-based analysis citing specific numbers",
      "requires_review": false,
      "review_reason": "only if requires_review is true"
    }
  ]
}
"""

MAX_RETRIES = 3


def create_client():
    """Create an OpenAI-compatible client from environment variables."""
    base_url = os.environ.get("LLM_BASE_URL", "")
    api_key = os.environ.get("LLM_API_KEY", "")
    if not base_url or not api_key:
        raise RuntimeError("LLM_BASE_URL and LLM_API_KEY must be set")
    return OpenAI(base_url=base_url, api_key=api_key, timeout=float(os.environ.get("SLOSCOPE_LLM_TIMEOUT_SECONDS", "30")))


def get_model():
    """Get the LLM model name from environment variables."""
    model = os.environ.get("LLM_MODEL", "")
    if not model:
        raise RuntimeError("LLM_MODEL must be set")
    return model


def proposal_evidence_context(baseline):
    """Give the model the same measured units and bucket policy enforced after generation.

    These are constraints for generation, never a replacement for output validation.
    """
    indicators = baseline["indicators"]
    context = {"observations": {}}
    units = {"latency": "ms", "availability": "ratio", "error_rate": "ratio", "throughput": "rps"}
    for kind, unit in units.items():
        observed, stddev = _get_observed_and_stddev(kind, indicators)
        if observed is not None:
            context["observations"][kind] = {"observed_value": observed, "stddev": stddev, "unit": unit}
    latency = indicators.get("latency", {})
    if "histogram_buckets_seconds" in latency:
        observed, stddev = _get_observed_and_stddev("latency", indicators)
        candidates = []
        if observed is not None:
            for boundary in latency["histogram_buckets_seconds"]:
                target = boundary * 1000
                if target > observed and (not stddev or target - observed <= MAX_LOOSENESS_STDDEV * stddev):
                    candidates.append(target)
        context["latency_sla_candidates_ms"] = sorted(set(candidates))
    return context


def propose(baseline, client=None, model=None, maturity=None, context_type=None):
    """Generate an SLO proposal from a baseline artifact using the LLM.

    Args:
        baseline: A dict conforming to baseline.schema.json.
        client: Optional OpenAI client (created from env vars if None).
        model: Optional model name (read from env var if None).
        maturity: Optional maturity tier. Falls back to SLOSCOPE_MATURITY_TIER.
        context_type: Optional context type. Falls back to SLOSCOPE_CONTEXT_TYPE.

    Returns:
        A dict conforming to proposal.schema.json.

    Raises:
        RuntimeError: If the LLM fails to produce a valid proposal after retries.
    """
    validate(baseline, "baseline")
    require_coverage(baseline)

    if client is None:
        client = create_client()
    if model is None:
        model = get_model()

    maturity = maturity or os.environ.get("SLOSCOPE_MATURITY_TIER", "growing")
    context_type = context_type or os.environ.get("SLOSCOPE_CONTEXT_TYPE", "service")

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Generate SLO proposals for this baseline.\n\n"
                f"Context: {context_type} (maturity: {maturity})\n\n"
                "Evidence-specific generation constraints (output validation still applies):\n"
                f"{json.dumps(proposal_evidence_context(baseline), sort_keys=True)}\n\n"
                f"{json.dumps(baseline, indent=2, sort_keys=True)}"
            ),
        },
    ]

    last_error = None
    for attempt in range(MAX_RETRIES + 1):
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=0.2,
        )

        content = response.choices[0].message.content.strip()

        # Strip markdown code fences if present
        if content.startswith("```"):
            lines = content.split("\n")
            if lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            content = "\n".join(lines)

        try:
            proposal = json.loads(content)
        except json.JSONDecodeError as e:
            last_error = "Invalid JSON: {}".format(e)
            if attempt < MAX_RETRIES:
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": "Your response was not valid JSON. Error: {}\n"
                        "Please respond with ONLY valid JSON conforming to the schema.".format(
                            e
                        ),
                    }
                )
                continue
            raise RuntimeError(
                "LLM failed to produce valid JSON after {} retries. Last error: {}".format(
                    MAX_RETRIES, last_error
                )
            )

        try:
            validate(proposal, "proposal")
        except Exception as e:
            last_error = "Schema validation failed: {}".format(e)
            if attempt < MAX_RETRIES:
                messages.append({"role": "assistant", "content": content})
                messages.append(
                    {
                        "role": "user",
                        "content": "Your response failed schema validation: {}\n"
                        "Please fix the issues and respond with valid JSON only.".format(
                            e
                        ),
                    }
                )
                continue
            raise RuntimeError(
                "LLM failed schema validation after {} retries. Last error: {}".format(
                    MAX_RETRIES, last_error
                )
            )

        # Consistency check
        consistency_errors = check_consistency(proposal, baseline)
        consistency_errors.extend(proposal_constraints(proposal, baseline))
        consistency_errors.extend(proposal_claim_errors(proposal, baseline))
        if consistency_errors:
            last_error = "Consistency check failed: {}".format(
                "; ".join(consistency_errors)
            )
            if attempt < MAX_RETRIES:
                messages.append({"role": "assistant", "content": content})
                error_list = "\n".join(consistency_errors)
                messages.append(
                    {
                        "role": "user",
                        "content": "Consistency check failed:\n{}\n"
                        "Please fix and respond with valid JSON only.".format(
                            error_list
                        ),
                    }
                )
                continue
            raise RuntimeError(
                "LLM failed consistency check after {} retries. Last error: {}".format(
                    MAX_RETRIES, last_error
                )
            )

        for slo in proposal["slos"]:
            slo["requires_review"] = True
            slo.setdefault("review_reason", "Proposed target and rationale require human review")
        return proposal

    raise RuntimeError(
        "LLM proposal failed after {} retries. Last error: {}".format(
            MAX_RETRIES, last_error
        )
    )


def main():
    """Read baseline from stdin, write proposal to stdout."""
    baseline = json.load(sys.stdin)
    proposal = propose(baseline)
    sys.stdout.write(serialize(proposal))


if __name__ == "__main__":
    main()
