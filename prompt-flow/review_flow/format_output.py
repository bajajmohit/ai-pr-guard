"""
format_output.py  –  Prompt Flow Python node (Node 5)
──────────────────────────────────────────────────────
Aggregates all upstream LLM node outputs into the canonical review JSON.

Inputs  (all str from Prompt Flow LLM nodes, or object for pr_metadata):
  classification_raw    – output of classify_changes node
  security_raw          – output of security_review node
  cost_compliance_raw   – output of cost_compliance_review node
  patches_raw           – output of generate_patches node
  pr_metadata           – dict passed from flow inputs

Output:
  dict matching the AI PR Guard review schema
"""

from __future__ import annotations

import json
import re
from typing import Any


# ── Utilities ────────────────────────────────────────────────────────────────

def _strip_fences(raw: str) -> str:
    """Remove ```json ... ``` or ``` ... ``` wrappers."""
    if not isinstance(raw, str):
        return "{}"
    raw = raw.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", raw)
    return match.group(1).strip() if match else raw


def _parse(raw: Any) -> dict:
    """Parse a string or dict into a dict, swallowing errors."""
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(_strip_fences(str(raw)))
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}


# ── Risk scoring ─────────────────────────────────────────────────────────────

_SEV_WEIGHT = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "INFO": 0}


def _compute_risk(must_fix: list[dict], warnings: list[dict]) -> tuple[int, str]:
    """
    Score 0-10 and label PASS/LOW/MEDIUM/HIGH/CRITICAL.

    Scoring:
      Each CRITICAL must_fix → +4 pts (capped contribution per item: 4)
      Each HIGH must_fix     → +3 pts
      Each MEDIUM warning    → +1 pt
      Each LOW warning       → +0.5 pt
    Total capped at 10.
    """
    score = 0.0
    for item in must_fix:
        sev = item.get("severity", "HIGH")
        score += _SEV_WEIGHT.get(sev, 3)
    for item in warnings:
        sev = item.get("severity", "MEDIUM")
        score += _SEV_WEIGHT.get(sev, 1) * 0.4

    score = min(round(score), 10)

    if score == 0:
        label = "PASS"
    elif score <= 2:
        label = "LOW"
    elif score <= 4:
        label = "MEDIUM"
    elif score <= 7:
        label = "HIGH"
    else:
        label = "CRITICAL"

    return score, label


def _build_summary(
    classification: dict,
    security: dict,
    cost_compliance: dict,
    score: int,
    label: str,
) -> str:
    types = classification.get("resource_types", [])
    actions = classification.get("change_actions", {})
    creates = len(actions.get("create", []))
    updates = len(actions.get("update", []))
    deletes = len(actions.get("delete", []))

    parts = []
    if types:
        parts.append(f"Changes to: {', '.join(types[:4])}" + (" and more" if len(types) > 4 else ""))
    if creates or updates or deletes:
        summary_parts = []
        if creates:
            summary_parts.append(f"{creates} create")
        if updates:
            summary_parts.append(f"{updates} update")
        if deletes:
            summary_parts.append(f"{deletes} delete")
        parts.append(f"Actions: {', '.join(summary_parts)}")

    must_fix_count = len(security.get("must_fix", []))
    warn_count     = len(security.get("warnings", []))
    cost_count     = len(cost_compliance.get("cost_flags", []))
    tag_count      = len(cost_compliance.get("missing_tags", []))

    if must_fix_count:
        parts.append(f"{must_fix_count} must-fix security issue(s)")
    if warn_count:
        parts.append(f"{warn_count} warning(s)")
    if cost_count:
        parts.append(f"{cost_count} cost flag(s)")
    if tag_count:
        parts.append(f"{tag_count} resource(s) missing required tags")

    base = " | ".join(parts) if parts else "Terraform changes analysed"
    return f"[{label} {score}/10] {base}."


# ── Main entry point (called by Prompt Flow runtime) ─────────────────────────

def format_output(
    classification_raw: Any,
    security_raw: Any,
    cost_compliance_raw: Any,
    patches_raw: Any,
    pr_metadata: Any,
) -> dict:
    classification  = _parse(classification_raw)
    security        = _parse(security_raw)
    cost_compliance = _parse(cost_compliance_raw)
    patches         = _parse(patches_raw)

    must_fix  = security.get("must_fix",  [])
    warnings  = security.get("warnings",  [])

    # Merge missing_tags into warnings list for visibility
    for mt in cost_compliance.get("missing_tags", []):
        resource = mt.get("resource", "unknown")
        missing  = mt.get("missing_tags", [])
        if missing:
            warnings.append(
                {
                    "title":       "Missing required tags",
                    "description": f"Resource `{resource}` is missing tags: {', '.join(missing)}",
                    "resource":    resource,
                    "severity":    "MEDIUM",
                    "category":    "TAG_COMPLIANCE",
                    "cis_control": "N/A",
                    "remediation": f"Add the following tags to the resource: {', '.join(missing)}",
                }
            )

    score, label = _compute_risk(must_fix, warnings)
    approved     = label in ("PASS", "LOW") and len(must_fix) == 0

    summary = _build_summary(classification, security, cost_compliance, score, label)

    return {
        "risk_score":       score,
        "risk_label":       label,
        "summary":          summary,
        "must_fix":         must_fix,
        "warnings":         warnings,
        "cost_flags":       cost_compliance.get("cost_flags",       []),
        "compliance_notes": cost_compliance.get("compliance_notes", []),
        "recommendations":  cost_compliance.get("recommendations",  []),
        "patch_snippets":   patches.get("patch_snippets",           []),
        "approved":         approved,
        "reviewer_notes": (
            f"Checkov: {security.get('checkov_critical_count', 0)} critical, "
            f"{security.get('checkov_high_count', 0)} high findings. "
            f"Estimated cost risk: {cost_compliance.get('estimated_monthly_risk', 'UNKNOWN')}."
        ),
        "classification": {
            "resource_types":           classification.get("resource_types",          []),
            "risk_surface":             classification.get("risk_surface",            []),
            "has_public_endpoints":     classification.get("has_public_endpoints",    False),
            "has_iam_changes":          classification.get("has_iam_changes",         False),
            "has_encryption_changes":   classification.get("has_encryption_changes",  False),
            "has_network_changes":      classification.get("has_network_changes",     False),
        },
    }
