# Kept out of this public repository; the operator sets TF_VAR_account_id from Key Vault (../README.md).
variable "account_id" {
  type      = string
  sensitive = true

  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.account_id))
    error_message = "account_id must be 32 hex digits."
  }
}
