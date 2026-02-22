#!/usr/bin/env python3
"""
test_local.py
─────────────
Run the AI PR Guard review locally without GitHub Actions.

Modes:
  --mode mock    Use a hard-coded mock response (no Azure needed)
  --mode live    Call real Azure AI Foundry endpoint (needs env vars)
  --mode flow    Run Prompt Flow locally via `pf run` (needs pf CLI)

Usage:
  # Mock mode (no credentials needed):
  python scripts/test_local.py --mode mock

  # Live endpoint:
  PROMPT_FLOW_ENDPOINT=https://... PROMPT_FLOW_API_KEY=... \\
    python scripts/test_local.py --mode live

  # Local Prompt Flow execution:
  python scripts/test_local.py --mode flow
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# Add .github/scripts to path so we can import the helper modules
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / ".github" / "scripts"))

from call_prompt_flow import build_payload, call_endpoint, _fallback_result  # noqa: E402
from format_pr_comment import build_comment  # noqa: E402

# ── Sample artefact paths ─────────────────────────────────────────────────────

SAMPLE_TF_DIR = REPO_ROOT / "terraform-example"

SAMPLE_ENV = {
    "PR_NUMBER":  "42",
    "PR_TITLE":   "[TEST] Add storage account with public blobs",
    "PR_AUTHOR":  "local-tester",
    "REPO_NAME":  "org/ai-pr-guard",
    "LINT_ISSUES": "main.tf: needs formatting on line 34",
}


# ── Mock response ─────────────────────────────────────────────────────────────

MOCK_REVIEW = {
    "risk_score": 8,
    "risk_label": "HIGH",
    "summary": (
        "[HIGH 8/10] Changes to: azurerm_storage_account, azurerm_network_security_group, "
        "azurerm_key_vault, azurerm_mssql_server | Actions: 6 create | "
        "4 must-fix security issue(s) | 2 warning(s) | 1 cost flag(s)"
    ),
    "must_fix": [
        {
            "title": "NSG allows inbound SSH from any source",
            "description": (
                "The NSG rule 'allow-ssh' uses source_address_prefix = '*', allowing "
                "SSH (port 22) connections from the entire internet. This is a critical "
                "exposure that should be locked down to specific IP ranges or Azure Bastion."
            ),
            "resource": "azurerm_network_security_group.app",
            "severity": "CRITICAL",
            "category": "NSG_WILDCARD",
            "cis_control": "CIS-6.2",
            "remediation": (
                "Replace source_address_prefix = '*' with the specific CIDR of your "
                "admin VPN or use Azure Bastion and remove direct SSH exposure entirely."
            ),
        },
        {
            "title": "Storage account allows blob public access",
            "description": (
                "allow_nested_items_to_be_public = true enables anonymous public read "
                "access to blob containers. This can lead to data exfiltration if any "
                "container is accidentally set to public."
            ),
            "resource": "azurerm_storage_account.main",
            "severity": "HIGH",
            "category": "STORAGE_INSECURE",
            "cis_control": "CIS-3.5",
            "remediation": "Set allow_nested_items_to_be_public = false",
        },
        {
            "title": "Storage account uses TLS 1.0",
            "description": "min_tls_version = 'TLS1_0' allows obsolete, insecure TLS versions.",
            "resource": "azurerm_storage_account.main",
            "severity": "HIGH",
            "category": "TLS_OUTDATED",
            "cis_control": "CIS-3.15",
            "remediation": "Set min_tls_version = 'TLS1_2'",
        },
        {
            "title": "SQL Server firewall open to entire internet",
            "description": (
                "azurerm_mssql_firewall_rule.allow_all exposes the SQL Server to "
                "0.0.0.0-255.255.255.255 — the entire public internet."
            ),
            "resource": "azurerm_mssql_firewall_rule.allow_all",
            "severity": "CRITICAL",
            "category": "SQL_OPEN_FIREWALL",
            "cis_control": "CIS-4.1.2",
            "remediation": (
                "Remove azurerm_mssql_firewall_rule.allow_all entirely and use "
                "Private Endpoint + VNet integration instead."
            ),
        },
    ],
    "warnings": [
        {
            "title": "Key Vault purge protection disabled",
            "description": "purge_protection_enabled = false allows permanent deletion of KV secrets.",
            "resource": "azurerm_key_vault.main",
            "severity": "MEDIUM",
            "category": "KEYVAULT_MISCONFIG",
            "cis_control": "CIS-8.5",
            "remediation": "Set purge_protection_enabled = true",
        },
        {
            "title": "Key Vault network ACL default action is Allow",
            "description": "network_acls.default_action = 'Allow' bypasses VNet restrictions.",
            "resource": "azurerm_key_vault.main",
            "severity": "MEDIUM",
            "category": "KEYVAULT_MISCONFIG",
            "cis_control": "CIS-8.7",
            "remediation": "Set default_action = 'Deny' and whitelist specific subnets/IPs.",
        },
    ],
    "cost_flags": [
        {
            "resource": "azurerm_storage_account.main",
            "sku": "Standard_LRS",
            "message": (
                "LRS provides no zone redundancy. Consider ZRS (Standard_ZRS) for "
                "production workloads. Cost delta: ~20% higher but protects against "
                "zone-level failures."
            ),
        }
    ],
    "compliance_notes": [
        {
            "framework": "CIS",
            "control": "CIS-3.1",
            "resource": "azurerm_storage_account.main",
            "message": "Secure transfer (HTTPS only) should be enforced — add enable_https_traffic_only = true",
        },
        {
            "framework": "ASB",
            "control": "NS-2",
            "resource": "azurerm_mssql_server.main",
            "message": "SQL Server should use Private Endpoint; public network access should be disabled.",
        },
    ],
    "recommendations": [
        {
            "title": "Use Azure Bastion instead of SSH NSG rules",
            "description": (
                "Deploy azurerm_bastion_host to provide secure RDP/SSH without "
                "opening any inbound ports on NSGs."
            ),
        },
        {
            "title": "Enable SQL Private Endpoint",
            "description": (
                "Add azurerm_private_endpoint for the SQL Server and set "
                "public_network_access_enabled = false on azurerm_mssql_server."
            ),
        },
    ],
    "patch_snippets": [
        {
            "title": "Fix NSG SSH rule – restrict to specific CIDR",
            "resource": "azurerm_network_security_group.app",
            "explanation": (
                "Replaces the wildcard source with a specific admin CIDR variable "
                "and changes the rule to DENY by default, ALLOW from known IPs only."
            ),
            "code": '''\
resource "azurerm_network_security_group" "app" {
  name                = "${var.prefix}-app-nsg"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name

  # REMOVED: open SSH rule
  # Add a Bastion subnet instead – see azurerm_bastion_host

  security_rule {
    name                       = "allow-https-inbound"
    priority                   = 200
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    destination_port_range     = "443"
    source_address_prefix      = "Internet"
    destination_address_prefix = "VirtualNetwork"
  }

  tags = var.common_tags
}''',
        },
        {
            "title": "Fix Storage Account – disable public access, enforce TLS 1.2",
            "resource": "azurerm_storage_account.main",
            "explanation": "Disables blob public access and enforces minimum TLS 1.2.",
            "code": '''\
resource "azurerm_storage_account" "main" {
  name                     = "${var.prefix}${var.environment}sa001"
  resource_group_name      = azurerm_resource_group.main.name
  location                 = azurerm_resource_group.main.location
  account_tier             = "Standard"
  account_replication_type = "ZRS"  # upgraded from LRS for zone resilience

  # Security: disable public blob access
  allow_nested_items_to_be_public = false

  # Security: enforce TLS 1.2+
  min_tls_version = "TLS1_2"

  # Security: enable infrastructure encryption (double encryption at rest)
  infrastructure_encryption_enabled = true

  # Security: HTTPS only
  enable_https_traffic_only = true

  blob_properties {
    delete_retention_policy {
      days = 7
    }
    versioning_enabled = true
  }

  tags = var.common_tags
}''',
        },
    ],
    "approved": False,
    "reviewer_notes": "Checkov: 2 critical, 3 high findings. Estimated cost risk: LOW.",
    "classification": {
        "resource_types": [
            "azurerm_storage_account",
            "azurerm_network_security_group",
            "azurerm_key_vault",
            "azurerm_mssql_server",
        ],
        "risk_surface": ["network", "storage", "database", "keyvault"],
        "has_public_endpoints": True,
        "has_iam_changes": False,
        "has_encryption_changes": True,
        "has_network_changes": True,
    },
}


# ── Local Prompt Flow execution ───────────────────────────────────────────────

def _generate_sample_diff() -> str:
    """Generate a minimal diff from the example Terraform files."""
    tf_files = list(SAMPLE_TF_DIR.glob("*.tf"))
    if not tf_files:
        return "# No .tf files found in terraform-example/"
    lines = []
    for tf in tf_files:
        content = tf.read_text(encoding="utf-8")
        lines.append(f"diff --git a/{tf.name} b/{tf.name}")
        lines.append(f"--- a/{tf.name}")
        lines.append(f"+++ b/{tf.name}")
        for line in content.splitlines():
            lines.append(f"+{line}")
    return "\n".join(lines)


def _generate_sample_plan() -> dict:
    return {
        "format_version": "1.2",
        "resource_changes": [
            {"address": "azurerm_resource_group.main",          "type": "azurerm_resource_group",          "change": {"actions": ["create"]}},
            {"address": "azurerm_network_security_group.app",   "type": "azurerm_network_security_group",  "change": {"actions": ["create"]}},
            {"address": "azurerm_storage_account.main",         "type": "azurerm_storage_account",         "change": {"actions": ["create"]}},
            {"address": "azurerm_key_vault.main",               "type": "azurerm_key_vault",               "change": {"actions": ["create"]}},
            {"address": "azurerm_mssql_server.main",            "type": "azurerm_mssql_server",            "change": {"actions": ["create"]}},
            {"address": "azurerm_mssql_firewall_rule.allow_all","type": "azurerm_mssql_firewall_rule",     "change": {"actions": ["create"]}},
        ],
    }


def run_mock(output_dir: Path) -> dict:
    print("[mock] Using built-in mock review result …")
    return MOCK_REVIEW


def run_live(output_dir: Path) -> dict:
    endpoint = os.getenv("PROMPT_FLOW_ENDPOINT", "").strip()
    api_key  = os.getenv("PROMPT_FLOW_API_KEY",  "").strip()

    if not endpoint or not api_key:
        print("[live] ERROR: Set PROMPT_FLOW_ENDPOINT and PROMPT_FLOW_API_KEY env vars.")
        sys.exit(1)

    # Write sample artefacts
    diff_path    = output_dir / "tf_diff.txt"
    plan_path    = output_dir / "plan.json"
    checkov_path = output_dir / "checkov.json"

    diff_path.write_text(_generate_sample_diff(), encoding="utf-8")
    plan_path.write_text(json.dumps(_generate_sample_plan(), indent=2), encoding="utf-8")
    checkov_path.write_text("{}", encoding="utf-8")

    # Set env for build_payload
    for k, v in SAMPLE_ENV.items():
        os.environ.setdefault(k, v)

    payload = build_payload(str(plan_path), str(diff_path), str(checkov_path))
    print(f"[live] Payload size: {len(json.dumps(payload)):,} bytes")
    print(f"[live] Calling endpoint: {endpoint[:60]}…")

    return call_endpoint(endpoint, api_key, payload)


def run_flow(output_dir: Path) -> dict:
    flow_dir = REPO_ROOT / "prompt-flow" / "review_flow"
    if not flow_dir.exists():
        print(f"[flow] ERROR: Flow directory not found: {flow_dir}")
        sys.exit(1)

    diff_str = _generate_sample_diff()[:8000]
    plan_obj = _generate_sample_plan()

    input_data = {
        "pr_metadata": {
            "pr_number": 42,
            "pr_title":  SAMPLE_ENV["PR_TITLE"],
            "pr_author": SAMPLE_ENV["PR_AUTHOR"],
            "repo_name": SAMPLE_ENV["REPO_NAME"],
        },
        "terraform_diff":      diff_str,
        "terraform_plan_json": json.dumps(plan_obj),
        "resource_summary":    plan_obj["resource_changes"],
        "checkov_results":     "{}",
        "lint_issues":         SAMPLE_ENV["LINT_ISSUES"],
    }

    input_file = output_dir / "pf_inputs.json"
    input_file.write_text(json.dumps(input_data, indent=2), encoding="utf-8")

    cmd = [
        "pf", "flow", "test",
        "--flow", str(flow_dir),
        "--inputs", str(input_file),
    ]
    print(f"[flow] Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)

    print(result.stdout)
    if result.returncode != 0:
        print(f"[flow] STDERR:\n{result.stderr}")
        sys.exit(result.returncode)

    # pf test writes output to a file – parse it
    output_file = flow_dir / ".promptflow" / "flow.output.json"
    if output_file.exists():
        return json.loads(output_file.read_text(encoding="utf-8"))

    # Fall back: try to parse stdout
    try:
        return json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        print("[flow] Could not parse pf output – returning raw stdout as string")
        return {"summary": result.stdout, "risk_label": "UNKNOWN", "risk_score": 0}


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(description="Local test runner for AI PR Guard")
    parser.add_argument(
        "--mode",
        choices=["mock", "live", "flow"],
        default="mock",
        help="Test mode: mock (no Azure), live (real endpoint), flow (local pf CLI)",
    )
    parser.add_argument(
        "--output",
        default="review_result_local.json",
        help="Path to write the review result JSON",
    )
    parser.add_argument(
        "--show-comment",
        action="store_true",
        help="Print the formatted PR comment to stdout",
    )
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)

        if args.mode == "mock":
            result = run_mock(tmp)
        elif args.mode == "live":
            result = run_live(tmp)
        else:
            result = run_flow(tmp)

    output_path = Path(args.output)
    output_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

    print(f"\n{'─'*60}")
    print(f"Risk: {result.get('risk_label', '?')}  Score: {result.get('risk_score', '?')}/10")
    print(f"Summary: {result.get('summary', '')[:120]}")
    print(f"Must-fix: {len(result.get('must_fix', []))}  "
          f"Warnings: {len(result.get('warnings', []))}  "
          f"Cost flags: {len(result.get('cost_flags', []))}")
    print(f"Review written → {output_path}")
    print(f"{'─'*60}\n")

    if args.show_comment:
        print("━" * 70)
        print("PR COMMENT PREVIEW")
        print("━" * 70)
        print(build_comment(result))

    # Exit non-zero if CRITICAL to mirror CI gate behaviour
    if result.get("risk_label") == "CRITICAL":
        sys.exit(1)


if __name__ == "__main__":
    main()
