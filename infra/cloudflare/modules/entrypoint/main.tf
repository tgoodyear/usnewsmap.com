# A guard for one phase entrypoint ruleset: a cloudflare_ruleset resource owns every rule in its phase, so a
# live rule the files don't name would be deleted by an apply. The guard fails the plan instead, naming each
# such rule. It reads nothing itself, so tests/entrypoint.tftest.hcl can check it with no provider.

variable "phase" {
  type = string
}

variable "file" {
  type        = string
  description = "Where unlisted rules belong, for the error message."
}

variable "entrypoint" {
  type        = object({ id = string, name = string })
  default     = null
  description = "The live entrypoint ruleset, or null if the phase has none yet."
}

variable "refs" {
  type        = list(string)
  description = "The refs of the rules the files define."
}

variable "live_refs" {
  type        = list(string)
  default     = []
  description = "The refs of the rules in the live entrypoint."
}

locals {
  unlisted = sort(setsubtract(var.live_refs, var.refs))
}

resource "terraform_data" "guard" {
  input = var.entrypoint

  lifecycle {
    precondition {
      condition     = length(local.unlisted) == 0
      error_message = "${var.phase} rules in the zone that no file names (refs ${join(", ", local.unlisted)}): applying would delete them. Add each to ${var.file} (infra/cloudflare/README.md)."
    }
  }
}

output "id" {
  value = try(var.entrypoint.id, null)
}

output "name" {
  # The live name, so importing the ruleset doesn't plan a replacement.
  value = try(var.entrypoint.name, "default")
}
