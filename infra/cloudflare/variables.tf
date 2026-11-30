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
