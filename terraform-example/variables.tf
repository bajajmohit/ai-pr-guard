###############################################################################
# terraform-example/variables.tf
###############################################################################

variable "prefix" {
  type        = string
  description = "Short prefix used for all resource names (2-8 chars, lowercase)"
  default     = "aiprg"

  validation {
    condition     = can(regex("^[a-z0-9]{2,8}$", var.prefix))
    error_message = "prefix must be 2-8 lowercase alphanumeric characters."
  }
}

variable "environment" {
  type        = string
  description = "Deployment environment: dev | staging | prod"
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be one of: dev, staging, prod."
  }
}

variable "location" {
  type        = string
  description = "Azure region for all resources"
  default     = "uksouth"
}

variable "sql_admin_password" {
  type        = string
  description = "SQL Server administrator password — store in Key Vault / CI secret"
  sensitive   = true

  validation {
    condition     = length(var.sql_admin_password) >= 12
    error_message = "sql_admin_password must be at least 12 characters."
  }
}

variable "sql_aad_admin_object_id" {
  type        = string
  description = "Azure AD Object ID of the SQL Server AAD admin group/user"
}

variable "common_tags" {
  type        = map(string)
  description = "Tags applied to every resource. Must include: environment, owner, cost_centre."
  default = {
    environment  = "dev"
    owner        = "platform-team"
    cost_centre  = "CC-1234"
    managed_by   = "terraform"
    project      = "ai-pr-guard-example"
  }
}
