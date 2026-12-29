#!/usr/bin/env python3
"""Runs your model over the open reading test's pictures and sends back what it read.

Your provider's key is read from MODEL_API_KEY and goes only to --endpoint. The site token comes from USNM_BENCH_TOKEN.
Stop it at any time: the next run carries on where this one stopped. Needs only Python 3.9 or later.
"""
import argparse, base64, json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request


class Refused(Exception):
    pass


def call(url, body=None, headers=None, timeout=300, tries=5):
    data = None if body is None else json.dumps(body).encode()
    for n in range(tries):
        req = urllib.request.Request(url, data=data, headers={"content-type": "application/json", "user-agent": "open-reading-test/1", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:300]
            if e.code not in (408, 409, 429, 500, 502, 503, 504, 529) or n == tries - 1:
                raise SystemExit(f"{url.split('?')[0]} answered {e.code}: {text}") if e.code != 422 else Refused(text)
            wait = e.headers.get("retry-after", "")
            time.sleep(min(120, int(wait)) if wait.isdigit() else 2 ** (n + 1))
        except (urllib.error.URLError, TimeoutError) as e:
            if n == tries - 1:
                raise SystemExit(f"can't reach {url.split('?')[0]}: {e}")
            time.sleep(2 ** (n + 1))


def read(a, key, instruction, image):
    """Returns text, status, tokens in, tokens out."""
    pic = base64.b64encode(image).decode()
    if a.provider == "anthropic":
        body = {"model": a.model, "max_tokens": a.max_tokens, "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": pic}}, {"type": "text", "text": instruction}]}], **a.extra}
        r = json.loads(call(a.endpoint.rstrip("/") + "/v1/messages", body, {"x-api-key": key, "anthropic-version": "2023-06-01"}))
        text = "".join(c.get("text", "") for c in r["content"] if c["type"] == "text")
        status = {"max_tokens": "cut_off", "refusal": "refused"}.get(r.get("stop_reason"), "ok")
        u = r.get("usage", {})
        return text, status, sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")), u.get("output_tokens") or 0
    body = {"model": a.model, a.max_tokens_name: a.max_tokens, "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + pic}}, {"type": "text", "text": instruction}]}], **a.extra}
    r = json.loads(call(a.endpoint.rstrip("/") + "/chat/completions", body, {"authorization": "Bearer " + key} if key else {}))
    c = r["choices"][0]
    status = {"length": "cut_off", "content_filter": "refused"}.get(c.get("finish_reason"), "ok")
    if c["message"].get("refusal"):
        status = "refused"
    u = r.get("usage") or {}
    return c["message"].get("content") or "", status, u.get("prompt_tokens") or 0, u.get("completion_tokens") or 0


def boxed(answer):
    """Turns a JSON answer into plain text and boxes as fractions of the picture. An answer that isn't such JSON keeps its text and has no boxes."""
    items, lines = [], []
    m = re.search(r"\[.*\]", answer, re.S)
    try:
        rows = json.loads(m.group(0)) if m else None
    except ValueError:
        rows = None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("text"), str) for r in rows):
        return answer, items
    for r in rows:
        lines.append(r["text"])
        b = r.get("box")
        if isinstance(b, list) and len(b) == 4 and all(type(v) in (int, float) and math.isfinite(v) for v in b):
            x0, y0, x1, y1 = (min(1, max(0, v / 1000)) for v in b)
            if x1 - x0 > 1e-4 and y1 - y0 > 1e-4:
                items.append([r["text"], x0, y0, x1, y1])
    return "\n".join(lines), items[:1000]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--site", required=True)
    p.add_argument("--provider", required=True, choices=["openai", "anthropic"], help="openai covers every server with an OpenAI-style API, such as vLLM, Ollama and llama.cpp")
    p.add_argument("--endpoint", required=True, help="for openai, up to and including /v1; for anthropic, the host")
    p.add_argument("--model", required=True)
    p.add_argument("--where", help="where the model runs, as shown in the results (default: the endpoint's host)")
    p.add_argument("--count", type=int, default=50, help="pictures to read in this run")
    p.add_argument("--lang", help="only this language, for example ger")
    p.add_argument("--boxes", action="store_true", help="also ask for a box round each line; counts as a different model from a run without it")
    p.add_argument("--max-tokens", type=int, default=4096)
    p.add_argument("--max-tokens-name", default="max_tokens", help="some models want max_completion_tokens")
    p.add_argument("--extra", type=json.loads, default={}, help='more request settings as JSON, for example \'{"temperature": 0}\'')
    p.add_argument("--price-in", type=float, help="dollars per million input tokens")
    p.add_argument("--price-out", type=float, help="dollars per million output tokens")
    p.add_argument("--max-cost", type=float, help="stop before this many dollars; needs both prices")
    p.add_argument("--accept-terms", action="store_true", help="confirm that your account's terms let you share the model's output")
    a = p.parse_args()
    token, key = os.environ.get("USNM_BENCH_TOKEN"), os.environ.get("MODEL_API_KEY", "")
    if not token:
        p.error("set USNM_BENCH_TOKEN")
    priced = a.price_in is not None and a.price_out is not None
    if a.max_cost is not None and not priced:
        p.error("--max-cost needs --price-in and --price-out")
    if not a.accept_terms and input("Do your account's terms let you share this model's output publicly? [y/N] ").strip().lower() != "y":
        raise SystemExit("stopped")
    site, auth = a.site.rstrip("/"), {"authorization": "Bearer " + token}
    host = a.where or urllib.parse.urlparse(a.endpoint).hostname
    settings = {"max_tokens": a.max_tokens, **({"boxes": "line"} if a.boxes else {}), **a.extra}
    model = json.loads(call(site + "/api/models", {"name": a.model, "provider": host, "settings": settings, "terms": True}, auth))["model"]
    done, spent, worst = 0, 0.0, 0.0
    while done < a.count:
        q = f"{site}/api/batch?model={model}&size={min(20, a.count - done)}" + (f"&lang={urllib.parse.quote(a.lang)}" if a.lang else "")
        batch = json.loads(call(q, headers=auth))
        if not batch["items"]:
            print("nothing left to read")
            break
        for item in batch["items"]:
            # Stops while the dearest picture so far would still fit, so one more can't pass the limit unless it costs more than any before.
            if a.max_cost is not None and spent + worst > a.max_cost:
                raise SystemExit(f"stopped at ${spent:.4f}: the next picture could pass --max-cost")
            picture = call(site + item["image"], headers=auth)
            try:
                text, status, tin, tout = read(a, key, batch["box_instruction" if a.boxes else "instruction"], picture)
            except Refused as e:
                raise SystemExit(f"{a.endpoint} answered 422: {e}")
            if priced:
                cost = (tin * a.price_in + tout * a.price_out) / 1e6
                spent, worst = spent + cost, max(worst, cost)
            extra = {}
            if a.boxes:
                text, items = boxed(text)
                extra = {"boxes": {"unit": "line", "source": "native", "items": items}}
            body = {"model": model, "task": item["task"], "text": text[:8000], "status": status, "tokens_in": tin, "tokens_out": tout, **extra}
            try:
                call(site + "/api/readings", body, auth)
            except Refused as e:
                print(f"\nnot accepted: {e}", file=sys.stderr)
                call(site + "/api/readings", {**body, "text": "", "status": "refused", **({"boxes": {**extra["boxes"], "items": []}} if a.boxes else {})}, auth)
            done += 1
            if done == 5 and priced:
                print(f"\nabout ${spent / 5 * a.count:.2f} for {a.count} pictures at this rate")
            print(f"\r{done} of {a.count}" + (f", ${spent:.4f}" if priced else ""), end="", flush=True)
    print()


if __name__ == "__main__":
    main()
