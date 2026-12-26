# BOINC mail Worker

Sends the BOINC project site's email through Cloudflare Email Sending. The BOINC server is its only
caller; [Email from the BOINC site](../../docs/boinc/server/email.md) covers the server's side,
the logs and turning email on or off.

`POST /send` with `Authorization: Bearer <RELAY_TOKEN>` and `{"to", "subject", "text", "html"}`
(one or both of `text` and `html`) sends one message to one address. The sender is always
`noreply@boinc.usnewsmap.com`: the binding refuses any other. The answer is `{"id"}` with
Cloudflare's message id, or `{"error"}` with a code. It never repeats the address or the message,
and the Worker logs nothing.

Two Worker secrets:

- `RELAY_TOKEN`: at least 32 characters. The same value is in the server's Key Vault.
- `ALLOWED_TO`: the addresses it may send to, separated by commas, or `*` for any. Without it, the
  Worker sends to nobody.

## Terraform

`terraform/` holds the sending domain `boinc.usnewsmap.com`, the Worker with its sender limit, and its
workers.dev address. Creating the domain makes Cloudflare add the bounce MX, SPF, DKIM and DMARC records
under it.

An operator applies it, after a change to `worker.mjs` or `terraform/` merges. It isn't part of
[infra/cloudflare](../../infra/cloudflare/README.md), which CI applies, because a token that can edit this
Worker can edit every Worker in the account, and that CI token is kept to zone settings.

It needs a Cloudflare account token that may edit Workers and Email Sending and read and write the R2
bucket `usnm-tfstate`. With the token in `CLOUDFLARE_API_TOKEN`, its id in `TOKEN_ID` and the account id in
`TF_VAR_account_id`, all from Key Vault and not typed on a command line:

```bash
cd edge/boinc-mail/terraform
export AWS_ACCESS_KEY_ID="$TOKEN_ID"
export AWS_SECRET_ACCESS_KEY=$(printf %s "$CLOUDFLARE_API_TOKEN" | sha256sum | cut -d' ' -f1)
printf 'endpoints = { s3 = "https://%s.r2.cloudflarestorage.com" }\n' "$TF_VAR_account_id" > backend.hcl
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan
terraform apply tfplan
```

## Secrets

The two secrets are not in Terraform, which would keep their values in its state. An apply leaves them as
they are. `wrangler` reads a new value from standard input:

```bash
npx --yes wrangler@4.154.0 secret put RELAY_TOKEN --name boinc-mail
npx --yes wrangler@4.154.0 secret put ALLOWED_TO --name boinc-mail
```

## Tests

`node --test edge/boinc-mail/worker.test.mjs`. The `cloudflare` workflow checks the Terraform's format and
validates it.
