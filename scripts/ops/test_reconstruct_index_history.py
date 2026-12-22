"""The pure helpers of scripts/ops/reconstruct-index-history.py: timestamp parsing, key sorting
and reading constants and file hashes out of a git commit. The git helpers run against a scratch
repository the test builds, by pointing the module's ROOT at it."""
import hashlib
import importlib.util
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


history = load("reconstruct-index-history")


class When(unittest.TestCase):
    def test_zulu_and_explicit_offsets_agree(self):
        self.assertEqual(history.when("2026-03-01T12:00:00Z"), history.when("2026-03-01T07:00:00-05:00"))

    def test_azure_nanosecond_fractions_are_cut_to_microseconds(self):
        t = history.when("2026-03-01T12:00:00.123456789Z")
        self.assertEqual(t, datetime(2026, 3, 1, 12, 0, 0, 123456, tzinfo=timezone.utc))

    def test_short_fractions_and_none_at_all(self):
        self.assertEqual(history.when("2026-03-01T12:00:00.5Z").microsecond, 500000)
        self.assertEqual(history.when("2026-03-01T12:00:00Z").microsecond, 0)

    def test_results_are_timezone_aware_and_orderable_across_formats(self):
        a, b = history.when("2026-03-01T12:00:00Z"), history.when("2026-03-01T12:00:00.000001+00:00")
        self.assertEqual(b - a, timedelta(microseconds=1))

    def test_garbage_is_an_error(self):
        for bad in ("", "yesterday", "2026-13-01T00:00:00Z"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                history.when(bad)


class SortKeys(unittest.TestCase):
    def test_sorts_nested_dicts_and_dicts_inside_lists(self):
        got = history.sort_keys({"b": {"z": 1, "a": 2}, "a": [{"y": 1, "x": 2}]})
        self.assertEqual(list(got), ["a", "b"])
        self.assertEqual(list(got["b"]), ["a", "z"])
        self.assertEqual(list(got["a"][0]), ["x", "y"])

    def test_list_order_and_scalars_are_kept(self):
        self.assertEqual(history.sort_keys([3, 1, 2]), [3, 1, 2])
        self.assertEqual(history.sort_keys("s"), "s")
        self.assertIsNone(history.sort_keys(None))
        self.assertEqual(history.sort_keys({}), {})

    def test_does_not_modify_its_argument(self):
        original = {"b": 1, "a": 2}
        history.sort_keys(original)
        self.assertEqual(list(original), ["b", "a"])


class GitHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.repo = Path(cls.tmp.name)
        cls.sources = {
            "crates/usnm-core/src/common_grams.rs": "pub const VERSION: u32 = 12;\n",
            "crates/usnm-core/src/ja.rs": "pub const FOLD_VERSION: u32 = 3;\npub const VERSION: u32 = 99;\n",
            "crates/other.rs": "pub const BIG: u64 = 5;\npub const NEG: u32 = x;\n",
            "docker/Dockerfile.ingest": "FROM quickwit/quickwit:v0.9.1\n",
        }
        for rel, text in cls.sources.items():
            (cls.repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (cls.repo / rel).write_text(text)
        cls.git("init", "-q")
        cls.git("add", "-A")
        cls.git("-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false",
                "commit", "-q", "-m", "one")
        cls.commit = cls.git("rev-parse", "HEAD").strip()
        cls.original_root, history.ROOT = history.ROOT, cls.repo
        cls.addClassCleanup(setattr, history, "ROOT", cls.original_root)

    @classmethod
    def git(cls, *args):
        return subprocess.run(["git", "-C", str(cls.repo), *args], check=True, capture_output=True, text=True).stdout

    def test_const_reads_the_value_at_that_commit(self):
        self.assertEqual(history.const(self.commit, "crates/usnm-core/src/common_grams.rs", "VERSION"), 12)

    def test_const_matches_the_whole_name_not_a_suffix(self):
        ja = "crates/usnm-core/src/ja.rs"
        self.assertEqual(history.const(self.commit, ja, "FOLD_VERSION"), 3)
        self.assertEqual(history.const(self.commit, ja, "VERSION"), 99)

    def test_const_is_none_for_a_wrong_type_a_non_number_a_missing_name_file_or_commit(self):
        other = "crates/other.rs"
        self.assertIsNone(history.const(self.commit, other, "BIG"))  # u64, not the u32 the versions use
        self.assertIsNone(history.const(self.commit, other, "NEG"))
        self.assertIsNone(history.const(self.commit, other, "ABSENT"))
        self.assertIsNone(history.const(self.commit, "nope.rs", "VERSION"))
        self.assertIsNone(history.const("0" * 40, other, "BIG"))

    def test_sha256_at_hashes_the_committed_text(self):
        rel = "docker/Dockerfile.ingest"
        self.assertEqual(history.sha256_at(self.commit, rel), hashlib.sha256(self.sources[rel].encode()).hexdigest())
        self.assertIsNone(history.sha256_at(self.commit, "missing"))

    def test_ingest_dockerfile_reads_docker_dir_then_the_old_root_location(self):
        self.assertIn("quickwit/quickwit:v0.9.1", history.ingest_dockerfile(self.commit))
        self.assertEqual(history.ingest_dockerfile("0" * 40), "")

    def test_git_returns_none_on_failure(self):
        self.assertIsNone(history.git("show", "0" * 40 + ":nothing"))


if __name__ == "__main__":
    unittest.main()
