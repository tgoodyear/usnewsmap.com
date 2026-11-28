"""The per-root index of held pages in qwen_submit.py: cached, invalidated and equivalent to a walk."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import qwen_submit  # noqa: E402


def write_job(path, *docs):
    path.parent.mkdir(parents=True, exist_ok=True)
    job = {"doc_id": docs[0]} if len(docs) == 1 else {"doc_id": docs[0], "pages": [{"doc_id": d} for d in docs]}
    path.write_text(json.dumps(job))


def old_held_elsewhere(share, root, reread_half=False):
    """held_elsewhere as it was before the index: a walk of every job under the share."""
    qwen = share / "qwen"
    elsewhere = set()
    for path, job in qwen_submit.jobs(qwen):
        if root in path.parents:
            continue
        if reread_half and qwen_submit.root_crop_res(qwen_submit.root_of(qwen, path)) == "half":
            continue
        elsewhere.update(qwen_submit.documents(job))
    return elsewhere


def old_documents_held(share):
    qwen = share / "qwen"
    seen, full = set(), set()
    for path, job in qwen_submit.jobs(qwen):
        docs = qwen_submit.documents(job)
        seen.update(docs)
        if qwen_submit.root_crop_res(qwen_submit.root_of(qwen, path)) == "full":
            full.update(docs)
    for marker in qwen.glob("*/*/*/too_large"):
        evidence = marker.parent / "rejected-qwen.json"
        if evidence.exists():
            docs = qwen_submit.documents(json.loads(evidence.read_text()))
            seen.update(docs)
            if qwen_submit.root_crop_res(qwen_submit.root_of(qwen, marker)) == "full":
                full.update(docs)
    return seen, full


class HeldIndexTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.share = Path(tmp.name)
        self.qwen = self.share / "qwen"
        self.half = self.qwen / "bundle-half"
        self.full = self.qwen / "bundle-full"
        self.mine = self.qwen / "mine"
        write_job(self.half / "pages/a/qwen.json", "a")
        write_job(self.half / "units/bundle-00001-b/qwen.json", "b", "c")
        write_job(self.full / "pages/d/qwen.json", "d")
        (self.full / "crop-res").write_text("full\n")
        marker = self.full / "units/bundle-00001-e"
        marker.mkdir(parents=True)
        (marker / "too_large").write_text("")
        (marker / "rejected-qwen.json").write_text(json.dumps({"doc_id": "e"}))
        write_job(self.mine / "pages/z/qwen.json", "z")

    def counting_walks(self):
        calls = []
        real = qwen_submit.walk_held

        def walk(root):
            calls.append(root.name)
            return real(root)
        return calls, mock.patch.object(qwen_submit, "walk_held", walk)

    def test_held_pages_match_a_walk_of_every_root(self):
        for reread in (False, True):
            self.assertEqual(qwen_submit.held_elsewhere(self.share, self.mine, reread),
                             old_held_elsewhere(self.share, self.mine, reread))
        self.assertEqual(qwen_submit.held_elsewhere(self.share, self.mine, True), {"d"})
        state = types.SimpleNamespace()
        with mock.patch.object(qwen_submit.subprocess, "check_output", return_value=json.dumps(
                {"ready": 0, "dispatched": 0, "fresh_pairs": 0, "unresolved_native": 0,
                 "app_versions": [], "min_version": 0})), \
                mock.patch.object(qwen_submit.shutil, "disk_usage", return_value=types.SimpleNamespace(free=1)):
            state = qwen_submit.inventory(self.share, self.share / "usnmocr", documents_held=True)
        seen, full = old_documents_held(self.share)
        self.assertEqual((set(state["documents"]), set(state["full_documents"])), (seen, full))
        self.assertEqual(set(state["full_documents"]), {"d", "e"})

    def test_a_second_pass_reads_the_index_not_the_jobs(self):
        calls, patch = self.counting_walks()
        with patch:
            first = qwen_submit.held_elsewhere(self.share, self.mine)
            second = qwen_submit.held_elsewhere(self.share, self.mine)
        self.assertEqual(first, second)
        self.assertEqual(sorted(calls), ["bundle-full", "bundle-half"])
        for root in (self.half, self.full):
            self.assertTrue((root / qwen_submit.HELD_INDEX).exists())

    def test_a_new_unit_or_page_is_seen_without_invalidation(self):
        qwen_submit.held_elsewhere(self.share, self.mine)
        write_job(self.half / "pages/n/qwen.json", "n")
        os.utime(self.half / "pages", ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
        self.assertIn("n", qwen_submit.held_elsewhere(self.share, self.mine))

    def test_an_invalidated_old_or_damaged_index_is_rebuilt(self):
        qwen_submit.held_elsewhere(self.share, self.mine)
        # A job added inside an existing directory leaves units/ and pages/ alone.
        write_job(self.half / "units/bundle-00001-b/qwen.json", "b", "c", "x")
        calls, patch = self.counting_walks()
        with patch:
            self.assertNotIn("x", qwen_submit.held_elsewhere(self.share, self.mine))
            qwen_submit.invalidate_held(self.half)
            self.assertIn("x", qwen_submit.held_elsewhere(self.share, self.mine))
            self.assertEqual(calls, ["bundle-half"])
            later = time.time() + qwen_submit.HELD_INDEX_MAX_AGE + 1
            qwen_submit.root_held(self.full, now=later)
            (self.half / qwen_submit.HELD_INDEX).write_text("{not json")
            qwen_submit.root_held(self.half)
        self.assertEqual(calls, ["bundle-half", "bundle-full", "bundle-half"])
        qwen_submit.invalidate_held(self.half)
        qwen_submit.invalidate_held(self.half)

    def test_staging_drops_the_roots_index_even_when_the_stage_fails(self):
        qwen_submit.root_held(self.mine)
        self.assertTrue((self.mine / qwen_submit.HELD_INDEX).exists())
        quality = self.share / "quality/mine"
        quality.mkdir(parents=True)
        plan = self.share / "plan.json"
        plan.write_text(json.dumps({"engine": {"image": "i", "llama": "l", "weights": "w"}}))
        a = types.SimpleNamespace(share=self.share, engine_plan=plan, stage_binary="/stage", bundle_size=1,
                                  prompt_version=3, page_records=None, reread_half=False)
        failed = qwen_submit.subprocess.CalledProcessError(137, "stage")
        with mock.patch.object(qwen_submit.subprocess, "run", side_effect=failed):
            with self.assertRaises(qwen_submit.subprocess.CalledProcessError):
                qwen_submit._stage_root(a, self.mine, quality, 1)
        self.assertFalse((self.mine / qwen_submit.HELD_INDEX).exists())

    def test_the_index_is_not_a_root_or_a_job(self):
        qwen_submit.held_elsewhere(self.share, self.mine)
        self.assertEqual([r.name for r in qwen_submit.qwen_roots(self.qwen)],
                         ["bundle-full", "bundle-half", "mine"])
        self.assertFalse(any(p.name == qwen_submit.HELD_INDEX for p, _ in qwen_submit.jobs(self.qwen)))
        self.assertEqual(qwen_submit.qwen_roots(self.share / "missing"), [])


if __name__ == "__main__":
    unittest.main()
