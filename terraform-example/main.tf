###############################################################################
# terraform-example/main.tf
#
# Intentionally contains a mix of good patterns and common misconfigurations
# so the AI PR Guard has interesting material to review.
###############################################################################

terraform {
  required_version = ">= 1.8.0"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 3.110"
    }
  }

  # Uncomment to use remote state
  # backend "azurerm" {
  #   resource_group_name  = "tfstate-rg"
  #   storage_account_name = "tfstateXXXXXX"
  #   container_name       = "tfstate"
  #   key                  = "terraform.tfstate"
  # }
}

provider "azurerm" {
  features {
    key_vault {
      purge_soft_delete_on_destroy    = false
      recover_soft_deleted_key_vaults = true
    }
  }
}

# ── Resource Group ─────────────────────────────────────────────────────────

resource "azurerm_resource_group" "main" {
  name     = "${var.prefix}-${var.environment}-rg"
  location = var.location

  tags = var.common_tags
}

# ── Virtual Network ────────────────────────────────────────────────────────

resource "azurerm_virtual_network" "main" {
  name                = "${var.prefix}-vnet"
  address_space       = ["10.0.0.0/16"]
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name

  tags = var.common_tags
}

resource "azurerm_subnet" "app" {
  name                 = "app-subnet"
  resource_group_name  = azurerm_resource_group.main.name
  virtual_network_name = azurerm_virtual_network.main.name
  address_prefixes     = ["10.0.1.0/24"]

  service_endpoints = ["Microsoft.KeyVault", "Microsoft.Storage", "Microsoft.Sql"]
}

# ── NSG — ⚠️ intentional misconfig: wildcard inbound on port 22 ────────────

resource "azurerm_network_security_group" "app" {
  name                = "${var.prefix}-app-nsg"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name

  # BAD: wildcard source for SSH — should be specific IP range or bastion only
  security_rule {
    name                       = "allow-ssh"
    priority                   = 100
    direction                  = "Inbound"
    access                     = "Allow"
    protocol                   = "Tcp"
    source_port_range          = "*"
    destination_port_range     = "22"
    source_address_prefix      = "*"         # ← must-fix: wildcard source
    destination_address_prefix = "*"
  }

  security_rule {
    name                       = "allow-https"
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
}

resource "azurerm_subnet_network_security_group_association" "app" {
  subnet_id                 = azurerm_subnet.app.id
  network_security_group_id = azurerm_network_security_group.app.id
}

# ── Storage Account — ⚠️ intentional misconfig: blob public access ─────────

resource "azurerm_storage_account" "main" {
  name                     = "${var.prefix}${var.environment}sa001"
  resource_group_name      = azurerm_resource_group.main.name
  location                 = azurerm_resource_group.main.location
  account_tier             = "Standard"
  account_replication_type = "LRS"   # ⚠️ cost flag: LRS only, consider ZRS/GRS

  # BAD: public blob access enabled
  allow_nested_items_to_be_public = true   # ← must-fix

  # BAD: minimum TLS should be TLS1_2 at minimum
  min_tls_version = "TLS1_0"              # ← must-fix

  blob_properties {
    delete_retention_policy {
      days = 7
    }
    versioning_enabled = true
  }

  # Missing: infrastructure_encryption_enabled = true

  tags = var.common_tags
}

# ── Key Vault — ⚠️ intentional misconfig: no purge protection ─────────────

resource "azurerm_key_vault" "main" {
  name                = "${var.prefix}-${var.environment}-kv"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  tenant_id           = data.azurerm_client_config.current.tenant_id
  sku_name            = "standard"

  soft_delete_retention_days = 7
  purge_protection_enabled   = false  # ← must-fix: should be true in production

  # BAD: using access policies instead of RBAC
  enable_rbac_authorization = false   # ← warning: prefer RBAC

  network_acls {
    default_action             = "Allow"   # ← must-fix: should be Deny with subnet exceptions
    bypass                     = "AzureServices"
    virtual_network_subnet_ids = [azurerm_subnet.app.id]
  }

  tags = var.common_tags
}

data "azurerm_client_config" "current" {}

# ── Azure SQL — ⚠️ intentional misconfig: open firewall rule ──────────────

resource "azurerm_mssql_server" "main" {
  name                         = "${var.prefix}-${var.environment}-sql"
  resource_group_name          = azurerm_resource_group.main.name
  location                     = azurerm_resource_group.main.location
  version                      = "12.0"
  administrator_login          = "sqladmin"
  administrator_login_password = var.sql_admin_password

  azuread_administrator {
    login_username = "AzureAD Admin"
    object_id      = var.sql_aad_admin_object_id
  }

  minimum_tls_version = "1.2"

  tags = var.common_tags
}

resource "azurerm_mssql_database" "main" {
  name           = "appdb"
  server_id      = azurerm_mssql_server.main.id
  collation      = "SQL_Latin1_General_CP1_CI_AS"
  license_type   = "LicenseIncluded"
  max_size_gb    = 32
  sku_name       = "GP_S_Gen5_2"   # ⚠️ Serverless — good for dev, flag for prod

  tags = var.common_tags
}

# BAD: open firewall allows all Azure services AND full public range
resource "azurerm_mssql_firewall_rule" "allow_azure_services" {
  name             = "AllowAllAzureIPs"
  server_id        = azurerm_mssql_server.main.id
  start_ip_address = "0.0.0.0"    # ← must-fix: allows all Azure IPs
  end_ip_address   = "0.0.0.0"
}

resource "azurerm_mssql_firewall_rule" "allow_all" {
  name             = "AllowAll"
  server_id        = azurerm_mssql_server.main.id
  start_ip_address = "0.0.0.0"    # ← must-fix: open to entire internet
  end_ip_address   = "255.255.255.255"
}

# ── App Service (good patterns) ────────────────────────────────────────────

resource "azurerm_service_plan" "main" {
  name                = "${var.prefix}-asp"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  os_type             = "Linux"
  sku_name            = "P1v3"

  tags = var.common_tags
}

resource "azurerm_linux_web_app" "main" {
  name                = "${var.prefix}-${var.environment}-app"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  service_plan_id     = azurerm_service_plan.main.id

  https_only = true

  site_config {
    minimum_tls_version = "1.2"
    ftps_state          = "Disabled"
    http2_enabled       = true

    application_stack {
      python_version = "3.12"
    }
  }

  identity {
    type = "SystemAssigned"
  }

  app_settings = {
    "KEYVAULT_URI"              = azurerm_key_vault.main.vault_uri
    "STORAGE_ACCOUNT_NAME"      = azurerm_storage_account.main.name
    "APPLICATIONINSIGHTS_CONNECTION_STRING" = azurerm_application_insights.main.connection_string
  }

  tags = var.common_tags
}

# ── Monitoring ─────────────────────────────────────────────────────────────

resource "azurerm_log_analytics_workspace" "main" {
  name                = "${var.prefix}-law"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  sku                 = "PerGB2018"
  retention_in_days   = 30

  tags = var.common_tags
}

resource "azurerm_application_insights" "main" {
  name                = "${var.prefix}-ai"
  location            = azurerm_resource_group.main.location
  resource_group_name = azurerm_resource_group.main.name
  workspace_id        = azurerm_log_analytics_workspace.main.id
  application_type    = "web"

  tags = var.common_tags
}

# ── Outputs ────────────────────────────────────────────────────────────────

output "resource_group_name" {
  value = azurerm_resource_group.main.name
}

output "web_app_url" {
  value = "https://${azurerm_linux_web_app.main.default_hostname}"
}

output "key_vault_uri" {
  value     = azurerm_key_vault.main.vault_uri
  sensitive = true
}

output "sql_server_fqdn" {
  value     = azurerm_mssql_server.main.fully_qualified_domain_name
  sensitive = true
}
