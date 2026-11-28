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

    def test_a_stage_during_the_walk_never_leaves_a_trusted_index(self):
        """Thread 1: the feed walks a root while a shipper stages into an existing unit there."""
        real = qwen_submit.walk_held

        def walk_with_a_concurrent_stage(root):
            result = real(root)
            if root == self.half:
                # The stage writes inside an existing unit, which moves no directory mtime, then
                # invalidates, after this walk has already listed the unit.
                write_job(self.half / "units/bundle-00001-b/qwen.json", "b", "c", "late")
                qwen_submit.invalidate_held(self.half)
            return result
        with mock.patch.object(qwen_submit, "walk_held", walk_with_a_concurrent_stage):
            self.assertNotIn("late", qwen_submit.root_held(self.half)[0])
        self.assertFalse((self.half / qwen_submit.HELD_INDEX).exists())
        self.assertIn("late", qwen_submit.root_held(self.half)[0])

    def test_an_index_that_lands_after_an_invalidation_is_not_trusted(self):
        before = qwen_submit.held_generation(self.half)
        stale = {"v": qwen_submit.HELD_INDEX_VERSION, "built_at": time.time(), "generation": before,
                 "signature": qwen_submit.held_signature(self.half), "docs": [], "too_large": []}
        qwen_submit.invalidate_held(self.half)
        (self.half / qwen_submit.HELD_INDEX).write_text(json.dumps(stale))
        self.assertEqual(qwen_submit.root_held(self.half)[0], {"a", "b", "c"})

    def test_an_unwritable_root_falls_back_to_the_walk(self):
        def refuse(*args, **kwargs):
            raise PermissionError("read-only root")
        with mock.patch.object(Path, "write_text", refuse), mock.patch.object(Path, "unlink", refuse):
            self.assertEqual(qwen_submit.root_held(self.half), ({"a", "b", "c"}, set()))
            self.assertEqual(qwen_submit.held_elsewhere(self.share, self.mine), {"a", "b", "c", "d"})
        self.assertFalse((self.half / qwen_submit.HELD_INDEX).exists())

    def test_every_stage_and_submit_call_invalidates_its_root_before_and_after(self):
        """Thread 3: each `qwen stage` / `qwen submit` subprocess sits in a try whose finally
        invalidates the root, right after an invalidation, so no run leaves a trusted index."""
        import ast
        tree = ast.parse((HERE / "qwen_submit.py").read_text())

        def runs_qwen(node):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "run"):
                return False
            words = {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            return ("qwen" in words and words & {"stage", "submit"}) or names & {"stage", "submit"}

        def invalidates(stmts):
            return any(isinstance(n, ast.Call) and getattr(n.func, "id", "") == "invalidate_held"
                       for s in stmts for n in ast.walk(s))
        guarded, found = 0, 0
        for parent in ast.walk(tree):
            body = getattr(parent, "body", None)
            if not isinstance(body, list):
                continue
            for i, stmt in enumerate(body):
                if isinstance(stmt, ast.Try) and any(isinstance(b, ast.Expr) and runs_qwen(b.value) for b in stmt.body):
                    self.assertTrue(invalidates(stmt.finalbody), ast.unparse(stmt)[:120])
                    self.assertTrue(i > 0 and invalidates([body[i - 1]]), ast.unparse(stmt)[:120])
                    guarded += 1
        for node in ast.walk(tree):
            if runs_qwen(node) and "--models-only" not in ast.unparse(node):
                found += 1
        self.assertEqual(found, guarded)
        self.assertEqual(guarded, 4)

    def test_a_root_the_stage_is_about_to_create_needs_no_mark(self):
        new = self.qwen / "not-yet"
        qwen_submit.invalidate_held(new)
        self.assertFalse(new.exists())
        write_job(new / "pages/q/qwen.json", "q")
        qwen_submit.root_held(new)
        qwen_submit.invalidate_held(new)
        self.assertIsNotNone(qwen_submit.held_generation(new))
        self.assertFalse((new / qwen_submit.HELD_INDEX).exists())

    def test_the_index_is_not_a_root_or_a_job(self):
        qwen_submit.held_elsewhere(self.share, self.mine)
        self.assertEqual([r.name for r in qwen_submit.qwen_roots(self.qwen)],
                         ["bundle-full", "bundle-half", "mine"])
        self.assertFalse(any(p.name == qwen_submit.HELD_INDEX for p, _ in qwen_submit.jobs(self.qwen)))
        self.assertEqual(qwen_submit.qwen_roots(self.share / "missing"), [])


if __name__ == "__main__":
    unittest.main()
