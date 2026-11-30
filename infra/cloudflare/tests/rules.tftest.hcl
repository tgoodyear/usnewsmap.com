# Offline checks of what main.tf builds from the rule files, with the provider mocked: no account or token.
# The mock reads the zone as having no cache or config entrypoint yet, so nothing is imported or guarded
# (tests/entrypoint.tftest.hcl checks the guard).
#
#   terraform init -backend=false && terraform test

mock_provider "cloudflare" {}

# Mock providers can't import: this stands in for the imported resource.
override_resource {
  target = cloudflare_zone_tracing.usnewsmap
}

run "rules_from_files" {
  command = plan

  # Whatever the *-other.json files hold, they come first and the site's rules keep their order after them.
  assert {
    condition = tolist(cloudflare_ruleset.cache.rules[*].ref) == tolist(concat(
      jsondecode(file("rules/cache-other.json"))[*].ref,
      ["usnm_versioned_basemap", "usnm_static_assets", "usnm_versioned_lookups", "usnm_pinned_searches",
      "usnm_dynamic_bypass"],
    ))
    error_message = "Cache Rules: cache-other.json, then the basemap rule, then cache-rules.json in order."
  }

  assert {
    condition = tolist(cloudflare_ruleset.config.rules[*].ref) == tolist(concat(
      jsondecode(file("rules/config-other.json"))[*].ref, ["usnm_azure_proxy"],
    ))
    error_message = "Configuration Rules: config-other.json, then the Azure proxy rule."
  }

  assert {
    condition     = cloudflare_ruleset.cache.rules[length(cloudflare_ruleset.cache.rules) - 1].action_parameters.cache == false
    error_message = "The last Cache Rule is the dynamic bypass, which turns caching off."
  }

  assert {
    condition     = cloudflare_zone_tracing.usnewsmap.enabled == false
    error_message = "Request tracing stays off."
  }
}
