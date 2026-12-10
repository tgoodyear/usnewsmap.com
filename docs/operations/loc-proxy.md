# LoC proxy (#2140) and the fetch queue (#1413)

All reads from loc.gov and its subdomains go through one budget per egress
address: 20 requests a minute, 12 for 24 hours after LoC pushes back, and
nothing at all while a hold is in force. The budget is the shared pacer
state file (#962). Two ways in use it:

- **Bulk work** (test-set builds, inventory sweeps, scan prefetch) goes on
  the fetch queue from #1413 (`scripts/onprem/fetch/`). The queue keeps
  the job until a slot is free, however long that takes.
- **Single reads** (a lookup, a page check, a script on a dev machine) go
  through the proxy: `usnm-ocr-worker loc-proxy`.

## The proxy

`GET /loc?url=<https URL on loc.gov>[&wait=<seconds>]`

- Only `https` URLs on `loc.gov` or a subdomain. Redirects are passed back,
  not followed.
- Answers are cached on disk by the SHA-256 of the URL. 2xx and 3xx answers
  are kept with no expiry; 404 and 410 expire after 7 days. The
  `X-USNM-Cache` header says `hit` or `miss`.
- A miss takes a slot from the shared budget. The caller waits up to
  `wait` seconds (default and cap: `--max-wait-secs`, 900). If the slot is
  further away, the proxy answers 503 with `Retry-After` and takes no slot.
  `wait=0` fails fast.
- While the budget is slowed, every miss gets 503 with `Retry-After` and
  nothing goes upstream.
- A challenge page, 403 or 429 from LoC puts a one-hour hold on the budget
  and slows it for 24 hours, for every client sharing it.
- Callers name themselves with `X-USNM-Caller` (a study id such as
  `chr-2128`). The log line has the name, the client address, the URL,
  the status, the bytes, the wait and whether it was a cache hit.
  `GET /loc/stats` returns counts per caller.
- Clients outside `--allow-net` get 403.

Example:

```sh
curl -fsS -H 'X-USNM-Caller: chr-2128' \
  "http://<proxy>/loc?url=$(jq -rn --arg u "$URL" '$u|@uri')&wait=600" -o page.jp2
```

## Science requirements

From the science coordinator, 10 December 2026:

- Science reads full JP2s and IIIF crops, ALTO text, item and batch JSON,
  and sometimes search results. Volume is tens to a few hundred pages per
  study build. Waiting minutes or hours is fine; jobs should wait rather
  than fail, with a fail-fast option for interactive checks.
- Test-set builds go through the fetch queue, not the proxy one page at a
  time.
- Anything a frozen test set references is kept indefinitely.
- Hugging Face, GitHub and the Wayback Machine are not LoC and do not use
  the LoC budget.

## Still to do

- Deploy the proxy next to the existing LoC clients so it shares their
  budget file.
- Block direct loc.gov traffic from development machines once their
  scripts use the proxy or the queue, with a day's notice to science.
- Point the science scripts at the proxy.
- Move scan prefetch onto the fetch queue and add the daily byte numbers
  (#1413).
