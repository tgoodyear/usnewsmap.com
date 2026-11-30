# Offline checks of what main.tf builds from the rule files, with the provider mocked: no account or token.
# The mock reads the zone as having no cache or config entrypoint yet, so nothing is imported or guarded
# (tests/entrypoint.tftest.hcl checks the guard).
#
#   terraform init -backend=false && terraform test

mock_provider "cloudflare" {}

variables {
  account_id = "00000000000000000000000000000000"
}

# Mock providers can't import: these two stand in for the imported resources.
override_resource {
  target = cloudflare_zero_trust_tunnel_cloudflared_config.serving
}

override_resource {
  target = cloudflare_zone_tracing.usnewsmap
}

override_data {
  target = data.cloudflare_zero_trust_tunnel_cloudflared.serving
  values = { id = "11111111-1111-1111-1111-111111111111" }
}

run "rules_from_files" {
  command = plan

  assert {
    condition = tolist(cloudflare_ruleset.cache.rules[*].ref) == tolist([
      "usnm_versioned_basemap", "usnm_static_assets", "usnm_versioned_lookups", "usnm_pinned_searches",
      "usnm_dynamic_bypass",
    ])
    error_message = "Cache Rules: the basemap rule first, then cache-rules.json in order, the bypass last."
  }

  assert {
    condition     = tolist(cloudflare_ruleset.config.rules[*].ref) == tolist(["usnm_azure_proxy"])
    error_message = "Configuration Rules: the Azure proxy rule."
  }

  assert {
    condition     = cloudflare_ruleset.cache.rules[4].action_parameters.cache == false
    error_message = "The dynamic bypass turns caching off."
  }

  assert {
    condition = [for r in cloudflare_zero_trust_tunnel_cloudflared_config.serving.config.ingress : r.service] == [
      "http://127.0.0.1:8080", "http://127.0.0.1:8080", "http://127.0.0.1:8080", "http_status:404",
    ]
    error_message = "The tunnel's ingress is tunnel-ingress.json's."
  }

  assert {
    condition     = cloudflare_zone_tracing.usnewsmap.enabled == false
    error_message = "Request tracing stays off."
  }
}
