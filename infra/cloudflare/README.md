# Cloudflare

Terraform for the `usnewsmap.com` zone's settings that the Worker deploys don't own:

- **Cache Rules** (`http_request_cache_settings`): `scripts/onprem/serving/basemap-cache-rule.json`, then
  `cache-rules.json` in order with the dynamic bypass last ([ADR-0027](../../docs/design/adr/0027-onprem-serving-behind-cloudflare.md)).
  Rules other services own, such as the OCR dashboard's for `ocr.usnewsmap.com`, go first, from
  `rules/cache-other.json`.
- **Configuration Rules** (`http_config_settings`): `scripts/onprem/serving/azure-proxy-config-rule.json`
  ([ADR-0028](../../docs/design/adr/0028-cloudflare-with-azure-origin.md)), after any in `rules/config-other.json`.
- **Request tracing**: off, since traces would carry the search words.
- **Search for Agents**: on, with the AI Search instance behind it (below).

The rule files stay in `scripts/onprem/serving/`, next to the tests that check them. Terraform
reads them from there. To change one, edit the file and open a pull request.

The Workers, and the routes, custom domains, observability and route failure mode their deploys set, stay
with `wrangler` and the deploy scripts (`edge/*/`). `edge-drift` still checks those against
`edge/fallback-worker/zone-expected.json`. `southernblackout.usnewsmap.com` belongs to the
great-southern-blackout repository's Terraform, and `nativeground.usnewsmap.com` to the native-ground
repository's.

Tunnels aren't here. The ingress of all three (`usnm-serving`, `usnm-boinc`, `usnm-ocrdash`) is in the private home-infra repository
(`scripts/lab/apply-tunnel-ingress.sh`), applied by an operator with the home-address-only token, so this
public repository's CI holds no token that can change a tunnel.

## Search for Agents

[Search for Agents](https://developers.cloudflare.com/ai-search/how-to/search-for-agents/) answers
`https://usnewsmap.com/.well-known/search?q=...` with passages, in Markdown, from the site's own pages, and
adds metadata to those pages so agents can find it. `search-for-agents.tf` turns on the zone setting and keeps
the AI Search instance, which reads the pages in `sitemap.xml` once a day. It doesn't search the newspapers:
agents use `/v1` or `/mcp` for that (`web/public/llms.txt`).

The provider has no field for the hostname an instance answers, so the workflow sets it after each apply with
`scripts/ci/link-search-for-agents.sh`. When the provider gains one, move it into `search-for-agents.tf`.

The endpoint is public, and [AI Search bills](https://developers.cloudflare.com/ai-search/platform/limits-pricing/)
past a monthly allowance: 5 million tokens read, 10 GB stored and 1,000 semantic and 1,000 full-text queries,
then $0.75 for each 1,000 hybrid queries (December 2026). To stop it, set the zone setting's `value` to `"off"`.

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

## Running it

The `cloudflare` workflow checks pull requests offline: `terraform fmt`, `validate` and `test`, with the
provider mocked, so it needs no token. Pushes to main, a daily run and a run by hand plan against Cloudflare
and then apply. The daily run puts back anything changed in the dashboard. A plan that deletes or replaces
anything isn't applied unless the workflow is run by hand with `allow-destroy`.

The workflow runs in the `prod` environment and reads four secrets from the vault `usnmtlskvprodffapzy`
with the CI identity ([ADR-0024](../../docs/design/adr/0024-cloudflare-tunnel-and-r2-credentials.md) item 6):

- `usnm-prod-cloudflare-tf-token`: the API token `usnm-terraform`
- `usnm-prod-cloudflare-tf-token-id`: that token's id, used as the R2 access key for the state
- `usnm-prod-cloudflare-account-id`: already there for the Worker deploy. Terraform takes it as `account_id`
  (`TF_VAR_account_id`)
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
   - Zone `usnewsmap.com`: Zone Read, Cache Rules Edit, Config Rules Edit, Zone Settings Edit, and the
     observability permission request tracing needs (Zone Observability Edit)
   - Account: AI Search Edit
   - R2: Object Read & Write on `usnm-tfstate` only

   Nothing else: in particular no Cloudflare Tunnel permission.

3. Store its value and id in the vault as `usnm-prod-cloudflare-tf-token` and `usnm-prod-cloudflare-tf-token-id`,
   and the home address as `usnm-prod-home-egress-ip`, then grant the CI identity read on them with `infra/modules/edge-worker-ci.bicep`
   (`scripts/onprem/serving/README.md`, "Deploys").
4. Run the workflow by hand. The first plan imports the existing rulesets and tracing setting
   (`imports.tf`, which looks their ids up), and should change nothing else. If it stops on rules no file
   names, copy them in as above.

### Locally

With the token in `CLOUDFLARE_API_TOKEN`, its id in `TOKEN_ID`, the account id in `ACCOUNT` and
`TF_VAR_account_id`, and the home address in `TF_VAR_home_egress_ip` (from the vault, not typed on a command line):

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
- the redirects (`www` to the apex, `usnm_boinc_models_r2`), the leaked-credential rate-limit rule and the
  managed WAF settings
- R2 buckets, the `usnm-check` D1 database and Turnstile widget
- Worker routes and custom domains, which are still `wrangler`'s
