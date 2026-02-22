#!/usr/bin/env python3
"""
format_pr_comment.py
────────────────────
Reads review_result.json and posts a structured Markdown comment on the
GitHub PR using the REST API.

Env vars:
  GITHUB_TOKEN  – GitHub Actions token with pull-requests: write
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import requests

GITHUB_API = "https://api.github.com"
BOT_HEADER  = "<!-- ai-pr-guard-comment -->"   # used to find & update existing comment


# ── Badge / emoji helpers ────────────────────────────────────────────────────

RISK_EMOJI = {
    "PASS":     "✅",
    "LOW":      "🟡",
    "MEDIUM":   "🟠",
    "HIGH":     "🔴",
    "CRITICAL": "🚨",
    "UNKNOWN":  "⚪",
}

RISK_COLOR = {
    "PASS":     "brightgreen",
    "LOW":      "yellow",
    "MEDIUM":   "orange",
    "HIGH":     "red",
    "CRITICAL": "darkred",
    "UNKNOWN":  "lightgrey",
}

SEVERITY_EMOJI = {
    "CRITICAL": "🚨",
    "HIGH":     "🔴",
    "MEDIUM":   "🟠",
    "LOW":      "🟡",
    "INFO":     "ℹ️",
}


def _badge(label: str, message: str, color: str) -> str:
    label_enc   = label.replace(" ", "_").replace("-", "--")
    message_enc = message.replace(" ", "_").replace("-", "--")
    return f"![{label}](https://img.shields.io/badge/{label_enc}-{message_enc}-{color}?style=flat-square)"


def _score_bar(score: int) -> str:
    filled  = "█" * score
    empty   = "░" * (10 - score)
    return f"`{filled}{empty}` {score}/10"


# ── Section builders ─────────────────────────────────────────────────────────

def _header(r: dict) -> str:
    label  = r.get("risk_label", "UNKNOWN")
    score  = r.get("risk_score", 0)
    emoji  = RISK_EMOJI.get(label, "⚪")
    color  = RISK_COLOR.get(label, "lightgrey")
    badge  = _badge("Risk", f"{emoji} {label}", color)
    bar    = _score_bar(score)

    lines = [
        BOT_HEADER,
        "## 🤖 AI PR Guard – Terraform Review",
        "",
        f"| Risk Level | Score |",
        f"|:----------:|:-----:|",
        f"| {badge} | {bar} |",
        "",
        f"**Summary:** {r.get('summary', '_No summary provided._')}",
        "",
    ]
    approved = r.get("approved", False)
    if approved:
        lines.append("> ✅ **Approved** – No blocking issues detected.")
    elif label in ("CRITICAL", "HIGH"):
        lines.append("> 🚫 **Blocked** – Resolve all `must_fix` issues before merging.")
    else:
        lines.append("> ⚠️ **Review required** – Address warnings before merging.")
    lines.append("")
    return "\n".join(lines)


def _must_fix_section(items: list[dict]) -> str:
    if not items:
        return "### ✅ Must-Fix Issues\n\nNone detected.\n"

    lines = [f"### 🚨 Must-Fix Issues ({len(items)})\n"]
    for i, item in enumerate(items, 1):
        sev   = item.get("severity", "HIGH")
        emoji = SEVERITY_EMOJI.get(sev, "🔴")
        lines += [
            f"<details>",
            f"<summary>{emoji} <strong>[{sev}] {item.get('title', 'Issue')}</strong>"
            f" — `{item.get('resource', 'unknown')}`</summary>",
            "",
            f"**Description:** {item.get('description', '')}",
            "",
            f"**Category:** {item.get('category', 'N/A')}  ",
            f"**CIS Control:** {item.get('cis_control', 'N/A')}",
            "",
            f"**Remediation:** {item.get('remediation', '_See patch snippets below._')}",
            "",
            "</details>",
            "",
        ]
    return "\n".join(lines)


def _warnings_section(items: list[dict]) -> str:
    if not items:
        return "### ✅ Warnings\n\nNone detected.\n"

    lines = [f"### ⚠️ Warnings ({len(items)})\n"]
    for item in items:
        sev   = item.get("severity", "MEDIUM")
        emoji = SEVERITY_EMOJI.get(sev, "🟠")
        lines += [
            f"<details>",
            f"<summary>{emoji} <strong>[{sev}] {item.get('title', 'Warning')}</strong>"
            f" — `{item.get('resource', 'unknown')}`</summary>",
            "",
            f"{item.get('description', '')}",
            "",
            f"**Remediation:** {item.get('remediation', '')}",
            "",
            "</details>",
            "",
        ]
    return "\n".join(lines)


def _cost_flags_section(flags: list[dict]) -> str:
    if not flags:
        return ""
    lines = ["### 💰 Cost Flags\n", "| Resource | SKU | Message |", "|----------|-----|---------|"]
    for f in flags:
        lines.append(
            f"| `{f.get('resource', '')}` | `{f.get('sku', 'N/A')}` | {f.get('message', '')} |"
        )
    return "\n".join(lines) + "\n"


def _compliance_section(notes: list[dict]) -> str:
    if not notes:
        return ""
    lines = [
        "### 📋 Compliance Notes\n",
        "| Framework | Control | Resource | Message |",
        "|-----------|---------|----------|---------|",
    ]
    for n in notes:
        lines.append(
            f"| {n.get('framework', '')} | {n.get('control', '')} "
            f"| `{n.get('resource', '')}` | {n.get('message', '')} |"
        )
    return "\n".join(lines) + "\n"


def _recommendations_section(recs: list[dict]) -> str:
    if not recs:
        return ""
    lines = ["### 💡 Recommendations\n"]
    for rec in recs:
        lines.append(f"- **{rec.get('title', '')}** – {rec.get('description', '')}")
    return "\n".join(lines) + "\n"


def _patches_section(patches: list[dict]) -> str:
    if not patches:
        return ""
    lines = ["### 🔧 Suggested Patch Snippets\n"]
    for p in patches:
        lines += [
            f"<details>",
            f"<summary><strong>{p.get('title', 'Patch')}</strong>"
            f" — `{p.get('resource', '')}`</summary>",
            "",
            f"_{p.get('explanation', '')}_",
            "",
            "```hcl",
            p.get("code", "").strip(),
            "```",
            "",
            "</details>",
            "",
        ]
    return "\n".join(lines)


def _footer() -> str:
    return (
        "\n---\n"
        "<sub>🤖 Powered by [Azure AI Foundry](https://ai.azure.com) Prompt Flow · "
        "Review may contain false positives – use engineering judgement.</sub>\n"
    )


# ── Assemble full comment ────────────────────────────────────────────────────

def build_comment(r: dict) -> str:
    sections = [
        _header(r),
        _must_fix_section(r.get("must_fix", [])),
        _warnings_section(r.get("warnings", [])),
        _cost_flags_section(r.get("cost_flags", [])),
        _compliance_section(r.get("compliance_notes", [])),
        _recommendations_section(r.get("recommendations", [])),
        _patches_section(r.get("patch_snippets", [])),
        _footer(),
    ]
    return "\n".join(s for s in sections if s)


# ── GitHub API helpers ───────────────────────────────────────────────────────

def _gh_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept":        "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _find_existing_comment(repo: str, pr_number: int, token: str) -> int | None:
    url  = f"{GITHUB_API}/repos/{repo}/issues/{pr_number}/comments"
    page = 1
    while True:
        resp = requests.get(
            url,
            headers=_gh_headers(token),
            params={"per_page": 100, "page": page},
            timeout=30,
        )
        resp.raise_for_status()
        comments = resp.json()
        if not comments:
            break
        for c in comments:
            if BOT_HEADER in c.get("body", ""):
                return c["id"]
        page += 1
    return None


def post_comment(repo: str, pr_number: int, body: str, token: str) -> None:
    existing_id = _find_existing_comment(repo, pr_number, token)

    if existing_id:
        url  = f"{GITHUB_API}/repos/{repo}/issues/comments/{existing_id}"
        resp = requests.patch(
            url,
            headers=_gh_headers(token),
            json={"body": body},
            timeout=30,
        )
        resp.raise_for_status()
        print(f"Updated existing PR comment #{existing_id}", flush=True)
    else:
        url  = f"{GITHUB_API}/repos/{repo}/issues/{pr_number}/comments"
        resp = requests.post(
            url,
            headers=_gh_headers(token),
            json={"body": body},
            timeout=30,
        )
        resp.raise_for_status()
        print(f"Posted new PR comment on PR#{pr_number}", flush=True)


# ── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Format and post AI review PR comment")
    parser.add_argument("--review",    required=True, help="Path to review_result.json")
    parser.add_argument("--pr-number", required=True, type=int)
    parser.add_argument("--repo",      required=True, help="owner/repo")
    args = parser.parse_args()

    token = os.getenv("GITHUB_TOKEN", "").strip()
    if not token:
        print("::error::GITHUB_TOKEN is not set – cannot post PR comment.", flush=True)
        sys.exit(1)

    review = json.loads(Path(args.review).read_text(encoding="utf-8"))
    comment_body = build_comment(review)

    print(f"Comment length: {len(comment_body):,} chars", flush=True)

    # GitHub comment limit is 65536 chars – truncate gracefully if needed
    if len(comment_body) > 65000:
        comment_body = comment_body[:64900] + "\n\n_[Comment truncated – see workflow logs for full output]_"

    post_comment(args.repo, args.pr_number, comment_body, token)


if __name__ == "__main__":
    main()
