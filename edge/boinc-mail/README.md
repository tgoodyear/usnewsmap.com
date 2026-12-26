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

Deploy from this directory with a Cloudflare token that may edit Workers. `wrangler secret put`
reads the value from standard input, so it stays off the command line:

```sh
npx --yes wrangler@4.154.0 deploy
npx --yes wrangler@4.154.0 secret put RELAY_TOKEN
npx --yes wrangler@4.154.0 secret put ALLOWED_TO
```

Tests: `node --test edge/boinc-mail/worker.test.mjs`.
