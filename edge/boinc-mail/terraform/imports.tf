# The domain and the Worker were first made by hand, on 26 December 2026. The domain's id is looked up when
# planning, so no id is kept here; once imported, these blocks do nothing.
data "cloudflare_email_sending_subdomains" "zone" {
  zone_id = local.zone_id
}

import {
  for_each = { for s in data.cloudflare_email_sending_subdomains.zone.result : "boinc" => s.tag if s.name == local.domain }
  to       = cloudflare_email_sending_subdomain.boinc
  id       = "${local.zone_id}/${each.value}"
}

import {
  to = cloudflare_workers_script.mail
  id = "${var.account_id}/boinc-mail"
}

import {
  to = cloudflare_workers_script_subdomain.mail
  id = "${var.account_id}/boinc-mail"
}
