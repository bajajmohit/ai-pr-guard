#!/usr/bin/env python3
"""
call_prompt_flow.py
───────────────────
Assembles the review payload from Terraform artefacts and calls the
Azure AI Foundry Prompt Flow online endpoint.

Env vars (injected by GitHub Actions):
  PROMPT_FLOW_ENDPOINT  – full HTTPS URL of the online endpoint scoring URI
  PROMPT_FLOW_API_KEY   – primary key for the managed online endpoint
  PR_NUMBER             – GitHub PR number
  PR_TITLE              – PR title string
  PR_AUTHOR             – GitHub login of PR author
  REPO_NAME             – owner/repo
  LINT_ISSUES           – raw output from terraform fmt (may be empty)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

# ── Constants ────────────────────────────────────────────────────────────────

MAX_DIFF_CHARS   = 28_000   # truncate large diffs to avoid token overflow
MAX_PLAN_CHARS   = 24_000
MAX_CHECKOV_CHARS = 12_000

RETRY_ATTEMPTS   = 4
RETRY_BASE_DELAY = 5        # seconds; doubled on each retry
REQUEST_TIMEOUT  = 120      # seconds


# ── Helpers ──────────────────────────────────────────────────────────────────

def _truncate(text: str, max_chars: int, label: str = "") -> str:
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars]
    suffix = f"\n\n[{label} truncated at {max_chars} chars]" if label else ""
    return truncated + suffix


def _strip_markdown_fences(raw: str) -> str:
    """Remove ```json ... ``` or ``` ... ``` wrappers that LLMs sometimes add."""
    raw = raw.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", raw)
    if match:
        return match.group(1).strip()
    return raw


def _load_json_file(path: str, max_chars: int, label: str) -> str:
    """Read a JSON file and return it as a truncated string."""
    p = Path(path)
    if not p.exists():
        return "{}"
    raw = p.read_text(encoding="utf-8")
    return _truncate(raw, max_chars, label)


def _load_text_file(path: str, max_chars: int, label: str) -> str:
    p = Path(path)
    if not p.exists():
        return ""
    raw = p.read_text(encoding="utf-8")
    return _truncate(raw, max_chars, label)


# ── Payload assembly ─────────────────────────────────────────────────────────

def build_payload(
    plan_json_path: str,
    diff_path: str,
    checkov_path: str,
) -> dict:
    plan_str    = _load_json_file(plan_json_path, MAX_PLAN_CHARS, "plan.json")
    diff_str    = _load_text_file(diff_path, MAX_DIFF_CHARS, "tf_diff")
    checkov_str = _load_json_file(checkov_path, MAX_CHECKOV_CHARS, "checkov")

    # Parse plan to extract a human-friendly resource change summary
    resource_summary: list[dict] = []
    try:
        plan = json.loads(plan_str)
        for change in plan.get("resource_changes", []):
            resource_summary.append(
                {
                    "address": change.get("address"),
                    "type":    change.get("type"),
                    "actions": change.get("change", {}).get("actions", []),
                }
            )
    except json.JSONDecodeError:
        pass

    return {
        "inputs": {
            "pr_metadata": {
                "pr_number": int(os.getenv("PR_NUMBER", "0")),
                "pr_title":  os.getenv("PR_TITLE", ""),
                "pr_author": os.getenv("PR_AUTHOR", ""),
                "repo_name": os.getenv("REPO_NAME", ""),
            },
            "terraform_diff":      diff_str,
            "terraform_plan_json": plan_str,
            "resource_summary":    resource_summary,
            "checkov_results":     checkov_str,
            "lint_issues":         os.getenv("LINT_ISSUES", ""),
        }
    }


# ── HTTP call with retries ───────────────────────────────────────────────────

def call_endpoint(endpoint: str, api_key: str, payload: dict) -> dict:
    headers = {
        "Content-Type":  "application/json",
        "Authorization": f"Bearer {api_key}",
        "azureml-model-deployment": os.getenv("PROMPT_FLOW_DEPLOYMENT", ""),
    }
    # Remove empty azureml-model-deployment header to avoid 400s
    if not headers["azureml-model-deployment"]:
        del headers["azureml-model-deployment"]

    last_exc: Exception | None = None
    delay = RETRY_BASE_DELAY

    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            print(f"[attempt {attempt}/{RETRY_ATTEMPTS}] POST → {endpoint}", flush=True)
            resp = requests.post(
                endpoint,
                headers=headers,
                json=payload,
                timeout=REQUEST_TIMEOUT,
            )

            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", delay))
                print(f"Rate-limited. Waiting {retry_after}s …", flush=True)
                time.sleep(retry_after)
                continue

            if resp.status_code >= 500:
                print(f"Server error {resp.status_code}. Retrying in {delay}s …", flush=True)
                time.sleep(delay)
                delay *= 2
                continue

            resp.raise_for_status()

            raw = resp.text
            clean = _strip_markdown_fences(raw)
            return json.loads(clean)

        except requests.exceptions.Timeout as exc:
            last_exc = exc
            print(f"Request timed out. Retrying in {delay}s …", flush=True)
            time.sleep(delay)
            delay *= 2

        except requests.exceptions.RequestException as exc:
            last_exc = exc
            print(f"Request error: {exc}. Retrying in {delay}s …", flush=True)
            time.sleep(delay)
            delay *= 2

        except json.JSONDecodeError as exc:
            print(f"Failed to parse response as JSON: {exc}", flush=True)
            print(f"Raw response (first 2000 chars):\n{raw[:2000]}", flush=True)
            raise

    raise RuntimeError(
        f"All {RETRY_ATTEMPTS} attempts failed. Last error: {last_exc}"
    )


# ── Fallback result (if endpoint unavailable in CI) ──────────────────────────

def _fallback_result(reason: str) -> dict:
    return {
        "risk_score":        0,
        "risk_label":        "UNKNOWN",
        "summary":           f"AI review unavailable: {reason}",
        "must_fix":          [],
        "warnings":          [],
        "cost_flags":        [],
        "compliance_notes":  [],
        "recommendations":   [],
        "patch_snippets":    [],
        "approved":          False,
        "reviewer_notes":    reason,
    }


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Call Azure AI Foundry Prompt Flow")
    parser.add_argument("--plan-json", required=True, help="Path to plan.json")
    parser.add_argument("--diff",      required=True, help="Path to tf_diff.txt")
    parser.add_argument("--checkov",   required=True, help="Path to checkov_output.json")
    parser.add_argument("--output",    required=True, help="Path to write review_result.json")
    args = parser.parse_args()

    endpoint = os.getenv("PROMPT_FLOW_ENDPOINT", "").strip()
    api_key  = os.getenv("PROMPT_FLOW_API_KEY",  "").strip()

    if not endpoint or not api_key:
        print(
            "::warning::PROMPT_FLOW_ENDPOINT or PROMPT_FLOW_API_KEY is not set. "
            "Writing fallback result.",
            flush=True,
        )
        result = _fallback_result("Missing endpoint or API key secret")
    else:
        payload = build_payload(args.plan_json, args.diff, args.checkov)

        print(
            f"Payload size: {len(json.dumps(payload)):,} bytes | "
            f"resource_changes: {len(payload['inputs']['resource_summary'])}",
            flush=True,
        )

        try:
            result = call_endpoint(endpoint, api_key, payload)
        except Exception as exc:
            print(f"::warning::Prompt Flow call failed: {exc}", flush=True)
            result = _fallback_result(str(exc))

    # Normalise – ensure all expected keys exist
    defaults = {
        "risk_score":       0,
        "risk_label":       "UNKNOWN",
        "summary":          "",
        "must_fix":         [],
        "warnings":         [],
        "cost_flags":       [],
        "compliance_notes": [],
        "recommendations":  [],
        "patch_snippets":   [],
        "approved":         False,
        "reviewer_notes":   "",
    }
    for k, v in defaults.items():
        result.setdefault(k, v)

    output_path = Path(args.output)
    output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(
        f"Review written → {output_path}  "
        f"[{result['risk_label']} | score={result['risk_score']}]",
        flush=True,
    )


if __name__ == "__main__":
    main()
