# Search words in the tunnel's error lines

**Status:** measured, filter changed · **Date:** January 2027 · **Measured on:** a test copy of the serving path, Caddy 2.6.2 and cloudflared 2026.10.6, 2 January 2027 · **Code:** `scripts/onprem/serving/run-cloudflared.sh`, `scripts/onprem/serving/Caddyfile`, [09 §9.4.2](../design/09-operations-security-cost.md) · **Issues:** #2901

## The question

Our logs must not hold a reader's search words or address. Caddy and cloudflared both write request data when a request fails, so both are set to drop it. Nobody had forced a failure at each of them and read the result.

## What we did

We ran the same Caddy and cloudflared programs as production in a test container, with the repository's `Caddyfile` and `run-cloudflared.sh`. A small stub stood in for the API, and a temporary tunnel address replaced the named tunnel. In each phase we broke one part only, sent six requests through the tunnel, and counted marker words and the sender's address in that time window. The markers were made for the run and sat in five places: a plain search, the `Referer` header, after an encoded quote (`%22`), after a raw backslash and after a raw quote. The status codes and the number of error lines showed that the errors came from the part we broke.

The first run used the filter as it was, which cut from a `?` to the next space, quote or backslash. The second run used the new filter, which cuts to the next space.

## What we measured

Each phase sent six requests. The counts were the same in both runs.

| Phase                              | Answers | Caddy error lines | cloudflared error lines |
| ---------------------------------- | ------- | ----------------- | ----------------------- |
| Everything working                 | 6 × 200 | 0                 | 0                       |
| API stopped                        | 6 × 502 | 6                 | 0                       |
| API drops the connection           | 6 × 502 | 6                 | 0                       |
| API stops in the middle of answers | 6 × 200 | 12                | 12                      |
| Caddy's port closed                | 6 × 502 | 0                 | 12                      |
| Caddy's port drops the connection  | 6 × 502 | 0                 | 12                      |
| Caddy's port stops mid-answer      | 6 × 200 | 0                 | 12                      |

Times a marker or the address appeared in the whole journal:

| What we looked for                        | Old filter | New filter |
| ----------------------------------------- | ---------- | ---------- |
| Plain search, `Referer`, or encoded quote | 0          | 0          |
| Word after a raw backslash                | 4          | 0          |
| Word after a raw quote                    | 4          | 0          |
| Sender's address                          | 0          | 0          |

All eight came from cloudflared, one of each kind in each of the four phases where it logged errors. Caddy's lines held none. With the filter taken out, the same count found four of the five markers, so it does detect a leak.

cloudflared puts the URL in quotes and writes a raw quote or backslash in it as `\"` or `\\`. The old filter stopped at that character and left the rest of the search in the line. The new one also removes the closing quote after the URL. The reason for the error stays.

First 16 digits of each marker's sha256, in the order plain, `Referer`, encoded quote, backslash, raw quote:

- old filter, 02:05:05 to 02:06:14 UTC: `65c57c76b7c0cba5`, `7ab16b199e54baa4`, `a93124f244feef43`, `8a2d035f1915d413`, `c8cfbb6b14d53fdb`
- new filter, 02:07:10 to 02:08:21 UTC: `ea732c715162c3d0`, `164c59182c45c010`, `b4007a02cf9fcccc`, `ba5e0cf0114a7649`, `ef778990b0708368`

## How to repeat it

Run this on a test copy only. Make a new random word for each marker, and write down the start time (`START=$(date +%s)`) before the first request. `$URL` is the tunnel's address.

```bash
get() { curl -sS --globoff --max-time 40 -o /dev/null -w '%{http_code}\n' "$@"; }
get "$URL/v1/hits?q=$PLAIN&state=GA"
get "$URL/?q=$PLAIN"
get -H "Referer: $URL/?q=$REFERER" "$URL/v1/status"
get "$URL/v1/hits?q=%22a%20$ENCODED%22"
get "$URL/v1/hits?q=a\\$BACKSLASH"
get "$URL/v1/hits?q=\"$QUOTE\""
```

A request the tunnel's edge refused before it reached us (`000` or `530`) is sent again. Send the six once per phase:

- **Stopped or port closed:** nothing listens on the port.
- **Drops the connection:** a listener reads the request headers and closes.
- **Stops in the middle:** it answers `200` with `Content-Length: 90000`, sends 20,000 bytes and closes.

The first three failures are behind Caddy, in the API's place. For the last three the tunnel points straight at the listener's port, in Caddy's place. The listener keeps `CF-Connecting-IP`, which is the sender's address to look for.

After each phase wait three seconds, then count. `$CADDY` and `$TUNNEL` are the two unit names, and `$PHASE` is the phase's start time in seconds. Matches are of the exact word, and each occurrence counts:

```bash
journalctl -u "$CADDY" --since "@$PHASE" -o cat --no-pager | grep -c '"level":"error"'
journalctl -u "$TUNNEL" --since "@$PHASE" -o cat --no-pager | grep -c ' ERR '
journalctl -u "$TUNNEL" --since "@$PHASE" -o cat --no-pager | grep -oF -- "$QUOTE" | wc -l
# at the end: every unit and every field, then files outside the journal
journalctl --since "@$START" -o json --all --no-pager | grep -oF -- "$QUOTE" | wc -l
grep -rlaF --exclude-dir=journal -- "$QUOTE" /var/log | wc -l
```

Repeat the marker counts for each marker and for the address. The last command found no file in either run. For the control, start cloudflared with its output sent straight to a file, close the port, send the six requests and count in that file.

## What is left

- The change takes effect when the new script is installed in production and the tunnel service restarts.
- The stub stood in for the API, so this says nothing about the API's own log lines.
- We did not count how often a real search was logged this way.
- A new cloudflared version can word its lines differently. A URL written with a raw space in it would get past this filter.
