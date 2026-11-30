# The account id is kept out of the repository (Key Vault secret usnm-prod-cloudflare-account-id); the
# workflow passes it as TF_VAR_account_id.
variable "account_id" {
  type = string

  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.account_id))
    error_message = "account_id: the Cloudflare account id, 32 hex digits."
  }
}

locals {
  # usnewsmap.com, as in scripts/azure/origin_tls.py.
  zone_id = "5c88f07cb8d4b5d2857cf5bd9dc7ab19"

  # The rule files stay beside the serving scripts and their tests (scripts/onprem/serving/README.md).
  serving = "${path.module}/../../scripts/onprem/serving"

  # Cache Rules, in order. Rules other services own (the OCR dashboard's, say) come first, then the apex
  # basemap rule, then the site's rules, with the dynamic bypass last (ADR-0027).
  cache_rules = concat(
    jsondecode(file("${path.module}/rules/cache-other.json")),
    [jsondecode(file("${local.serving}/basemap-cache-rule.json"))],
    jsondecode(file("${local.serving}/cache-rules.json")),
  )

  # Configuration Rules: the Azure proxy settings for the apex, www and api (ADR-0028).
  config_rules = concat(
    jsondecode(file("${path.module}/rules/config-other.json")),
    [jsondecode(file("${local.serving}/azure-proxy-config-rule.json"))],
  )

  # The zone's phase entrypoint rulesets as they are now, by phase.
  entrypoints = {
    for r in data.cloudflare_rulesets.zone.rulesets : r.phase => r
    if r.kind == "zone" && contains(["http_request_cache_settings", "http_config_settings"], r.phase)
  }

  tunnel_ingress = jsondecode(file("${local.serving}/tunnel-ingress.json")).config.ingress
}

data "cloudflare_rulesets" "zone" {
  zone_id = local.zone_id
}

data "cloudflare_ruleset" "live" {
  for_each = local.entrypoints
  zone_id  = local.zone_id
  id       = each.value.id
}

module "cache_entrypoint" {
  source     = "./modules/entrypoint"
  phase      = "http_request_cache_settings"
  entrypoint = try(local.entrypoints.http_request_cache_settings, null)
  refs       = local.cache_rules[*].ref
  live_refs  = try(data.cloudflare_ruleset.live["http_request_cache_settings"].rules[*].ref, [])
  file       = "infra/cloudflare/rules/cache-other.json"
}

module "config_entrypoint" {
  source     = "./modules/entrypoint"
  phase      = "http_config_settings"
  entrypoint = try(local.entrypoints.http_config_settings, null)
  refs       = local.config_rules[*].ref
  live_refs  = try(data.cloudflare_ruleset.live["http_config_settings"].rules[*].ref, [])
  file       = "infra/cloudflare/rules/config-other.json"
}

resource "cloudflare_ruleset" "cache" {
  zone_id = local.zone_id
  name    = module.cache_entrypoint.name
  kind    = "zone"
  phase   = "http_request_cache_settings"
  rules   = local.cache_rules

  # Not before the guard has checked the live rules.
  depends_on = [module.cache_entrypoint]
}

resource "cloudflare_ruleset" "config" {
  zone_id = local.zone_id
  name    = module.config_entrypoint.name
  kind    = "zone"
  phase   = "http_config_settings"
  rules   = local.config_rules

  # Not before the guard has checked the live rules.
  depends_on = [module.config_entrypoint]
}

# The remotely managed tunnel the on-prem site is served through (#955). Its ingress is
# scripts/onprem/serving/tunnel-ingress.json: each hostname to Caddy on loopback, 404 for anything else.
data "cloudflare_zero_trust_tunnel_cloudflared" "serving" {
  account_id = var.account_id
  filter = {
    name       = "usnm-serving"
    is_deleted = false
  }
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "serving" {
  account_id = var.account_id
  tunnel_id  = data.cloudflare_zero_trust_tunnel_cloudflared.serving.id
  config     = { ingress = local.tunnel_ingress }

  lifecycle {
    precondition {
      condition     = length(local.tunnel_ingress) > 0 && !can(local.tunnel_ingress[length(local.tunnel_ingress) - 1].hostname)
      error_message = "tunnel-ingress.json needs one catch-all rule, last."
    }
  }
}

# Request tracing stays off: traces would carry the search words in the query string
# (edge/fallback-worker/README.md). The edge-drift workflow checks it too.
resource "cloudflare_zone_tracing" "usnewsmap" {
  zone_id = local.zone_id
  enabled = false
}
