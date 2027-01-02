"""The per-root index of held pages in qwen_submit.py: cached, invalidated and equivalent to a walk."""
import contextlib
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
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

    def test_every_stage_and_submit_call_runs_inside_held_run(self):
        """Each `qwen stage` / `qwen submit` subprocess is inside `with held_run(root)`, which marks
        the run active and invalidates before and after."""
        import ast
        tree = ast.parse((HERE / "qwen_submit.py").read_text())

        def runs_qwen(node):
            if not (isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "run"):
                return False
            words = {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
            names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
            return ("qwen" in words and words & {"stage", "submit"}) or names & {"stage", "submit"}
        guarded = []
        for node in ast.walk(tree):
            if isinstance(node, ast.With) and any(
                    isinstance(item.context_expr, ast.Call) and getattr(item.context_expr.func, "id", "") == "held_run"
                    for item in node.items):
                guarded += [n for b in node.body for n in ast.walk(b) if runs_qwen(n)]
        every = [n for n in ast.walk(tree) if runs_qwen(n) and "--models-only" not in ast.unparse(n)]
        self.assertEqual(len(every), 4)
        self.assertEqual({id(n) for n in every}, {id(n) for n in guarded})

    def test_a_walk_between_the_two_invalidations_caches_nothing(self):
        """Thread 1 at :176: a walk entirely inside a run sees an unfinished unit."""
        with qwen_submit.held_run(self.half):
            write_job(self.half / "units/bundle-00001-b/qwen.json", "b", "c", "mid")
            self.assertIn("mid", qwen_submit.root_held(self.half)[0])
            self.assertFalse((self.half / qwen_submit.HELD_INDEX).exists())
        self.assertFalse(qwen_submit.held_runs(self.half))
        qwen_submit.root_held(self.half)
        self.assertTrue((self.half / qwen_submit.HELD_INDEX).exists())

    def test_a_killed_run_forces_walks_until_a_run_finishes_cleanly(self):
        """A SIGKILL'd run never reaches its finally: its marker stays and readers keep walking."""
        qwen_submit.root_held(self.half)
        cached = (self.half / qwen_submit.HELD_INDEX).read_text()
        dead = self.qwen / qwen_submit.HELD_ACTIVE / f"{self.half.name}.999999.dead0000.json"
        dead.parent.mkdir(parents=True, exist_ok=True)
        dead.write_text(json.dumps({"root": self.half.name, "pid": 999999, "start": 1, "started_at": 0}))
        write_job(self.half / "units/bundle-00001-b/qwen.json", "b", "c", "killed")
        calls, patch = self.counting_walks()
        with patch:
            for _ in range(2):
                self.assertIn("killed", qwen_submit.root_held(self.half)[0])
        self.assertEqual(calls, ["bundle-half", "bundle-half"])
        # The index from before the marker is ignored, not rewritten.
        self.assertEqual((self.half / qwen_submit.HELD_INDEX).read_text(), cached)
        # A failed run leaves its marker too.
        with self.assertRaises(RuntimeError), qwen_submit.held_run(self.half):
            raise RuntimeError("stage failed")
        self.assertEqual(len(qwen_submit.held_runs(self.half)), 2)
        # A clean run clears its own marker and those of runs that are gone.
        with qwen_submit.held_run(self.half):
            pass
        self.assertFalse(qwen_submit.held_runs(self.half))
        qwen_submit.root_held(self.half)
        self.assertTrue((self.half / qwen_submit.HELD_INDEX).exists())

    def test_a_live_runs_marker_survives_another_runs_clean_finish(self):
        # Another process's run: the test's parent is alive, with this start time.
        parent = os.getppid()
        live = self.qwen / qwen_submit.HELD_ACTIVE / f"{self.half.name}.{parent}.11ve0000.json"
        live.parent.mkdir(parents=True, exist_ok=True)
        live.write_text(json.dumps({"root": self.half.name, "pid": parent,
                                    "start": qwen_submit.proc_start(parent), "started_at": 0}))
        with qwen_submit.held_run(self.half):
            pass
        self.assertEqual([p for p, _ in qwen_submit.held_runs(self.half)], [live])
        qwen_submit.root_held(self.half)
        self.assertFalse((self.half / qwen_submit.HELD_INDEX).exists())
        live.unlink()
        self.assertFalse(qwen_submit.held_runs(self.half))

    def test_an_unreadable_or_empty_generation_is_never_cached(self):
        """Thread 2 at :157: None only when the token is missing."""
        self.assertIsNone(qwen_submit.held_generation(self.half))
        for broken in ("empty", "directory"):
            token = self.half / qwen_submit.HELD_GENERATION
            if broken == "empty":
                token.write_text("\n")
            else:
                token.mkdir()
            self.assertIs(qwen_submit.held_generation(self.half), qwen_submit.UNREADABLE)
            calls, patch = self.counting_walks()
            with patch:
                qwen_submit.root_held(self.half)
                qwen_submit.root_held(self.half)
            self.assertEqual(calls, ["bundle-half", "bundle-half"])
            self.assertFalse((self.half / qwen_submit.HELD_INDEX).exists())
            token.unlink() if broken == "empty" else token.rmdir()

    def test_an_unreadable_or_malformed_marker_is_kept_by_a_clean_finish(self):
        """Thread at :222: only provably gone runs' markers are removed."""
        directory = self.qwen / qwen_submit.HELD_ACTIVE
        directory.mkdir(parents=True, exist_ok=True)
        broken = {"garbled": "{not json", "no-pid": json.dumps({"root": self.half.name, "start": 1}),
                  "pid-text": json.dumps({"root": self.half.name, "pid": "12", "start": 1}),
                  "list": json.dumps([1, 2])}
        paths = []
        for i, (label, body) in enumerate(broken.items()):
            path = directory / f"{self.half.name}.{1000 + i}.{label.replace('-', '')}.json"
            path.write_text(body)
            paths.append(path)
        with qwen_submit.held_run(self.half):
            pass
        self.assertEqual(sorted(p for p, _ in qwen_submit.held_runs(self.half)), sorted(paths))
        calls, patch = self.counting_walks()
        with patch:
            qwen_submit.root_held(self.half)
        self.assertEqual(calls, ["bundle-half"])
        self.assertFalse((self.half / qwen_submit.HELD_INDEX).exists())

    def test_a_marker_for_a_root_with_a_longer_name_is_not_this_roots(self):
        other = self.qwen / qwen_submit.HELD_ACTIVE / f"{self.half.name}-2.1.abcd.json"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("{}")
        self.assertFalse(qwen_submit.held_runs(self.half))
        self.assertNotIn(qwen_submit.HELD_ACTIVE, [r.name for r in qwen_submit.qwen_roots(self.qwen)])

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


def serial_walk(root):
    """walk_held as it was when it read one file at a time."""
    docs = set()
    for _, job in qwen_submit.jobs(root):
        docs.update(qwen_submit.documents(job))
    too_large = set()
    for marker in root.glob("*/*/too_large"):
        evidence = marker.parent / "rejected-qwen.json"
        if evidence.exists():
            too_large.update(qwen_submit.documents(json.loads(evidence.read_text())))
    return docs, too_large


class ParallelReadTest(unittest.TestCase):
    """The threaded reads find the same files, in the same order, and fail as the serial ones did."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "root"
        for n in range(60):
            write_job(self.root / f"pages/p{n:02d}/qwen.json", f"p{n}")
        write_job(self.root / "units/bundle-00001-b/qwen.json", "b", "c")

    def reject(self, directory, doc, evidence=True):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "too_large").touch()
        if evidence:
            (directory / "rejected-qwen.json").write_text(json.dumps({"doc_id": doc}))

    def odd_tree(self):
        write_job(self.root / "qwen.json", "shallow0")
        write_job(self.root / "pages/qwen.json", "shallow1")
        write_job(self.root / "pages/p01/deeper/still/qwen.json", "deep")
        write_job(self.root / ".hidden/x/qwen.json", "hidden")
        (self.root / "pages/empty").mkdir()
        (self.root / "pages/a-file").touch()
        self.reject(self.root / "pages/large", "large")
        self.reject(self.root / "pages/p02", "large-with-job")
        self.reject(self.root / "pages/no-evidence", "-", evidence=False)
        self.reject(self.root / "units/u/too-deep", "too-deep")
        self.reject(self.root / "shallow", "too-shallow")
        outside = self.root.parent / "outside"
        write_job(outside / "x/qwen.json", "behind-a-link")
        self.reject(outside / "y", "large-behind-a-link")
        (self.root / "linked").symlink_to(outside)
        (self.root / "pages/linked").symlink_to(outside / "y")
        (self.root / "pages/linked-job").symlink_to(outside / "x")
        (self.root / "pages/broken").symlink_to(outside / "none")
        (self.root / "broken").symlink_to(outside / "none")
        (self.root / "pages/file-link").mkdir()
        (self.root / "pages/file-link/qwen.json").symlink_to(outside / "x/qwen.json")

    def same_as_serial(self):
        paths = sorted(self.root.glob("**/qwen.json"))
        found = qwen_submit.jobs_once(self.root)
        self.assertEqual([p for p, _, _ in found], paths)
        self.assertEqual(found, [(p, p.read_bytes(), json.loads(p.read_bytes())) for p in paths])
        self.assertEqual(qwen_submit.walk_held(self.root), serial_walk(self.root))

    def test_a_job_that_is_a_broken_symlink_is_not_found(self):
        # As with glob up to Python 3.12; from 3.13 it gives such a path.
        expected = qwen_submit.walk_held(self.root)
        (self.root / "pages/dangling").mkdir()
        (self.root / "pages/dangling/qwen.json").symlink_to(self.root / "none")
        self.assertEqual(qwen_submit.walk_held(self.root), expected)

    def test_nested_shallow_symlinked_and_missing_files(self):
        self.odd_tree()
        self.same_as_serial()
        docs, too_large = qwen_submit.walk_held(self.root)
        self.assertLessEqual({"shallow0", "shallow1", "deep", "hidden", "b", "c", "p59"}, docs)
        self.assertEqual(too_large, {"large", "large-with-job", "large-behind-a-link"})
        # A publication's audit starts at units/, one level further down.
        units = self.root / "units"
        self.assertEqual([p for p, _, _ in qwen_submit.jobs_once(units)], sorted(units.glob("**/qwen.json")))
        for gone in (self.root / "none", self.root / "qwen.json"):
            self.assertEqual(qwen_submit.walk_held(gone), (set(), set()))
            self.assertEqual(qwen_submit.jobs_once(gone), [])

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_directories_without_permission_are_skipped(self):
        self.odd_tree()
        self.reject(self.root / "pages/unlisted", "unlisted")
        write_job(self.root / "pages/unlisted/qwen.json", "unlisted-job")
        for name, mode in (("pages/p05", 0), ("pages/unlisted", 0o100), ("pages/p06", 0o400), (".hidden", 0)):
            (self.root / name).chmod(mode)
            self.addCleanup((self.root / name).chmod, 0o700)
        self.same_as_serial()
        docs, too_large = qwen_submit.walk_held(self.root)
        self.assertFalse(docs & {"p5", "p6", "hidden"})
        self.assertIn("unlisted-job", docs)
        self.assertIn("unlisted", too_large)

    def test_the_first_bad_file_in_order_gives_its_error(self):
        bad = self.root / "pages/p20/qwen.json"
        later = self.root / "pages/p40/qwen.json"
        later.write_text("later")

        def raised(call):
            try:
                return call()
            except Exception as error:
                return type(error), str(error)

        def text():
            bad.write_text("{not json")

        def not_utf8():
            bad.write_bytes(b"\xff")

        def no_identity():
            bad.write_text("{}")

        def directory():
            bad.unlink()
            bad.mkdir()

        def serial():
            return [(p, p.read_bytes(), json.loads(p.read_bytes().decode()))
                    for p in sorted(self.root.glob("**/qwen.json"))]

        for broken, kind in ((text, json.JSONDecodeError), (not_utf8, UnicodeDecodeError),
                             (no_identity, KeyError), (directory, IsADirectoryError)):
            with self.subTest(broken=broken.__name__):
                broken()
                expected = raised(lambda: serial_walk(self.root))
                self.assertEqual(expected[0], kind)
                self.assertEqual(raised(lambda: qwen_submit.walk_held(self.root)), expected)
                self.assertEqual(raised(lambda: qwen_submit.jobs_once(self.root)), raised(serial))

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_an_unreadable_job_raises(self):
        path = self.root / "pages/p20/qwen.json"
        path.chmod(0)
        for call in (qwen_submit.jobs_once, qwen_submit.walk_held, serial_walk):
            with self.assertRaises(PermissionError) as raised:
                call(self.root)
            self.assertEqual(raised.exception.filename, str(path))

    def test_bad_evidence_raises(self):
        self.reject(self.root / "pages/large", "large")
        (self.root / "pages/large/rejected-qwen.json").write_text("{not json")
        with self.assertRaises(json.JSONDecodeError):
            qwen_submit.walk_held(self.root)

    def test_a_page_rejected_while_the_jobs_are_read_is_seen(self):
        (self.root / "pages/late").mkdir()
        real = qwen_submit.documents

        def reject_meanwhile(job):
            self.reject(self.root / "pages/late", "late")
            return real(job)
        with mock.patch.object(qwen_submit, "documents", reject_meanwhile):
            self.assertEqual(qwen_submit.walk_held(self.root)[1], {"late"})

    def test_a_page_rejected_in_a_new_directory_while_the_jobs_are_read_is_seen(self):
        real = qwen_submit.documents

        def reject_meanwhile(job):
            if "doc_id" not in job or not job["doc_id"].startswith("new-"):  # not while evidence is read
                self.reject(self.root / "pages/new", "new-page")
                self.reject(self.root / "units/new", "new-unit")
            return real(job)
        with mock.patch.object(qwen_submit, "documents", reject_meanwhile):
            self.assertEqual(qwen_submit.walk_held(self.root)[1], {"new-page", "new-unit"})

    def test_a_page_rejected_beside_a_job_already_read_is_seen(self):
        real = qwen_submit.in_threads
        self.assertEqual(qwen_submit.walk_held(self.root)[1], set())

        def reject_after_reading(call, items):
            results = real(call, items)
            if call.__name__ == "held":
                self.reject(self.root / "pages/p05", "rejected-page")
                self.reject(self.root / "units/bundle-00001-b", "rejected-unit")
            return results
        with mock.patch.object(qwen_submit, "in_threads", reject_after_reading):
            self.assertEqual(qwen_submit.walk_held(self.root)[1], {"rejected-page", "rejected-unit"})

    def scandir_with(self, name, error, link_error=None):
        """os.scandir, on a file system that gives no entry types and fails to look up `name`."""
        real = os.scandir

        class Entry:
            def __init__(self, entry):
                self.entry, self.name, self.path = entry, entry.name, entry.path

            def is_dir(self, **how):
                if self.name == name:
                    raise error
                return self.entry.is_dir(**how)

            def is_symlink(self):
                if self.name == name and link_error:
                    raise link_error
                return self.entry.is_symlink()

        @contextlib.contextmanager
        def scandir(directory):
            with real(directory) as listing:
                yield [Entry(entry) for entry in listing]
        return mock.patch.object(qwen_submit.os, "scandir", scandir)

    def test_an_entry_of_unknown_type_hides_no_job(self):
        paths = sorted(self.root.glob("**/qwen.json"))
        self.assertEqual(len(paths), 61)
        # A file whose type is unknown is looked into as well, and skipped.
        (self.root / "pages/p00-file").touch()
        for name in ("p20", "p00-file", "pages"):
            with self.subTest(name=name), self.scandir_with(name, PermissionError(errno.EACCES, "denied")):
                self.assertEqual(qwen_submit.find_jobs(self.root), paths)

    def test_an_entry_of_unknown_type_that_is_a_link_is_not_entered(self):
        paths = sorted(self.root.glob("**/qwen.json"))
        (self.root / "pages/link").symlink_to(self.root / "units", target_is_directory=True)
        with self.scandir_with("link", PermissionError(errno.EACCES, "denied")), \
                self.assertNoLogs(level="WARNING"):
            self.assertEqual(qwen_submit.find_jobs(self.root), paths)

    def test_an_entry_that_may_be_a_link_is_skipped_with_a_warning(self):
        paths = [p for p in sorted(self.root.glob("**/qwen.json")) if p.parent.name != "p20"]
        denied = PermissionError(errno.EACCES, "denied")
        with self.scandir_with("p20", denied, denied), self.assertLogs(level="WARNING") as logs:
            self.assertEqual(qwen_submit.find_jobs(self.root), paths)
        self.assertRegex(logs.output[0], "1 directories.*pages")

    def test_a_failing_share_raises_rather_than_shorten_the_list(self):
        for code in (errno.EIO, errno.ESTALE, errno.ETIMEDOUT):
            with self.subTest(code=code), self.scandir_with("p20", OSError(code, "share")), \
                    self.assertRaises(OSError) as raised:
                qwen_submit.walk_held(self.root)
            self.assertEqual(raised.exception.errno, code)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_directories_hidden_by_permissions_are_reported(self):
        with self.assertNoLogs(level="WARNING"):
            qwen_submit.find_jobs(self.root)
        for name, mode in (("p05", 0), ("p06", 0o400)):
            (self.root / "pages" / name).chmod(mode)
            self.addCleanup((self.root / "pages" / name).chmod, 0o700)
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(len(qwen_submit.find_jobs(self.root)), 59)
        self.assertRegex(logs.output[0], "2 directories.*pages/p05")
        self.assertEqual(len(logs.output), 1)

    def test_a_directory_removed_or_replaced_after_its_parent_is_listed_is_skipped(self):
        expected = qwen_submit.walk_held(self.root)
        gone, replaced = self.root / "pages/gone", self.root / "pages/replaced"
        real = os.scandir

        def scandir(directory):
            if directory == gone:
                gone.rmdir()
            elif directory == replaced:
                replaced.rmdir()
                replaced.touch()
            return real(directory)
        for call in (lambda: qwen_submit.walk_held(self.root), lambda: len(qwen_submit.jobs_once(self.root))):
            replaced.unlink(missing_ok=True)
            gone.mkdir()
            replaced.mkdir()
            with mock.patch.object(qwen_submit.os, "scandir", scandir):
                self.assertIn(call(), (expected, 61))
            self.assertFalse(gone.exists())
            self.assertTrue(replaced.is_file())

    def test_an_entry_whose_directory_was_replaced_before_its_type_is_read_is_skipped(self):
        # A share that gives no type with the name needs one more call for it.
        entry = mock.Mock()
        entry.name = "odd"
        with mock.patch.object(qwen_submit.os, "scandir") as scandir:
            scandir.return_value.__enter__.return_value = [entry]
            for error in (NotADirectoryError, FileNotFoundError):
                entry.is_dir.side_effect = error
                self.assertEqual(qwen_submit.look_in(self.root), (False, [], False))
            entry.is_dir.side_effect = OSError(errno.ESTALE, "stale")
            with self.assertRaises(OSError):
                qwen_submit.look_in(self.root)

    def test_a_job_removed_after_it_is_found_still_raises(self):
        path = self.root / "pages/p20/qwen.json"
        real = qwen_submit.find_jobs

        def find_then_remove(root):
            found = real(root)
            path.unlink(missing_ok=True)
            return found
        for call in (qwen_submit.walk_held, qwen_submit.jobs_once):
            write_job(path, "p20")
            with mock.patch.object(qwen_submit, "find_jobs", find_then_remove), \
                    self.assertRaises(FileNotFoundError) as raised:
                call(self.root)
            self.assertEqual(raised.exception.filename, str(path))

    def test_a_failure_behind_a_slow_read_stops_the_rest(self):
        release, begun = threading.Event(), []
        self.addCleanup(release.set)

        def call(n):
            begun.append(n)
            if n == 0:
                release.wait(1)
                raise OSError("first")
            raise OSError("later")
        # The first error in order is raised, though others came sooner.
        with self.assertRaisesRegex(OSError, "first"):
            qwen_submit.in_threads(call, range(5000))
        self.assertLessEqual(len(begun), qwen_submit.READ_THREADS)

    def test_only_a_window_of_items_is_read_past_a_slow_one(self):
        begun, past_the_slow_one = [], []

        def call(n):
            begun.append(n)
            if n == 0:
                time.sleep(0.5)
                past_the_slow_one.extend(begun)
            return n
        self.assertEqual(qwen_submit.in_threads(call, range(5000)), list(range(5000)))
        self.assertLessEqual(len(past_the_slow_one), qwen_submit.READ_AHEAD)

    def test_work_runs_at_the_same_time_and_stops_at_a_failure(self):
        together = threading.Barrier(qwen_submit.READ_THREADS, timeout=30)
        self.assertEqual(qwen_submit.in_threads(lambda n: (together.wait(), n)[1], range(32)), list(range(32)))
        begun = []

        def fail(n):
            begun.append(n)
            if n == 0:
                raise OSError("first")
            time.sleep(0.01)
        with self.assertRaisesRegex(OSError, "first"):
            qwen_submit.in_threads(fail, range(5000))
        self.assertLess(len(begun), 2500)
        self.assertEqual(qwen_submit.in_threads(fail, []), [])


if __name__ == "__main__":
    unittest.main()
