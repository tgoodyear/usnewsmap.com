# The BOINC project site's outgoing email: the sending domain and the Worker the BOINC server posts to
# (../worker.mjs). ../README.md says how to run this and why it isn't in infra/cloudflare.
locals {
  # usnewsmap.com, as in infra/cloudflare/main.tf.
  zone_id = "5c88f07cb8d4b5d2857cf5bd9dc7ab19"
  domain  = "boinc.usnewsmap.com"
  worker  = "${path.module}/../worker.mjs"
}

# Creating this adds the domain's own records to the zone: the bounce MX and SPF, the DKIM key and a p=reject
# DMARC record. They aren't declared here, since the DKIM key is Cloudflare's to issue.
resource "cloudflare_email_sending_subdomain" "boinc" {
  zone_id = local.zone_id
  name    = local.domain

  # Destroying it would take the domain's DKIM key with it.
  lifecycle {
    prevent_destroy = true
  }
}

resource "cloudflare_workers_script" "mail" {
  account_id     = var.account_id
  script_name    = "boinc-mail"
  main_module    = "worker.mjs"
  content_file   = local.worker
  content_sha256 = filesha256(local.worker)

  # Pinned, so a runtime change cannot alter the Worker's behaviour unnoticed.
  compatibility_date = "2026-10-01"

  # The binding itself refuses any other sender.
  bindings = [{
    name                     = "EMAIL"
    type                     = "send_email"
    allowed_sender_addresses = ["noreply@${local.domain}"]
  }]

  # RELAY_TOKEN and ALLOWED_TO are set outside Terraform, which would keep their values in its state. An
  # upload keeps them.
  keep_bindings = ["secret_text"]

  # Logs stay off. The BOINC server logs every result (docs/boinc/server/email.md).
  observability = {
    enabled = false
  }
}

# No routes: only the BOINC server calls the Worker, on its workers.dev name.
resource "cloudflare_workers_script_subdomain" "mail" {
  account_id       = var.account_id
  script_name      = cloudflare_workers_script.mail.script_name
  enabled          = true
  previews_enabled = false
}
