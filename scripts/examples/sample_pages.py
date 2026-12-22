#!/usr/bin/env python3
"""Sample matching pages for each example search, for its written summary.

For every example in the live sitemap, read the example's summary from the
public API, then up to SAMPLE pages spread over its places in proportion to
their hits (at least one page from each of the top places, best matches
first). Writes one JSON file per example with the pages' dates, titles,
places and OCR snippets. A file that exists is skipped, so a run can stop and
resume. SUMMARIES.md says how the summaries are written from them. Requests
are spaced out to stay well inside the API's rate limit.

    python3 scripts/examples/sample_pages.py --out-dir DIR [--base URL] [--only ID ...]
"""

import argparse
import json
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

SAMPLE = 240
MAX_PLACES = 60
PAGE_LIMIT = 50  # the most /v1/hits returns at once
PAUSE = 0.8
COMPUTING_WAIT = 600
REPO = pathlib.Path(__file__).resolve().parents[2]


def get(base, path, params):
    url = f"{base}{path}?{urllib.parse.urlencode(params, doseq=True)}"
    req = urllib.request.Request(url, headers={"User-Agent": "usnewsmap-example-sampler"})
    waited = 0
    attempt = 0
    while True:
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                if resp.status != 202:
                    return json.load(resp)
                # The API is still computing: the body has no results yet.
                wait = max(1, int(resp.headers.get("Retry-After") or 2))
            if waited >= COMPUTING_WAIT:
                raise TimeoutError(f"still computing after {waited} s: {url}")
            time.sleep(wait)
            waited += wait
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 3:
                attempt += 1
                time.sleep(30 * attempt)
                continue
            raise
        finally:
            time.sleep(PAUSE)  # set from --pause in main


def allocate(places, n=SAMPLE, cap=MAX_PLACES):
    """Pages per place: one each for the top places, the rest by hits.

    No place is given more pages than it has hits; what it can't fill goes to
    the places with hits left, most hits first.
    """
    top = sorted((p for p in places if p["hits"] > 0), key=lambda p: (-p["hits"], p["place_id"]))[:cap]
    share = {p["place_id"]: 1 for p in top[:n]}
    left = n - len(share)
    spare = left
    total = sum(p["hits"] for p in top)
    for p in top[:n]:
        extra = min(left, spare * p["hits"] // total, p["hits"] - 1)
        share[p["place_id"]] += extra
        left -= extra
    while left > 0:
        room = [p["place_id"] for p in top if share.get(p["place_id"], 0) < p["hits"]]
        if not room:
            break
        for pid in room[:left]:
            share[pid] += 1
        left -= len(room[:left])
    return share


def hits(base, params, place_id, k):
    """The place's best `k` matching pages, read in as many requests as it takes."""
    items, place, cursor = [], {}, None
    while len(items) < k:
        page = {**params, "place": place_id, "limit": min(PAGE_LIMIT, k - len(items)), "sort": "relevant"}
        if cursor:
            page["cursor"] = cursor
        res = get(base, "/v1/hits", page)
        place = place or res.get("place") or {}
        items += res.get("items", [])
        cursor = res.get("next_cursor")
        if not cursor or not res.get("items"):
            break
    return place, items


def clean(snippet):
    text = re.sub(r"</?mark>", "", snippet)
    for a, b in (("&quot;", '"'), ("&#39;", "'"), ("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&")):
        text = text.replace(a, b)
    return text


def main():
    global PAUSE
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--base", default="https://usnewsmap.com")
    ap.add_argument("--sitemap", default="https://usnewsmap.com/sitemap.xml",
                    help="URL or file listing the examples to sample")
    ap.add_argument("--pause", type=float, default=PAUSE,
                    help="seconds between requests; lower for a local API")
    ap.add_argument("--only", nargs="*")
    args = ap.parse_args()
    PAUSE = args.pause
    out = pathlib.Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    examples = json.loads((REPO / "web/src/examples.json").read_text())
    if pathlib.Path(args.sitemap).exists():
        sitemap = pathlib.Path(args.sitemap).read_text()
    else:
        with urllib.request.urlopen(args.sitemap, timeout=60) as resp:
            sitemap = resp.read().decode()
    listed = set(re.findall(r"/examples/([^<\"/]+)</loc>", sitemap))
    for ex in examples:
        if ex["id"] not in listed or (args.only and ex["id"] not in args.only):
            continue
        path = out / f"{ex['id']}.json"
        if path.exists():
            continue
        params = dict(urllib.parse.parse_qsl(ex["aggregate"]))
        agg = get(args.base, "/v1/aggregate", params)
        if (agg.get("total") or {}).get("hits") is None:
            raise ValueError(f"no total for {ex['id']}: {str(agg)[:200]}")
        hits_params = {k: v for k, v in params.items() if k != "bucket"}
        pages = []
        cols = agg.get("places") or {}
        places = [{"place_id": i, "hits": h} for i, h in zip(cols.get("id", []), cols.get("hits", []))]
        for pid, k in allocate(places).items():
            place, items = hits(args.base, hits_params, pid, k)
            for item in items:
                pages.append({
                    "doc_id": item["doc_id"],
                    "date": item["date"],
                    "title": item.get("title"),
                    "place": ", ".join(x for x in (place.get("name"), place.get("state")) if x),
                    "snippets": [clean(s) for s in item.get("snippets", [])],
                })
        pages.sort(key=lambda p: p["date"])
        record = {
            "id": ex["id"],
            "title": ex["title"],
            "blurb": ex.get("blurb"),
            "query": params,
            "index_version": agg.get("index_version"),
            "total": {k: agg.get("total", {}).get(k) for k in ("hits", "places", "papers", "days")},
            "languages": dict(zip((agg.get("languages") or {}).get("code", []), (agg.get("languages") or {}).get("hits", []))),
            "pages": pages,
        }
        path.write_text(json.dumps(record, ensure_ascii=False, indent=1))
        print(ex["id"], len(pages), flush=True)


if __name__ == "__main__":
    main()
