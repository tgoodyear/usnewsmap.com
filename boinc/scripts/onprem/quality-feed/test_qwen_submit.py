"""The staging and publishing phases of qwen_submit.py, without BOINC or a server."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import qwen_submit  # noqa: E402


class PhaseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.share = Path(tmp.name)
        (self.share / "qwen/camp/units").mkdir(parents=True)
        (self.share / "quality/camp/pages").mkdir(parents=True)
        self.plan = self.share / "plan.json"
        self.plan.write_text(json.dumps({"engine": {"image": "i", "llama": "l", "weights": "w"}}))
        self.calls = []

    def run_main(self, *extra, bundle=None, unsent=0, held=0, binaries=()):
        argv = ["qwen_submit.py", "--share", str(self.share), "--project", str(self.share / "usnmocr"),
                "--campaign", "camp", "--engine-plan", str(self.plan), "--models", "/models",
                "--max-pages", "7", "--stage-binary", "/ops/usnm-boinc-stage", *extra]
        if bundle:
            argv += ["--bundle-size", str(bundle)]
        admitted = []
        self.batches = []
        self.walks = []
        patches = (
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(qwen_submit, "stop_with_client"),
            mock.patch.object(qwen_submit, "inventory",
                              lambda share, project, batch=8, documents_held=False:
                              self.batches.append(("inventory", batch))
                              or self.walks.append(documents_held) or {}),
            mock.patch.object(qwen_submit, "admission", lambda a, state, root: admitted.append(a.max_pages)),
            mock.patch.object(qwen_submit, "assert_bundle_layout"),
            mock.patch.object(qwen_submit, "unsubmitted_units", return_value=unsent),
            mock.patch.object(qwen_submit, "held_pages", return_value=held),
            mock.patch.object(qwen_submit, "assert_submitted"),
            mock.patch.object(qwen_submit, "audit",
                              lambda root, project, batch=8: self.batches.append(("audit", batch))
                              or {"verified_new": 0}),
            mock.patch.object(qwen_submit.subprocess, "run", lambda cmd, **kw: self.calls.append(cmd)),
        )
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                qwen_submit.main()
        return admitted, out.getvalue()

    def verbs(self):
        return [(c[0], c[2]) for c in self.calls]

    def test_all_stays_one_run_that_stages_then_submits(self):
        self.run_main("--prompt-version", "3")
        self.assertEqual(self.verbs(), [("/ops/usnm-boinc-stage", "stage"), ("/ops/usnm-boinc-stage", "submit")])
        self.assertNotIn("--models-prechecked", self.calls[1])
        self.assertNotIn("--models-only", self.calls[1])

    def test_crop_rule_and_resolution_reach_qwen_stage_only_when_set(self):
        # Unset, the stage call names neither, so an older stage binary keeps working.
        self.run_main("--prompt-version", "3")
        stage = self.calls[0]
        self.assertNotIn("--crop-rule", stage)
        self.assertNotIn("--crop-res", stage)
        self.calls.clear()
        self.run_main("--prompt-version", "5", "--crop-rule", "block-share-60", "--crop-res", "full")
        stage, submit = self.calls
        self.assertEqual(stage[stage.index("--crop-rule") + 1], "block-share-60")
        self.assertEqual(stage[stage.index("--crop-res") + 1], "full")
        self.assertNotIn("--crop-res", submit)

    def test_crop_values_are_checked(self):
        for extra in (["--crop-rule", "wide"], ["--crop-res", "quarter"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.run_main("--prompt-version", "3", *extra)

    def put_job(self, root, unit, *docs, crop_res=None):
        d = self.share / "qwen" / root
        (d / "units" / unit).mkdir(parents=True, exist_ok=True)
        if crop_res:
            (d / "crop-res").write_text(crop_res + "\n")
        job = {"pages": [{"doc_id": doc} for doc in docs]} if len(docs) > 1 else {"doc_id": docs[0]}
        (d / "units" / unit / "qwen.json").write_text(json.dumps(job))
        return d

    def test_a_full_resolution_reread_may_take_only_half_resolution_roots_pages(self):
        # #968 A/B: a --reread-half root reads again pages that half-resolution roots hold
        # (a root without crop-res is half). Pages a full-resolution root holds, and the ordinary
        # protection without the flag, stay as they were.
        self.put_job("old-half", "u1", "doc_half")
        self.put_job("marked-half", "u1", "doc_marked", crop_res="half")
        self.put_job("other-full", "u1", "doc_full", "doc_full2", crop_res="full")
        own = self.put_job("reread", "u1", "doc_own", crop_res="full")
        everything = {"doc_half", "doc_marked", "doc_full", "doc_full2"}
        self.assertEqual(qwen_submit.held_elsewhere(self.share, own), everything)
        self.assertEqual(qwen_submit.held_elsewhere(self.share, own, reread_half=True), {"doc_full", "doc_full2"})
        self.assertEqual(qwen_submit.root_crop_res(self.share / "qwen" / "old-half"), "half")
        (self.share / "qwen" / "old-half" / "crop-res").write_text("quarter\n")
        with self.assertRaises(ValueError):
            qwen_submit.held_elsewhere(self.share, own, reread_half=True)

    def test_the_inventory_names_the_pages_full_resolution_roots_hold(self):
        self.put_job("old-half", "u1", "doc_half")
        self.put_job("full", "u1", "doc_full", crop_res="full")
        counts = json.dumps({"ready": 0, "dispatched": 0, "fresh_pairs": 0, "unresolved_native": 0,
                             "app_versions": [], "min_version": 0})
        (self.share / "quality").mkdir(exist_ok=True)
        with mock.patch.object(qwen_submit.subprocess, "check_output", return_value=counts), \
                mock.patch.object(qwen_submit.shutil, "disk_usage", return_value=mock.Mock(free=1)):
            inv = qwen_submit.inventory(self.share, self.share / "usnmocr", documents_held=True)
        self.assertEqual(inv["documents"], ["doc_full", "doc_half"])
        self.assertEqual(inv["full_documents"], ["doc_full"])

    def test_admission_counts_never_read_the_roots_jobs(self):
        # A publication takes its counts under the bridge step lock; walking every root's jobs
        # there kept the lock for minutes (28 Nov 2026), so only --inventory reads them.
        self.put_job("full", "u1", "doc_full", crop_res="full")
        counts = json.dumps({"ready": 0, "dispatched": 0, "fresh_pairs": 0, "unresolved_native": 0,
                             "app_versions": [], "min_version": 0})
        (self.share / "quality").mkdir(exist_ok=True)
        with mock.patch.object(qwen_submit.subprocess, "check_output", return_value=counts), \
                mock.patch.object(qwen_submit.shutil, "disk_usage", return_value=mock.Mock(free=1)), \
                mock.patch.object(qwen_submit, "jobs", side_effect=AssertionError("walked the roots")):
            inv = qwen_submit.inventory(self.share, self.share / "usnmocr")
        self.assertNotIn("documents", inv)
        self.assertEqual((inv["fresh_pairs"], inv["free_bytes"]), (0, 1))

    def test_reread_half_needs_full_resolution(self):
        for extra in (["--reread-half"], ["--reread-half", "--crop-res", "half"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.run_main("--prompt-version", "3", *extra)

    def test_prepare_stages_and_verifies_the_models_but_submits_nothing(self):
        _, out = self.run_main("--phase", "prepare", "--prompt-version", "3")
        stage, models = self.calls
        self.assertEqual(stage[2], "stage")
        self.assertEqual(stage[stage.index("--max-pages") + 1], "7")
        self.assertEqual(models[:3], ["/ops/usnm-boinc-stage", "qwen", "submit"])
        self.assertIn("--models-only", models)
        self.assertNotIn("--max-units", models)
        self.assertEqual(json.loads(out)["phase"], "prepared")

    def test_publish_submits_only_and_skips_the_model_hashing_with_the_stage_binary(self):
        admitted, _ = self.run_main("--phase", "publish", "--prompt-version", "3")
        (submit,) = self.calls
        self.assertEqual(submit[:3], ["/ops/usnm-boinc-stage", "qwen", "submit"])
        self.assertIn("--models-prechecked", submit)
        self.assertEqual(submit[submit.index("--max-units") + 1], "7")
        self.assertEqual(admitted, [7])
        # Under the step lock, admission takes counts only and never walks the roots' jobs.
        self.assertEqual(self.walks, [False])

    def test_only_a_submission_passes_on_that_its_range_is_opened_later(self):
        for phase, passed in (("publish", True), ("prepare", False)):
            with self.subTest(phase=phase):
                self.calls.clear()
                self.run_main("--phase", phase, "--prompt-version", "3", "--before-opening")
                self.assertEqual("--before-opening" in self.calls[-1], passed)
        self.calls.clear()
        self.run_main("--phase", "publish", "--prompt-version", "3")
        self.assertNotIn("--before-opening", self.calls[-1])

    def test_publish_counts_the_staged_units_when_bundling(self):
        admitted, _ = self.run_main("--phase", "publish", "--prompt-version", "3", bundle=4, unsent=3)
        (submit,) = self.calls
        self.assertEqual(submit[submit.index("--max-units") + 1], "3")
        self.assertEqual(admitted, [3])

    def test_only_a_run_that_packs_counts_the_held_pages(self):
        admitted, _ = self.run_main("--phase", "publish", "--prompt-version", "3", bundle=4, unsent=3, held=5)
        self.assertEqual(admitted, [3])
        admitted, _ = self.run_main("--phase", "prepare", "--prompt-version", "3", bundle=4, unsent=3, held=5)
        self.assertEqual(admitted, [15])

    def test_a_publication_with_nothing_unsent_still_checks_its_units(self):
        # Empty, or with held pages only: neither submits, and the audit is --phase verify's.
        for held in (0, 5):
            for only in ((), ("--held-only",)):
                with self.subTest(held=held, only=only), \
                        mock.patch.object(qwen_submit, "staged_units") as checked:
                    admitted, out = self.run_main("--phase", "publish", "--prompt-version", "3", *only,
                                                  bundle=4, held=held)
                    self.assertEqual((admitted, self.calls), ([], []))
                    checked.assert_called_once()
                    self.assertEqual(self.batches, [("inventory", 8)])
                    self.assertEqual(json.loads(out), {"campaign": "camp", "status": "nothing_unsent"})

    def test_a_publication_leaves_the_audit_and_the_samples_check_to_verify(self):
        sample = ("--sample", str(self.share / "sample.jsonl"))
        with mock.patch.object(qwen_submit, "assert_processed") as processed:
            _, out = self.run_main("--phase", "publish", "--prompt-version", "3", *sample, bundle=4, unsent=3)
            self.assertEqual(self.batches, [("inventory", 8)])
            processed.assert_not_called()
            self.assertEqual(json.loads(out), {"campaign": "camp", "phase": "published"})
            # A run with no --phase does both itself, as before.
            (self.share / "sample.jsonl").write_text("")
            self.run_main("--prompt-version", "3", *sample)
            self.assertEqual(self.batches, [("inventory", 8), ("audit", 8)])
            processed.assert_called_once()

    def test_publish_with_the_images_own_binary_hashes_the_models_as_before(self):
        self.run_main("--phase", "publish", "--prompt-version", "3", "--submit-binary", "usnm-boinc")
        (submit,) = self.calls
        self.assertEqual(submit[0], "usnm-boinc")
        self.assertNotIn("--models-prechecked", submit)

    def test_staging_holds_one_lock_across_roots(self):
        import fcntl
        seen = []

        def staged(cmd, **kw):
            with (self.share / "qwen" / ".stage-roots.lock").open("a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    seen.append((cmd[2], "free"))
                except BlockingIOError:
                    seen.append((cmd[2], "held"))

        with mock.patch.object(qwen_submit.subprocess, "run", staged):
            qwen_submit.stage_root(types.SimpleNamespace(
                share=self.share, engine_plan=self.plan, stage_binary="/ops/s", bundle_size=1, prompt_version=3,
                page_records=None), self.share / "qwen/camp", self.share / "quality/camp", 1)
        self.assertEqual(seen, [("stage", "held")])

    def stage_chunk(self, chunk, quality="pages", **more):
        """stage_root for `chunk`'s page numbers: the stage command and the pages it names, if any."""
        for n in range(1, 4):
            page = self.share / "quality/camp" / quality / f"sn1_1900-01-01_ed-1_seq-{n}"
            page.mkdir(parents=True, exist_ok=True)
            (page / "quality.json").write_text(json.dumps({"doc_id": page.name, "language": "rus"}))
        # Another chunk's page: reading it would fail.
        (self.share / "quality/camp" / quality / "sn1_1900-01-01_ed-1_seq-3/quality.json").write_text("{")
        path = self.share / "sample.jsonl"
        path.write_text("".join(json.dumps({"doc_id": f"sn1_1900-01-01_ed-1_seq-{n}"}) + "\n" for n in chunk))
        seen = []

        def staged(cmd, **kw):
            named = json.loads(Path(cmd[cmd.index("--members") + 1]).read_text()) if "--members" in cmd else None
            seen.append((cmd, named))

        with mock.patch.object(qwen_submit.subprocess, "run", staged):
            qwen_submit.stage_root(types.SimpleNamespace(**{
                "share": self.share, "engine_plan": self.plan, "stage_binary": "/ops/s", "bundle_size": 32,
                "prompt_version": 3, "page_records": None, "sample": path, **more}),
                self.share / "qwen/camp", self.share / "quality/camp", 2)
        ((cmd, named),) = seen
        self.assertEqual("--pack-whole-root" in cmd, named is not None and more.get("bundle_size", 32) > 1)
        return cmd[cmd.index("--max-pages") + 1], named

    def test_a_chunk_reads_and_stages_its_own_pages_only(self):
        docs = ["sn1_1900-01-01_ed-1_seq-1", "sn1_1900-01-01_ed-1_seq-2"]
        self.assertEqual(self.stage_chunk([1, 2]), ("2", docs))
        self.assertEqual(self.stage_chunk([1, 2], bundle_size=1), ("2", docs))
        # Page 9 has no quality.json: LoC had no scan of it.
        self.assertEqual(self.stage_chunk([2, 9]), ("2", docs[1:]))

    def test_a_campaign_without_pages_stages_its_units(self):
        (self.share / "quality/camp/pages").rmdir()
        self.assertEqual(self.stage_chunk([1], quality="units"), ("2", ["sn1_1900-01-01_ed-1_seq-1"]))

    def test_a_page_only_under_units_is_staged_beside_pages(self):
        old = self.share / "quality/camp/units/sn1_1900-01-01_ed-1_seq-9"
        old.mkdir(parents=True)
        (old / "quality.json").write_text(json.dumps({"doc_id": old.name, "language": "rus"}))
        self.assertEqual(self.stage_chunk([1, 9]), ("2", ["sn1_1900-01-01_ed-1_seq-1", old.name]))

    def test_a_run_with_no_page_of_its_own_stages_none(self):
        self.assertEqual(self.stage_chunk([9]), ("0", None))

    def test_held_pages_alone_read_no_quality_page(self):
        self.assertIsNone(self.stage_chunk([], held_only=True, sample=None)[1])

    def test_a_chunk_page_another_root_holds_is_refused(self):
        self.put_job("other", "u1", "sn1_1900-01-01_ed-1_seq-1")
        with self.assertRaisesRegex(RuntimeError, "duplicate page"):
            self.stage_chunk([1])

    def test_a_transaction_defers_rather_than_wait_for_a_long_staging(self):
        import fcntl
        (self.share / "qwen").mkdir(exist_ok=True)
        with (self.share / "qwen" / ".stage-roots.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as stop, qwen_submit.stage_roots_lock(self.share, wait_secs=0):
                    pass
        self.assertEqual(stop.exception.code, 75)

    def test_versions_1_to_4_stage_unpinned_and_send_native_8b_as_batch_8(self):
        for version in ("1", "2", "3", "4"):
            self.calls = []
            self.run_main("--prompt-version", version)
            stage, submit = self.calls
            self.assertNotIn("--model", stage)
            self.assertEqual(stage[stage.index("--prompt-version") + 1], version)
            self.assertEqual(submit[submit.index("--target") + 1], "native-8b")
            self.assertEqual(submit[0], "/ops/usnm-boinc-stage" if version in ("3", "4") else "usnm-boinc")
            self.assertEqual(self.batches, [("inventory", 8), ("audit", 8)])

    def test_version_5_pins_xiaomi_and_sends_native_xiaomi_as_batch_108(self):
        self.run_main("--prompt-version", "5", bundle=32)
        stage, submit = self.calls
        self.assertEqual(stage[stage.index("--model") + 1], "xiaomi-ocr-0-q8")
        self.assertEqual(stage[stage.index("--prompt-version") + 1], "5")
        self.assertEqual(stage[stage.index("--bundle-size") + 1], "32")
        self.assertEqual(submit[:3], ["/ops/usnm-boinc-stage", "qwen", "submit"])
        self.assertEqual(submit[submit.index("--target") + 1], "native-xiaomi")
        self.assertEqual(self.batches, [("inventory", 108), ("audit", 108)])
        self.calls = []
        self.run_main("--phase", "prepare", "--prompt-version", "5", bundle=32)
        self.assertEqual(self.calls[1][self.calls[1].index("--target") + 1], "native-xiaomi")
        self.assertEqual(qwen_submit.REQUEST_MIN_APP[5], 120)

    def test_english_needs_a_xiaomi_root_that_allows_it(self):
        page = self.share / "quality/camp/pages/sn1_1900-01-01_ed-1_seq-1"
        page.mkdir(parents=True)
        (page / "quality.json").write_text(json.dumps(
            {"doc_id": page.name, "language": "eng", "pages": []}))
        for extra in ((), ("--prompt-version", "4"), ("--prompt-version", "5")):
            with self.assertRaisesRegex(RuntimeError, "Refusing English"):
                self.run_main(*extra)
        self.calls = []
        self.run_main("--prompt-version", "5", "--allow-english")
        self.assertEqual(self.verbs(), [("/ops/usnm-boinc-stage", "stage"), ("/ops/usnm-boinc-stage", "submit")])
        argv = ["qwen_submit.py", "--share", str(self.share), "--campaign", "camp", "--engine-plan", str(self.plan),
                "--models", "/models", "--prompt-version", "3", "--allow-english"]
        with mock.patch.object(sys, "argv", argv):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                qwen_submit.main()
        self.assertIn("--allow-english is for a Xiaomi-OCR-0 root", err.getvalue())

    def test_a_phase_is_not_a_preflight_or_a_transaction(self):
        argv = ["qwen_submit.py", "--share", str(self.share), "--campaign", "camp", "--engine-plan", str(self.plan),
                "--models", "/models", "--phase", "publish", "--preflight"]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(qwen_submit, "inventory", return_value={}):
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
                qwen_submit.main()
        self.assertIn("--phase is for a native submission", err.getvalue())


def old_admission_checks(a, root):
    """The admission checks as they were before each job was read once: the outcome, as the
    error text or the (pending, seen identities) pair."""
    try:
        for _, job in qwen_submit.jobs(root):
            if job.get("prompt_version") != a.prompt_version:
                raise RuntimeError(f"Root {a.campaign} holds request version {job.get('prompt_version')}, "
                                   f"not {a.prompt_version}; a version gets its own root")
        if list(root.glob("units/*/submitting")):
            raise RuntimeError("Uncertain Qwen submission: reconcile existing markers against BOINC, never replay")
        receipt = root / "audit.json"
        verified = json.loads(receipt.read_bytes()) if receipt.exists() else {}
        pending, seen = 0, []
        for path, job in qwen_submit.jobs(root / "units"):
            if job["id"] in seen:
                raise RuntimeError(f"Duplicate staged Qwen identity: {job['id']}; reconcile, never replay")
            seen.append(job["id"])
            previous = verified.get(job["id"])
            if previous is not None and previous["job_sha256"] != hashlib.sha256(path.read_bytes()).hexdigest():
                raise RuntimeError(f"Previously audited Qwen job changed: {path}; reconcile, never replay")
            pending += not (path.parent / "submitted").exists()
        if set(verified) - set(seen):
            raise RuntimeError("Previously audited Qwen job missing or identity changed; reconcile, never replay")
        return pending, len(verified)
    except RuntimeError as error:
        return str(error)


class PublishReadsTest(unittest.TestCase):
    """Admission reads each job file once (#2387) and decides exactly what it decided when it read
    them several times. A publication reads the unsent units' only, and verify the submitted ones'."""

    STATE = {"app_versions": [], "min_version": 0, "fresh_pairs": 0, "unresolved_native": 0, "free_bytes": 2**50}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "qwen" / "camp"
        self.a = types.SimpleNamespace(campaign="camp", prompt_version=3, preflight=True, max_pages=4, phase="all",
                                       max_ready=1000, max_unresolved=2000, reserve_mib=64, min_free_gb=50)

    def put(self, kind, name, identity, *, version=3, submitted=False, audited=False):
        d = self.root / kind / name
        d.mkdir(parents=True)
        path = d / "qwen.json"
        path.write_text(json.dumps({"id": identity, "prompt_version": version, "doc_id": name}))
        if submitted:
            (d / "submitted").write_text("")
        if audited:
            receipt = self.root / "audit.json"
            verified = json.loads(receipt.read_text()) if receipt.exists() else {}
            verified[identity] = {"job_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            receipt.write_text(json.dumps(verified))
        return path

    def receipt(self, name):
        path = self.root / "units" / name / "qwen.json"
        raw = path.read_bytes()
        qwen_submit.add_receipts(self.root, {json.loads(raw)["id"]: {
            "job_sha256": hashlib.sha256(raw).hexdigest(), "workunit_id": 1, "audited_at": 1.0}})

    def fixture(self):
        self.put("units", "bundle-00001-a", "a" * 64, submitted=True, audited=True)
        self.put("units", "bundle-00002-b", "b" * 64, submitted=True, audited=True)
        self.put("units", "bundle-00003-c", "c" * 64, submitted=True)
        self.put("units", "bundle-00004-d", "d" * 64)
        self.put("units", "bundle-00005-e", "e" * 64)
        self.put("pages", "page-1", "f" * 64)
        return self.root

    def new_admission(self):
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                qwen_submit.admission(self.a, dict(self.STATE), self.root)
        except RuntimeError as error:
            return str(error)
        decision = json.loads(out.getvalue())
        return decision["pending_staged_units"], decision["audit_total"]

    @contextlib.contextmanager
    def count_job_reads(self):
        reads = []
        real_bytes, real_text = Path.read_bytes, Path.read_text

        def read_bytes(path):
            reads.append(path) if path.name == "qwen.json" else None
            return real_bytes(path)

        def read_text(path, *args, **kw):
            reads.append(path) if path.name == "qwen.json" else None
            return real_text(path, *args, **kw)

        with mock.patch.object(Path, "read_bytes", read_bytes), mock.patch.object(Path, "read_text", read_text):
            yield reads

    def test_admission_decides_what_it_did_before_on_every_kind_of_root(self):
        def changed():
            self.put("units", "bundle-00001-a", "a" * 64, audited=True).write_text(
                json.dumps({"id": "a" * 64, "prompt_version": 3, "doc_id": "edited"}))

        cases = {
            "clean": lambda: None,
            "page of another version": lambda: self.put("pages", "page-2", "9" * 64, version=4),
            "unit of another version": lambda: self.put("units", "bundle-00006-g", "8" * 64, version=1),
            "duplicate identity": lambda: self.put("units", "bundle-00007-h", "d" * 64),
            "audited job changed": changed,
            "audited job missing": lambda: (self.root / "audit.json").write_text(json.dumps({"7" * 64: {"job_sha256": "0"}})),
            "uncertain marker": lambda: (self.root / "units/bundle-00004-d/submitting").write_text(""),
        }
        for name, damage in cases.items():
            with self.subTest(name):
                shutil.rmtree(self.root, ignore_errors=True)
                if name != "audited job changed":
                    self.fixture()
                else:
                    self.put("units", "bundle-00002-b", "b" * 64, submitted=True, audited=True)
                damage()
                before = old_admission_checks(self.a, self.root)
                self.assertEqual(self.new_admission(), before)
                self.assertEqual(isinstance(before, str), name != "clean")
        shutil.rmtree(self.root)
        self.fixture()
        self.assertEqual(self.new_admission(), (2, 2))

    def test_admission_reads_each_job_once(self):
        self.fixture()
        with self.count_job_reads() as reads:
            self.assertEqual(self.new_admission(), (2, 2))
        self.assertEqual(sorted(reads), sorted(self.root.glob("**/qwen.json")))

    def test_a_publication_checks_the_units_and_never_opens_the_pages(self):
        self.fixture()
        self.a.phase = "publish"
        with self.count_job_reads() as reads:
            self.assertEqual(self.new_admission(), (2, 2))
        self.assertEqual(sorted(reads), sorted(self.root.glob("units/*/qwen.json")))
        self.put("units", "bundle-00006-g", "8" * 64, version=1)
        self.assertIn("holds request version 1", self.new_admission())

    def test_a_publication_reads_the_unsent_units_only_once_the_rest_have_receipts(self):
        self.fixture()
        self.receipt("bundle-00003-c")
        self.a.phase = "publish"
        with self.count_job_reads() as reads:
            self.assertEqual(self.new_admission(), (2, 3))
        self.assertEqual([p.parent.name for p in sorted(reads)], ["bundle-00004-d", "bundle-00005-e"])
        # An audited unit that lost its marker, or another unit with its identity, is never sent.
        marker = self.root / "units/bundle-00003-c/submitted"
        marker.unlink()
        self.assertIn("Previously audited Qwen job is unsent", self.new_admission())
        marker.touch()
        self.put("units", "bundle-00006-g", "a" * 64)
        self.assertIn("reconcile, never replay", self.new_admission())

    def test_a_publication_reserves_what_its_pending_units_ship(self):
        self.fixture()
        self.a.phase = "publish"
        big = 5 * 64 * 1024**2  # sparse; past the four pages' reserve
        for unit in ("bundle-00001-a", "bundle-00004-d"):  # the first is submitted already
            with open(self.root / "units" / unit / "page.jpg", "wb") as f:
                f.truncate(big)
        shipped = sum(f.stat().st_size for unit in ("bundle-00004-d", "bundle-00005-e")
                      for f in (self.root / "units" / unit).iterdir())
        for spare, reason in ((0, None), (-1, "reserved_input_free_space")):
            out = io.StringIO()
            state = dict(self.STATE, free_bytes=50 * 1024**3 + shipped + spare)
            with self.assertRaises(SystemExit) if reason else contextlib.nullcontext():
                with contextlib.redirect_stdout(out):
                    qwen_submit.admission(self.a, state, self.root)
            decision = json.loads(out.getvalue())
            self.assertEqual((decision["reason"], decision["reserve_bytes"]), (reason, shipped))

    def test_a_publication_keeps_the_floor_in_the_thin_pool_too(self):
        # The host's pool, which only the shipper can read, may be fuller than the filesystems.
        self.fixture()
        self.a.phase = "publish"
        for unit in ("bundle-00004-d", "bundle-00005-e"):
            with open(self.root / "units" / unit / "page.jpg", "wb") as f:
                f.truncate(5 * 64 * 1024**2)  # sparse
        shipped = sum(f.stat().st_size for unit in ("bundle-00004-d", "bundle-00005-e")
                      for f in (self.root / "units" / unit).iterdir())
        enough = 50 * 1024**3 + shipped
        for filesystem, pool, reason in (
                (2 * enough, enough, None), (2 * enough, enough - 1, "reserved_input_free_space"),
                (2 * enough, 0, "reserved_input_free_space"),
                (enough - 1, 2 * enough, "reserved_input_free_space"), (enough, None, None)):
            with self.subTest(filesystem=filesystem, pool=pool):
                self.a.pool_free_bytes = pool
                out = io.StringIO()
                with self.assertRaises(SystemExit) if reason else contextlib.nullcontext() as caught:
                    with contextlib.redirect_stdout(out):
                        qwen_submit.admission(self.a, dict(self.STATE, free_bytes=filesystem), self.root)
                if reason:
                    self.assertEqual(caught.exception.code, 75)
                decision = json.loads(out.getvalue())
                self.assertEqual((decision["reason"], decision["free_bytes"], decision["pool_free_bytes"]),
                                 (reason, filesystem, pool))

    def test_the_receipt_check_names_the_same_units_without_reading_them(self):
        self.fixture()
        with self.count_job_reads() as reads:
            with self.assertRaisesRegex(RuntimeError, "0 uncertain, 2 without receipts"):
                qwen_submit.assert_submitted(self.root)
            for unit in ("bundle-00004-d", "bundle-00005-e"):
                (self.root / "units" / unit / "submitted").write_text("")
            qwen_submit.assert_submitted(self.root)
            (self.root / "units/bundle-00005-e/submitting").write_text("")
            with self.assertRaisesRegex(RuntimeError, "1 uncertain, 0 without receipts"):
                qwen_submit.assert_submitted(self.root)
        self.assertEqual(reads, [])

    def test_the_audit_sends_the_same_jobs_and_hashes_from_one_read_each(self):
        self.fixture()
        units = sorted((self.root / "units").glob("*/qwen.json"))
        expected = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in units[2:]}
        sent = {}

        def php(cmd, input, text):
            sent.update(json.loads(input))
            return json.dumps({json.loads(Path(p).read_text())["id"]: {"job_sha256": sha, "workunit_id": 1}
                               for p, sha in sent.items()})

        with mock.patch.object(qwen_submit.subprocess, "check_output", php), \
                mock.patch.object(qwen_submit, "source_bindings", return_value=None):
            with self.count_job_reads() as reads:
                with mock.patch.object(qwen_submit.subprocess, "check_output",
                                       lambda cmd, input, text: (sent.update(json.loads(input)), "{}")[1]):
                    with self.assertRaisesRegex(RuntimeError, "Incomplete or changed"):
                        qwen_submit.audit(self.root, self.root, 8)
            self.assertEqual(sent, expected)
            self.assertEqual(sorted(reads), units)
            sent.clear()
            result = qwen_submit.audit(self.root, self.root, 8)
        self.assertEqual(sent, expected)
        self.assertEqual((result["verified_new"], result["verified_total"]), (3, 5))
        self.assertEqual(qwen_submit.audit(self.root, self.root, 8), {"verified_new": 0, "verified_total": 5})

    def run_phase(self, phase, *extra, unmarked=()):
        """main() in `phase` on the fixture's root, with a BOINC that has every submitted unit: what
        it printed, the units it submitted and the units it sent to the database check. The submit
        ends well but leaves the `unmarked` units without their marker."""
        submitted, asked = [], []

        def submit(cmd, **kw):
            self.assertEqual(cmd[1:3], ["qwen", "submit"])
            for path in sorted((self.root / "units").glob("*/qwen.json")):
                if not (path.parent / "submitted").exists() and path.parent.name not in unmarked:
                    (path.parent / "submitted").write_text("")
                    submitted.append(path.parent.name)

        def php(cmd, input, text):
            sent = json.loads(input)
            asked.extend(Path(p).parent.name for p in sent)
            return json.dumps({json.loads(Path(p).read_text())["id"]: {"job_sha256": sha, "workunit_id": 7}
                               for p, sha in sent.items()})

        argv = ["qwen_submit.py", "--share", str(self.root.parent.parent), "--campaign", "camp",
                "--prompt-version", "3", "--phase", phase, *extra]
        out = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out), \
                mock.patch.object(qwen_submit, "inventory", lambda *a, **kw: dict(self.STATE)), \
                mock.patch.object(qwen_submit, "stop_with_client"), \
                mock.patch.object(qwen_submit, "source_bindings", return_value=None), \
                mock.patch.object(qwen_submit.subprocess, "run", submit), \
                mock.patch.object(qwen_submit.subprocess, "check_output", php):
            qwen_submit.main()
        return [json.loads(line) for line in out.getvalue().splitlines()], submitted, asked

    PUBLISH = ("publish", "--engine-plan", "/project/plan.json", "--models", "/models", "--bundle-size", "4")

    def test_a_publication_reads_no_unit_after_submitting_and_verify_audits_them(self):
        self.fixture()
        self.receipt("bundle-00003-c")
        receipt = self.root / "audit.json"
        before = receipt.read_bytes()
        with self.count_job_reads() as reads:
            out, submitted, asked = self.run_phase(*self.PUBLISH)
        # Under the step lock: each unsent unit once, for admission, and no audit.
        self.assertEqual(submitted, ["bundle-00004-d", "bundle-00005-e"])
        self.assertEqual([p.parent.name for p in sorted(reads)], submitted)
        self.assertEqual((asked, receipt.read_bytes()), ([], before))
        self.assertEqual(out[-1], {"campaign": "camp", "phase": "published"})
        # Stopped before its verify: the next publication has nothing to send and reads no unit.
        with self.count_job_reads() as reads:
            out, submitted, asked = self.run_phase(*self.PUBLISH)
        self.assertEqual((reads, submitted, asked), ([], [], []))
        self.assertEqual(out, [{"campaign": "camp", "status": "nothing_unsent"}])
        with self.count_job_reads() as reads:
            out, submitted, asked = self.run_phase("verify")
        self.assertEqual((submitted, asked), ([], ["bundle-00004-d", "bundle-00005-e"]))
        units = sorted((self.root / "units").glob("*/qwen.json"))
        self.assertEqual(sorted(reads[:5]), units)  # the rest is the database check's stand-in
        self.assertEqual(out, [{"campaign": "camp", "phase": "verified", "unsent_units": 0, "verified_new": 2,
                                "verified_total": 5, "workunit_ids": [7, 7]}])
        rows = json.loads(receipt.read_text())
        self.assertEqual(rows["c" * 64]["audited_at"], 1.0)
        self.assertEqual(rows["d" * 64]["workunit_id"], 7)
        self.assertEqual(self.run_phase("verify")[0][0]["verified_new"], 0)

    def test_verify_writes_the_receipt_only_and_leaves_unsent_units_alone(self):
        self.fixture()
        files = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with mock.patch.object(qwen_submit, "admission", side_effect=AssertionError("admitted")):
            out, submitted, asked = self.run_phase("verify")
        self.assertEqual((submitted, asked), ([], ["bundle-00003-c"]))
        self.assertEqual((out[0]["verified_total"], out[0]["unsent_units"]), (3, 2))
        after = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual({p.name for p in after if files.get(p) != after[p]}, {"audit.json", ".audit.lock"})
        self.assertEqual(files.keys() - after.keys(), set())

    def test_verify_checks_that_every_page_of_the_chunk_has_its_outcome(self):
        self.fixture()
        unit = self.root / "units/bundle-00006-g"
        unit.mkdir()
        (unit / "qwen.json").write_text(json.dumps(
            {"id": "8" * 64, "prompt_version": 3,
             "pages": [{"doc_id": f"sn1_1900-01-01_ed-1_seq-{n}"} for n in (2, 3)]}))
        (unit / "submitted").touch()
        sample = self.root.parent / "sample.jsonl"
        sample.write_text("".join(f'{{"doc_id": "sn1_1900-01-01_ed-1_seq-{n}"}}\n' for n in (2, 3)))
        self.assertEqual(self.run_phase("verify", "--sample", str(sample))[2], ["bundle-00003-c", "bundle-00006-g"])
        sample.write_text("".join(f'{{"doc_id": "sn1_1900-01-01_ed-1_seq-{n}"}}\n' for n in (2, 9)))
        for _ in range(2):  # a repeat finds the same error
            with self.assertRaisesRegex(RuntimeError, "unprocessed native source: .*seq-9; retain READY"):
                self.run_phase("verify", "--sample", str(sample))

    def test_verify_stops_on_anything_to_reconcile(self):
        unit = self.root / "units/bundle-00001-a"
        cases = {
            "Submitted unit bundle-00001-a has no qwen.json": lambda: (unit / "qwen.json").unlink(),
            "Submitted unit bundle-00001-a has an unreadable": lambda: (unit / "qwen.json").write_text("{"),
            "Previously audited Qwen job changed": lambda: (unit / "qwen.json").write_text(
                json.dumps({"id": "a" * 64, "prompt_version": 3, "doc_id": "edited"})),
            "Previously audited Qwen job missing": lambda: shutil.rmtree(unit),
            "Duplicate staged Qwen identity": lambda: self.put("units", "bundle-00006-g", "c" * 64, submitted=True),
            "holds request version 1": lambda: self.put("units", "bundle-00006-g", "8" * 64, version=1, submitted=True),
        }
        for message, damage in cases.items():
            with self.subTest(message):
                shutil.rmtree(self.root, ignore_errors=True)
                self.fixture()
                damage()
                before = (self.root / "audit.json").read_bytes()
                with self.assertRaisesRegex(RuntimeError, message):
                    self.run_phase("verify")
                self.assertEqual((self.root / "audit.json").read_bytes(), before)
        shutil.rmtree(self.root)
        with self.assertRaisesRegex(RuntimeError, "does not exist"):
            self.run_phase("verify")

    def test_verify_counts_a_unit_that_another_publication_is_sending_as_unsent(self):
        self.fixture()
        unsent = self.run_phase("verify")[0][0]["unsent_units"]
        (self.root / "units/bundle-00004-d/submitting").touch()
        self.assertEqual(self.run_phase("verify")[0][0]["unsent_units"], unsent)
        with self.assertRaisesRegex(RuntimeError, "Uncertain Qwen submission"):
            self.run_phase(*self.PUBLISH)

    def test_verify_refuses_the_other_modes(self):
        self.fixture()
        for extra in (["--recipe-inputs"], ["--source-status"], ["--retire-parent", "x"],
                      ["--preflight"], ["--transaction", "x"], ["--held-only"], ["--inventory"],
                      ["--pool-free-bytes", "1"], ["--campaign", "../camp"]):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit) as stop:
                self.run_phase("verify", *extra)
            self.assertEqual(stop.exception.code, 2)
            self.assertIn("--phase verify", err.getvalue())

    def test_a_publication_that_leaves_a_unit_without_its_marker_fails(self):
        self.fixture()
        self.receipt("bundle-00003-c")
        with self.assertRaisesRegex(RuntimeError, "submission incomplete: 0 uncertain, 1 without receipts"):
            self.run_phase(*self.PUBLISH, unmarked=["bundle-00005-e"])
        self.assertTrue((self.root / "units/bundle-00004-d/submitted").exists())

    def test_verify_audits_the_batch_of_the_roots_version_and_resolution(self):
        for version, crop_res, batch in (("3", None, 8), ("3", "half", 8), ("3", "full", 9), ("5", None, 108)):
            with self.subTest(version=version, crop_res=crop_res), \
                    mock.patch.object(qwen_submit, "audit", return_value={}) as audit:
                shutil.rmtree(self.root, ignore_errors=True)
                self.put("units", "bundle-00001-a", "a" * 64, version=int(version), submitted=True)
                if crop_res:
                    (self.root / "crop-res").write_text(crop_res + "\n")
                self.run_phase("verify", "--prompt-version", version)
                self.assertEqual(audit.call_args.args[2], batch)

    @contextlib.contextmanager
    def after_the_first_of(self, names, event):
        """Runs `event` once, as another process would, right after the first call of any of the
        functions `names`."""
        left = [event]

        def then(real):
            def call(*args, **kw):
                result = real(*args, **kw)
                if left:
                    left.pop()()
                return result
            return call

        with contextlib.ExitStack() as stack:
            for name in names:
                stack.enter_context(mock.patch.object(qwen_submit, name, then(getattr(qwen_submit, name))))
            yield
        self.assertEqual(left, [])

    def test_a_unit_sent_and_audited_while_a_verify_starts_is_not_a_missing_one(self):
        self.fixture()
        unit = self.root / "units/bundle-00004-d"

        def sent_and_audited():
            (unit / "submitted").touch()
            raw = (unit / "qwen.json").read_bytes()
            qwen_submit.add_receipts(self.root, {"d" * 64: {
                "job_sha256": hashlib.sha256(raw).hexdigest(), "workunit_id": 7, "audited_at": 1.0}})

        # The receipt must be read before the units are listed.
        with self.after_the_first_of(["read_receipt", "submitted_jobs"], sent_and_audited):
            out, _, _ = self.run_phase("verify")
        self.assertEqual(out[0]["verified_total"], 4)

    def test_a_unit_staged_sent_and_audited_while_a_preparation_starts_is_not_a_missing_one(self):
        self.fixture()

        def staged_sent_and_audited():
            self.put("units", "bundle-00006-g", "8" * 64, submitted=True)
            self.receipt("bundle-00006-g")

        for phase in ("all", "prepare"):
            with self.subTest(phase=phase):
                shutil.rmtree(self.root)
                self.fixture()
                self.a.phase = phase
                with self.after_the_first_of(["read_receipt", "jobs_once"], staged_sent_and_audited):
                    pending, _, _ = qwen_submit.staged_units(self.a, self.root)
                self.assertEqual([p.name for p in pending], ["bundle-00004-d", "bundle-00005-e"])

    def test_a_unit_sent_while_a_verify_runs_is_audited_or_counted_as_unsent(self):
        self.fixture()
        shutil.rmtree(self.root / "units/bundle-00005-e")
        with self.after_the_first_of(["unsubmitted_units", "submitted_jobs"],
                                     (self.root / "units/bundle-00004-d/submitted").touch):
            out, _, asked = self.run_phase("verify")
        self.assertTrue(out[0]["unsent_units"] or "bundle-00004-d" in asked, out)
        self.assertEqual(self.run_phase("verify")[0][0]["unsent_units"], 0)

    def test_submitted_jobs_keep_the_units_order_and_name_the_first_bad_unit(self):
        self.fixture()
        units = sorted(p.parent for p in (self.root / "units").glob("*/submitted"))
        self.assertGreater(len(units), 1)
        jobs = [unit / "qwen.json" for unit in units]
        self.assertEqual([p for p, _, _ in qwen_submit.submitted_jobs(self.root)], jobs)
        self.assertEqual(qwen_submit.read_jobs(jobs[::-1]), qwen_submit.submitted_jobs(self.root)[::-1])
        jobs[-1].unlink()
        with self.assertRaisesRegex(RuntimeError, f"{units[-1].name} has no qwen.json"):
            qwen_submit.submitted_jobs(self.root)
        with self.assertRaises(FileNotFoundError):
            qwen_submit.read_jobs(jobs)
        jobs[0].write_text("{not json")
        with self.assertRaisesRegex(RuntimeError, f"{units[0].name} has an unreadable qwen.json"):
            qwen_submit.submitted_jobs(self.root)

    def test_the_receipt_is_replaced_whole(self):
        self.fixture()
        receipt = self.root / "audit.json"
        before = receipt.read_bytes()
        row = {"job_sha256": "9", "workunit_id": 9}
        # A write that fails part of the way leaves the receipt as it was.
        with self.assertRaises(TypeError):
            qwen_submit.add_receipts(self.root, {"9" * 64: {**row, "audited_at": object()}})
        self.assertEqual(receipt.read_bytes(), before)
        # A reader that has the old file open still reads all of it.
        with receipt.open("rb") as reader:
            qwen_submit.add_receipts(self.root, {"9" * 64: row})
            self.assertEqual(reader.read(), before)
        self.assertEqual(len(json.loads(receipt.read_text())), 3)

    def test_a_verify_puts_the_receipt_on_disk_also_when_it_finds_nothing_new(self):
        self.fixture()
        events, replace = [], Path.replace

        def fsync(fd):
            events.append("directory" if os.path.samestat(os.fstat(fd), self.root.stat()) else "file")

        with mock.patch.object(qwen_submit.os, "fsync", fsync), \
                mock.patch.object(Path, "replace", lambda p, to: (events.append("rename"), replace(p, to))[1]):
            qwen_submit.add_receipts(self.root, {"9" * 64: {"job_sha256": "9", "workunit_id": 9}})
            self.assertEqual(events, ["file", "rename", "directory"])
            events.clear()
            self.assertEqual(qwen_submit.audit(self.root, self.root, 8, [])["verified_new"], 0)
            self.assertEqual(events, ["directory"])

    def test_two_audits_at_once_keep_each_others_receipts(self):
        self.fixture()
        php = {}

        def check(cmd, input, text):
            # Another verify adds a row while this one waits for the database.
            qwen_submit.add_receipts(self.root, {"9" * 64: {"job_sha256": "9", "workunit_id": 9, "audited_at": 2.0}})
            php.update(json.loads(input))
            return json.dumps({json.loads(Path(p).read_text())["id"]: {"job_sha256": sha, "workunit_id": 1}
                               for p, sha in php.items()})

        with mock.patch.object(qwen_submit.subprocess, "check_output", check), \
                mock.patch.object(qwen_submit, "source_bindings", return_value=None):
            result = qwen_submit.audit(self.root, self.root, 8)
        rows = json.loads((self.root / "audit.json").read_text())
        self.assertEqual((len(rows), result["verified_total"]), (6, 6))
        self.assertEqual(rows["9" * 64]["workunit_id"], 9)
        # The same job again keeps its first row; another workunit for it is an error.
        same = {"9" * 64: {"job_sha256": "9", "workunit_id": 9, "audited_at": 3.0}}
        self.assertEqual(qwen_submit.add_receipts(self.root, same)["9" * 64]["audited_at"], 2.0)
        with self.assertRaisesRegex(RuntimeError, "another receipt"):
            qwen_submit.add_receipts(self.root, {"9" * 64: {"job_sha256": "9", "workunit_id": 8}})
        self.assertEqual(json.loads((self.root / "audit.json").read_text()), rows)

    def test_receipts_added_by_many_processes_at_once_are_all_kept(self):
        self.root.mkdir(parents=True)
        script = ("import sys, pathlib, qwen_submit\n"
                  "for n in range(20):\n"
                  "    qwen_submit.add_receipts(pathlib.Path(sys.argv[1]), {f'{sys.argv[2]}-{n}': {'workunit_id': n}})\n")
        runs = [subprocess.Popen([sys.executable, "-c", script, str(self.root), str(i)], cwd=HERE) for i in range(4)]
        self.assertEqual([run.wait(timeout=60) for run in runs], [0] * 4)
        self.assertEqual(len(json.loads((self.root / "audit.json").read_text())), 80)


class ClientGoneTest(unittest.TestCase):
    """stop_with_client in a process of its own, as the server runs it."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.share = Path(tmp.name)

    def start(self, body, first=b"hold\n"):
        script = ("import subprocess, sys, time\nfrom pathlib import Path\nimport qwen_submit\n"
                  "share = Path(sys.argv[1])\nqwen_submit.stop_with_client()\n" + body)
        child = subprocess.Popen([sys.executable, "-c", script, str(self.share)], cwd=HERE,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(child.stderr.close)
        self.addCleanup(child.stdout.close)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        child.stdin.write(first)
        child.stdin.flush()
        self.assertEqual(child.stdout.readline(), b"ready\n")
        return child

    def assert_stops(self, child):
        time.sleep(0.2)
        self.assertIsNone(child.poll())
        child.stdin.close()
        self.assertEqual(child.wait(20), 1)
        self.assertIn(b"the shipper went away", child.stderr.read())

    def test_it_stops_waiting_for_the_staging_lock(self):
        with qwen_submit.stage_roots_lock(self.share):
            self.assert_stops(self.start(
                "print('ready', flush=True)\nwith qwen_submit.stage_roots_lock(share):\n    pass\n"))

    # One read that never ends (a stalled share) among others that do. An idle thread in `read` stands
    # in for it, as it does for a file operation: neither is interrupted by the signal.
    STALLED = ("import os, threading\nstalled = os.pipe()[0]\nreached = threading.Event()\n"
               "def read(n):\n    if n == 1:\n        reached.set()\n        os.read(stalled, 1)\n"
               "    elif n == 0:\n        reached.wait()\n        first()\n    return n\n")

    def test_a_stalled_read_keeps_neither_the_lock_nor_the_process(self):
        # After the lock is released the child waits for a line, so the test can take the lock
        # before the process ends.
        child = self.start(
            self.STALLED + "def first():\n    print('ready', flush=True)\n"
            "try:\n    with qwen_submit.stage_roots_lock(share):\n        qwen_submit.in_threads(read, range(100))\n"
            "finally:\n    (share / 'released').touch()\n    while not (share / 'go').exists():\n        time.sleep(0.02)\n")
        time.sleep(0.2)
        with self.assertRaises(SystemExit), contextlib.redirect_stdout(io.StringIO()):
            with qwen_submit.stage_roots_lock(self.share, wait_secs=0):
                pass
        child.stdin.close()
        deadline = time.monotonic() + 20
        while not (self.share / "released").exists():
            self.assertLess(time.monotonic(), deadline, "the stalled read kept the staging lock")
            time.sleep(0.02)
        self.assertIsNone(child.poll())
        with qwen_submit.stage_roots_lock(self.share, wait_secs=0):
            pass
        (self.share / "go").touch()
        self.assertEqual(child.wait(20), 1)
        self.assertIn(b"the shipper went away", child.stderr.read())

    def test_a_failed_read_ends_the_process_though_another_is_stalled(self):
        child = self.start(self.STALLED + "def first():\n    raise OSError('read failed')\n"
                           "print('ready', flush=True)\nqwen_submit.in_threads(read, range(100))\n")
        self.assertEqual(child.wait(20), 1)
        self.assertIn(b"read failed", child.stderr.read())

    def test_a_step_that_has_begun_finishes_before_it_stops(self):
        # Killed half-way, a stage can leave a page a retry refuses, and a model copy its temporary file.
        stage = ("import sys, time; from pathlib import Path; share = Path(sys.argv[1]); "
                 "(share / 'begun').touch(); time.sleep(1.5); (share / 'done').touch()")
        child = self.start(
            "root = share / 'qwen' / 'root'\nroot.mkdir(parents=True)\nprint('ready', flush=True)\n"
            "with qwen_submit.stage_roots_lock(share):\n    with qwen_submit.whole_step(), qwen_submit.held_run(root):\n"
            f"        subprocess.run([sys.executable, '-c', {stage!r}, str(share)], check=True)\n"
            "    (share / 'next step').touch()\n")
        deadline = time.monotonic() + 20
        while not (self.share / "begun").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        self.assert_stops(child)
        self.assertTrue((self.share / "done").exists())
        self.assertFalse((self.share / "next step").exists())
        # The step ended cleanly: its marker is cleared and the lock is free.
        self.assertEqual(qwen_submit.held_runs(self.share / "qwen" / "root"), [])
        with qwen_submit.stage_roots_lock(self.share, wait_secs=0):
            pass

    def test_a_pipe_that_closes_before_the_whole_line_counts_as_gone(self):
        for first in (b"", b"hol"):
            with self.subTest(first=first):
                self.assert_stops(self.start("print('ready', flush=True)\ntime.sleep(60)\n", first))

    def test_a_stdin_that_does_not_ask_for_it_is_not_watched(self):
        body = "print('ready', flush=True)\ntime.sleep(0.5)\n"
        child = self.start(body, b"other\n")
        child.stdin.close()
        self.assertEqual(child.wait(20), 0, child.stderr.read())
        script = "import qwen_submit, time\nqwen_submit.stop_with_client()\n" + body
        done = subprocess.run([sys.executable, "-c", script], cwd=HERE, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=20)
        self.assertEqual((done.returncode, done.stdout), (0, b"ready\n"), done.stderr)
        closed = subprocess.run(["sh", "-c", 'exec "$0" -c "$1" <&-', sys.executable, script], cwd=HERE,
                                capture_output=True, timeout=20)
        self.assertEqual((closed.returncode, closed.stdout), (0, b"ready\n"), closed.stderr)

    def test_only_a_preparation_watches(self):
        for phase, watches in (("prepare", 1), ("publish", 0), ("all", 0), ("verify", 0)):
            with self.subTest(phase=phase), \
                    mock.patch.object(sys, "argv", ["qwen_submit.py", "--campaign", "camp", "--phase", phase]), \
                    mock.patch.object(qwen_submit, "verify", side_effect=RuntimeError("far enough")), \
                    mock.patch.object(qwen_submit, "inventory", side_effect=RuntimeError("far enough")), \
                    mock.patch.object(qwen_submit, "stop_with_client") as watch:
                with self.assertRaisesRegex(RuntimeError, "far enough"):
                    qwen_submit.main()
                self.assertEqual(watch.call_count, watches)


if __name__ == "__main__":
    unittest.main()
