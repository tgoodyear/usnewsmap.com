# These were all made by hand or by the scripts in scripts/onprem/serving before Terraform. The ids are looked
# up when planning, so no id is kept here; once imported, these blocks do nothing.

import {
  for_each = { for p, r in local.entrypoints : p => r.id if p == "http_request_cache_settings" }
  to       = cloudflare_ruleset.cache
  id       = "zones/${local.zone_id}/${each.value}"
}

import {
  for_each = { for p, r in local.entrypoints : p => r.id if p == "http_config_settings" }
  to       = cloudflare_ruleset.config
  id       = "zones/${local.zone_id}/${each.value}"
}

import {
  to = cloudflare_zero_trust_tunnel_cloudflared_config.serving
  id = "${var.account_id}/${data.cloudflare_zero_trust_tunnel_cloudflared.serving.id}"
}

import {
  to = cloudflare_zone_tracing.usnewsmap
  id = local.zone_id
}
