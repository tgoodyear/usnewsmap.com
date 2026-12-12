# LoC proxy (#2140) and the fetch queue (#1413)

All reads from loc.gov and its subdomains should share one budget per
egress address: 20 requests a minute, 12 for 24 hours after LoC pushes
back, and nothing at all while a hold is in force. Today two budget
backends exist, and they don't share limits or slow-downs:

- The **pacer state file** (#962). The page fetchers, the bulk prefetch
  and this proxy all use it, so they share one budget when they run on the
  same host with the same file.
- The **fetch queue** from #1413 (`scripts/onprem/fetch/`) keeps its budgets
  in PostgreSQL. Work there doesn't count against the pacer file, and a
  push-back there doesn't slow it.

Until the two share budget state, keep bulk page work (test-set builds,
inventory sweeps, scan prefetch) on the pacer-backed page fetchers, and use
the proxy for single reads (a lookup, a page check, a script on a dev
machine): `usnm-ocr-worker loc-proxy`. Run the proxy on the host that holds
the pacer file.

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
  The check and the reservation happen under the pacer file's lock.
  `wait=0` takes a slot that is free now and otherwise fails fast.
- While the budget is slowed, slots come at the slow rate, as for every
  other client of the pacer file. While a hold is in force, no slot comes
  before it ends.
- Requests for the same URL at the same time share one upstream fetch; the
  others wait for it and read the cache.
- Answers are read up to `--max-bytes`, with or without a
  `Content-Length`; a longer one gets 502 and isn't cached. A cached answer
  over the cap the proxy now runs with (kept under a larger one) also gets 502.
- A challenge (a `cf-mitigated: challenge` header, or a Cloudflare HTML
  page with status 403, 429 or 503), 403 or 429 from LoC puts a one-hour hold on the budget
  and slows it for 24 hours, for every client sharing it.
- Callers name themselves with `X-USNM-Caller` (a study id such as
  `chr-2128`). The log line has the name, the client address, the URL,
  the status, the bytes, the wait and whether it was a cache hit.
  `GET /loc/stats` returns counts per caller.
- Clients outside `--allow-net` get 403, on `/loc` and `/loc/stats`.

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
- Test-set builds are bulk work: they belong on a queue, not the proxy one
  page at a time (see above for which queue shares the budget today).
- Anything a frozen test set references is kept indefinitely.
- Hugging Face, GitHub and the Wayback Machine are not LoC and do not use
  the LoC budget.

## Still to do

- Deploy the proxy next to the existing LoC clients so it shares their
  budget file.
- Block direct loc.gov traffic from development machines once their
  scripts use the proxy or the queue, with a day's notice to science.
- Point the science scripts at the proxy.
- Share budget state between the pacer file and the #1413 fetch queue,
  then move scan prefetch onto the fetch queue and add the daily byte
  numbers (#1413).
