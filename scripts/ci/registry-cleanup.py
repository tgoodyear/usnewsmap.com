#!/usr/bin/env python3
"""Deletes old commit builds of the images CI publishes from main.

    registry-cleanup.py --registry NAME --resource-group RG --settings infra/env/prod.json
        [--keep-days 7] [--keep-newest 10] [--delete]

Without --delete it only says what would go. CI pushes the API, ingest and Japanese OCR
images for every merge, each under its commit's tag, and nothing else removes them. Other
repositories (the BOINC images, Quickwit) are never read or changed.

A tagged image stays when any of these holds:
  - it has a tag that isn't a 40-digit commit, such as `main`;
  - it was pushed or tagged in the last --keep-days days;
  - it's one of the repository's --keep-newest newest tagged images;
  - a container app in --resource-group, or one of its active revisions, names it by tag or digest;
  - a *_IMAGE_TAG setting in --settings names its tag;
  - it or one of its tags is locked (deleteEnabled or writeEnabled is false).
So does every manifest a kept image lists. Builds that change nothing share a manifest
between commits, which is why this isn't `acr purge`: that deletes a shared manifest along
with the first old commit that lists it, and breaks the newer ones (acr-cli, 28 December 2026).
Untagged manifests nothing kept lists go once they are --keep-days days old.

Any read that fails, or an image in use that the registry doesn't have, stops the run before
the first delete, and a delete that fails ends it. On-prem serving isn't asked: it follows
`main`. A build held there by hand needs a lock (scripts/onprem/serving/README.md).
"""

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REPOSITORIES = ("usnewsmap-api", "usnewsmap-ingest", "usnewsmap-ja-ocr")
COMMIT = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)


def az(*args):
    out = subprocess.run(["az", *args, "-o", "json"], check=True, stdout=subprocess.PIPE, text=True).stdout
    return json.loads(out)


def when(text):
    """An ACR time; it has up to seven decimals, which fromisoformat can't take."""
    return dt.datetime.fromisoformat(re.sub(r"\.\d+", "", text).replace("Z", "+00:00"))


def is_locked(entry):
    """ACR refuses to delete a manifest or tag when either of these is off."""
    a = entry["changeableAttributes"]
    return not (a["deleteEnabled"] and a["writeEnabled"])


class Registry:
    """The registry's data-plane API, signed in as whoever `az` is."""

    def __init__(self, name):
        self.host = f"{name}.azurecr.io"
        self.refresh = az("acr", "login", "--name", name, "--expose-token")["accessToken"]
        self.tokens = {}

    def token(self, repo):
        token, expires = self.tokens.get(repo, ("", 0))
        if time.monotonic() > expires:
            form = {
                "grant_type": "refresh_token",
                "service": self.host,
                "scope": f"repository:{repo}:pull,delete,metadata_read",
                "refresh_token": self.refresh,
            }
            with urllib.request.urlopen(
                f"https://{self.host}/oauth2/token", urllib.parse.urlencode(form).encode(), timeout=60
            ) as r:
                token = json.load(r)["access_token"]
            self.tokens[repo] = (token, time.monotonic() + 1800)
        return token

    def call(self, method, repo, path, accept="application/json"):
        headers = {"Authorization": f"Bearer {self.token(repo)}", "Accept": accept}
        request = urllib.request.Request(f"https://{self.host}{path}", method=method, headers=headers)
        with urllib.request.urlopen(request, timeout=60) as r:
            body = r.read()
        return json.loads(body) if body else None

    def entries(self, repo, kind, key):
        """Every entry of repo's _manifests or _tags list, whose pages continue after `key`."""
        found, last = [], ""
        while True:
            query = urllib.parse.urlencode({"n": 500, **({"last": last} if last else {})})
            page = self.call("GET", repo, f"/acr/v1/{repo}/_{kind}?{query}").get(kind) or []
            # Only an empty page is the end: ACR may return fewer than it was asked for.
            if not page:
                return found
            found += page
            last = page[-1][key]

    def manifests(self, repo):
        """Every manifest of repo, with `locked`, and the digests an index lists as `children`."""
        # A tag has its own lock, which its manifest doesn't show.
        locked = {t["digest"] for t in self.entries(repo, "tags", "name") if is_locked(t)}
        found = self.entries(repo, "manifests", "digest")
        for m in found:
            m["locked"] = m["digest"] in locked or is_locked(m)
            m["children"] = []
            if m["mediaType"] in INDEX_TYPES:
                index = self.call("GET", repo, f"/v2/{repo}/manifests/{m['digest']}", m["mediaType"])
                m["children"] = [c["digest"] for c in index["manifests"]]
        return found

    def delete(self, repo, digest):
        self.call("DELETE", repo, f"/v2/{repo}/manifests/{digest}")


def references(host, group, settings):
    """{repo: tags and digests container apps run}, and the tags the settings pin."""
    used = {repo: set() for repo in REPOSITORIES}
    for app in az("containerapp", "list", "--resource-group", group):
        # After a roll that failed, the app names the new image and an older revision still serves.
        revisions = az("containerapp", "revision", "list", "--resource-group", group, "--name", app["name"])
        for template in [r["properties"]["template"] for r in (app, *revisions)]:
            for c in (template.get("containers") or []) + (template.get("initContainers") or []):
                server, _, image = c["image"].partition("/")
                repo, sep, ref = image.partition("@") if "@" in image else image.partition(":")
                repo = repo.split(":")[0]
                if server == host and repo in used:
                    used[repo].add(ref if sep else "latest")
    with open(settings, encoding="utf-8") as f:
        pins = {v for k, v in json.load(f).items() if k.endswith("_IMAGE_TAG") and v}
    return used, pins


def plan(manifests, used, pins, cutoff, newest):
    """(digests to delete, tagged ones first; {digest: why it stays} of the tagged ones)."""
    by_digest = {m["digest"]: m for m in manifests}
    tagged = [m for m in manifests if m.get("tags")]
    names = set(by_digest) | {t for m in tagged for t in m["tags"]}
    if missing := used - names:
        raise SystemExit(f"error: in use but not in the registry: {', '.join(sorted(missing))}")
    recent = sorted(tagged, key=lambda m: when(m["lastUpdateTime"]), reverse=True)[:newest]
    recent = {m["digest"] for m in recent}

    def reason(m):
        tags = set(m.get("tags") or [])
        if m["locked"]:
            return "locked"
        if (tags | {m["digest"]}) & used:
            return "in use"
        if tags & pins:
            return "pinned"
        if any(not COMMIT.fullmatch(t) for t in tags):
            return "named tag"
        if m["digest"] in recent:
            return "newest"
        if when(m["lastUpdateTime"]) >= cutoff:
            return "recent"
        return ""

    why = {m["digest"]: r for m in manifests if (r := reason(m))}
    keep, queue = set(), list(why)
    while queue:
        d = queue.pop()
        if d not in keep:
            keep.add(d)
            queue += by_digest[d]["children"] if d in by_digest else []
    gone = [m for m in manifests if m["digest"] not in keep]
    # An index before what it lists: an interrupted run leaves strays for the next one, never a
    # tagged image with a piece missing.
    gone.sort(key=lambda m: (not m.get("tags"), not m["children"]))
    return [m["digest"] for m in gone], {m["digest"]: why[m["digest"]] for m in tagged if m["digest"] in why}


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--registry", required=True, help="the registry's name, as in NAME.azurecr.io")
    p.add_argument("--resource-group", required=True)
    p.add_argument("--settings", required=True, help="the environment's settings file")
    p.add_argument("--keep-days", type=int, default=7)
    p.add_argument("--keep-newest", type=int, default=10)
    p.add_argument("--delete", action="store_true")
    a = p.parse_args()
    if a.keep_days < 1 or a.keep_newest < 1:
        p.error("--keep-days and --keep-newest must be at least 1")

    registry = Registry(a.registry)
    used, pins = references(registry.host, a.resource_group, a.settings)
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=a.keep_days)
    plans = {}
    for repo in REPOSITORIES:
        manifests = registry.manifests(repo)
        gone, why = plan(manifests, used[repo], pins, cutoff, a.keep_newest)
        plans[repo] = gone
        tags = {m["digest"]: m.get("tags") or [] for m in manifests}
        old = [d for d in gone if tags[d]]
        print(f"{repo}: {len(why)} images stay, {len(old)} go ({len(gone)} of {len(manifests)} manifests)")
        for d, r in why.items():
            if r not in ("newest", "recent"):
                print(f"  stays, {r}: {' '.join(tags[d])}")
        for d in old:
            print(f"  {'deleting' if a.delete else 'would delete'} {' '.join(tags[d])} {d}")
    if not a.delete:
        print("Dry run: nothing was deleted.")
        return 0
    done = 0
    for repo, gone in plans.items():
        for d in gone:
            try:
                registry.delete(repo, d)
            except urllib.error.HTTPError as e:
                # Going on could delete what an index that is still there lists.
                if e.code != 404:
                    print(f"::error::{repo}@{d}: HTTP {e.code}. Stopped after {done} manifests; run it again.")
                    return 1
            done += 1
    print(f"Deleted {done} manifests.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
