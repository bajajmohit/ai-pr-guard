# AI PR Guard

Automated Terraform pull request reviews powered by **Azure AI Foundry Prompt Flow** and **GitHub Actions**.

Every PR touching `.tf` files gets:
- Security vulnerability scan (NSGs, Key Vault, SQL, storage, TLS, hardcoded secrets)
- Cost flags and tag compliance check (CIS Azure, ASB, MCSB)
- Copy-paste HCL remediation patches
- Structured risk score (0–10) with a PASS / LOW / MEDIUM / HIGH / CRITICAL label
- CI gate that blocks merges on CRITICAL risk

---

## Architecture

```
Pull Request (.tf change)
         │
         ▼
┌─────────────────────────────────────────────────────────────┐
│  GitHub Actions  (ai-pr-guard.yml)                          │
│                                                             │
│  Job 1: terraform-analysis                                  │
│    terraform fmt / validate / plan -out=tfplan              │
│    terraform show -json tfplan > plan.json                  │
│    checkov -d . --output json                               │
│    git diff (*.tf)                                          │
│                                                             │
│  Job 2: ai-review                                           │
│    call_prompt_flow.py  ──────────────────────────────────┐ │
│    format_pr_comment.py  (posts comment, sets risk gate)  │ │
└───────────────────────────────────────────────────────────┼─┘
                                                            │
                          ┌─────────────────────────────────▼──┐
                          │  Azure AI Foundry Prompt Flow       │
                          │                                     │
                          │  Node 1: classify_changes  (LLM)   │
                          │  Node 2: security_review   (LLM)   │
                          │  Node 3: cost_compliance   (LLM)   │
                          │  Node 4: generate_patches  (LLM)   │
                          │  Node 5: format_output     (Python)│
                          └─────────────────────────────────────┘
```

---

## Project Structure

```
ai-pr-guard/
├── .github/
│   ├── workflows/
│   │   └── ai-pr-guard.yml            # Main CI workflow
│   └── scripts/
│       ├── call_prompt_flow.py        # Calls Foundry endpoint, handles retries
│       └── format_pr_comment.py       # Renders JSON → GitHub PR comment
├── prompt-flow/review_flow/
│   ├── flow.dag.yaml                  # Prompt Flow DAG definition
│   ├── classify_changes.jinja2        # Node 1 – resource & risk classification
│   ├── security_review.jinja2         # Node 2 – security vulnerability scan
│   ├── cost_compliance_review.jinja2  # Node 3 – cost flags + CIS/ASB mapping
│   ├── generate_patches.jinja2        # Node 4 – HCL remediation snippets
│   ├── format_output.py               # Node 5 – aggregation + risk scoring
│   └── requirements.txt
├── terraform-example/
│   ├── main.tf                        # Example with intentional misconfigs
│   ├── variables.tf
│   └── terraform.tfvars.example
├── scripts/
│   ├── deploy_foundry.sh              # One-shot Azure AI Foundry provisioning
│   └── test_local.py                  # Local test runner (mock / live / pf CLI)
└── README.md
```

---

## Quick Start

### 1. Deploy Azure AI Foundry

```bash
# Install az CLI ml extension
az extension add --name ml

# Login
az login
az account set --subscription "<YOUR_SUBSCRIPTION_ID>"

# Run the deployment script (~10 minutes)
chmod +x scripts/deploy_foundry.sh
./scripts/deploy_foundry.sh \
  --subscription "<YOUR_SUBSCRIPTION_ID>" \
  --location uksouth \
  --prefix myprg \
  --environment dev
```

The script outputs the exact secrets to add to GitHub.

### 2. Add GitHub Secrets

In your repository: **Settings → Secrets and variables → Actions**

| Secret | Value |
|--------|-------|
| `PROMPT_FLOW_ENDPOINT` | Scoring URI from deploy script output |
| `PROMPT_FLOW_API_KEY` | Primary key from deploy script output |
| `PROMPT_FLOW_DEPLOYMENT` | Deployment name (e.g. `myprg-dev-pf-dep`) |
| `ARM_SUBSCRIPTION_ID` | Azure subscription ID |
| `ARM_TENANT_ID` | Azure tenant ID |
| `ARM_CLIENT_ID` | Service principal app ID |
| `ARM_CLIENT_SECRET` | Service principal secret |

### 3. Open a Pull Request

Create a branch, edit any `.tf` file, and open a PR. The workflow triggers automatically.

---

## Review JSON Schema

```jsonc
{
  "risk_score": 0,            // Integer 0-10
  "risk_label": "PASS",       // PASS | LOW | MEDIUM | HIGH | CRITICAL
  "summary": "string",
  "approved": false,
  "reviewer_notes": "string",

  "must_fix": [{
    "title": "string",
    "description": "string",
    "resource": "azurerm_type.name",
    "severity": "CRITICAL | HIGH",
    "category": "NSG_WILDCARD | ...",
    "cis_control": "CIS-6.2",
    "remediation": "string"
  }],

  "warnings": [{ /* same shape as must_fix */ }],

  "cost_flags": [{
    "resource": "string",
    "sku": "string",
    "message": "string"
  }],

  "compliance_notes": [{
    "framework": "CIS | ASB | MCSB",
    "control": "string",
    "resource": "string",
    "message": "string"
  }],

  "recommendations": [{
    "title": "string",
    "description": "string"
  }],

  "patch_snippets": [{
    "title": "string",
    "resource": "string",
    "explanation": "string",
    "code": "HCL string"
  }],

  "classification": {
    "resource_types": ["azurerm_storage_account"],
    "risk_surface": ["network", "storage"],
    "has_public_endpoints": true,
    "has_iam_changes": false,
    "has_encryption_changes": true,
    "has_network_changes": true
  }
}
```

---

## Risk Gate

| Label | Score | Behaviour |
|-------|-------|-----------|
| PASS | 0 | Approved, no blocking issues |
| LOW | 1-2 | Approved with suggestions |
| MEDIUM | 3-4 | Review required |
| HIGH | 5-7 | Review required, warnings posted |
| CRITICAL | 8-10 | CI fails – must fix before merging |

---

## Local Testing

```bash
pip install requests

# Mock mode — no Azure credentials needed
python scripts/test_local.py --mode mock --show-comment

# Live endpoint
export PROMPT_FLOW_ENDPOINT="https://..."
export PROMPT_FLOW_API_KEY="..."
python scripts/test_local.py --mode live --show-comment

# Local Prompt Flow execution (requires pf CLI)
pip install promptflow
python scripts/test_local.py --mode flow
```

---

## Prompt Flow Nodes

| Node | Type | Purpose |
|------|------|---------|
| `classify_changes` | LLM (GPT-4o) | Identifies resource types, actions, risk surfaces |
| `security_review` | LLM (GPT-4o) | Finds must-fix issues: public endpoints, NSG wildcards, Key Vault misconfig, TLS, SQL firewall, hardcoded secrets |
| `cost_compliance_review` | LLM (GPT-4o) | Cost flags, missing tags, CIS/ASB/MCSB control mapping |
| `generate_patches` | LLM (GPT-4o) | Produces copy-paste HCL remediation snippets |
| `format_output` | Python | Aggregates all nodes, computes risk score, returns canonical JSON |

---

## Security Categories Detected

| Code | Description |
|------|-------------|
| `PUBLIC_ENDPOINT` | Resources exposed to the internet |
| `NSG_WILDCARD` | NSG rules with `*` source/destination |
| `KEYVAULT_MISCONFIG` | Missing soft-delete, purge protection, RBAC |
| `TLS_OUTDATED` | TLS version below 1.2 |
| `SQL_OPEN_FIREWALL` | `0.0.0.0/0` or `255.255.255.255` SQL firewall |
| `STORAGE_INSECURE` | Public blob access, HTTP-only, no infra encryption |
| `IDENTITY_RISK` | Over-privileged service principals |
| `SECRET_HARDCODED` | Passwords/keys in plaintext |
| `MISSING_DIAG_LOGS` | Critical resources without diagnostic settings |

---

## Customisation

### Change the risk gate threshold

Edit the `Enforce risk gate` step in `.github/workflows/ai-pr-guard.yml`:

```python
# Default: block on CRITICAL only
if label in ("CRITICAL",):
    sys.exit(1)

# Stricter: also block on HIGH
if label in ("CRITICAL", "HIGH"):
    sys.exit(1)
```

### Add custom security rules

Extend the system prompt in `prompt-flow/review_flow/security_review.jinja2` with additional vulnerability categories.

### Change the LLM model

Update `deployment_name` in `flow.dag.yaml` for any node. The connection must have access to that deployment.

---

## Prerequisites

| Tool | Version | Purpose |
|------|---------|---------|
| Terraform | >= 1.8 | Plan + validate |
| Checkov | >= 3.2 | Static analysis |
| Python | >= 3.11 | Scripts |
| az CLI | >= 2.61 | Foundry provisioning |
| pf CLI | >= 1.14 | Local flow testing |

---

## Limitations

- Prompt Flow LLM responses may produce false positives — always apply engineering judgement
- Large diffs (>28 KB) are truncated before being sent to the model
- Terraform plan requires valid provider credentials; the plan step soft-fails if credentials are absent
- Cost estimates are qualitative (LOW / MEDIUM / HIGH), not numerical

---

## Licence

MIT