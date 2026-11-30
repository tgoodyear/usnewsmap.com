# The guard in modules/entrypoint: a plan fails rather than delete a live rule the files don't name.

variables {
  phase      = "http_request_cache_settings"
  file       = "infra/cloudflare/rules/cache-other.json"
  entrypoint = { id = "c0ffee00c0ffee00c0ffee00c0ffee00", name = "default" }
  refs       = ["usnm_static_assets", "usnm_dynamic_bypass"]
}

run "every_live_rule_named" {
  command = plan
  module {
    source = "./modules/entrypoint"
  }

  variables {
    live_refs = ["usnm_static_assets", "usnm_dynamic_bypass"]
  }

  assert {
    condition     = output.id == "c0ffee00c0ffee00c0ffee00c0ffee00" && output.name == "default"
    error_message = "The live entrypoint's id and name pass through."
  }
}

run "unlisted_live_rule" {
  command = plan
  module {
    source = "./modules/entrypoint"
  }

  variables {
    live_refs = ["ocr", "usnm_static_assets"]
  }

  expect_failures = [terraform_data.guard]
}

run "no_entrypoint_yet" {
  command = plan
  module {
    source = "./modules/entrypoint"
  }

  variables {
    entrypoint = null
  }

  assert {
    condition     = output.id == null && output.name == "default"
    error_message = "With no entrypoint there is nothing to read, and the ruleset is created as default."
  }
}
