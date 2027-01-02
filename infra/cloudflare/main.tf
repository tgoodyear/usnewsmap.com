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
  # HOME_EGRESS_IP in a rule's expression is the home address (variables.tf).
  config_rules = concat(
    [for r in jsondecode(file("${path.module}/rules/config-other.json")) :
    merge(r, { expression = replace(r.expression, "HOME_EGRESS_IP", var.home_egress_ip) })],
    [jsondecode(file("${local.serving}/azure-proxy-config-rule.json"))],
  )

  # Managed firewall rules, in order: a skip rule passes over only the rules after it. Rate limiting rules: the
  # Pro plan allows two. README.md, "Firewall and rate limiting".
  managed_rules    = jsondecode(file("${path.module}/rules/managed.json"))
  rate_limit_rules = jsondecode(file("${path.module}/rules/rate-limits.json"))

  # The phases managed here.
  phases = ["http_config_settings", "http_ratelimit", "http_request_cache_settings", "http_request_firewall_managed"]

  # The zone's phase entrypoint rulesets as they are now, by phase.
  entrypoints = {
    for r in data.cloudflare_rulesets.zone.rulesets : r.phase => r
    if r.kind == "zone" && contains(local.phases, r.phase)
  }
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

module "managed_entrypoint" {
  source     = "./modules/entrypoint"
  phase      = "http_request_firewall_managed"
  entrypoint = try(local.entrypoints.http_request_firewall_managed, null)
  refs       = local.managed_rules[*].ref
  live_refs  = try(data.cloudflare_ruleset.live["http_request_firewall_managed"].rules[*].ref, [])
  file       = "infra/cloudflare/rules/managed.json"
}

module "rate_limit_entrypoint" {
  source     = "./modules/entrypoint"
  phase      = "http_ratelimit"
  entrypoint = try(local.entrypoints.http_ratelimit, null)
  refs       = local.rate_limit_rules[*].ref
  live_refs  = try(data.cloudflare_ruleset.live["http_ratelimit"].rules[*].ref, [])
  file       = "infra/cloudflare/rules/rate-limits.json"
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

resource "cloudflare_ruleset" "managed" {
  zone_id = local.zone_id
  name    = module.managed_entrypoint.name
  kind    = "zone"
  phase   = "http_request_firewall_managed"
  rules   = local.managed_rules

  # Not before the guard has checked the live rules.
  depends_on = [module.managed_entrypoint]
}

resource "cloudflare_ruleset" "rate_limit" {
  zone_id = local.zone_id
  name    = module.rate_limit_entrypoint.name
  kind    = "zone"
  phase   = "http_ratelimit"
  rules   = local.rate_limit_rules

  # Not before the guard has checked the live rules.
  depends_on = [module.rate_limit_entrypoint]
}

# Request tracing stays off: traces would carry the search words in the query string
# (edge/fallback-worker/README.md). The edge-drift workflow checks it too.
#
# The API takes the whole settings object: a field left out reaches it as null and the update fails (400).
# These are the zone's own values, read on 30 November 2026; with tracing off they have no effect.
resource "cloudflare_zone_tracing" "usnewsmap" {
  zone_id            = local.zone_id
  enabled            = false
  persist            = true
  sampling_ratio     = 1
  destinations       = []
  propagation_policy = "reject"
  forward_context    = true
}

# Nothing older than TLS 1.2 is accepted. R2 custom domains (models.usnewsmap.com) don't follow this: each has its
# own minimum, set on the bucket.
resource "cloudflare_zone_setting" "min_tls_version" {
  zone_id    = local.zone_id
  setting_id = "min_tls_version"
  value      = "1.2"
}

# Strict: Cloudflare checks an origin's certificate. Every proxied name here is served by a Worker, R2 or a tunnel, so
# nothing relies on the looser "full"; this covers any origin added later.
resource "cloudflare_zone_setting" "ssl" {
  zone_id    = local.zone_id
  setting_id = "ssl"
  value      = "strict"
}
