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

# A documentation address (RFC 5737), not the real one.
variables {
  account_id     = "c0ffee00c0ffee00c0ffee00c0ffee00"
  home_egress_ip = "192.0.2.10"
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

  # The home address goes into the rule that names it, and no placeholder reaches Cloudflare.
  assert {
    condition = (
      length([for r in cloudflare_ruleset.config.rules : r if strcontains(r.expression, "ip.src eq 192.0.2.10")]) ==
      length([for r in jsondecode(file("rules/config-other.json")) : r if strcontains(r.expression, "HOME_EGRESS_IP")]) &&
      alltrue([for r in cloudflare_ruleset.config.rules : !strcontains(r.expression, "HOME_EGRESS_IP")])
    )
    error_message = "HOME_EGRESS_IP in config-other.json is replaced with home_egress_ip."
  }

  assert {
    condition     = cloudflare_ruleset.cache.rules[length(cloudflare_ruleset.cache.rules) - 1].action_parameters.cache == false
    error_message = "The last Cache Rule is the dynamic bypass, which turns caching off."
  }

  assert {
    condition     = cloudflare_zone_tracing.usnewsmap.enabled == false
    error_message = "Request tracing stays off."
  }

  assert {
    condition = (
      cloudflare_ai_search_instance.site.source_params.web_crawler.parse_type == "sitemap" &&
      tolist(cloudflare_ai_search_instance.site.source_params.web_crawler.parse_options.specific_sitemaps) ==
      tolist(["https://usnewsmap.com/sitemap.xml"])
    )
    error_message = "Search for Agents reads only the pages in sitemap.xml."
  }

  assert {
    condition = (
      cloudflare_ai_search_instance.site.source_params.web_crawler.parse_options.use_browser_rendering &&
      cloudflare_ai_search_instance.site.source_params.web_crawler.parse_options.include_headers["DNT"] == "1"
    )
    error_message = "The crawler runs the pages' scripts, and asks to be left out of the search log."
  }

  assert {
    condition     = cloudflare_ai_search_instance.site.cache == false
    error_message = "AI Search doesn't cache visitors' questions."
  }
}

run "home_egress_ip_is_an_address" {
  command = plan

  variables {
    home_egress_ip = "192.0.2.10 or true"
  }

  expect_failures = [var.home_egress_ip]
}
