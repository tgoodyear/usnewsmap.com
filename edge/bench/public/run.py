#!/usr/bin/env python3
"""Runs your model over the open reading test's pictures and sends back what it read.

Your provider's key is read from MODEL_API_KEY and goes only to --endpoint. The site token comes from USNM_BENCH_TOKEN.
Stop it at any time: the next run carries on where this one stopped. Needs only Python 3.9 or later.
"""
import argparse, base64, http.client, json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request


TEXT_MAX = 8000   # the site counts UTF-16 units, so a letter outside the basic plane is two


class Refused(Exception):
    pass


class Blocked(Exception):
    """The provider's content filter turned one picture down."""


BLOCKED = re.compile(r"content[_ ](?:filter|policy|management policy)|responsibleaipolicy", re.I)


class SameSite(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only within one site: Python would send the key or token along to any other."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise SystemExit(f"{old.scheme}://{old.netloc} sends requests on to {new.scheme}://{new.netloc}; stopped so your key doesn't go there")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPEN = urllib.request.build_opener(SameSite).open


def units(text):
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def clip(text):
    """The text as far as the site takes it, and whether anything was cut."""
    if units(text) <= TEXT_MAX:
        return text, False
    return text.encode("utf-16-le", "surrogatepass")[:2 * TEXT_MAX].decode("utf-16-le", "ignore"), True


def total(*counts):
    """The sum, or None if the server gave none of them."""
    known = [c for c in counts if c is not None]
    return sum(known) if known else None


def call(url, body=None, headers=None, timeout=300, tries=5):
    data = None if body is None else json.dumps(body).encode()
    for n in range(tries):
        req = urllib.request.Request(url, data=data, headers={"content-type": "application/json", "user-agent": "open-reading-test/1", **(headers or {})})
        try:
            with OPEN(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:4000]
            if e.code in (400, 403, 422) and BLOCKED.search(text):
                raise Blocked(text[:300])
            text = text[:300]
            if e.code not in (408, 409, 429, 500, 502, 503, 504, 529) or n == tries - 1:
                raise SystemExit(f"{url.split('?')[0]} answered {e.code}: {text}") if e.code != 422 else Refused(text)
            wait = e.headers.get("retry-after", "")
            time.sleep(min(120, int(wait)) if wait.isdigit() else 2 ** (n + 1))
        except (OSError, http.client.HTTPException) as e:   # can't connect, timed out, or the connection dropped
            if n == tries - 1:
                raise SystemExit(f"can't reach {url.split('?')[0]}: {e}")
            time.sleep(2 ** (n + 1))


def read(a, key, instruction, image):
    """Returns text, status, tokens in, tokens out. A count the server doesn't give is None."""
    pic = base64.b64encode(image).decode()
    if a.provider == "anthropic":
        body = {"model": a.model, "max_tokens": a.max_tokens, "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": pic}}, {"type": "text", "text": instruction}]}], **a.extra}
        r = json.loads(call(a.endpoint.rstrip("/") + "/v1/messages", body, {"x-api-key": key, "anthropic-version": "2023-06-01"}))
        text = "".join(c.get("text", "") for c in r["content"] if c["type"] == "text")
        status = {"max_tokens": "cut_off", "refusal": "refused"}.get(r.get("stop_reason"), "ok")
        u = r.get("usage", {})
        return text, status, total(*(u.get(k) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))), u.get("output_tokens")
    body = {"model": a.model, a.max_tokens_name: a.max_tokens, "messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + pic}}, {"type": "text", "text": instruction}]}], **a.extra}
    r = json.loads(call(a.endpoint.rstrip("/") + "/chat/completions", body, {"authorization": "Bearer " + key} if key else {}))
    c = r["choices"][0]
    status = {"length": "cut_off", "content_filter": "refused"}.get(c.get("finish_reason"), "ok")
    if c["message"].get("refusal"):
        status = "refused"
    u = r.get("usage") or {}
    return c["message"].get("content") or "", status, u.get("prompt_tokens"), u.get("completion_tokens")


def boxed(answer):
    """Turns a JSON answer into plain text, boxes as fractions of the picture, and whether anything was cut to fit the site's limits.
    An answer that isn't such JSON keeps its text and has no boxes."""
    items, lines, size = [], [], 0
    m = re.search(r"\[.*\]", answer, re.S)
    try:
        rows = json.loads(m.group(0)) if m else None
    except ValueError:
        rows = None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get("text"), str) for r in rows):
        text, cut = clip(answer)
        return text, items, cut
    for r in rows:
        size += units(r["text"]) + 1
        if size > TEXT_MAX + 1 or len(items) == 1000:
            return "\n".join(lines) or clip(r["text"])[0], items, True
        lines.append(r["text"])
        b = r.get("box")
        if isinstance(b, list) and len(b) == 4 and all(type(v) in (int, float) and math.isfinite(v) for v in b):
            x0, y0, x1, y1 = (min(1, max(0, v / 1000)) for v in b)
            if x1 - x0 > 1e-4 and y1 - y0 > 1e-4:
                items.append([r["text"], x0, y0, x1, y1])
    return "\n".join(lines), items, False


def settings_json(text):
    v = json.loads(text)
    if not isinstance(v, dict):
        raise ValueError
    taken = {"model", "messages", "stream"} & set(v)
    if taken:
        raise argparse.ArgumentTypeError(f"can't set {', '.join(sorted(taken))}")
    return v


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--site", required=True)
    p.add_argument("--provider", required=True, choices=["openai", "anthropic"], help="openai covers every server with an OpenAI-style API, such as vLLM, Ollama and llama.cpp")
    p.add_argument("--endpoint", required=True, help="for openai, up to and including /v1; for anthropic, the host")
    p.add_argument("--model", required=True)
    p.add_argument("--where", required=True, help="a name for the service the model runs on, such as openai or my-server. "
                   "Everyone sees it. Use another name for each service, and the same one each time you go on with a model")
    p.add_argument("--count", type=int, default=50, help="pictures to read in this run")
    p.add_argument("--lang", help="only this language, for example ger")
    p.add_argument("--boxes", action="store_true", help="also ask for a box round each line; counts as a different model from a run without it")
    p.add_argument("--max-tokens", type=int, default=4096)
    p.add_argument("--max-tokens-name", default="max_tokens", help="some models want max_completion_tokens")
    p.add_argument("--extra", type=settings_json, default={}, help='more request settings as JSON, for example \'{"temperature": 0}\'')
    p.add_argument("--price-in", type=float, help="dollars per million input tokens")
    p.add_argument("--price-out", type=float, help="dollars per million output tokens")
    p.add_argument("--max-cost", type=float, help="stop once another picture could pass this many dollars; needs both prices. "
                   "The first picture and requests the provider bills although they failed can go a little over")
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
    settings = {"max_tokens": a.max_tokens, **({"boxes": "line"} if a.boxes else {}), **a.extra}
    model = json.loads(call(site + "/api/models", {"name": a.model, "provider": a.where, "settings": settings, "terms": True}, auth))["model"]
    done, spent, dearest = 0, 0.0, 0.0
    full = a.extra.get(a.max_tokens_name if a.provider == "openai" else "max_tokens", a.max_tokens) * (a.price_out or 0) / 1e6   # the longest answer
    while done < a.count:
        q = f"{site}/api/batch?model={model}&size={min(20, a.count - done)}" + (f"&lang={urllib.parse.quote(a.lang)}" if a.lang else "")
        batch = json.loads(call(q, headers=auth))
        if not batch["items"]:
            print("nothing left to read")
            break
        for item in batch["items"]:
            # The next picture is taken to cost the dearest input so far and the longest answer the settings allow.
            if a.max_cost is not None and spent + dearest + full > a.max_cost:
                raise SystemExit(f"stopped at ${spent:.4f}: the next picture could pass --max-cost")
            picture = call(site + item["image"], headers=auth)
            try:
                text, status, tin, tout = read(a, key, batch["box_instruction" if a.boxes else "instruction"], picture)
            except Refused as e:
                raise SystemExit(f"{a.endpoint} answered 422: {e}")
            except Blocked as e:
                print(f"\nthe provider's filter turned this picture down: {e}", file=sys.stderr)
                text, status, tin, tout = "", "refused", None, None   # it may still be charged for
            blind = priced and (tin is None or tout is None)
            if priced and not blind:
                spent, dearest = spent + (tin * a.price_in + tout * a.price_out) / 1e6, max(dearest, tin * a.price_in / 1e6)
            extra = {}
            if not a.boxes:
                text, cut = clip(text)
            else:
                text, items, cut = boxed(text)
                extra = {"boxes": {"unit": "line", "source": "native", "items": items}}
            body = {"model": model, "task": item["task"], "text": text, "status": "cut_off" if cut and status == "ok" else status, "tokens_in": tin, "tokens_out": tout, **extra}
            # What the site won't take goes in without its boxes, and failing that as an empty reading, so the picture still counts.
            bare = {**body, "boxes": {**extra["boxes"], "items": []}} if a.boxes else body
            for attempt in ([body, bare] if a.boxes else [body]) + [{**bare, "text": "", "status": "refused"}]:
                try:
                    call(site + "/api/readings", attempt, auth)
                    break
                except Refused as e:
                    print(f"\nnot accepted: {e}", file=sys.stderr)
            done += 1
            if blind and a.max_cost is not None:
                raise SystemExit(f"\nstopped after {done}: {a.endpoint} doesn't say how many tokens it used, so --max-cost can't be kept")
            if blind:
                priced = False
            if done == 5 and priced:
                print(f"\nabout ${spent / 5 * a.count:.2f} for {a.count} pictures at this rate")
            print(f"\r{done} of {a.count}" + (f", ${spent:.4f}" if priced else ""), end="", flush=True)
    print()


if __name__ == "__main__":
    main()
