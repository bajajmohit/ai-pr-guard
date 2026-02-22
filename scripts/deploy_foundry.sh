#!/usr/bin/env bash
# =============================================================================
# deploy_foundry.sh
# =============================================================================
# Creates the full Azure AI Foundry stack required by AI PR Guard:
#   1. Resource Group
#   2. Azure OpenAI (with GPT-4o deployment)
#   3. AI Hub
#   4. AI Project
#   5. OpenAI connection inside the project
#   6. Prompt Flow online endpoint + deployment
#
# At the end, prints the GitHub Secrets you need to configure.
#
# Prerequisites:
#   az cli >= 2.61  (az extension add -n ml)
#   jq
#   Logged in:  az login && az account set -s <subscription-id>
#
# Usage:
#   chmod +x deploy_foundry.sh
#   ./deploy_foundry.sh [options]
#
# Options (all have defaults):
#   --subscription    Azure subscription ID
#   --location        Azure region            (default: uksouth)
#   --prefix          Resource name prefix    (default: aiprg)
#   --environment     dev | staging | prod    (default: dev)
#   --openai-sku      Azure OpenAI SKU        (default: S0)
#   --model-capacity  PTUs / TPM capacity     (default: 80)
# =============================================================================

set -euo pipefail

# ── Defaults ─────────────────────────────────────────────────────────────────

SUBSCRIPTION="${AZURE_SUBSCRIPTION_ID:-}"
LOCATION="uksouth"
PREFIX="aiprg"
ENVIRONMENT="dev"
OPENAI_SKU="S0"
MODEL_CAPACITY=80

# ── Parse arguments ───────────────────────────────────────────────────────────

while [[ $# -gt 0 ]]; do
  case "$1" in
    --subscription)    SUBSCRIPTION="$2";    shift 2 ;;
    --location)        LOCATION="$2";        shift 2 ;;
    --prefix)          PREFIX="$2";          shift 2 ;;
    --environment)     ENVIRONMENT="$2";     shift 2 ;;
    --openai-sku)      OPENAI_SKU="$2";      shift 2 ;;
    --model-capacity)  MODEL_CAPACITY="$2";  shift 2 ;;
    *) echo "Unknown argument: $1"; exit 1 ;;
  esac
done

# ── Derived names ─────────────────────────────────────────────────────────────

RG_NAME="${PREFIX}-${ENVIRONMENT}-rg"
OPENAI_NAME="${PREFIX}-${ENVIRONMENT}-oai"
HUB_NAME="${PREFIX}-${ENVIRONMENT}-hub"
PROJECT_NAME="${PREFIX}-${ENVIRONMENT}-project"
CONNECTION_NAME="azure-openai-connection"
ENDPOINT_NAME="${PREFIX}-${ENVIRONMENT}-pf-ep"
DEPLOYMENT_NAME="${PREFIX}-${ENVIRONMENT}-pf-dep"
STORAGE_NAME="${PREFIX}${ENVIRONMENT}tfstate001"   # for hub backing store

# ── Colours ───────────────────────────────────────────────────────────────────

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info()    { echo -e "${CYAN}[INFO]${NC}  $*"; }
success() { echo -e "${GREEN}[OK]${NC}    $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error()   { echo -e "${RED}[ERROR]${NC} $*" >&2; exit 1; }
step()    { echo -e "\n${BOLD}══ $* ══${NC}"; }

# ── Preflight checks ──────────────────────────────────────────────────────────

step "Preflight"

command -v az  >/dev/null 2>&1 || error "az CLI not found. Install from https://learn.microsoft.com/cli/azure/install-azure-cli"
command -v jq  >/dev/null 2>&1 || error "jq not found. Install with: sudo apt-get install jq"

AZ_VERSION=$(az version --output json | jq -r '."azure-cli"')
info "az CLI version: ${AZ_VERSION}"

if [[ -z "$SUBSCRIPTION" ]]; then
  SUBSCRIPTION=$(az account show --query id -o tsv 2>/dev/null) \
    || error "No active subscription. Run: az login && az account set -s <id>"
fi

az account set --subscription "$SUBSCRIPTION"
TENANT_ID=$(az account show --query tenantId -o tsv)
success "Using subscription: ${SUBSCRIPTION} | tenant: ${TENANT_ID}"

# ── 1. Resource Group ─────────────────────────────────────────────────────────

step "1/6 – Resource Group"

if az group show --name "$RG_NAME" &>/dev/null; then
  warn "Resource group '${RG_NAME}' already exists – skipping creation"
else
  az group create \
    --name "$RG_NAME" \
    --location "$LOCATION" \
    --tags environment="$ENVIRONMENT" managed_by=deploy_foundry.sh
  success "Created: ${RG_NAME}"
fi

# ── 2. Azure OpenAI ───────────────────────────────────────────────────────────

step "2/6 – Azure OpenAI"

if az cognitiveservices account show --name "$OPENAI_NAME" --resource-group "$RG_NAME" &>/dev/null; then
  warn "Azure OpenAI '${OPENAI_NAME}' already exists – skipping creation"
else
  az cognitiveservices account create \
    --name "$OPENAI_NAME" \
    --resource-group "$RG_NAME" \
    --location "$LOCATION" \
    --kind "OpenAI" \
    --sku "$OPENAI_SKU" \
    --custom-domain "$OPENAI_NAME" \
    --tags environment="$ENVIRONMENT" managed_by=deploy_foundry.sh
  success "Created Azure OpenAI: ${OPENAI_NAME}"
fi

info "Deploying GPT-4o model …"
az cognitiveservices account deployment create \
  --name "$OPENAI_NAME" \
  --resource-group "$RG_NAME" \
  --deployment-name "gpt-4o" \
  --model-name "gpt-4o" \
  --model-version "2024-11-20" \
  --model-format "OpenAI" \
  --sku-capacity "$MODEL_CAPACITY" \
  --sku-name "GlobalStandard" 2>/dev/null \
  || warn "GPT-4o deployment may already exist – continuing"

OPENAI_ENDPOINT=$(az cognitiveservices account show \
  --name "$OPENAI_NAME" \
  --resource-group "$RG_NAME" \
  --query properties.endpoint -o tsv)

OPENAI_KEY=$(az cognitiveservices account keys list \
  --name "$OPENAI_NAME" \
  --resource-group "$RG_NAME" \
  --query key1 -o tsv)

success "OpenAI endpoint: ${OPENAI_ENDPOINT}"

# ── 3. AI Hub ─────────────────────────────────────────────────────────────────

step "3/6 – Azure AI Hub"

# Ensure ml extension
az extension add --name ml --only-show-errors 2>/dev/null || true
az extension update --name ml --only-show-errors 2>/dev/null || true

# Hub needs a storage account
if ! az storage account show --name "$STORAGE_NAME" --resource-group "$RG_NAME" &>/dev/null; then
  info "Creating backing storage account for hub …"
  az storage account create \
    --name "$STORAGE_NAME" \
    --resource-group "$RG_NAME" \
    --location "$LOCATION" \
    --sku Standard_LRS \
    --kind StorageV2 \
    --allow-blob-public-access false \
    --min-tls-version TLS1_2 \
    --tags environment="$ENVIRONMENT" managed_by=deploy_foundry.sh
fi

STORAGE_ID=$(az storage account show \
  --name "$STORAGE_NAME" \
  --resource-group "$RG_NAME" \
  --query id -o tsv)

if az ml workspace show --name "$HUB_NAME" --resource-group "$RG_NAME" &>/dev/null; then
  warn "AI Hub '${HUB_NAME}' already exists – skipping"
else
  az ml workspace create \
    --name "$HUB_NAME" \
    --resource-group "$RG_NAME" \
    --location "$LOCATION" \
    --kind "hub" \
    --storage-account "$STORAGE_ID" \
    --tags environment="$ENVIRONMENT" managed_by=deploy_foundry.sh
  success "Created AI Hub: ${HUB_NAME}"
fi

# ── 4. AI Project ─────────────────────────────────────────────────────────────

step "4/6 – Azure AI Project"

if az ml workspace show --name "$PROJECT_NAME" --resource-group "$RG_NAME" &>/dev/null; then
  warn "AI Project '${PROJECT_NAME}' already exists – skipping"
else
  az ml workspace create \
    --name "$PROJECT_NAME" \
    --resource-group "$RG_NAME" \
    --location "$LOCATION" \
    --kind "project" \
    --hub-id "$(az ml workspace show --name "$HUB_NAME" --resource-group "$RG_NAME" --query id -o tsv)" \
    --tags environment="$ENVIRONMENT" managed_by=deploy_foundry.sh
  success "Created AI Project: ${PROJECT_NAME}"
fi

# ── 5. OpenAI Connection ──────────────────────────────────────────────────────

step "5/6 – OpenAI Connection"

cat > /tmp/oai_connection.yaml <<YAML
name: ${CONNECTION_NAME}
type: azure_open_ai
endpoint: ${OPENAI_ENDPOINT}
api_key: ${OPENAI_KEY}
api_type: azure
api_version: "2024-08-01-preview"
YAML

az ml connection create \
  --file /tmp/oai_connection.yaml \
  --resource-group "$RG_NAME" \
  --workspace-name "$PROJECT_NAME" 2>/dev/null \
  || warn "Connection may already exist – continuing"

rm -f /tmp/oai_connection.yaml
success "OpenAI connection '${CONNECTION_NAME}' configured in project"

# ── 6. Online Endpoint + Deployment ──────────────────────────────────────────

step "6/6 – Prompt Flow Online Endpoint"

# Create endpoint
if az ml online-endpoint show \
  --name "$ENDPOINT_NAME" \
  --resource-group "$RG_NAME" \
  --workspace-name "$PROJECT_NAME" &>/dev/null; then
  warn "Endpoint '${ENDPOINT_NAME}' already exists – skipping creation"
else
  az ml online-endpoint create \
    --name "$ENDPOINT_NAME" \
    --resource-group "$RG_NAME" \
    --workspace-name "$PROJECT_NAME" \
    --auth-mode key
  success "Created endpoint: ${ENDPOINT_NAME}"
fi

# Create deployment (points at the prompt flow in the repo)
cat > /tmp/pf_deployment.yaml <<YAML
name: ${DEPLOYMENT_NAME}
endpoint_name: ${ENDPOINT_NAME}
flow:
  path: ../prompt-flow/review_flow
environment:
  image: mcr.microsoft.com/azureml/promptflow/promptflow-runtime:latest
  inference_config:
    liveness_route:
      path: /health
      port: 8080
    readiness_route:
      path: /health
      port: 8080
    scoring_route:
      path: /score
      port: 8080
instance_type: Standard_DS3_v2
instance_count: 1
YAML

az ml online-deployment create \
  --file /tmp/pf_deployment.yaml \
  --resource-group "$RG_NAME" \
  --workspace-name "$PROJECT_NAME" \
  --all-traffic 2>/dev/null \
  || warn "Deployment may already exist or need manual flow upload – see README"

rm -f /tmp/pf_deployment.yaml

# Retrieve scoring URI and key
SCORING_URI=$(az ml online-endpoint show \
  --name "$ENDPOINT_NAME" \
  --resource-group "$RG_NAME" \
  --workspace-name "$PROJECT_NAME" \
  --query scoring_uri -o tsv 2>/dev/null || echo "PENDING")

ENDPOINT_KEY=$(az ml online-endpoint get-credentials \
  --name "$ENDPOINT_NAME" \
  --resource-group "$RG_NAME" \
  --workspace-name "$PROJECT_NAME" \
  --query primaryKey -o tsv 2>/dev/null || echo "PENDING")

# ── Summary & GitHub Secrets ──────────────────────────────────────────────────

echo ""
echo -e "${BOLD}═══════════════════════════════════════════════════════════════${NC}"
echo -e "${GREEN}  Deployment Complete!${NC}"
echo -e "${BOLD}═══════════════════════════════════════════════════════════════${NC}"
echo ""
echo -e "${BOLD}Add these secrets to your GitHub repository:${NC}"
echo -e "${CYAN}  Settings → Secrets and variables → Actions → New repository secret${NC}"
echo ""
echo -e "  ${YELLOW}PROMPT_FLOW_ENDPOINT${NC}     =  ${SCORING_URI}"
echo -e "  ${YELLOW}PROMPT_FLOW_API_KEY${NC}      =  ${ENDPOINT_KEY}"
echo -e "  ${YELLOW}PROMPT_FLOW_DEPLOYMENT${NC}   =  ${DEPLOYMENT_NAME}"
echo ""
echo -e "${BOLD}Azure credentials for Terraform plan (one of the following):${NC}"
echo ""
echo -e "  ${YELLOW}ARM_SUBSCRIPTION_ID${NC}      =  ${SUBSCRIPTION}"
echo -e "  ${YELLOW}ARM_TENANT_ID${NC}            =  ${TENANT_ID}"
echo -e "  ${YELLOW}ARM_CLIENT_ID${NC}            =  <service-principal-app-id>"
echo -e "  ${YELLOW}ARM_CLIENT_SECRET${NC}        =  <service-principal-secret>"
echo ""
echo -e "${BOLD}Azure AI Foundry Portal:${NC}"
echo -e "  ${CYAN}https://ai.azure.com/resource/${RG_NAME}/${HUB_NAME}${NC}"
echo ""
echo -e "${BOLD}═══════════════════════════════════════════════════════════════${NC}"
