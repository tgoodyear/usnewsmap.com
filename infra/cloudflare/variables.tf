# The home network's public address. The BOINC rule in rules/config-other.json names it as HOME_EGRESS_IP, so
# the address stays out of this public repository. The workflow sets TF_VAR_home_egress_ip from the Key Vault
# secret usnm-prod-home-egress-ip (README.md, "Running it").
variable "home_egress_ip" {
  type      = string
  sensitive = true

  validation {
    condition     = can(regex("^((25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])\\.){3}(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])$", var.home_egress_ip))
    error_message = "home_egress_ip must be one IPv4 address."
  }
}

# The Cloudflare account, which owns the AI Search instance (search-for-agents.tf). It stays out of this public
# repository: the workflow sets TF_VAR_account_id from the Key Vault secret usnm-prod-cloudflare-account-id.
variable "account_id" {
  type      = string
  sensitive = true

  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.account_id))
    error_message = "account_id must be 32 hexadecimal digits."
  }
}
