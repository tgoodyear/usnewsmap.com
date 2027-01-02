# Cloudflare

Terraform for the `usnewsmap.com` zone's settings that the Worker deploys don't own:

- **Cache Rules** (`http_request_cache_settings`): `scripts/onprem/serving/basemap-cache-rule.json`, then
  `cache-rules.json` in order with the dynamic bypass last ([ADR-0027](../../docs/design/adr/0027-onprem-serving-behind-cloudflare.md)).
  Rules other services own, such as the OCR dashboard's for `ocr.usnewsmap.com`, go first, from
  `rules/cache-other.json`.
- **Configuration Rules** (`http_config_settings`): `scripts/onprem/serving/azure-proxy-config-rule.json`
  ([ADR-0028](../../docs/design/adr/0028-cloudflare-with-azure-origin.md)), after any in `rules/config-other.json`.
- **Managed firewall rules** (`http_request_firewall_managed`): `rules/managed.json`, and **rate limiting rules**
  (`http_ratelimit`): `rules/rate-limits.json`. See "Firewall and rate limiting" below.
- **TLS**: 1.2 or newer from visitors, and strict certificate checks on origins. The minimum doesn't cover R2
  custom domains: `models.usnewsmap.com` has its own, set to 1.2 on the bucket `usnm-boinc-models` and not in
  Terraform.
- **Request tracing**: off, since traces would carry the search words.

The rule files stay in `scripts/onprem/serving/`, next to the tests that check them. Terraform
reads them from there. To change one, edit the file and open a pull request.

The Workers, and the routes, custom domains, observability and route failure mode their deploys set, stay
with `wrangler` and the deploy scripts (`edge/*/`). `edge-drift` still checks those against
`edge/fallback-worker/zone-expected.json`. The BOINC mail Worker and its sending domain have their own
Terraform, in [`edge/boinc-mail`](../../edge/boinc-mail/README.md), applied by an operator. `southernblackout.usnewsmap.com` belongs to the
great-southern-blackout repository's Terraform, and `nativeground.usnewsmap.com` and its preview,
`nativeground-preview.usnewsmap.com`, to the native-ground repository's.

Tunnels aren't here. The ingress of all three (`usnm-serving`, `usnm-boinc`, `usnm-ocrdash`) is in the private operations
repository, applied by an operator with the home-address-only token, so this
public repository's CI holds no token that can change a tunnel.

## Rules other services own

A ruleset resource owns every rule in its phase, so an apply would delete a live rule that no file names.
`modules/entrypoint` checks for that, and the plan fails instead, naming each rule's `ref`. To keep such a
rule, read it from the zone and add it to `rules/cache-other.json` or `rules/config-other.json` with its
`ref`, `description`, `expression`, `action`, `action_parameters` and `enabled`, in the order the zone has
them. The token goes to curl in a header it reads from a pipe, never as an argument
([ADR-0024](../../docs/design/adr/0024-cloudflare-tunnel-and-r2-credentials.md)):

```bash
curl -fsS -H @<(printf 'Authorization: Bearer %s\n' "$CLOUDFLARE_API_TOKEN") \
  https://api.cloudflare.com/client/v4/zones/5c88f07cb8d4b5d2857cf5bd9dc7ab19/rulesets/phases/http_request_cache_settings/entrypoint |
  jq '[.result.rules[] | {ref, description, expression, action, action_parameters, enabled}]'
```

The OCR dashboard's cache rule is known to be in the zone, so the first plan will stop on it until it's
copied in.

## Firewall and rate limiting

These need the zone to be on the Pro plan, which has the Cloudflare Managed Ruleset and two rate limiting rules.

- The Managed Ruleset only logs so far. Searches are free text, and a search for `union select` could match an
  injection rule. Before taking out the `log` override, look through the Managed Rules events (Security, Events)
  for real searches and BOINC pages it would have blocked.
- The BOINC scheduler and upload handler skip it: their requests are XML and result files, not forms.
- The Managed Free Ruleset, which every zone runs, is named first, so it keeps blocking while the other one logs.
- The API already limits each client to 120 requests a minute that reach it (`crates/usnm-api/src/ratelimit.rs`).
  The edge rule is for floods, and counts cached answers too. The busiest address in the week to 2 January 2027
  made 278 `/v1` requests in a minute, so the limit is 600. Cloudflare counts per address in each data centre.

## Running it

The `cloudflare` workflow checks pull requests offline: `terraform fmt`, `validate` and `test`, with the
provider mocked, so it needs no token. Pushes to main, a daily run and a run by hand plan against Cloudflare
and then apply. The daily run puts back anything changed in the dashboard. A plan that deletes or replaces
anything isn't applied unless the workflow is run by hand with `allow-destroy`.

The workflow runs in the `prod` environment and reads four secrets from the vault `usnmtlskvprodffapzy`
with the CI identity ([ADR-0024](../../docs/design/adr/0024-cloudflare-tunnel-and-r2-credentials.md) item 6):

- `usnm-prod-cloudflare-tf-token`: the API token `usnm-terraform`
- `usnm-prod-cloudflare-tf-token-id`: that token's id, used as the R2 access key for the state
- `usnm-prod-cloudflare-account-id`: already there for the Worker deploy
- `usnm-prod-home-egress-ip`: the home network's public address. The BOINC rule in `rules/config-other.json`
  names it as `HOME_EGRESS_IP`, and Terraform puts it in from the variable `home_egress_ip`
  (`TF_VAR_home_egress_ip`), so the address is never in this repository. When you copy in a rule that names
  it, write `HOME_EGRESS_IP` instead.

State is in the R2 bucket `usnm-tfstate`.

### One-time setup

1. Create the private R2 bucket `usnm-tfstate`.
2. Create the account API token `usnm-terraform` with an expiry and no client IP condition, since it's used
   from GitHub-hosted runners.
   Give it:
   - Zone `usnewsmap.com`: Zone Read, Cache Rules Edit, Config Rules Edit, Zone Settings Edit, Zone WAF
     Edit, and the observability permission request tracing needs (Zone Observability Edit)
   - R2: Object Read & Write on `usnm-tfstate` only

   Nothing else: in particular no Cloudflare Tunnel permission.

3. Store its value and id in the vault as `usnm-prod-cloudflare-tf-token` and `usnm-prod-cloudflare-tf-token-id`,
   and the home address as `usnm-prod-home-egress-ip`, then grant the CI identity read on them with `infra/modules/edge-worker-ci.bicep`
   (`scripts/onprem/serving/README.md`, "Deploys").
4. Run the workflow by hand. The first plan imports the existing rulesets and tracing setting
   (`imports.tf`, which looks their ids up), and should change nothing else. If it stops on rules no file
   names, copy them in as above.

### Locally

With the token in `CLOUDFLARE_API_TOKEN`, its id in `TOKEN_ID`, the account id in `ACCOUNT` and the home
address in `TF_VAR_home_egress_ip` (from the vault, not typed on a command line):

```bash
export AWS_ACCESS_KEY_ID="$TOKEN_ID"
export AWS_SECRET_ACCESS_KEY=$(printf %s "$CLOUDFLARE_API_TOKEN" | sha256sum | cut -d' ' -f1)
printf 'endpoints = { s3 = "https://%s.r2.cloudflarestorage.com" }\n' "$ACCOUNT" > backend.hcl
terraform init -backend-config=backend.hcl
terraform plan
```

The offline checks need nothing:

```bash
terraform init -backend=false
terraform test
```

## Not here yet

These are set in the dashboard, and the repository doesn't record their current values, so bringing them in
means reading them from the zone first:

- DNS records (the tunnel CNAMEs, `boinc`, `ocr`, `models`, CAA, SPF, DMARC, DKIM, verification TXT)
- the other zone settings ([ADR-0027](../../docs/design/adr/0027-onprem-serving-behind-cloudflare.md) decision 3)
- the redirects (`www` to the apex, `usnm_boinc_models_r2`) and the custom firewall rules
- R2 buckets, the `usnm-check` D1 database and Turnstile widget
- Worker routes and custom domains, which are still `wrangler`'s
