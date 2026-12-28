# Email from the BOINC site

The project site emails volunteers about private messages, friend requests and forum threads they
subscribed to, as each account's community preferences say, and sends the account messages BOINC
has: login links, address changes and account deletion.

## How a message is sent

1. BOINC's `send_email()` calls PHP's `mail()`, which runs `/usr/sbin/sendmail`. In the server image
   that is `boinc/images/server/sendmail.py`.
2. It posts the message to the `boinc-mail` Worker ([edge/boinc-mail](../../../edge/boinc-mail/README.md))
   with a token. The server holds no Cloudflare credential.
3. The Worker sends it with Cloudflare Email Sending, always from `noreply@boinc.usnewsmap.com`.
   Cloudflare signs it (DKIM) and holds the SPF and DMARC records under `boinc.usnewsmap.com`.
   The sending domain and the Worker are in Terraform, beside the Worker.

The Worker's address and token are the Key Vault secret `boinc-mail-relay`, a JSON object
`{"url": "https://.../send", "token": "..."}`. The server reads it at each start. If the secret is
missing or can't be read, the server starts anyway and every message is logged as
`failed not_configured`.

There is no queue and no retry. An immediate email is sent while the sender's page loads, with a
limit of 8 seconds on each network step. One page load stops sending after 20 seconds of email in
all, so a forum post with many subscribers can't hold a page open; Apache's error log has a line for
each message skipped. If an email fails or is skipped, the notification is still on the site.

## Changes to BOINC's own pages

`boinc/images/server/patch-site-email.py` changes three stock files when the image is built, and each
server start copies them to the project:

- `ops/notify.php`: the daily summary includes new threads in a subscribed forum. BOINC's script
  deleted those notifications without sending them. It also sorts by account, so each account gets
  one summary.
- `inc/email.inc`: when an account's address changes, the old address gets its undo link even if the
  message to the new address fails. One page load stops sending after 20 seconds.
- `user/info.php`: the privacy policy says that Cloudflare delivers the site's email, and what it
  receives.

If a new BOINC version changes one of these texts, the image build stops.

## The daily summary

Accounts set to a daily summary get one email a day from the `usnm_notify.php` task in
`config.xml.template`. It runs BOINC's `notify.php`, which covers the last 25 hours, so a
notification can appear in two summaries. The same script deletes on-site notifications older than
90 days, for every account. The private messages themselves are kept.

## Logs

- `mail.log` in the project's log directory (`log_<host>/`) has one line per message:
  `sent <message id>`, or `failed` and a reason. It holds no address, subject or text. If it can't
  be written, the line goes to Apache's error log or the task's output file.
- `notify.out` in the same directory shows each run of the daily task, without addresses.
- Cloudflare's dashboard (Email Sending, activity log) shows deliveries and bounces, found by
  message id. Cloudflare stops sending to an address after a hard bounce or a complaint.

| Reason                                         | Meaning                                                                           |
| ---------------------------------------------- | --------------------------------------------------------------------------------- |
| `not_configured`, `bad_relay_settings`         | The Key Vault secret is missing or malformed.                                     |
| `no_answer ...`                                | The Worker didn't answer in time or couldn't be reached.                          |
| `http_401 unauthorised`                        | The token in Key Vault and the Worker's `RELAY_TOKEN` differ.                     |
| `http_403 recipient_not_allowed`               | `ALLOWED_TO` on the Worker doesn't include this address.                          |
| `http_502 E_...`                               | Cloudflare refused the message; the code is from its Email Sending documentation. |
| `not_one_recipient`, `empty_body`, `too_large` | The message isn't one the site should send.                                       |

## Turning email on, off, or limiting it

The Worker's `ALLOWED_TO` secret decides who can get email: a list of addresses for a test, `*` for
everyone, and nobody when it is unset. A change takes effect at once and needs no server restart.

To change the token, set the new value as `RELAY_TOKEN` and in `boinc-mail-relay`, then restart the
server. Messages fail with `http_401` in between. [ADR-0024](../../design/adr/0024-cloudflare-tunnel-and-r2-credentials.md)
(item 7) records why this shared token is allowed and what it can do.
