"""scripts/ci/registry-cleanup.py: old builds go, and nothing an image that stays needs."""

import contextlib
import datetime as dt
import importlib.util
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("registry_cleanup", ROOT / "scripts/ci/registry-cleanup.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

NOW = dt.datetime.now(dt.timezone.utc)
CUTOFF = NOW - dt.timedelta(days=7)


def commit(n):
    return f"{n:040x}"


def manifest(digest, age, tags=(), children=(), locked=False):
    m = {
        "digest": digest,
        "lastUpdateTime": (NOW - dt.timedelta(days=age)).strftime("%Y-%m-%dT%H:%M:%S.1234567Z"),
        "locked": locked,
        "children": list(children),
    }
    return {**m, "tags": list(tags)} if tags else m


def plan(manifests, used=(), pins=(), newest=1):
    return mod.plan(manifests, set(used), set(pins), CUTOFF, newest)


class Plan(unittest.TestCase):
    def test_old_builds_go_and_the_newest_stay(self):
        ms = [manifest(f"d{n}", 10 + n, [commit(n)]) for n in range(4)]
        gone, why = plan(ms, newest=2)
        self.assertEqual(gone, ["d2", "d3"])
        self.assertEqual(why, {"d0": "newest", "d1": "newest"})

    def test_what_protects_an_old_build(self):
        ms = [
            manifest("new", 1, [commit(1)]),
            manifest("recent", 6, [commit(2)]),
            manifest("main", 30, [commit(3), "main"]),
            manifest("tag-in-use", 30, [commit(4)]),
            manifest("digest-in-use", 30, [commit(5)]),
            manifest("pinned", 30, [commit(6)]),
            manifest("locked", 30, [commit(7)], locked=True),
            manifest("old", 30, [commit(8)]),
        ]
        gone, why = plan(ms, used=[commit(4), "digest-in-use"], pins=[commit(6)])
        self.assertEqual(gone, ["old"])
        self.assertEqual(
            why,
            {
                "new": "newest",
                "recent": "recent",
                "main": "named tag",
                "tag-in-use": "in use",
                "digest-in-use": "in use",
                "pinned": "pinned",
                "locked": "locked",
            },
        )

    def test_a_manifest_shared_with_an_image_that_stays_is_kept(self):
        ms = [
            manifest("shared", 30),
            manifest("only-old", 30),
            manifest("old", 30, [commit(1)], ["shared", "only-old"]),
            manifest("new", 1, [commit(2)], ["shared"]),
        ]
        self.assertEqual(plan(ms)[0], ["old", "only-old"])

    def test_strays_go_only_when_old(self):
        ms = [manifest("new", 1, [commit(1)]), manifest("stray", 30), manifest("fresh-stray", 0)]
        self.assertEqual(plan(ms)[0], ["stray"])

    def test_an_image_in_use_that_is_missing_stops_the_run(self):
        with self.assertRaisesRegex(SystemExit, "in use but not in the registry"):
            plan([manifest("new", 1, [commit(1)])], used=[commit(9)])

    def test_untagged_index_goes_before_its_children(self):
        ms = [
            manifest("child", 30),
            manifest("index", 30, (), ["child"]),
            manifest("new", 1, [commit(1)]),
            manifest("old", 30, [commit(2)]),
        ]
        self.assertEqual(plan(ms)[0], ["old", "index", "child"])


class References(unittest.TestCase):
    def test_tags_digests_and_pins(self):
        images = [
            f"r.azurecr.io/usnewsmap-api:{commit(1)}",
            "r.azurecr.io/usnewsmap-api@sha256:aa",
            f"r.azurecr.io/usnewsmap-ingest:{commit(2)}@sha256:bb",
            "r.azurecr.io/quickwit/quickwit-usnm@sha256:cc",
            f"other.azurecr.io/usnewsmap-api:{commit(3)}",
        ]
        apps = [{"properties": {"template": {"containers": [{"image": i} for i in images], "initContainers": None}}}]
        apps[0]["name"] = "api"
        serving = f"r.azurecr.io/usnewsmap-ja-ocr:{commit(5)}"
        revisions = [{"properties": {"template": {"containers": None, "initContainers": [{"image": serving}]}}}]

        def az(*args):
            return revisions if "revision" in args else apps

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(mod, "az", az):
            settings = Path(tmp) / "prod.json"
            settings.write_text(json.dumps({"USNM_API_IMAGE_TAG": commit(4), "USNM_REGION": "x"}))
            used, pins = mod.references("r.azurecr.io", "rg", settings)
        self.assertEqual(used["usnewsmap-api"], {commit(1), "sha256:aa"})
        self.assertEqual(used["usnewsmap-ingest"], {"sha256:bb"})
        self.assertEqual(used["usnewsmap-ja-ocr"], {commit(5)})
        self.assertEqual(pins, {commit(4)})


class Locks(unittest.TestCase):
    def test_a_lock_on_the_manifest_or_a_tag_counts(self):
        def entry(delete=True, write=True, **more):
            return {"changeableAttributes": {"deleteEnabled": delete, "writeEnabled": write}, **more}

        registry = mod.Registry.__new__(mod.Registry)
        lists = {
            "tags": [entry(digest="a"), entry(digest="b", delete=False)],
            "manifests": [entry(digest=d, mediaType="image") for d in "ab"]
            + [entry(digest="c", mediaType="image", write=False)],
        }
        registry.entries = lambda repo, kind, key: lists[kind]
        self.assertEqual({m["digest"]: m["locked"] for m in registry.manifests("r")}, {"a": False, "b": True, "c": True})


class Entries(unittest.TestCase):
    def test_reads_on_after_a_short_page(self):
        registry = mod.Registry.__new__(mod.Registry)
        pages = {None: ["a", "b"], "b": ["c"], "c": []}

        def call(method, repo, path):
            last = dict(p.split("=") for p in path.split("?")[1].split("&")).get("last")
            return {"tags": [{"name": n} for n in pages[last]]}

        registry.call = call
        self.assertEqual([t["name"] for t in registry.entries("r", "tags", "name")], ["a", "b", "c"])


class Main(unittest.TestCase):
    def run_main(self, *flags, missing=False, error=None):
        registry = mock.Mock(host="r.azurecr.io")
        registry.delete.side_effect = error
        registry.manifests.return_value = [manifest("new", 1, [commit(1)]), manifest("old", 30, [commit(2)])]
        # The last repository read is the one that has a problem.
        used = {r: set() for r in mod.REPOSITORIES}
        if missing:
            used[mod.REPOSITORIES[-1]] = {commit(9)}
        argv = ["x", "--registry", "r", "--resource-group", "g", "--settings", "s", "--keep-newest", "1", *flags]
        with (
            mock.patch.object(mod, "Registry", return_value=registry),
            mock.patch.object(mod, "references", return_value=(used, set())),
            mock.patch("sys.argv", argv),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            try:
                mod.main()
            except SystemExit:
                self.assertTrue(missing)
        return [c.args for c in registry.delete.call_args_list]

    def test_deletes_only_when_asked(self):
        self.assertEqual(self.run_main(), [])
        self.assertEqual(self.run_main("--delete"), [(r, "old") for r in mod.REPOSITORIES])

    def test_a_failed_delete_ends_the_run(self):
        def error(code):
            return urllib.error.HTTPError("u", code, "", None, None)

        self.assertEqual(self.run_main("--delete", error=error(500)), [(mod.REPOSITORIES[0], "old")])
        self.assertEqual(len(self.run_main("--delete", error=error(404))), len(mod.REPOSITORIES))

    def test_nothing_is_deleted_when_any_repository_has_a_problem(self):
        self.assertEqual(self.run_main("--delete", missing=True), [])


if __name__ == "__main__":
    unittest.main()
