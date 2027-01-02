"""Regression tests for real-source Qwen replenishment; no GPU, Pillow or network."""
import hashlib
import contextlib
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import inspect
import json
import os
import queue
import re
from pathlib import Path
import shutil
import subprocess
import sys
import stat
import tarfile
import tempfile
import time
import threading
import types
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name, path=None):
    spec = importlib.util.spec_from_file_location(name, path or HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archive = load("archive_alto")
quality = load("quality_feed")
submit = load("qwen_submit")
driver = load("qwen_feed")
source = load("qwen_source")
shipment = load("qwen_shipment")
cohort = load("qwen_auto_cohort", HERE.parents[1] / "qwen-auto-cohort.py")
DOC = "sn1_1900-01-02_ed-1_seq-3"


def frozen_page(doc=DOC):
    return {"doc_id": doc, "batch": "xx_test", "batch_version": 1,
            "bytes": 12, "sha256": "a" * 64}


def terminal_provenance(unit):
    image = {"bytes": 3, "sha256": hashlib.sha256(b"jpg").hexdigest()}
    quality = json.dumps({"doc_id": unit.name, "inputs": {"page": image}}).encode()
    (unit / "quality.json").write_bytes(quality)
    binding = {"schema": 1, "source": frozen_page(unit.name), "jpeg": image}
    (unit / "source-provenance.json").write_text(json.dumps({
        "schema": 1, "binding": binding, "quality_sha256": hashlib.sha256(quality).hexdigest()}))


def empty_boinc_php(project):
    directory = project / "html/inc"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "boinc_db.inc").write_text("""<?php
class BoincApp {
    static function lookup($query) { return (object)["id" => 1]; }
}
class BoincWorkunit {
    static function enum($query) { return []; }
}
""")


_SETTINGS = mock.patch.dict(os.environ, {"SERVER_HOST": "settings.example.invalid", "SERVER_CT": "903",
                                         "SCAN_SERVER": "http://scan.example.invalid:8380"})


def setUpModule():
    """The scripts have no built-in server host, container or scan server: the tests set them."""
    _SETTINGS.start()


def tearDownModule():
    _SETTINGS.stop()


class ConcentrateTest(unittest.TestCase):
    def test_max_archives_flag_default_validation_and_use(self):
        import qwen_feed
        base = ["--campaign", "test", "--archive-host", "archive.invalid", "--state", "/tmp/x", "--server-host", "example.invalid",
                "--scan-server", "http://scan.invalid"]
        for value, ok in (("1", True), ("32", True), ("0", False), ("33", False)):
            with self.subTest(value=value), mock.patch.object(sys, "argv", ["qwen_feed.py", *base, "--max-archives", value, "--prep-ct", "901"]):
                with mock.patch.object(qwen_feed, "ship_subsets", return_value=None), \
                        mock.patch.object(qwen_feed, "tick", return_value=None):
                    try:
                        qwen_feed.main()
                        accepted = True
                    except SystemExit:
                        accepted = False
                    self.assertEqual(accepted, ok)
        self.assertEqual(qwen_feed.MAX_BATCHES, 4)
        pages = [{"batch": "a", "batch_version": 1}] * 3 + [{"batch": "b", "batch_version": 1}] * 2
        self.assertEqual([p["batch"] for p in qwen_feed.concentrate(pages, 9, 1)], list("aaa"))
        self.assertEqual([p["batch"] for p in qwen_feed.concentrate(pages, 9, 2)], list("aaabb"))

    def test_a_chunk_comes_from_the_most_represented_batches_in_damage_order(self):
        # #1435: one archive scan yields every page of its batch, so few batches make a fast tick.
        from qwen_feed import concentrate
        pages = [{"batch": b, "batch_version": 1, "doc_id": str(i)} for i, b in enumerate("aabcbbbddea")]
        self.assertEqual([p["batch"] + p["doc_id"] for p in concentrate(pages, 5)],
                         ["b2", "b4", "b5", "b6", "a0"])
        # At most max_batches batches, even when that leaves the chunk short.
        self.assertEqual([p["batch"] for p in concentrate(pages, 20, max_batches=2)], list("bbbbaaa"))
        # Equal counts go by first appearance.
        self.assertEqual([p["batch"] for p in concentrate(pages[:4], 4, max_batches=1)], list("aa"))
        self.assertEqual(concentrate([], 5), [])
        # A batch's versions are separate archives, so separate groups.
        versions = [{"batch": "a", "batch_version": v, "doc_id": str(v)} for v in (1, 2, 2, 3)]
        self.assertEqual([p["batch_version"] for p in concentrate(versions, 4, max_batches=1)], [2, 2])


@unittest.skipUnless(shutil.which("php"), "PHP CLI required for actual query JSON encoding")
class PublicationRowsPhpTest(unittest.TestCase):
    def test_real_php_empty_result_for_fresh_and_no_selected_workunits(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            empty_boinc_php(project)
            job = {"id": "a" * 64, "doc_id": DOC}
            path = project / "qwen.json"
            path.write_text(json.dumps(job))
            for selected in ([], [(path, job)]):
                with self.subTest(selected=len(selected)):
                    self.assertEqual(submit.publication_rows(project, selected, "usnm_qwen"), {})

    def test_admission_counts_the_queue_without_loading_its_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder)
            (project / "html/inc").mkdir(parents=True)
            (project / "download").mkdir()
            (project / "quality").mkdir()
            (project / "html/inc/boinc_db.inc").write_text("""<?php
class BoincApp { static function lookup($where) { return (object)["id" => 6, "min_version" => 117]; } }
class BoincAppVersion { static function enum($where) {
    return [(object)["plan_class" => "test_8b", "platformid" => "1", "version_num" => "117"]]; } }
class BoincDb {
    static function get() { return new BoincDb; }
    function count($table, $where) {
        if ($table === "result" && $where === "appid=6 AND server_state=2") return 20000;
        if ($table === "result" && $where === "appid=6 AND server_state=4") return "31";
        if ($table === "workunit") return strpos($where, "min_quorum=2") === false ? 10000 : 9000;
        throw new RuntimeException("unexpected count: $table $where");
    }
}
""")
            state = submit.inventory(project, project, batch=8)
        self.assertGreater(state.pop("free_bytes"), 0)
        self.assertEqual(state, {
            "ready": 20000, "dispatched": 31, "fresh_pairs": 9000, "unresolved_native": 10000, "min_version": 117,
            "app_versions": [{"plan_class": "test_8b", "platformid": 1, "version_num": 117}]})

    def test_non_object_publication_response_fails_closed(self):
        with mock.patch.object(submit.subprocess, "check_output", return_value="[]"):
            with self.assertRaisesRegex(RuntimeError, "changed publication reconciliation"):
                submit.publication_rows(Path("."), [], "usnm_qwen")


@unittest.skipUnless(shutil.which("flock"), "real util-linux flock required for host/CT gate rehearsal")
class LockedThinPoolTest(unittest.TestCase):
    def test_pool_probe_and_publication_share_the_lock_and_failed_probes_never_publish(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            for name, body in {
                "pct": """import os, sys
args = sys.argv[4:]
args = [os.environ["BRIDGE_LOCK"] if a == "/run/usnm-boinc-step.lock" else a for a in args]
os.execvp(args[0], args)
""",
                "lvs": """import fcntl, json, os, sys
with open(os.environ["BRIDGE_LOCK"], "a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        raise RuntimeError("thin-pool probe outside bridge mutex")
if os.environ["POOL_FREE"] == "fail":
    sys.exit(2)
print(json.dumps({"report": [{"lv": [{"lv_size": os.environ["POOL_FREE"], "data_percent": "0"}]}]}))
""",
            }.items():
                path = base / name
                path.write_text("#!" + sys.executable + "\n" + body)
                path.chmod(0o755)
            server = """import fcntl, os
from pathlib import Path
with open(os.environ["BRIDGE_LOCK"], "a") as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        raise RuntimeError("publication outside bridge mutex")
Path(os.environ["PUBLISHED"]).write_text("published")
print("server entered")
"""
            script = (inspect.getsource(shipment.locked_transaction)
                      + "\nimport sys, json\nraise SystemExit(locked_transaction(*json.loads(sys.argv[1])))")
            published = base / "published"
            environment = dict(os.environ, PATH=str(base) + os.pathsep + os.environ["PATH"],
                               BRIDGE_LOCK=str(base / "bridge.lock"), PUBLISHED=str(published))
            minimum = 50 * 1024**3 + 54 * 64 * 1024**2
            for free, status in ((str(minimum - 1), 75), ("fail", 1), (str(minimum), 0)):
                with self.subTest(free=free):
                    result = subprocess.run(
                        [sys.executable, "-c", script,
                         json.dumps([103, 1, "a" * 64, 54, 50, [sys.executable, "-c", server]])],
                        env=dict(environment, POOL_FREE=free), capture_output=True, text=True, timeout=10)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual(published.exists(), status == 0)
                    if status == 75:
                        self.assertEqual(json.loads(result.stdout)["shipment_gate"]["reserve_pages"], 54)
                    with (base / "bridge.lock").open("a") as lock:
                        driver.fcntl.flock(lock, driver.fcntl.LOCK_EX | driver.fcntl.LOCK_NB)


@unittest.skipUnless(os.environ.get("USNM_QUALITY_BUNDLE_FIXTURE"),
                     "invoked by the actual Rust default-bundle staging regression")
class RustQualityBundleContractTest(unittest.TestCase):
    def test_actual_default_bundle_and_retained_acknowledgement_share_worker_defaults(self):
        base = Path(os.environ["USNM_QUALITY_BUNDLE_FIXTURE"])
        qroot = base / "quality/v1-wave5"
        native_root = base / "qwen/v1-wave5"
        quality_path, = (qroot / "units").glob("*/quality.json")
        raw_bundle = quality_path.read_bytes()
        bundle = json.loads(raw_bundle)
        self.assertEqual(len(bundle["pages"]), 2)
        self.assertTrue(bundle["function_words"])
        self.assertTrue(all("function_words" not in page for page in bundle["pages"]))
        native = list(submit.jobs(native_root))
        recipe = {
            "campaign": "v1-wave5", "prompt_version": 3, "bundle_size": 200,
            "engine_image": bundle["engine"]["image"], "readers": "loc,as,ours-tesseract",
            "native_engine": native[0][1]["engine"],
        }

        def fingerprint(path):
            return {"bytes": path.stat().st_size, "sha256": shipment.file_hash(path)}

        recipe["stage_binary"] = fingerprint(Path(os.environ["USNM_QUALITY_STAGE_BINARY"]))
        recipe["places"] = fingerprint(base / "places.txt")
        samples = {row["doc_id"]: row for row in map(json.loads, (base / "sample.jsonl").read_text().splitlines())}
        members = []
        for page in bundle["pages"]:
            doc = page["doc_id"]
            original = json.loads((qroot / "texts" / (doc + ".image-provenance.json")).read_text())
            provenance = qroot / "texts" / (doc + ".loc-provenance.json")
            shipment.save(provenance, {
                "doc_id": doc, "sha256": shipment.file_hash(base / "scans" / (doc + ".xml")),
                "archive": "dlc_abc_ver01.tar.bz2", "member": doc + "/ocr.xml", "archive_bytes": 1000})
            files = {f"scans/{doc}.{ext}": fingerprint(base / "scans" / (doc + "." + ext))
                     for ext in ("jpg", "xml")}
            files[f"texts/{doc}.json"] = fingerprint(base / "texts" / (doc + ".json"))
            for suffix in ("image-provenance.json", "loc-provenance.json"):
                files[f"texts/{doc}.{suffix}"] = fingerprint(qroot / "texts" / (doc + "." + suffix))
            member = {"source": original["source"], "sample": samples[doc], "files": files,
                      "quality_alto": shipment.quality_alto((base / "scans" / (doc + ".xml")).read_bytes())}
            members.append(member)
        parent = {"schema": 1, "campaign": "v1-wave5", "chunk": "c00001",
                  "checksums_sha256": "a" * 64, "members": members}
        value = shipment.manifest(parent, members, recipe)
        for member in members:
            submit.quality_source_binding(qroot, member, recipe, create=True)
        quality_jobs = [(quality_path, bundle)]
        submit.check_transaction_jobs(value, native, quality_jobs, recipe["native_engine"])

        tx = base / "qwen-shipments/v1-wave5" / value["id"]
        shipment.freeze(tx / "engine.json", recipe["native_engine"])
        receipt = {"schema": 1, "transaction_id": value["id"], "parent_id": value["parent"]["id"],
                   "status": "acknowledged", "native_acknowledged": True, "quality_acknowledged": True,
                   "members": {m["source"]["doc_id"]: {"native": "published", "quality": "published"} for m in members}}
        for kind, selected, app in (("native", native, "usnm_qwen"), ("quality", quality_jobs, "usnm_quality")):
            shipment.freeze(tx / (kind + "-intent.json"), {job["id"]: shipment.file_hash(path) for path, job in selected})
            rows = {}
            for number, (path, job) in enumerate(selected, 1):
                (path.parent / "submitted").write_text(app + "_" + job["id"])
                rows[job["id"]] = {"job_sha256": shipment.file_hash(path), "workunit_id": number,
                                   "batch": 8 if kind == "native" else 0, "min_quorum": 2, "target_nresults": 2}
                if kind == "native":
                    rows[job["id"]]["source_bindings"] = submit.source_bindings(native_root, job)
            receipt[kind + "_workunits"] = rows
        shipment.save(native_root / "audit.json", receipt["native_workunits"])
        args = types.SimpleNamespace(share=base, campaign="v1-wave5")
        submit.verify_acknowledgement(args, tx, value, receipt)

        # serde defaults absent/empty page words; the worker inherits the bundle list.
        for words in ([], bundle["function_words"]):
            changed = json.loads(raw_bundle)
            changed["pages"][0]["function_words"] = words
            submit.check_transaction_jobs(value, native, [(quality_path, changed)], recipe["native_engine"])
        for field in ("function_words", "crop_seed", "k_crops", "bundle_words", "null_words"):
            changed = json.loads(raw_bundle)
            if field == "bundle_words":
                changed["function_words"] = ["different"]
            elif field in ("function_words", "null_words"):
                changed["pages"][0]["function_words"] = ["different"] if field == "function_words" else None
            else:
                changed["pages"][0][field] += 1
            quality_path.write_text(json.dumps(changed))
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "quality job staging parameters"):
                submit.verify_acknowledgement(args, tx, value, receipt)
        quality_path.write_bytes(raw_bundle)
        submit.verify_acknowledgement(args, tx, value, receipt)


class SubsetShipmentTest(unittest.TestCase):
    """Offline process-boundary rehearsal; never a live BOINC/SSH proof."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.base = Path(self.folder.name)
        self.outbox = self.base / "outbox"
        self.chunk = self.outbox / "test/c00001"
        self.chunk.parent.mkdir(parents=True)
        pages = [{**frozen_page(f"sn1_1900-01-02_ed-1_seq-{i}"), "date": "1900-01-02", "lang": "srp"}
                 for i in range(1, 97)]
        cache = self.base / "archive-cache"
        cache.mkdir()
        for page in pages:
            doc = page["doc_id"]
            (cache / (doc + ".provenance.json")).write_text(json.dumps({
                "doc_id": doc, "sha256": hashlib.sha256(b"alto").hexdigest(),
                "archive": "xx_test_ver01.tar.bz2", "member": doc + "/ocr.xml",
                "archive_bytes": 1000}, indent=2) + "\n")
        quality.write_chunk(str(self.chunk.parent), self.chunk.name, pages,
                            {p["doc_id"]: (b"jpg", b"alto", {}, None) for p in pages}, str(cache))
        self.share = self.base / "server"
        (self.share / "quality/v1-wave9").mkdir(parents=True)
        (self.share / "quality/v1-wave9/places.txt").write_text("London\n")
        self.plan = self.base / "plan.json"
        self.plan.write_text(json.dumps({"engine": dict(cohort.ENGINE, models=cohort.MODELS)}))
        self.binary = self.base / "usnm-boinc-stage"
        self.binary.write_text("offline stage fixture")
        self.state = {"fresh_pairs": 446, "unresolved_native": 1946, "free_bytes": 100 * 1024**3,
                      "app_versions": [{"plan_class": "test_8b", "platformid": 1, "version_num": 117}],
                      "min_version": 117}
        self.args = types.SimpleNamespace(
            campaign="test", outbox=self.outbox, server_host="offline", server_ct=903,
            qwen_root=None, prompt_version=3, qwen_yiddish_root=None, yiddish_prompt_version=4,
            engine_image="sha256:" + "a" * 64, readers="loc-hist,as", bundle_size=200,
            max_chunks=1, min_free_gb=50, qwen_max_ready=1000, max_unresolved=2000,
            qwen_engine_plan="/project/plan.json", qwen_models="/project/models",
            step_window_minutes=0, what_if=False)
        self.db = {"usnm_qwen": {}, "usnm_quality": {}}
        self.commands = []
        self.transfers = []
        self.native_crash = False
        self.quality_failure = False
        self.lose_response = False
        self.outcomes = {}
        self.server_race = False
        self.locked_pool_free = 100 * 1024**3
        self.real_publication_rows = submit.publication_rows
        self.real_subprocess_run = subprocess.run
        for owner, name, replacement in (
                (driver, "remote", self.remote), (driver, "transfer_subset", self.transfer),
                (submit, "publication_rows", self.rows),
                (submit.subprocess, "run", self.run_command),
                (submit, "inventory", lambda *_: {**self.state, **(
                    {"fresh_pairs": 500, "unresolved_native": 2000} if self.server_race else {})})):
            patch = mock.patch.object(owner, name, side_effect=replacement)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(driver.shutil, "disk_usage", return_value=types.SimpleNamespace(free=100 * 1024**3))
        patch.start()
        self.addCleanup(patch.stop)

    def transfer(self, args, payload, identity):
        value = shipment.validate(json.loads((payload / "manifest.json").read_text()))
        shipment.verify_payload(payload, value)
        self.transfers.append(value)
        token = "upload-" + "a" * 32
        target = self.share / "qwen-shipments/test" / identity / token
        target.parent.mkdir(parents=True, exist_ok=True)
        driver.shutil.copytree(payload, target)
        return token

    def server_args(self, identity=None):
        return types.SimpleNamespace(
            campaign="test", share=self.share, project=self.share / "usnmocr", transaction=identity,
            upload="upload-" + "a" * 32, prompt_version=3, max_pages=100,
            stage_binary=str(self.binary), engine_plan=self.plan, models=self.base / "models",
            max_ready=self.args.qwen_max_ready, max_unresolved=self.args.max_unresolved, reserve_mib=64,
            min_free_gb=50, before_opening=False)

    def remote(self, host, args, data=None, user="root"):
        if "--recipe-inputs" in args:
            return json.dumps(submit.recipe_inputs(self.server_args())).encode()
        if "--inventory" in args:
            return json.dumps(self.state).encode()
        if "lvs" in args:
            return json.dumps({"report": [{"lv": [{"lv_size": str(100 * 1024**3), "data_percent": "0"}]}]}).encode()
        if args[:2] == ["python3", "-c"]:
            ct, wait, identity, pages, floor, command = json.loads(args[-1])
            self.assertEqual(ct, self.args.server_ct)
            self.assertIn("/run/usnm-boinc-step.lock", args[2])
            if self.locked_pool_free - pages * 64 * 1024**2 < floor * 1024**3:
                gate = {"shipment_gate": {"transaction_id": identity, "reserve_pages": pages,
                                          "phase": "locked_thin_pool", "free_bytes": self.locked_pool_free}}
                raise subprocess.CalledProcessError(75, args, output=json.dumps(gate).encode())
            args = command
        else:
            self.assertIn("/run/usnm-boinc-step.lock", args)
        if "--retire-parent" in args:
            a = self.server_args()
            a.retire_parent = args[args.index("--retire-parent") + 1]
            with contextlib.redirect_stdout(io.StringIO()) as output:
                submit.retire_parent(a)
            return output.getvalue().encode()
        identity = args[args.index("--transaction") + 1]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                submit.run_transaction(self.server_args(identity))
            except (subprocess.CalledProcessError, SystemExit) as error:
                code = error.returncode if isinstance(error, subprocess.CalledProcessError) else error.code
                raise subprocess.CalledProcessError(code, args, output=output.getvalue().encode()) from error
        if self.lose_response:
            self.lose_response = False
            raise subprocess.TimeoutExpired(args, 7200)
        return output.getvalue().encode()

    def rows(self, project, selected, app, batch=8):
        return {job["id"]: self.db[app][job["id"]] for _, job in selected if job["id"] in self.db[app]}

    def run_command(self, command, **kwargs):
        self.commands.append(command)
        app, operation = command[1:3]
        if operation == "function-words":
            return
        root = Path(command[command.index("--root") + 1])
        if operation == "stage" and app == "quality":
            sample = Path(command[command.index("--sample") + 1])
            for row in map(json.loads, sample.read_text().splitlines()):
                doc = row["doc_id"]
                if any((root / layout / doc / "quality.json").exists() for layout in ("pages", "units")):
                    continue
                prepared = shipment.encoded({
                    "export": json.loads((sample.parent / f"texts/{doc}.json").read_text()),
                    "readers": command[command.index("--readers") + 1]})
                job = {"doc_id": doc, "id": shipment.digest(row), "language": row["lang"], "group": "test",
                       "engine": {"image": self.args.engine_image},
                       "function_words": ["the"], "crop_seed": 522, "k_crops": 12,
                       "readers": [{"name": "loc", "source": "loc-alto"}], "inputs": {
                    "page": {"bytes": 3, "sha256": hashlib.sha256(b"jpg").hexdigest()},
                    "alto": shipment.quality_alto((sample.parent / f"scans/{doc}.xml").read_bytes()),
                    "places": {"bytes": (root / "places.txt").stat().st_size,
                               "sha256": shipment.file_hash(root / "places.txt")},
                    "texts": {"bytes": len(prepared), "sha256": hashlib.sha256(prepared).hexdigest()}}}
                job["id"] = shipment.digest(job)
                for layout in ("pages", "units"):
                    shipment.save(root / layout / doc / "quality.json", job)
                    (root / layout / doc / "texts.json").write_bytes(prepared)
                    (root / layout / doc / "page.jpg").write_bytes(b"jpg")
                    shipment.save(root / layout / doc / "sample.json", row)
            return
        members = json.loads(Path(command[command.index("--members") + 1]).read_text())
        if operation == "stage":
            qroot = Path(command[command.index("--quality-root") + 1])
            for doc in members:
                unit = root / "units" / doc
                if (unit / "qwen.json").exists() or any((unit / marker).exists() for marker in ("no_crops", "too_large")):
                    continue
                raw = (qroot / "pages" / doc / "quality.json").read_bytes()
                job = json.loads(raw)
                shipment.mkdir(unit)
                (unit / "quality.json").write_bytes(raw)
                binding = json.loads((qroot / "texts" / (doc + ".image-provenance.json")).read_text())
                shipment.save(unit / "source-provenance.json", {
                    "schema": 1, "quality_sha256": hashlib.sha256(raw).hexdigest(), "binding": binding})
                native = {"doc_id": doc, "id": shipment.digest({"qwen": job}), "input": job["inputs"]["page"],
                          "v": 1, "prompt_version": 3, "language": "srp", "group": "test",
                          "gpu_timeout_secs": 14400, "cpu_timeout_secs": 7200,
                          "max_tokens_per_1000px2": 4, "crops": [{"id": "c01", "loc_text": "text"}],
                          "engine": json.loads(self.plan.read_text())["engine"]}
                for name in ("page.jpg", "sample.json"):
                    shutil.copyfile(qroot / "pages" / doc / name, unit / name)
                outcome = self.outcomes.get(doc)
                if outcome:
                    (unit / outcome).write_text("bound terminal evidence")
                    if outcome == "too_large":
                        shipment.save(unit / "rejected-qwen.json", native)
                else:
                    shipment.save(unit / "qwen.json", native)
            return
        self.assertEqual(operation, "submit")
        if app == "quality" and self.quality_failure:
            raise subprocess.CalledProcessError(75, command)
        for path, job in submit.selected_jobs(root, app + ".json", members):
            if (path.parent / "submitted").exists():
                continue
            name = "usnm_" + app + "_" + job["id"]
            (path.parent / "submitting").write_text(name)
            self.db["usnm_" + app][job["id"]] = {
                "job_sha256": shipment.file_hash(path), "workunit_id": len(self.db["usnm_" + app]) + 1,
                "batch": 8 if app == "qwen" else 0, "min_quorum": 2, "target_nresults": 2}
            if app == "qwen":
                download = self.server_args().project / "download"
                shipment.mkdir(download)
                shutil.copyfile(path, download / (job["id"] + "_qwen_json"))
                shutil.copyfile(path.parent / "page.jpg", download / (job["id"] + "_page_jpg"))
            if app == "qwen" and self.native_crash:
                self.native_crash = False
                raise subprocess.CalledProcessError(1, command)
            (path.parent / "submitting").replace(path.parent / "submitted")

    def ship(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = driver.ship_subsets(self.args)
        return code, output.getvalue()

    def receipts(self):
        return [json.loads(path.read_text()) for path in
                (self.outbox / ".qwen-transactions/test/c00001").glob("*/receipt.json")]

    def test_exact_54_of_96_transfer_mixed_outcomes_and_parent_retirement(self):
        self.outcomes = {DOC: "no_crops", "sn1_1900-01-02_ed-1_seq-4": "too_large"}
        unrelated = self.share / "qwen/test/units/sn9_1900-01-02_ed-1_seq-1"
        shipment.save(unrelated / "qwen.json", {"doc_id": unrelated.name, "id": "d" * 64, "prompt_version": 3})
        code, output = self.ship()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.transfers), 1)
        self.assertEqual(len(self.transfers[0]["members"]), 54)
        self.assertEqual([m["source"]["doc_id"] for m in self.transfers[0]["members"]],
                         [f"sn1_1900-01-02_ed-1_seq-{i}" for i in range(1, 55)])
        self.assertEqual(len(self.db["usnm_qwen"]), 52)
        self.assertFalse((unrelated / "submitted").exists())
        self.assertTrue((self.chunk / "READY").exists())
        receipt = self.receipts()[0]
        self.assertEqual(receipt["reserve_pages"], 54)
        self.assertEqual(receipt["members"][DOC]["native"], "no_crops")
        self.assertIn('"native_acknowledged": true', output)
        retire = self.server_args()
        retire.retire_parent = self.transfers[0]["parent"]["id"]
        with self.assertRaisesRegex(RuntimeError, "incomplete or overlapping"):
            submit.retire_parent(retire)
        self.assertTrue(list((self.share / "qwen-shipments/test").glob("*/input")))
        self.state.update(fresh_pairs=0, unresolved_native=0)
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual([len(v["members"]) for v in self.transfers], [54, 42])
        self.assertFalse(self.chunk.exists())
        self.assertEqual(len(self.db["usnm_qwen"]), 94)
        self.assertEqual(len(self.db["usnm_quality"]), 96)
        self.assertFalse(list((self.share / "qwen-shipments/test").glob("*/input")))

    def test_native_publication_crash_reconciles_then_quality_exit75_is_partial(self):
        self.native_crash = True
        self.assertEqual(self.ship()[0], 1)
        self.assertEqual(len(self.db["usnm_qwen"]), 1)
        self.assertTrue(self.chunk.exists())
        self.quality_failure = True
        code, output = self.ship()
        self.assertEqual(code, 75)
        self.assertIn('"status": "partial"', output)
        self.assertIn('"native_acknowledged": true', output)
        self.assertEqual(len(self.db["usnm_qwen"]), 54)
        self.assertEqual(len(self.transfers), 1)
        before = dict(self.db["usnm_qwen"])
        self.quality_failure = False
        # A published replay needs no new native headroom.
        self.server_race = True
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(self.db["usnm_qwen"], before)
        self.assertTrue(self.chunk.exists())
        self.assertFalse(list((self.share / "qwen/test/units").glob("*/submitting")))

    def test_locked_capacity_race_defers_without_publication_and_keeps_subset(self):
        self.server_race = True
        code, output = self.ship()
        self.assertEqual(code, 75)
        self.assertIn('"status": "deferred"', output)
        self.assertEqual(len(self.transfers[0]["members"]), 54)
        self.assertEqual(len(self.db["usnm_qwen"]), 0)
        self.assertEqual(len(list((self.share / "qwen/test/units").glob("*/qwen.json"))), 54)
        self.server_race = False
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(len(self.transfers), 1)

    def test_locked_thin_pool_race_preserves_reservation_and_uncertain_publication(self):
        self.locked_pool_free = 50 * 1024**3 + 54 * 64 * 1024**2 - 1
        code, output = self.ship()
        event = json.loads(output)["shipment_invocation"]
        self.assertEqual((code, event["phase"], event["status"]), (75, "locked_thin_pool", "deferred"))
        self.assertFalse(event["publication_attempted"])
        self.assertFalse(self.commands)
        self.assertEqual(len(self.transfers[0]["members"]), 54)
        self.locked_pool_free = 100 * 1024**3
        self.lose_response = True
        with self.assertRaises(subprocess.TimeoutExpired):
            self.ship()
        self.locked_pool_free = 50 * 1024**3
        code, output = self.ship()
        event = json.loads(output)["shipment_invocation"]
        self.assertEqual((code, event["status"]), (75, "uncertain"))
        self.assertTrue(event["publication_attempted"])
        self.assertEqual(len(self.transfers), 1)
        self.locked_pool_free = 100 * 1024**3
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(len(self.db["usnm_qwen"]), 54)

    def test_engine_binary_and_places_pins_are_frozen_before_any_locked_staging(self):
        with mock.patch.object(submit, "inventory", return_value={**self.state, "free_bytes": 50 * 1024**3}):
            self.assertEqual(self.ship()[0], 75)
        self.assertFalse(self.commands)
        value = self.transfers[0]
        tx = self.share / "qwen-shipments/test" / value["id"]
        self.assertFalse((tx / "engine.json").exists())
        original = self.plan.read_bytes()
        for field in ("image", "llama", "weights", "models"):
            engine = json.loads(original)
            engine["engine"][field] = ([{**engine["engine"]["models"][0], "min_gpu_mb": 1}]
                                        if field == "models" else "sha256:" + "f" * 64)
            self.plan.write_text(json.dumps(engine))
            with self.subTest(field=field), contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaisesRegex(RuntimeError, "changed frozen staging recipe"):
                submit.run_transaction(self.server_args(value["id"]))
            self.assertFalse(self.commands)
        self.plan.write_bytes(original)
        for path in (self.binary, self.share / "quality/v1-wave9/places.txt"):
            raw = path.read_bytes()
            path.write_bytes(raw + b"changed")
            with self.subTest(path=path.name), contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaisesRegex(RuntimeError, "changed frozen staging recipe"):
                submit.run_transaction(self.server_args(value["id"]))
            path.write_bytes(raw)
        self.assertEqual(self.ship()[0], 0)
        # A later subset of this same parent must not acquire newly installed pins.
        self.plan.write_text(json.dumps({"engine": {**json.loads(original)["engine"], "llama": "sha256:" + "e" * 64}}))
        with self.assertRaisesRegex(ValueError, "changed frozen shipment evidence"):
            self.ship()
        self.assertEqual(len(self.transfers), 1)
        self.assertEqual(len(self.db["usnm_qwen"]), 54)

    def test_places_copy_crash_never_promotes_partial_bytes_or_changes_retry_recipe(self):
        places = self.share / "quality/test/places.txt"
        source = self.share / "quality/v1-wave9/places.txt"
        original = shutil.copyfile

        def partial_copy(src, dst, *args, **kwargs):
            if Path(dst) == places.with_name("places.txt.pending"):
                Path(dst).write_bytes(b"Lon")
                raise OSError("interrupted places copy")
            return original(src, dst, *args, **kwargs)

        with mock.patch.object(shutil, "copyfile", side_effect=partial_copy), \
                self.assertRaisesRegex(OSError, "interrupted places copy"):
            self.ship()
        self.assertFalse(places.exists())
        self.assertFalse(self.commands)
        source.write_text("changed vocabulary\n")
        with self.assertRaisesRegex(ValueError, "changed frozen shipment evidence"):
            self.ship()
        source.write_text("London\n")
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(places.read_bytes(), source.read_bytes())
        self.assertFalse(places.with_name("places.txt.pending").exists())
        self.assertEqual(len(self.transfers), 1)

    def marker_sync_crash(self, app):
        original = shipment.sync_dir
        failed = []

        def crash(path):
            if (not failed and path.parent == self.share / app / "test/units"
                    and (path / "submitted").exists()):
                failed.append(path)
                raise OSError("interrupted marker directory sync")
            original(path)

        with mock.patch("qwen_shipment.sync_dir", side_effect=crash), \
                self.assertRaisesRegex(OSError, "interrupted marker directory sync"):
            self.ship()
        tx = self.share / "qwen-shipments/test" / self.transfers[0]["id"]
        receipt = json.loads((tx / "receipt.json").read_text())
        self.assertFalse(receipt["quality_acknowledged" if app == "quality" else "native_acknowledged"])
        before = dict(self.db["usnm_" + app])
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(self.db["usnm_" + app], before)
        self.assertTrue(self.receipts()[0]["quality_acknowledged"])

    def test_native_existing_submitted_marker_sync_failure_cannot_acknowledge(self):
        self.marker_sync_crash("qwen")

    def test_quality_existing_submitted_marker_sync_failure_cannot_acknowledge(self):
        self.marker_sync_crash("quality")

    def test_positive_reconciliation_durably_finishes_duplicate_matching_markers(self):
        self.native_crash = True
        self.assertEqual(self.ship()[0], 1)
        marker = next((self.share / "qwen/test/units").glob("*/submitting"))
        marker.with_name("submitted").write_bytes(marker.read_bytes())
        self.assertEqual(self.ship()[0], 0)
        self.assertFalse(marker.exists())
        self.assertEqual(len(self.db["usnm_qwen"]), 54)

    def test_acknowledgement_uses_one_campaign_audit_snapshot(self):
        self.assertEqual(self.ship()[0], 0)
        audit = self.share / "qwen/test/audit.json"
        original = Path.read_text
        reads = []

        def observe(path, *args, **kwargs):
            if path == audit:
                reads.append(path)
            return original(path, *args, **kwargs)

        value = self.transfers[0]
        tx = self.share / "qwen-shipments/test" / value["id"]
        with mock.patch.object(Path, "read_text", observe):
            submit.verify_acknowledgement(self.server_args(), tx, value, self.receipts()[0])
        self.assertEqual(reads, [audit])

    def test_retained_jobs_cannot_bypass_the_complete_frozen_recipe(self):
        self.assertEqual(self.ship()[0], 0)
        value = self.transfers[0]
        docs = [member["source"]["doc_id"] for member in value["members"]]
        native = submit.selected_jobs(self.share / "qwen/test", "qwen.json", docs)
        quality_jobs = submit.selected_jobs(self.share / "quality/test", "quality.json", docs)
        engine = value["recipe"]["native_engine"]
        for field in ("group", "gpu_timeout_secs", "cpu_timeout_secs", "max_tokens_per_1000px2", "engine"):
            path, job = native[0]
            changed = json.loads(json.dumps(job))
            if field == "engine":
                changed[field]["models"][0]["min_gpu_mb"] += 1
            else:
                changed[field] = "changed" if field == "group" else 1
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "native job"):
                submit.check_transaction_jobs(value, [(path, changed)], quality_jobs, engine)
        for field in ("places", "function_words", "crop_seed", "k_crops"):
            path, job = quality_jobs[0]
            changed = json.loads(json.dumps(job))
            if field == "places":
                changed["inputs"]["places"]["sha256"] = "e" * 64
            else:
                changed[field] = [] if field == "function_words" else 1
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "quality job"):
                submit.check_transaction_jobs(value, native, [(path, changed)], engine)

    def test_lost_success_response_replays_exact_identity_without_retransfer(self):
        self.lose_response = True
        with self.assertRaises(subprocess.TimeoutExpired):
            self.ship()
        before = dict(self.db["usnm_qwen"])
        self.assertTrue(self.chunk.exists())
        # A durable complete acknowledgement remains valid after DB history is purged.
        self.db = {"usnm_qwen": {}, "usnm_quality": {}}
        self.assertEqual(self.ship()[0], 0)
        self.assertTrue(before)
        self.assertEqual(self.db["usnm_qwen"], {})
        self.assertEqual(len(self.transfers), 1)

    def test_deferrals_preserve_newer_uncertain_invocation_until_server_reconciliation(self):
        self.server_race = True
        self.assertEqual(self.ship()[0], 75)
        self.assertFalse(self.receipts()[0]["publication_attempted"])
        self.server_race = False
        self.lose_response = True
        with self.assertRaises(subprocess.TimeoutExpired):
            self.ship()
        tx = self.outbox / ".qwen-transactions/test/c00001" / self.transfers[0]["id"]
        before = dict(self.db["usnm_qwen"])
        self.args.step_window_minutes = 5
        outside = types.SimpleNamespace(tm_min=30, tm_sec=0)

        def no_publication(host, args, data=None, user="root"):
            self.assertFalse(args[:2] == ["python3", "-c"])
            return self.remote(host, args, data)

        with mock.patch.object(driver.time, "localtime", return_value=outside), \
                mock.patch.object(driver, "remote", side_effect=no_publication):
            for phase in ("step_window", "step_window", "preflight"):
                if phase == "preflight":
                    self.state["free_bytes"] = 50 * 1024**3
                code, output = self.ship()
                event = json.loads(output)
                event = event.get("shipment_invocation", event)
                self.assertEqual((code, event["phase"], event["status"]), (75, phase, "uncertain"))
                self.assertTrue(event["publication_attempted"])
                self.assertTrue(json.loads((tx / "invocation.json").read_text())["publication_attempted"])
        self.assertFalse(self.receipts()[0]["publication_attempted"])
        self.assertEqual(self.db["usnm_qwen"], before)
        self.assertEqual(len(self.transfers), 1)
        self.state["free_bytes"] = 100 * 1024**3
        self.args.step_window_minutes = 0
        self.assertEqual(self.ship()[0], 0)
        self.assertTrue(self.receipts()[0]["native_acknowledged"])
        self.assertEqual(self.db["usnm_qwen"], before)

    def test_step_window_and_storage_preserve_positive_evidence_in_either_journal(self):
        self.quality_failure = True
        self.assertEqual(self.ship()[0], 75)
        tx = self.outbox / ".qwen-transactions/test/c00001" / self.transfers[0]["id"]
        partial = self.receipts()[0]
        zero = {**partial, "status": "deferred", "publication_attempted": False, "native_acknowledged": False}
        self.args.step_window_minutes = 5
        with mock.patch.object(driver.time, "localtime", return_value=types.SimpleNamespace(tm_min=30)):
            for positive in ("receipt.json", "invocation.json"):
                for phase in ("step_window", "preflight"):
                    shipment.save(tx / "receipt.json", partial if positive == "receipt.json" else zero)
                    shipment.save(tx / "invocation.json", partial if positive == "invocation.json" else zero)
                    self.state["free_bytes"] = (50 if phase == "preflight" else 100) * 1024**3
                    code, output = self.ship()
                    event = json.loads(output)
                    event = event.get("shipment_invocation", event)
                    self.assertEqual((code, event["phase"], event["status"]), (75, phase, "partial"))
                    self.assertTrue(event["native_acknowledged"])
                    self.assertTrue(event["publication_attempted"])

    def test_server_storage_receipt_cannot_clear_an_unreconciled_local_attempt(self):
        self.server_race = True
        self.assertEqual(self.ship()[0], 75)
        self.server_race = False

        def lost_response(host, args, data=None, user="root"):
            if args[:2] == ["python3", "-c"]:
                raise subprocess.TimeoutExpired(args, 7200)
            return self.remote(host, args, data)

        with mock.patch.object(driver, "remote", side_effect=lost_response), \
                self.assertRaises(subprocess.TimeoutExpired):
            self.ship()
        with mock.patch.object(submit, "inventory", return_value={**self.state, "free_bytes": 50 * 1024**3}):
            code, output = self.ship()
        event = json.loads(output)["shipment_invocation"]
        self.assertEqual((code, event["phase"], event["status"]), (75, "locked_storage", "uncertain"))
        self.assertTrue(event["publication_attempted"])
        self.assertFalse(self.receipts()[0]["publication_attempted"])
        self.assertEqual(self.ship()[0], 0)
        self.assertTrue(self.receipts()[0]["native_acknowledged"])

    def test_first_out_of_window_deferral_does_not_invent_publication(self):
        self.args.step_window_minutes = 5
        with mock.patch.object(driver.time, "localtime", return_value=types.SimpleNamespace(tm_min=30)):
            code, output = self.ship()
        event = json.loads(output)["shipment_invocation"]
        self.assertEqual((code, event["status"], event["publication_attempted"]), (75, "deferred", False))
        self.assertFalse(self.commands)
        self.assertFalse(self.db["usnm_qwen"])

    def test_mutex_and_locked_storage_deferrals_do_not_claim_zero_publication(self):
        with mock.patch.object(driver.fcntl, "flock", side_effect=BlockingIOError):
            code, output = self.ship()
        self.assertEqual((code, json.loads(output)["status"]), (75, "uncertain"))
        self.assertIsNone(json.loads(output)["publication_attempted"])
        self.native_crash = True
        self.assertEqual(self.ship()[0], 1)
        with mock.patch.object(submit, "inventory", return_value={**self.state, "free_bytes": 50 * 1024**3}):
            code, output = self.ship()
        event = json.loads(output)["shipment_invocation"]
        self.assertEqual((code, event["phase"], event["status"]), (75, "locked_storage", "uncertain"))
        self.assertTrue(event["publication_attempted"])
        self.assertEqual(len(self.db["usnm_qwen"]), 1)

    def test_subset_rejects_mixed_request_versions_across_unselected_root_before_staging(self):
        for layout, version, submitted in (("units", 2, False), ("units", 4, True), ("bundles", 4, False)):
            with self.subTest(layout=layout, version=version, submitted=submitted):
                unit = self.share / "qwen/test" / layout / "unrelated"
                shipment.save(unit / "qwen.json",
                              {"id": "e" * 64, "doc_id": "unrelated", "prompt_version": version})
                if submitted:
                    (unit / "submitted").write_text("usnm_qwen_" + "e" * 64)
                with self.assertRaisesRegex(RuntimeError, f"holds request version {version}, not 3"):
                    self.ship()
                self.assertFalse(self.commands)
                self.assertFalse(self.db["usnm_qwen"])
                self.assertTrue((self.chunk / "READY").is_file())
                shutil.rmtree(unit)
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(len(self.transfers), 1)

    def test_retirement_rejects_changed_acknowledged_jobs_and_retains_all_sources(self):
        self.assertEqual(self.ship()[0], 0)
        path = next((self.share / "qwen/test/units").glob("*/qwen.json"))
        job = json.loads(path.read_text())
        job["prompt_version"] = 4
        path.write_text(json.dumps(job))
        value = self.transfers[0]
        receipt = self.receipts()[0]
        with self.assertRaisesRegex(RuntimeError, "request version"):
            submit.verify_acknowledgement(self.server_args(),
                                          self.share / "qwen-shipments/test" / value["id"], value, receipt)
        self.assertTrue((self.chunk / "READY").exists())

    def test_changed_frozen_membership_and_unbound_legacy_receipts_are_rejected(self):
        self.assertEqual(self.ship()[0], 0)
        frozen = next((self.outbox / ".qwen-transactions/test/c00001").glob("*/manifest.json"))
        value = json.loads(frozen.read_text())
        value["members"][0]["source"]["batch_version"] = 2
        frozen.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, "changed frozen"):
            self.ship()
        value = self.transfers[0]
        self.assertFalse(driver.acknowledged(value, {"status": "acknowledged",
                                                     "native_acknowledged": True,
                                                     "quality_acknowledged": True}))

    def test_uncertain_missing_database_row_is_never_cleared_or_replayed(self):
        self.native_crash = True
        self.assertEqual(self.ship()[0], 1)
        self.db["usnm_qwen"].clear()
        with self.assertRaisesRegex(RuntimeError, "history unavailable/uncertain"):
            self.ship()
        self.assertTrue(list((self.share / "qwen/test/units").glob("*/submitting")))
        self.assertTrue((self.chunk / "READY").exists())

    def outbox_free(self, gib, pages=0):
        free = gib * 1024**3 + pages * 64 * 1024**2
        return mock.patch.object(driver.shutil, "disk_usage",
                                 return_value=types.SimpleNamespace(free=free))

    def test_shipping_without_a_producer_floor_is_as_before(self):
        # Unset: the outbox shares --min-free-gb and the 64 MiB a page reservation, as on main.
        with self.outbox_free(50, 10):
            code, _ = self.ship()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.transfers[0]["members"]), 10)

    def test_a_producer_floor_caps_new_subsets_by_its_headroom(self):
        self.args.min_producer_free_gb = 8
        with self.outbox_free(8, 20):  # a small outbox, far under the server's 50 GB
            code, _ = self.ship()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.transfers[0]["members"]), 20)

    def test_a_producer_floor_without_headroom_ships_nothing(self):
        self.args.min_producer_free_gb = 8
        with self.outbox_free(8, 0):
            code, output = self.ship()
        self.assertEqual(code, 75)
        self.assertFalse(self.transfers)
        self.assertEqual(json.loads(output)["reserve_pages"], 0)

    def test_an_active_subset_keeps_its_reservation_against_the_producer_floor(self):
        self.args.min_producer_free_gb = 8
        self.lose_response = True
        with self.outbox_free(100), self.assertRaises(subprocess.TimeoutExpired):
            self.ship()
        self.lose_response = False
        with self.outbox_free(8, 53):  # one page short of the active subset's 54
            code, output = self.ship()
        self.assertEqual((code, json.loads(output)["reserve_pages"]), (75, 54))
        self.assertEqual(len(self.transfers), 1)
        with self.outbox_free(8, 54):
            self.assertEqual(self.ship()[0], 0)
        self.assertEqual(len(self.db["usnm_qwen"]), 54)

    def test_a_deep_target_fills_in_bounded_shipments_and_then_defers(self):
        # 10,000 ready results are 5,000 pairs: ten full shipments, never one of 5,000.
        state = {"fresh_pairs": 0, "unresolved_native": 300, "free_bytes": 2**50}
        limits = {"max_ready": 10000, "max_unresolved": shipment.UNRESOLVED_CEILING}
        sizes = []
        while count := shipment.capacity(state, 2**50, **limits):
            sizes.append(count)
            state["fresh_pairs"] += count
            state["unresolved_native"] += count
        self.assertEqual(sizes, [shipment.SHIPMENT_PAGES] * 10)
        # Units already running count against the unresolved limit, so they can stop it earlier.
        state.update(fresh_pairs=4000, unresolved_native=shipment.UNRESOLVED_CEILING - 7)
        self.assertEqual(shipment.capacity(state, 2**50, **limits), 7)
        # The disk floor counts the shipment about to go, at any depth.
        state["unresolved_native"] = 4000
        floor, page = 50 * 1024**3, 64 * 1024**2
        self.assertEqual(shipment.capacity(state, floor + 20 * page - 1, **limits), 19)
        self.assertEqual(shipment.capacity(state, floor + page - 1, **limits), 0)

    def test_a_deep_target_ships_past_the_default_one_and_stops_at_the_floor(self):
        self.state.update(fresh_pairs=2000, unresolved_native=4000)
        self.assertEqual(self.ship()[0], 75)  # the default target has long been reached
        self.assertEqual(self.transfers, [])
        self.args.qwen_max_ready, self.args.max_unresolved = 10000, 10000
        self.locked_pool_free = 50 * 1024**3 + 96 * 64 * 1024**2 - 1
        code, output = self.ship()  # room is gone by the time the step lock is held
        self.assertEqual(code, 75)
        self.assertIn('"locked_thin_pool"', output)
        self.assertEqual(self.db["usnm_qwen"], {})
        self.locked_pool_free += 1
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(len(self.transfers), 1)  # resumed, not sent again
        self.assertEqual(len(self.db["usnm_qwen"]), 96)

    def test_both_subset_parsers_take_the_ceiling_and_refuse_more(self):
        ready, unresolved = shipment.READY_CEILING, shipment.UNRESOLVED_CEILING
        self.assertEqual(ready, 2 * unresolved)
        feed = ["qwen_feed.py", "--ship-subsets", "--qwen-subsets", "--campaign", "test", "--server-host", "s",
                "--server-ct", "903", "--outbox", str(self.outbox), "--engine-image", "sha256:" + "a" * 64,
                "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models", "--ship-lock-fd", "9"]
        server = ["qwen_submit.py", "--share", str(self.share), "--project", str(self.share),
                  "--campaign", "deep", "--engine-plan", str(self.plan), "--models", str(self.share),
                  "--transaction", "b" * 64]
        for values, accepted in (((), True), ((ready, unresolved, 50), True), ((ready + 1, unresolved, 50), False),
                                 ((ready, unresolved + 1, 50), False), ((ready, unresolved, 49), False)):
            with self.subTest(values=values):
                flags = [[]] * 2 if not values else [
                    [name, str(values[0]), "--max-unresolved", str(values[1]), "--min-free-gb", str(values[2])]
                    for name in ("--qwen-max-ready", "--max-ready")]
                with mock.patch.object(sys, "argv", [*feed, *flags[0]]), \
                        mock.patch.object(driver, "ship_subsets", return_value=0) as ship, \
                        mock.patch.dict(os.environ), contextlib.redirect_stderr(io.StringIO()):
                    try:
                        driver.ship_main()
                    except SystemExit as error:
                        self.assertEqual(error.code, 2)
                self.assertEqual(ship.called, accepted)
                with mock.patch.object(sys, "argv", [*server, *flags[1]]), \
                        mock.patch.object(submit, "run_transaction") as run, \
                        mock.patch.object(submit, "inventory", return_value=self.state), \
                        contextlib.redirect_stderr(io.StringIO()):
                    try:
                        submit.main()
                    except SystemExit as error:
                        self.assertEqual(error.code, 2)
                self.assertEqual(run.called, accepted)

    def test_before_opening_reaches_the_transaction_only_when_asked(self):
        argv = ["qwen_feed.py", "--ship-subsets", "--qwen-subsets", "--campaign", "test", "--server-host", "s",
                "--server-ct", "903", "--outbox", str(self.outbox), "--engine-image", "sha256:" + "a" * 64,
                "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models", "--ship-lock-fd", "9"]
        for flags, wanted in (([], False), (["--qwen-before-opening"], True)):
            with self.subTest(flags=flags), mock.patch.object(sys, "argv", [*argv, *flags]), \
                    mock.patch.object(driver, "ship_subsets", return_value=0) as ship:
                driver.ship_main()
                self.assertEqual(ship.call_args.args[0].before_opening, wanted)
        submits, remote = [], driver.remote

        def record(host, args):
            if args[:2] == ["python3", "-c"] and "locked_transaction" in args[2]:
                submits.append(json.loads(args[-1])[-1])
            return remote(host, args)

        for self.args.before_opening in (False, True):
            with mock.patch.object(driver, "remote", side_effect=record):
                self.ship()
        self.assertEqual(["--before-opening" in command for command in submits], [False, True])

    def test_a_subset_shipment_starts_only_from_the_shipper(self):
        # quality-ship.sh pays the owed verifies and holds the roots' locks; its open lock shows it did.
        argv = ["qwen_feed.py", "--ship-subsets", "--qwen-subsets", "--campaign", "test", "--server-host", "s",
                "--server-ct", "903", "--outbox", str(self.outbox), "--engine-image", "sha256:" + "a" * 64,
                "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models"]
        errors = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(driver, "ship_subsets") as ship, \
                contextlib.redirect_stderr(errors), self.assertRaises(SystemExit) as stopped:
            driver.ship_main()
        self.assertEqual(stopped.exception.code, 2)
        self.assertIn("quality-ship.sh --qwen-subsets", errors.getvalue())
        ship.assert_not_called()

    def test_reservation_and_transfer_membership_reject_boundaries(self):
        self.assertEqual(shipment.capacity(self.state, 100 * 1024**3), 54)
        self.assertEqual(shipment.capacity(self.state, 50 * 1024**3 + 53 * 64 * 1024**2), 53)
        self.assertEqual(shipment.capacity(self.state, 50 * 1024**3 - 1), 0)
        parent = shipment.chunk_snapshot(self.chunk, "test")
        recipe = {"campaign": "test", "prompt_version": 3, "engine_image": self.args.engine_image,
                  "readers": self.args.readers, "bundle_size": 200, **submit.recipe_inputs(self.server_args())}
        value = shipment.manifest(parent, parent["members"][:2], recipe)
        payload = self.base / "payload"
        shipment.materialize(self.chunk, payload, value)
        (payload / "unrelated.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "outside frozen subset"):
            shipment.verify_payload(payload, value)
        with self.assertRaisesRegex(ValueError, "order/identity"):
            shipment.manifest(parent, list(reversed(parent["members"][:2])), recipe)
        (self.chunk / f"texts/{DOC}.image-provenance.json").unlink()
        with self.assertRaises(FileNotFoundError):
            shipment.chunk_snapshot(self.chunk, "test")

    def test_normalized_alto_cannot_publish_with_incompatible_downstream_archive_binding(self):
        raw = b'<alto xmlns="http://schema.ccs-gmbh.com/ALTO"></alto>'
        path = self.chunk / f"scans/{DOC}.xml"
        path.write_bytes(raw)
        sums = self.chunk / "SHA256SUMS"
        provenance = self.chunk / f"texts/{DOC}.loc-provenance.json"
        shipment.save(provenance, {**json.loads(provenance.read_text()), "sha256": hashlib.sha256(raw).hexdigest()})
        sums.write_text("".join(shipment.file_hash(self.chunk / line.split("  ", 1)[1]) + "  "
                               + line.split("  ", 1)[1] + "\n" for line in sums.read_text().splitlines()))
        with self.assertRaisesRegex(RuntimeError, "archive provenance does not bind prepared ALTO"):
            self.ship()
        member = next(m for m in self.transfers[0]["members"] if m["source"]["doc_id"] == DOC)
        self.assertNotEqual(member["quality_alto"], member["files"][f"scans/{DOC}.xml"])
        self.assertEqual(path.read_bytes(), raw)
        self.assertFalse(self.commands)
        self.assertFalse(self.db["usnm_qwen"])
        self.assertTrue((self.chunk / "READY").is_file())

    def test_partial_local_materialization_recovers_without_changing_parent(self):
        parent = shipment.chunk_snapshot(self.chunk, "test")
        value = shipment.manifest(parent, parent["members"][:1], {
            "campaign": "test", "prompt_version": 3, "engine_image": self.args.engine_image,
            "readers": self.args.readers, "bundle_size": 200, **submit.recipe_inputs(self.server_args())})
        payload = self.base / "partial"
        original_copy = shipment.shutil.copyfile

        def partial_copy(src, dst):
            Path(dst).write_bytes(b"partial")
            raise OSError("crash")

        with mock.patch.object(shipment.shutil, "copyfile", side_effect=partial_copy), self.assertRaises(OSError):
            shipment.materialize(self.chunk, payload, value)
        with mock.patch.object(shipment.shutil, "copyfile", side_effect=original_copy):
            shipment.materialize(self.chunk, payload, value)
        shipment.verify_payload(payload, value)
        self.assertEqual(shipment.chunk_snapshot(self.chunk, "test"), parent)

    def crash_parent_cleanup(self, remove_ready=False):
        self.state.update(fresh_pairs=0, unresolved_native=0)
        original = shutil.rmtree

        def partial_cleanup(path, *args, **kwargs):
            if Path(path).name == "retired-parent":
                next((path / "scans").glob("*.jpg")).unlink()
                (path / ".qwen-shipment-owner.json").unlink()
                if remove_ready:
                    (path / "READY").unlink()
                raise OSError("interrupted parent cleanup")
            return original(path, *args, **kwargs)

        with mock.patch.object(driver.shutil, "rmtree", side_effect=partial_cleanup):
            with self.assertRaisesRegex(OSError, "interrupted parent cleanup"):
                self.ship()
        return self.outbox / ".qwen-transactions/test/c00001"

    def test_parent_cleanup_resumes_before_snapshot_with_ready_retained(self):
        journal = self.crash_parent_cleanup()
        self.assertFalse(self.chunk.exists())
        self.assertTrue((journal / "retired-parent/READY").exists())
        before = dict(self.db["usnm_qwen"])
        with mock.patch.object(driver, "remote", side_effect=AssertionError("must not republish")):
            self.assertEqual(self.ship()[0], 0)
        self.assertFalse(self.chunk.exists())
        self.assertTrue((journal / "retired.json").exists())
        self.assertTrue((journal / "cleaned.json").exists())
        self.assertFalse((journal / "retired-parent").exists())
        self.assertEqual(self.db["usnm_qwen"], before)

    def test_parent_cleanup_resumes_even_if_ready_was_already_removed(self):
        journal = self.crash_parent_cleanup(remove_ready=True)
        self.assertFalse((journal / "retired-parent/READY").exists())
        with mock.patch.object(driver, "remote", side_effect=AssertionError("must not republish")):
            self.assertEqual(self.ship()[0], 0)
        self.assertFalse(self.chunk.exists())

    def replacement_parent(self):
        # A re-created directory with identical source bytes is still a new incarnation.
        original = self.base / "replacement-source"
        if not original.exists():
            shutil.copytree(self.chunk, original, ignore=shutil.ignore_patterns(".qwen-shipment-owner.json"))
        if self.chunk.exists():
            shutil.rmtree(self.chunk)
        shutil.copytree(original, self.chunk)
        return shipment.chunk_snapshot(self.chunk, "test")

    def test_retirement_never_deletes_replacement_after_completed_cleanup(self):
        self.replacement_parent()
        self.state.update(fresh_pairs=0, unresolved_native=0)
        self.assertEqual(self.ship()[0], 0)
        expected = self.replacement_parent()
        with self.assertRaisesRegex(ValueError, "retired chunk name reused"):
            self.ship()
        self.assertEqual(shipment.chunk_snapshot(self.chunk, "test"), expected)

    def test_retirement_recovers_partial_tombstone_without_deleting_replacement(self):
        self.replacement_parent()
        journal = self.crash_parent_cleanup(remove_ready=True)
        expected = self.replacement_parent()
        with self.assertRaisesRegex(ValueError, "retired chunk name reused"):
            self.ship()
        self.assertEqual(shipment.chunk_snapshot(self.chunk, "test"), expected)
        self.assertFalse((journal / "retired-parent").exists())
        self.assertTrue((journal / "cleaned.json").exists())

    def test_retirement_crash_before_move_cannot_claim_replacement_incarnation(self):
        self.replacement_parent()
        self.state.update(fresh_pairs=0, unresolved_native=0)
        original = Path.rename

        def fail_move(path, destination):
            if path == self.chunk:
                raise OSError("crash before rename")
            return original(path, destination)

        with mock.patch.object(Path, "rename", fail_move), self.assertRaisesRegex(OSError, "before rename"):
            self.ship()
        expected = self.replacement_parent()
        with self.assertRaisesRegex(ValueError, "parent directory incarnation changed"):
            self.ship()
        self.assertEqual(shipment.chunk_snapshot(self.chunk, "test"), expected)

    def test_unbound_legacy_retirement_never_claims_or_deletes_a_parent(self):
        journal = self.crash_parent_cleanup()
        (journal / "owner.json").unlink()
        with self.assertRaisesRegex(ValueError, "unbound parent incarnation"):
            self.ship()
        self.assertTrue((journal / "retired-parent").exists())

    def test_retirement_recovers_rename_and_completed_delete_crash_boundaries(self):
        self.state.update(fresh_pairs=0, unresolved_native=0)
        journal = self.outbox / ".qwen-transactions/test/c00001"
        original_sync = shipment.sync_dir

        def fail_after_move(path):
            if path == self.chunk.parent and (journal / "retired-parent").exists():
                raise OSError("crash after rename")
            original_sync(path)

        # Both modules import the canonical shipment helper internally.
        with mock.patch("qwen_shipment.sync_dir", side_effect=fail_after_move), \
                self.assertRaisesRegex(OSError, "after rename"):
            self.ship()
        self.assertFalse(self.chunk.exists())
        original_freeze = shipment.freeze

        def fail_after_delete(path, value):
            if path == journal / "cleaned.json":
                raise OSError("crash after deletion")
            original_freeze(path, value)

        with mock.patch("qwen_shipment.freeze", side_effect=fail_after_delete), \
                self.assertRaisesRegex(OSError, "after deletion"):
            self.ship()
        self.assertFalse((journal / "retired-parent").exists())
        with mock.patch.object(driver, "remote", side_effect=AssertionError("must not republish")):
            self.assertEqual(self.ship()[0], 0)
        self.assertTrue((journal / "cleaned.json").exists())

    def test_parent_ownership_recovers_crash_between_marker_and_journal(self):
        original = shipment.freeze
        journal = self.outbox / ".qwen-transactions/test/c00001"

        def fail_owner(path, value):
            if path == journal / "owner.json":
                raise OSError("crash before owner journal")
            original(path, value)

        with mock.patch("qwen_shipment.freeze", side_effect=fail_owner), \
                self.assertRaisesRegex(OSError, "before owner journal"):
            self.ship()
        owner = json.loads((self.chunk / ".qwen-shipment-owner.json").read_text())
        self.assertFalse(self.transfers)
        self.assertEqual(self.ship()[0], 0)
        self.assertEqual(json.loads((journal / "owner.json").read_text()), owner)

    def test_retirement_record_cannot_bypass_incomplete_acknowledgements(self):
        self.assertEqual(self.ship()[0], 0)
        journal = self.outbox / ".qwen-transactions/test/c00001"
        shipment.save(journal / "retired.json", {"retired_parent": self.transfers[0]["parent"]["id"]})
        with self.assertRaisesRegex(ValueError, "incomplete parent retirement acknowledgement"):
            self.ship()
        self.assertTrue((self.chunk / "READY").exists())
        self.assertEqual(len(self.transfers), 1)

    @unittest.skipUnless(shutil.which("php"), "PHP CLI required for all-terminal native reconciliation")
    def test_all_terminal_subset_uses_real_php_empty_native_results(self):
        self.outcomes = {f"sn1_1900-01-02_ed-1_seq-{i}": "no_crops" for i in range(1, 55)}
        empty_boinc_php(self.server_args().project)

        def rows(project, selected, app, batch=8):
            if app == "usnm_qwen":
                self.assertEqual(selected, [])
                with mock.patch.object(submit.subprocess, "run", self.real_subprocess_run):
                    return self.real_publication_rows(project, selected, app, batch)
            return self.rows(project, selected, app)

        with mock.patch.object(submit, "publication_rows", side_effect=rows):
            self.assertEqual(self.ship()[0], 0)
        self.assertEqual(self.db["usnm_qwen"], {})
        self.assertEqual(len(self.db["usnm_quality"]), 54)
        self.assertTrue(self.receipts()[0]["native_acknowledged"])
        self.assertTrue((self.chunk / "READY").exists())

    def test_exact_archive_provenance_survives_retirement_and_actual_cohort_binding(self):
        expected = {path.name: path.read_bytes() for path in (self.chunk / "texts").glob("*.loc-provenance.json")}
        self.assertEqual(self.ship()[0], 0)
        self.state.update(fresh_pairs=0, unresolved_native=0)
        self.assertEqual(self.ship()[0], 0)
        self.assertFalse(self.chunk.exists())
        self.assertFalse(list((self.share / "qwen-shipments/test").glob("*/input")))
        project = self.server_args().project
        audit = json.loads((self.share / "qwen/test/audit.json").read_text())
        for path, job in submit.jobs(self.share / "qwen/test"):
            identity, doc = job["id"], job["doc_id"]
            names = (identity + "_qwen_json", identity + "_page_jpg")
            row = {"unit": {"id": audit[identity]["workunit_id"], "name": "usnm_qwen_" + identity,
                           "xml_doc": "".join("<file_info><name>" + name + "</name><url>"
                                             "https://example.test/usnmocr_download/" + name
                                             + "</url></file_info>" for name in names)}}
            bound = cohort.bind_inputs(project, row, identity, audit[identity], "test", 3)
            raw = expected[doc + ".loc-provenance.json"]
            self.assertEqual(bound["provenance_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual((self.share / "quality/test/texts" / (doc + ".loc-provenance.json")).read_bytes(), raw)
        self.assertEqual(len(audit), 96)

    def test_missing_or_changed_archive_provenance_cannot_publish(self):
        self.server_race = True
        self.assertEqual(self.ship()[0], 75)
        path = self.share / "quality/test/texts" / (DOC + ".loc-provenance.json")
        original = path.read_bytes()
        path.write_bytes(original + b"\n")
        self.server_race = False
        with self.assertRaisesRegex(ValueError, "changed shipment input"):
            self.ship()
        self.assertEqual(path.read_bytes(), original + b"\n")
        self.assertFalse(self.db["usnm_qwen"])
        path.write_bytes(original)
        value = json.loads(json.dumps(self.transfers[0]))
        value["members"][0]["files"].pop(f"texts/{value['members'][0]['source']['doc_id']}.loc-provenance.json")
        tx = self.share / "qwen-shipments/test" / value["id"]
        with self.assertRaisesRegex(RuntimeError, "missing frozen archive provenance"):
            submit.transaction_quality(self.server_args(), value, tx / "input", self.share / "quality/test")

    def test_archive_provenance_copy_recovers_crash_before_publication(self):
        original = shutil.copyfile
        interrupted = []

        def partial_copy(src, dst, *args, **kwargs):
            if (Path(dst).parent == self.share / "quality/test/texts"
                    and Path(dst).name.endswith(".loc-provenance.json.pending")):
                Path(dst).write_bytes(b"partial")
                interrupted.append(Path(dst))
                raise OSError("interrupted provenance retention")
            return original(src, dst, *args, **kwargs)

        with mock.patch.object(shutil, "copyfile", side_effect=partial_copy), \
                self.assertRaisesRegex(OSError, "interrupted provenance retention"):
            self.ship()
        self.assertFalse(self.db["usnm_qwen"])
        self.assertFalse(self.commands)
        self.assertEqual(len(interrupted), 1)
        self.assertEqual(self.ship()[0], 0)
        self.assertFalse(interrupted[0].exists())
        self.assertEqual(len(self.transfers), 1)

    def test_preexisting_quality_job_without_reader_text_binding_is_not_adopted(self):
        parent = shipment.chunk_snapshot(self.chunk, "test")
        member = parent["members"][0]
        doc = member["source"]["doc_id"]
        qroot = self.share / "quality/test"
        # A legacy job can match source/JPEG/ALTO while reading older exported
        # text with another reader recipe; image provenance alone is insufficient.
        binding = json.loads((self.chunk / f"texts/{doc}.image-provenance.json").read_text())
        shipment.save(qroot / "texts" / (doc + ".image-provenance.json"), binding)
        old_text = b'{"readers":[{"name":"as","source":"american-stories","text":"old export"}]}'
        shipment.save(qroot / "units" / doc / "quality.json",
                      {"id": "b" * 64, "doc_id": doc, "language": "srp", "group": "test",
                       "engine": {"image": self.args.engine_image},
                       "readers": [{"name": "as", "source": "american-stories"}],
                       "inputs": {"page": member["files"][f"scans/{doc}.jpg"],
                                  "alto": member["quality_alto"],
                                  "texts": {"bytes": len(old_text), "sha256": hashlib.sha256(old_text).hexdigest()}}})
        (qroot / "units" / doc / "texts.json").write_bytes(old_text)
        shutil.copytree(qroot / "units" / doc, qroot / "pages" / doc)
        with self.assertRaisesRegex(RuntimeError, "unbound retained quality reader/text"):
            self.ship()
        self.assertFalse((qroot / "shipment-quality" / (doc + ".json")).exists())
        self.assertEqual(self.db["usnm_qwen"], {})
        self.assertTrue((self.chunk / "READY").exists())

    def test_retained_quality_binding_rejects_changed_requested_readers(self):
        self.server_race = True
        self.assertEqual(self.ship()[0], 75)
        value = self.transfers[0]
        value = json.loads(json.dumps(value))
        value["recipe"]["readers"] = "loc-hist,ours-tesseract"
        tx = self.share / "qwen-shipments/test" / self.transfers[0]["id"]
        with self.assertRaisesRegex(RuntimeError, "changed retained quality reader/text binding"):
            submit.transaction_quality(self.server_args(), value, tx / "input", self.share / "quality/test")
        self.assertEqual(self.db["usnm_qwen"], {})
        self.assertTrue((self.chunk / "READY").exists())

    def test_retained_quality_binding_rejects_changed_exported_text(self):
        self.server_race = True
        self.assertEqual(self.ship()[0], 75)
        value = json.loads(json.dumps(self.transfers[0]))
        member = value["members"][0]
        doc = member["source"]["doc_id"]
        tx = self.share / "qwen-shipments/test" / value["id"]
        path = tx / "input/texts" / (doc + ".json")
        path.write_text('{"readers":[{"name":"as","text":"changed exported text"}]}')
        member["files"][f"texts/{doc}.json"] = {"bytes": path.stat().st_size, "sha256": shipment.file_hash(path)}
        with self.assertRaisesRegex(RuntimeError, "changed retained quality reader/text binding"):
            submit.transaction_quality(self.server_args(), value, tx / "input", self.share / "quality/test")
        self.assertEqual(self.db["usnm_quality"], {})
        self.assertTrue((self.chunk / "READY").exists())

    def test_quality_bundle_reader_text_must_match_bound_source_job(self):
        self.assertEqual(self.ship()[0], 0)
        value = self.transfers[0]
        quality_jobs = submit.selected_jobs(self.share / "quality/test", "quality.json",
                                            [m["source"]["doc_id"] for m in value["members"]])
        path, job = quality_jobs[0]
        for field in ("readers", "texts"):
            changed = json.loads(json.dumps(job))
            if field == "readers":
                changed["readers"] = [{"name": "as", "source": "american-stories"}]
            else:
                changed["inputs"]["texts"]["sha256"] = "e" * 64
            bundle = {**job, "pages": [changed]}
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "reader/text inputs changed"):
                submit.check_transaction_jobs(value, [], [(path, bundle)], {})


class PrepareDiagnosticsTest(unittest.TestCase):
    def test_child_stdout_is_preserved_and_exceptions_propagate(self):
        for error in (subprocess.CalledProcessError(1, ["prepare"], output=b'{"doc_id":"p","error":"bad"}\n'),
                      subprocess.TimeoutExpired(["prepare"], 30, output=b"partial prepare output")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(driver, "command", side_effect=error), \
                    contextlib.redirect_stderr(io.StringIO()) as output:
                with self.assertRaises(type(error)) as raised:
                    driver.prepare(["prepare"])
                self.assertIs(raised.exception, error)
                self.assertIn(error.output.decode(), output.getvalue())

    def test_success_forwards_diagnostics_and_counts_only_ready_pages(self):
        output = (b'{"msg":"page failed; will retry","doc_id":"p"}\n'
                  b'{"msg":"chunk ready","pages":2}\nignored line\n'
                  b'{"msg":"chunk ready","pages":1}\n')
        with mock.patch.object(driver, "command", return_value=output), \
                contextlib.redirect_stdout(io.StringIO()) as logged:
            self.assertEqual(driver.prepare(["prepare"]), 3)
        self.assertIn("page failed; will retry", logged.getvalue())
        with mock.patch.object(driver, "command", return_value=b'{"msg":"chunk ready","pages":true}\n'), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(ValueError, "invalid prepared chunk page count"):
            driver.prepare(["prepare"])


class SourceRequestTest(unittest.TestCase):
    def test_concurrent_progress_saves_publish_complete_unique_atomic_files(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "request.progress"
            barrier = threading.Barrier(2)
            fsync = source.os.fsync

            def synchronize(descriptor):
                if stat.S_ISREG(source.os.fstat(descriptor).st_mode):
                    barrier.wait(timeout=5)
                fsync(descriptor)

            values = [{"value": "a" * 10000}, {"value": "b" * 10000}]
            with mock.patch.object(source.os, "fsync", side_effect=synchronize), \
                    ThreadPoolExecutor(2) as executor:
                list(executor.map(lambda value: source.save(path, value), values))
            self.assertIn(json.loads(path.read_text()), values)
            self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_selectors_are_exact_and_bounded(self):
        row = {"doc_id": DOC, "batch": "xx_test", "batch_version": 2}
        for value in (DOC, "sn1", "xx_test_ver02"):
            self.assertTrue(source.matches(row, source.specification(value, 100, "test")))
        for value in ("sn10", "xx_test_ver01"):
            self.assertFalse(source.matches(row, source.specification(value, 100, "test")))
        for value, cap in (("../anything", 1), ("xx_test", 1), ("sn1", 0), ("sn1", 10001),
                           ("sn1", True)):
            with self.assertRaises(ValueError):
                source.specification(value, cap, "test")

    def test_page_ids_take_every_lccn_form(self):
        # Not every LCCN starts with sn: usnm_core's PageKey takes up to 16 lowercase letters and digits.
        for lccn in ("sn1", "2010270504", "n78890351", "a" * 16):
            page = frozen_page(f"{lccn}_1900-01-02_ed-1_seq-3")
            self.assertEqual(submit.source_fingerprint(page), page)
            self.assertEqual(shipment.source(page), page)
            self.assertEqual(source.specification(page["doc_id"], 1, "test")["kind"], "page")
        for lccn in ("", "SN1", "sn-1", "a" * 17):
            page = frozen_page(f"{lccn}_1900-01-02_ed-1_seq-3")
            with self.assertRaises(ValueError):
                submit.source_fingerprint(page)
            with self.assertRaises(ValueError):
                shipment.source(page)
            with self.assertRaises(ValueError):
                source.specification(page["doc_id"], 1, "test")

    def test_frozen_priority_replays_and_completed_requests_do_not_starve_normal_feed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requests").mkdir()
            page = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1,
                    "bytes": 12, "sha256": "a" * 64}
            other = {**page, "doc_id": "sn2_1900-01-02_ed-1_seq-3"}
            spec = source.specification("sn1", 100, "test")
            identity = source.digest(spec)
            record = {"request_id": identity, "spec": spec, "pages": [page],
                      "pages_sha256": source.digest([page])}
            path = root / "requests" / (identity + ".json")
            source.save(path, record)
            index = b"".join((json.dumps(p) + "\n").encode() for p in (other, page))
            selected, request_id = source.priority_index(index, root, "test", set())
            self.assertEqual(json.loads(selected), page)
            self.assertEqual(request_id, identity)
            self.assertEqual(source.priority_index(index, root, "test", {DOC}), (index, None))
            changed = json.dumps({**page, "sha256": "b" * 64}).encode()
            with self.assertRaisesRegex(ValueError, "changed"):
                source.priority_index(changed, root, "test", set())
            record["pages"][0]["bytes"] += 1
            source.save(path, record)
            with self.assertRaisesRegex(ValueError, "integrity"):
                source.read(path)

    def test_quarantined_frozen_member_never_rebinds_and_does_not_stop_other_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requests").mkdir()
            old = frozen_page()
            good = frozen_page("sn1_1900-01-02_ed-1_seq-4")
            spec = source.specification("sn1", 10, "test")
            record = {"request_id": source.digest(spec), "spec": spec, "pages": [old, good],
                      "pages_sha256": source.digest([old, good])}
            source.save(root / "requests" / (record["request_id"] + ".json"), record)
            changed = {**old, "sha256": "b" * 64}
            index = b"".join((json.dumps(p) + "\n").encode() for p in (changed, good))
            quarantine_id = quality.scan_quarantine.source_id(old)
            self.assertEqual(source.source_id(old), quarantine_id)
            with self.assertRaisesRegex(ValueError, "requested source changed"):
                source.priority_index(index, root, "test", set())
            selected, request_id = source.priority_index(index, root, "test", set(),
                                                         quarantined_ids={quarantine_id})
            self.assertEqual(request_id, record["request_id"])
            self.assertEqual(json.loads(selected), good)
            selected, request_id = source.priority_index(index, root, "test", {good["doc_id"]},
                                                         quarantined_ids={quarantine_id})
            self.assertEqual((selected, request_id), (index, None))
            self.assertEqual(source.read(root / "requests" / (record["request_id"] + ".json")), record)

    def test_local_prep_ct_runs_source_commands_directly(self):
        page = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1}
        for prep_ct, prefix in ((901, ["pct", "exec", "901", "--"]), ("local", [])):
            with self.subTest(prep_ct=prep_ct), tempfile.TemporaryDirectory() as folder:
                args = types.SimpleNamespace(state=Path(folder), prep_ct=prep_ct, scan_server="http://scan")
                spec = source.specification(DOC, 1, "test")
                with mock.patch.object(source.urllib.request, "urlopen",
                                       return_value=contextlib.closing(io.BytesIO(
                                           (json.dumps(page) + "\n").encode()))), \
                        mock.patch("qwen_feed.command", side_effect=[b"", b"", b"", b"",
                                                                   json.dumps(page).encode()]) as command:
                    source.register(args, spec)
                commands = [call.args[0] for call in command.call_args_list]
                self.assertEqual(commands[0][:len(prefix) + 1], prefix + ["mkdir"])
                self.assertEqual(commands[3][len(prefix)], "/opt/usnm-quality-feed/venv/bin/python")
                self.assertEqual(commands[0][:4] == ["pct", "exec", "901", "--"], prep_ct == 901)

    def test_registered_source_replays_without_rerunning_selection(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder)
            args = types.SimpleNamespace(state=state, prep_ct=902, scan_server="http://scan")
            spec = source.specification(DOC, 1, "test")
            page = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1}
            with mock.patch.object(source.urllib.request, "urlopen",
                                   return_value=contextlib.closing(io.BytesIO(
                                       (json.dumps(page) + "\n").encode()))), \
                    mock.patch("qwen_feed.command", side_effect=[b"", b"", b"", b"",
                                                               json.dumps(page).encode()]) as command:
                first = source.register(args, spec)
            self.assertEqual(command.call_count, 5)
            with mock.patch("qwen_feed.command", side_effect=AssertionError("must replay")), \
                    mock.patch.object(source.urllib.request, "urlopen",
                                      side_effect=AssertionError("must replay")):
                self.assertEqual(source.register(args, spec), first)

    def test_ineligible_oldest_request_falls_through_to_later_request_or_ordinary_pages(self):
        for later_request in (False, True):
            with self.subTest(later_request=later_request), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "requests").mkdir()
                old = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1,
                       "bytes": 12, "sha256": "a" * 64, "damage_rate": 0.9}
                fresh = {**old, "doc_id": "sn2_1900-01-02_ed-1_seq-3"}
                for age, page in enumerate([old, fresh] if later_request else [old]):
                    spec = source.specification(page["doc_id"], 1, "test")
                    path = root / "requests" / (source.digest(spec) + ".json")
                    source.save(path, {"request_id": source.digest(spec), "spec": spec, "pages": [page],
                                       "pages_sha256": source.digest([page])})
                    # Requests go oldest first; two quick saves can get equal times.
                    os.utime(path, (1_000_000 + age, 1_000_000 + age))
                args = types.SimpleNamespace(
                    state=root, outbox=root, campaign="test", prep_ct=902, server_ct=903,
                    server_host="server", archive_host="archive", scan_server="http://scan",
                    archives="/archives", alto_export="/cache", min_free_gb=50, max_ready=1000,
                    max_unresolved=2000, max_pending=3, chunk_pages=100, max_archives=4, reserve_mib=64,
                    yiddish_budget=None, german_budget=None, german_pages=None,
                    serbian_budget=None, serbian_pages=None)
                index = b"".join((json.dumps(p) + "\n").encode() for p in (old, fresh))
                attempts = []
                selected = b""

                def command(argv, data=None):
                    nonlocal selected
                    if "tee" in argv and argv[-1].endswith("/index.jsonl"):
                        attempts.append([json.loads(line) for line in data.splitlines()])
                    if "select" in argv:
                        selected = b"".join((json.dumps(p) + "\n").encode()
                                            for p in attempts[-1] if p["doc_id"] != DOC)
                    if "cat" in argv:
                        return selected
                    return b"[]" if "-c" in argv else b""

                remote = [
                    {"fresh_pairs": 0, "unresolved_native": 0, "documents": [], "free_bytes": 10**12,
                     "ready": 0},
                    {"report": [{"lv": [{"lv_size": 10**12, "data_percent": 0}]}]},
                    {"available_archives": ["xx_test_ver01.tar.bz2"]},
                    {"cached": [], "missing": [], "pending": [fresh["doc_id"]]},
                ]
                with mock.patch.object(driver, "remote", side_effect=[
                        json.dumps(value).encode() for value in remote]), \
                        mock.patch.object(driver, "command", side_effect=command), \
                        mock.patch.object(driver.shutil, "disk_usage",
                                          return_value=types.SimpleNamespace(free=10**12)), \
                        mock.patch.object(driver.urllib.request, "urlopen",
                                          return_value=contextlib.closing(io.BytesIO(index))), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    driver.tick(args)
                self.assertEqual(attempts[0], [old])
                self.assertEqual(attempts[1], [fresh] if later_request else [old, fresh])
                self.assertIn('"source_request_no_eligible_pages"', output.getvalue())
                for path in (root / "requests").glob("*.json"):
                    source.read(path)

    def test_native_source_status_binds_exact_audit_and_never_counts_source_rejections_as_jobs(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            campaign = root / "qwen/test"
            unit = campaign / "units" / DOC
            unit.mkdir(parents=True)
            image = {"bytes": 3, "sha256": "b" * 64}
            binding = {"schema": 1, "source": frozen_page(), "jpeg": image}
            job = {"id": "a" * 64, "doc_id": DOC, "input": image}
            raw = json.dumps(job).encode()
            (unit / "qwen.json").write_bytes(raw)
            (unit / "submitted").touch()
            entry = {"workunit_id": 42, "job_sha256": hashlib.sha256(raw).hexdigest(),
                     "batch": 8, "min_quorum": 2, "target_nresults": 2,
                     "source_bindings": {DOC: binding}}
            (campaign / "audit.json").write_text(json.dumps({job["id"]: entry}))
            rejected = "sn2_1900-01-02_ed-1_seq-3"
            no_crops = campaign / "units" / rejected
            no_crops.mkdir()
            (no_crops / "no_crops").touch()
            terminal_provenance(no_crops)
            sample = "\n".join(json.dumps(frozen_page(d)) for d in (DOC, rejected))
            response = json.dumps([{"id": 42, "canonical_resultid": 0, "error_mask": 0,
                                    "unsent": 2, "running": 0, "returned": 0, "invalid": 0}])
            with mock.patch.object(submit.subprocess, "check_output", return_value=response):
                status = submit.source_status(root, root, sample)
            self.assertEqual(status["published_workunits"], 1)
            self.assertEqual(status["unsent_replicas"], 2)
            self.assertEqual(status["agreed_workunits"], 0)
            self.assertEqual(status["pages"][rejected]["status"], "no_crops")
            (unit / "too_large").touch()
            other = "sn3_1900-01-02_ed-1_seq-3"
            other_unit = campaign / "units" / other
            other_unit.mkdir()
            other_job = {"id": "b" * 64, "doc_id": other, "input": image}
            other_raw = json.dumps(other_job).encode()
            (other_unit / "qwen.json").write_bytes(other_raw)
            (other_unit / "submitted").touch()
            (campaign / "audit.json").write_text(json.dumps({
                job["id"]: entry,
                other_job["id"]: {**entry, "workunit_id": 43,
                                  "job_sha256": hashlib.sha256(other_raw).hexdigest(),
                                  "source_bindings": {other: {**binding, "source": frozen_page(other)}}},
            }))
            with mock.patch.object(submit.subprocess, "check_output", return_value=response):
                status = submit.source_status(root, root, sample + "\n" + json.dumps(frozen_page(other)))
            self.assertEqual(status["published_workunits"], 2)
            self.assertEqual(status["unsent_replicas"], 2)
            self.assertEqual(status["history_unavailable_workunits"], 1)
            self.assertEqual(status["pages"][DOC]["status"], "published")
            self.assertEqual(status["pages"][other]["status"], "native_history_unavailable")
            for change in ({"sha256": "c" * 64}, {"bytes": 13}, {"batch": "xx_other"}, {"batch_version": 2}):
                with mock.patch.object(submit.subprocess, "check_output") as query:
                    conflict = submit.source_status(root, root, json.dumps({**frozen_page(), **change}))
                self.assertEqual(conflict["pages"][DOC]["status"], "source_conflict")
                self.assertEqual(conflict["published_workunits"], 0)
                self.assertEqual(conflict["agreed_workunits"], 0)
                self.assertEqual(conflict["source_conflict_pages"], 1)
                query.assert_not_called()
            (campaign / "audit.json").write_text(json.dumps({job["id"]: {
                k: v for k, v in entry.items() if k != "source_bindings"}}))
            with mock.patch.object(submit.subprocess, "check_output") as query:
                legacy = submit.source_status(root, root, sample)
            self.assertEqual(legacy["pages"][DOC]["status"], "source_provenance_unavailable")
            self.assertEqual(legacy["published_workunits"], 0)
            query.assert_not_called()
            (unit / "qwen.json").write_bytes(raw + b" ")
            with self.assertRaisesRegex(ValueError, "changed or unbound"):
                submit.source_status(root, root, sample)

    def test_source_rejections_are_reported_in_single_page_and_bundle_layouts(self):
        for layout in ("units", "pages"):
            for disposition in ("no_crops", "too_large"):
                with self.subTest(layout=layout, disposition=disposition), \
                        tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    page = root / "qwen/test" / layout / DOC
                    page.mkdir(parents=True)
                    (page / disposition).touch()
                    terminal_provenance(page)
                    if disposition == "too_large":
                        (page / "qwen.json").write_text(json.dumps({"id": "a" * 64, "doc_id": DOC}))
                    with mock.patch.object(submit.subprocess, "check_output") as query:
                        result = submit.source_status(root, root, json.dumps(frozen_page()))
                    self.assertEqual(result["pages"][DOC]["status"], disposition)
                    self.assertEqual(result["published_workunits"], 0)
                    query.assert_not_called()
                    if disposition == "too_large":
                        (page / "qwen.json").unlink()
                        self.assertEqual(submit.source_status(root, root, json.dumps(frozen_page()))[
                            "pages"][DOC]["status"], "too_large")

    def test_terminal_dispositions_require_exact_retained_source_and_quality_evidence(self):
        for layout in ("units", "pages"):
            for disposition in ("no_crops", "too_large"):
                with self.subTest(layout=layout, disposition=disposition), \
                        tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    unit = root / "qwen/test" / layout / DOC
                    unit.mkdir(parents=True)
                    (unit / disposition).touch()
                    sample = json.dumps(frozen_page())
                    with self.assertLogs(level="WARNING"):
                        legacy = submit.source_status(root, root, sample)
                    self.assertEqual(legacy["pages"][DOC]["status"], "source_provenance_unavailable")
                    self.assertEqual(legacy["source_conflict_pages"], 1)
                    self.assertFalse((unit / "source-provenance.json").exists())
                    terminal_provenance(unit)
                    for change in ({"sha256": "c" * 64}, {"bytes": 13},
                                   {"batch": "xx_other"}, {"batch_version": 2}):
                        result = submit.source_status(
                            root, root, json.dumps({**frozen_page(), **change}))
                        self.assertEqual(result["pages"][DOC]["status"], "source_conflict")
                        self.assertEqual(result["source_conflict_pages"], 1)
                        self.assertEqual(result["published_workunits"], 0)
                    (unit / "quality.json").write_text((unit / "quality.json").read_text() + " ")
                    with self.assertRaisesRegex(ValueError, "changed or unbound terminal"):
                        submit.source_status(root, root, sample)

    def test_later_terminal_marker_cannot_hide_a_conflicting_source(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for campaign in ("a", "z"):
                unit = root / "qwen" / campaign / "units" / DOC
                unit.mkdir(parents=True)
                (unit / "too_large").touch()
                terminal_provenance(unit)
            (unit / "qwen.json").write_text(json.dumps({"id": "a" * 64, "doc_id": DOC}))
            receipt = root / "qwen/a/units" / DOC / "source-provenance.json"
            record = json.loads(receipt.read_text())
            record["binding"]["source"]["batch_version"] = 2
            receipt.write_text(json.dumps(record))
            result = submit.source_status(root, root, json.dumps(frozen_page()))
            self.assertEqual(result["pages"][DOC]["status"], "source_conflict")
            self.assertEqual(result["source_conflict_pages"], 1)

    def test_partial_terminal_evidence_is_not_a_completed_disposition(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            unit = root / "qwen/test/units" / DOC
            unit.mkdir(parents=True)
            terminal_provenance(unit)
            result = submit.source_status(root, root, json.dumps(frozen_page()))
            self.assertEqual(result["pages"][DOC]["status"], "pending")
            (unit / "no_crops").touch()
            result = submit.source_status(root, root, json.dumps(frozen_page()))
            self.assertEqual(result["pages"][DOC]["status"], "no_crops")
            receipt = unit / "source-provenance.json"
            record = json.loads(receipt.read_text())
            record["binding"]["jpeg"]["bytes"] += 1
            receipt.write_text(json.dumps(record))
            with self.assertRaisesRegex(ValueError, "changed or unbound terminal"):
                submit.source_status(root, root, json.dumps(frozen_page()))

    def test_published_work_does_not_hide_terminal_conflicts_in_either_campaign_order(self):
        for published, rejected in (("a", "z"), ("z", "a")):
            for kind in ("matching", "conflict", "legacy"):
                with self.subTest(published=published, kind=kind), \
                        tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    campaign = root / "qwen" / published
                    unit = campaign / "units" / DOC
                    unit.mkdir(parents=True)
                    image = {"bytes": 3, "sha256": hashlib.sha256(b"jpg").hexdigest()}
                    binding = {"schema": 1, "source": frozen_page(), "jpeg": image}
                    job = {"id": "a" * 64, "doc_id": DOC, "input": image}
                    raw = json.dumps(job).encode()
                    (unit / "qwen.json").write_bytes(raw)
                    (unit / "submitted").touch()
                    (campaign / "audit.json").write_text(json.dumps({job["id"]: {
                        "workunit_id": 42, "job_sha256": hashlib.sha256(raw).hexdigest(),
                        "batch": 8, "min_quorum": 2, "target_nresults": 2,
                        "source_bindings": {DOC: binding}}}))
                    terminal = root / "qwen" / rejected / "units" / DOC
                    terminal.mkdir(parents=True)
                    (terminal / "no_crops").touch()
                    if kind != "legacy":
                        terminal_provenance(terminal)
                        if kind == "conflict":
                            path = terminal / "source-provenance.json"
                            record = json.loads(path.read_text())
                            record["binding"]["source"]["batch_version"] = 2
                            path.write_text(json.dumps(record))
                    response = json.dumps([{"id": 42, "canonical_resultid": 0, "error_mask": 0,
                                            "unsent": 2, "running": 0, "returned": 0, "invalid": 0}])
                    with mock.patch.object(submit.subprocess, "check_output", return_value=response):
                        result = submit.source_status(root, root, json.dumps(frozen_page()))
                    self.assertEqual(result["published_workunits"], 1)
                    self.assertEqual(result["source_conflict_pages"], int(kind == "conflict"))
                    self.assertEqual(result["pages"][DOC]["status"],
                                     "source_conflict" if kind == "conflict" else "published")

    def test_native_audit_retains_original_to_jpeg_binding_after_handoff_cleanup(self):
        with tempfile.TemporaryDirectory() as folder:
            share = Path(folder)
            root = share / "qwen/test"
            unit = root / "units" / DOC
            unit.mkdir(parents=True)
            image = {"bytes": 3, "sha256": hashlib.sha256(b"jpg").hexdigest()}
            job = {"id": "a" * 64, "doc_id": DOC, "input": image}
            raw = json.dumps(job).encode()
            (unit / "qwen.json").write_bytes(raw)
            (unit / "submitted").touch()
            source = share / "quality/test/texts" / (DOC + ".image-provenance.json")
            source.parent.mkdir(parents=True)
            binding = {"schema": 1, "source": frozen_page(), "jpeg": image}
            source.write_text(json.dumps({**binding, "jpeg": {**image, "sha256": "c" * 64}}))
            with self.assertRaisesRegex(ValueError, "does not bind"):
                submit.audit(root, share)
            source.write_text(json.dumps(binding))
            receipt = {job["id"]: {"job_sha256": hashlib.sha256(raw).hexdigest(),
                                  "workunit_id": 42, "batch": 8, "min_quorum": 2, "target_nresults": 2}}
            with mock.patch.object(submit.subprocess, "check_output", return_value=json.dumps(receipt)):
                submit.audit(root, share)
            source.unlink()
            with mock.patch.object(submit.subprocess, "check_output", return_value=json.dumps([
                    {"id": 42, "canonical_resultid": 43, "error_mask": 0, "unsent": 0,
                     "running": 0, "returned": 2, "invalid": 0}])):
                progress = submit.source_status(share, share, json.dumps(frozen_page()))
            self.assertEqual(progress["published_workunits"], 1)
            self.assertEqual(progress["agreed_workunits"], 1)
            self.assertEqual(progress["source_conflict_pages"], 0)
            self.assertEqual(progress["pages"][DOC]["status"], "published")

    def test_source_progress_exists_before_the_first_native_campaign_is_staged(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(submit.subprocess, "check_output") as query:
            result = submit.source_status(Path(folder), Path(folder), json.dumps(frozen_page()))
        self.assertEqual(result["pages"][DOC]["status"], "pending")
        self.assertEqual(result["published_workunits"], 0)
        query.assert_not_called()

    def test_progress_distinguishes_publication_dispatch_consensus_and_error(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requests").mkdir()
            args = types.SimpleNamespace(state=root, prep_ct=902, server_ct=903,
                                         campaign="test", server_host="server", archive_host="archive")
            spec = source.specification(DOC, 1, "test")
            page = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1}
            record = {"request_id": source.digest(spec), "spec": spec,
                      "pages": [page], "pages_sha256": source.digest([page])}
            base = {"pages": {DOC: {"status": "published"}}, "published_workunits": 1,
                    "agreed_workunits": 0, "unsent_replicas": 2, "running_replicas": 0,
                    "returned_replicas": 0, "invalid_replicas": 0, "error_workunits": 0,
                    "history_unavailable_workunits": 0, "source_conflict_pages": 0}
            for delta, expected in (
                    ({}, "awaiting_dispatch_or_admission"),
                    ({"pages": {DOC: {"status": "published", "provenance": "verified_reconstruction"}}},
                     "awaiting_dispatch_or_admission"),
                    ({"pages": {DOC: {"status": "source_conflict", "provenance": "verified_reconstruction"}},
                      "source_conflict_pages": 1}, "needs_science_review"),
                    ({"running_replicas": 1}, "awaiting_host_results"),
                    ({"agreed_workunits": 1}, "native_consensus_complete"),
                    ({"error_workunits": 1}, "needs_science_review"),
                    ({"history_unavailable_workunits": 1}, "needs_science_review"),
                    ({"source_conflict_pages": 1}, "needs_science_review"),
                    *[({"pages": {DOC: {"status": disposition}}, "published_workunits": 0},
                       "needs_science_review")
                      for disposition in ("no_crops", "too_large", "preparation_rejected")]):
                with mock.patch("qwen_feed.remote", side_effect=[
                        json.dumps({**base, **delta}).encode(),
                        b'{"available_archives":["xx_test_ver01.tar.bz2"]}']), \
                        mock.patch("qwen_feed.command",
                                   return_value=b'{"done.txt":{},"skipped.txt":{}}'):
                    result = source.inspect(args, record)
                self.assertEqual(result["state"], expected)
                self.assertEqual(result["selected_pages"], 1)
                self.assertEqual(result["reconstructed_source_pages"], int(
                    delta.get("pages", {}).get(DOC, {}) == {
                        "status": "published", "provenance": "verified_reconstruction"}))

    def test_quarantine_progress_binds_exact_fingerprint_even_after_another_copy_is_prepared(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requests").mkdir()
            args = types.SimpleNamespace(state=root, prep_ct=902, server_ct=903, campaign="test",
                                         server_host="server", archive_host="archive")
            spec, page = source.specification(DOC, 1, "test"), frozen_page()
            record = {"request_id": source.digest(spec), "spec": spec, "pages": [page],
                      "pages_sha256": source.digest([page])}
            native = {"pages": {DOC: {"status": "pending"}}, "published_workunits": 0,
                      "agreed_workunits": 0, "unsent_replicas": 0, "running_replicas": 0,
                      "returned_replicas": 0, "invalid_replicas": 0, "error_workunits": 0,
                      "history_unavailable_workunits": 0, "source_conflict_pages": 0}
            for sha, done, expected in ((page["sha256"], {DOC: "another copy"}, "preparation_quarantined"),
                                        ("b" * 64, {}, "awaiting_preparation")):
                prepared = {"done.txt": done, "skipped.txt": {},
                            "quarantine": [{"source": {**page, "sha256": sha}, "refetch_state": "manual_review"}]}
                with mock.patch("qwen_feed.remote", side_effect=[
                        json.dumps(native).encode(), b'{"available_archives":["xx_test_ver01.tar.bz2"]}']), \
                        mock.patch("qwen_feed.command", return_value=json.dumps(prepared).encode()):
                    result = source.inspect(args, record)
                self.assertEqual(result["source_dispositions"], {expected: 1})
                self.assertEqual(result["state"], "needs_science_review" if done else "preparing_and_publishing")
                self.assertEqual(result["quarantined_refetch_states"], {"manual_review": 1} if done else {})

    def test_source_truncated_member_is_terminal_not_waiting_or_under_review(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requests").mkdir()
            args = types.SimpleNamespace(state=root, prep_ct=902, server_ct=903, campaign="test",
                                         server_host="server", archive_host="archive")
            other = DOC.replace("seq-3", "seq-4")
            spec, page = source.specification("sn1", 10, "test"), frozen_page()
            pages = [page, frozen_page(other)]
            record = {"request_id": source.digest(spec), "spec": spec, "pages": pages,
                      "pages_sha256": source.digest(pages)}
            native = {"pages": {DOC: {"status": "pending"}, other: {"status": "published"}},
                      "published_workunits": 1, "agreed_workunits": 1, "unsent_replicas": 0,
                      "running_replicas": 0, "returned_replicas": 0, "invalid_replicas": 0,
                      "error_workunits": 0, "history_unavailable_workunits": 0, "source_conflict_pages": 0}
            prepared = {"done.txt": {}, "skipped.txt": {},
                        "quarantine": [{"source": page, "refetch_state": "source_truncated"}]}
            with mock.patch("qwen_feed.remote", side_effect=[
                    json.dumps(native).encode(), b'{"available_archives":["xx_test_ver01.tar.bz2"]}']), \
                    mock.patch("qwen_feed.command", return_value=json.dumps(prepared).encode()):
                result = source.inspect(args, record)
        self.assertEqual(result["source_dispositions"], {"source_truncated": 1, "published": 1})
        self.assertEqual(result["state"], "native_consensus_complete")
        self.assertEqual(result["waiting_source_pages"], 0)
        self.assertEqual(result["quarantined_refetch_states"], {"source_truncated": 1})

    def test_an_all_truncated_request_ends_without_work_but_a_mix_with_rejections_needs_review(self):
        other = DOC.replace("seq-3", "seq-4")
        pages = [frozen_page(), frozen_page(other)]
        native = {"pages": {DOC: {"status": "pending"}, other: {"status": "pending"}},
                  "published_workunits": 0, "agreed_workunits": 0, "unsent_replicas": 0,
                  "running_replicas": 0, "returned_replicas": 0, "invalid_replicas": 0,
                  "error_workunits": 0, "history_unavailable_workunits": 0, "source_conflict_pages": 0}
        for members, skipped, expected in (
                (pages, {}, "source_truncated_no_work"),
                (pages[:1], {other: "no LoC text"}, "needs_science_review")):
            with self.subTest(expected), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "requests").mkdir()
                args = types.SimpleNamespace(state=root, prep_ct=902, server_ct=903, campaign="test",
                                             server_host="server", archive_host="archive")
                spec = source.specification("sn1", 10, "test")
                record = {"request_id": source.digest(spec), "spec": spec, "pages": pages,
                          "pages_sha256": source.digest(pages)}
                prepared = {"done.txt": {}, "skipped.txt": skipped,
                            "quarantine": [{"source": page, "refetch_state": "source_truncated"}
                                           for page in members]}
                with mock.patch("qwen_feed.remote", side_effect=[
                        json.dumps(native).encode(), b'{"available_archives":["xx_test_ver01.tar.bz2"]}']), \
                        mock.patch("qwen_feed.command", return_value=json.dumps(prepared).encode()):
                    result = source.inspect(args, record)
                self.assertEqual(result["state"], expected)
                self.assertEqual(result["waiting_source_pages"], 0)


class ArchiveTest(unittest.TestCase):
    def test_existing_forced_stdin_command_returns_additive_inventory_on_empty_input(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "xx_present_ver01.tar.bz2").write_bytes(b"not opened")
            output = io.StringIO()
            with mock.patch.object(sys, "argv", [
                    "archive_alto.py", "--pages", "-", "--archives", str(root),
                    "--out", str(root / "cache")]), \
                    mock.patch.object(sys, "stdin", io.StringIO("")), \
                    mock.patch.object(archive.tarfile, "open", side_effect=AssertionError("not metadata-only")), \
                    contextlib.redirect_stdout(output):
                archive.main()
            self.assertEqual(json.loads(output.getvalue()), {
                "cached": [], "missing": [], "pending": [],
                "available_archives": ["xx_present_ver01.tar.bz2"]})

    def test_inventory_lists_only_retained_supported_archive_files_without_opening_them(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in ("xx_present_ver01.tar.bz2", "xx_invalid_ver00.tar.bz2", "unrelated.tar.bz2"):
                (root / name).write_bytes(b"not an archive; inventory never reads contents")
            (root / "xx_directory_ver01.tar.bz2").mkdir()
            with mock.patch.object(archive.tarfile, "open", side_effect=AssertionError("not metadata-only")):
                self.assertEqual(archive.available_archives(root), ["xx_present_ver01.tar.bz2"])

    def test_budget_yields_between_archives_without_deferring_unread_pages(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            body = b"<alto>original</alto>"
            pages = []
            for n, batch in enumerate(("xx_first", "xx_second", "xx_third"), 1):
                doc = f"sn{n}_1900-01-02_ed-1_seq-3"
                pages.append({"doc_id": doc, "batch": batch, "batch_version": 1})
                with tarfile.open(root / f"{batch}_ver01.tar.bz2", "w:bz2") as packed:
                    info = tarfile.TarInfo(f"sn{n}/1900/01/02/ed-1/seq-3/ocr.xml")
                    info.size = len(body)
                    packed.addfile(info, io.BytesIO(body))
            out = root / "cache"
            for n in range(1, 4):
                with mock.patch.object(archive.time, "monotonic", side_effect=[0, 2, 2]):
                    report = archive.extract(pages, root, out, max_seconds=1)
                self.assertEqual(report["cached"], [p["doc_id"] for p in pages[:n]])
                self.assertEqual(report["pending"], [p["doc_id"] for p in pages[n:]])
                self.assertEqual(report["missing"], [])

    def packed_archives(self, root, count, pages_each=1):
        """`count` archives of `pages_each` pages, and the request for every page in them."""
        pages = []
        for n in range(1, count + 1):
            with tarfile.open(root / f"xx_b{n}_ver01.tar.bz2", "w:bz2") as packed:
                for seq in range(pages_each, 0, -1):  # not in name order
                    body = f"<alto>{n} {seq}</alto>".encode()
                    info = tarfile.TarInfo(f"sn{n}/1900/01/02/ed-1/seq-{seq}/ocr.xml")
                    info.size = len(body)
                    packed.addfile(info, io.BytesIO(body))
                    pages.append({"doc_id": f"sn{n}_1900-01-02_ed-1_seq-{seq}", "batch": f"xx_b{n}",
                                  "batch_version": 1})
        return pages

    def test_report_order_does_not_depend_on_which_archive_ends_first(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pages = self.packed_archives(root, 4, pages_each=3)
            missing = [{"doc_id": f"sn{n}_1900-01-02_ed-1_seq-9", "batch": f"xx_b{n}", "batch_version": 1}
                       for n in (3, 1, 7)]
            real = archive.tarfile.open

            def first_is_slowest(path, mode):
                time.sleep(0.2 if "xx_b1_" in path.name else 0)
                return real(path, mode)
            with mock.patch.object(archive.tarfile, "open", first_is_slowest):
                report = archive.extract((pages + missing)[::-1], root, root / "cache")
            self.assertEqual(report, {"cached": [p["doc_id"] for p in pages],
                                      "missing": [f"sn{n}_1900-01-02_ed-1_seq-9" for n in (1, 3, 7)],
                                      "pending": []})
            for page in pages:
                self.assertTrue(quality.cached_alto(str(root / "cache"), page["doc_id"]))
            # Cached pages are named in page order, archive by archive, and no archive is opened.
            with mock.patch.object(archive.tarfile, "open", side_effect=AssertionError("cache reread")):
                self.assertEqual(archive.extract(pages, root, root / "cache")["cached"],
                                 sorted(p["doc_id"] for p in pages))

    def test_three_archives_are_read_at_once_and_none_begun_after_the_deadline(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pages = self.packed_archives(root, 5)
            together = threading.Barrier(3, timeout=30)
            real, now, opened = archive.tarfile.open, [0], []

            def past_the_deadline_once_open(path, mode):
                opened.append(path.name)
                together.wait()
                now[0] = 2
                return real(path, mode)
            with mock.patch.object(archive.time, "monotonic", lambda: now[0]), \
                    mock.patch.object(archive.tarfile, "open", past_the_deadline_once_open):
                report = archive.extract(pages, root, root / "cache", max_seconds=1)
            self.assertEqual(sorted(opened), [f"xx_b{n}_ver01.tar.bz2" for n in (1, 2, 3)])
            self.assertEqual(report, {"cached": [p["doc_id"] for p in pages[:3]], "missing": [],
                                      "pending": [p["doc_id"] for p in pages[3:]]})

    def test_archives_begun_before_a_failure_are_finished_and_no_other_is_begun(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "cache"
            pages = self.packed_archives(root, 5, pages_each=2)
            (root / "xx_b2_ver01.tar.bz2").write_bytes(b"not an archive")
            real_open, real_atomic, real_wait = archive.tarfile.open, archive.atomic, archive.wait
            together, failure_seen, opened = threading.Barrier(3, timeout=30), threading.Event(), []

            def open_together(path, mode):
                opened.append(path.name)
                together.wait()
                return real_open(path, mode)

            def wait(*args, **kwargs):
                # The other two archives write nothing until the failed one has ended.
                try:
                    return real_wait(*args, **kwargs)
                finally:
                    failure_seen.set()

            def atomic(path, raw):
                failure_seen.wait(30)
                real_atomic(path, raw)
            with mock.patch.object(archive.tarfile, "open", open_together), \
                    mock.patch.object(archive, "wait", wait), mock.patch.object(archive, "atomic", atomic), \
                    self.assertRaises(tarfile.ReadError):
                archive.extract(pages, root, out)
            self.assertEqual(sorted(opened), [f"xx_b{n}_ver01.tar.bz2" for n in (1, 2, 3)])
            finished = sorted(p["doc_id"] for p in pages if p["batch"] in ("xx_b1", "xx_b3"))
            self.assertEqual(sorted(p.name.split(".")[0] for p in out.glob("*.provenance.json")), finished)
            self.assertEqual(sorted(p.stem for p in out.glob("*.xml")), finished)
            self.assertFalse(list(out.glob("*.tmp")))
            for doc in finished:
                self.assertTrue(quality.cached_alto(str(out), doc))

    def same_page_archives(self, root):
        """Three archives that hold the same page with different text, and the request for each."""
        doc = "sn1_1900-01-02_ed-1_seq-1"
        for n in (1, 2, 3):
            with tarfile.open(root / f"xx_b{n}_ver01.tar.bz2", "w:bz2") as packed:
                info = tarfile.TarInfo("sn1/1900/01/02/ed-1/seq-1/ocr.xml")
                info.size = 1
                packed.addfile(info, io.BytesIO(str(n).encode()))
        return doc, [{"doc_id": doc, "batch": f"xx_b{n}", "batch_version": 1} for n in (1, 2, 3)]

    def test_the_last_archive_holding_a_page_is_the_one_cached(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "cache"
            doc, pages = self.same_page_archives(root)
            real = archive.tarfile.open

            def first_is_slowest(path, mode):
                time.sleep(0.3 if "xx_b1_" in path.name else 0)
                return real(path, mode)
            # The second time the last archive's page is cached already, until the first replaces it.
            for start in ("empty", "cached"):
                with self.subTest(start=start), mock.patch.object(archive.tarfile, "open", first_is_slowest):
                    report = archive.extract(pages, root, out)
                    self.assertEqual(report, {"cached": [doc] * 3, "missing": [], "pending": []})
                    self.assertEqual((out / (doc + ".xml")).read_text(), "3")
                    self.assertEqual(json.loads((out / (doc + ".provenance.json")).read_text())["archive"],
                                     "xx_b3_ver01.tar.bz2")

    def test_a_cached_page_replaced_before_the_deadline_is_pending(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            doc, pages = self.same_page_archives(root)
            archive.extract(pages[2:], root, root / "cache")
            real, now = archive.tarfile.open, [0]

            def past_the_deadline_once_open(path, mode):
                now[0] = 2
                return real(path, mode)
            with mock.patch.object(archive.time, "monotonic", lambda: now[0]), \
                    mock.patch.object(archive.tarfile, "open", past_the_deadline_once_open):
                report = archive.extract(pages, root, root / "cache", max_seconds=1)
            self.assertEqual(report, {"cached": [doc], "missing": [], "pending": [doc] * 2})

    def test_a_thread_free_only_after_a_failure_or_the_deadline_opens_no_archive(self):
        for failing in (True, False):
            with self.subTest(failing=failing), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                pages = self.packed_archives(root, 3)
                all_submitted, first_ended = threading.Event(), threading.Event()
                real, now, opened, submitted = archive.tarfile.open, [0], [], []

                class LatePool(ThreadPoolExecutor):
                    """Begins the first scan once all three are submitted, the others once it has ended."""
                    def submit(self, call, *args):
                        if call.__name__ not in ("scan", "begin"):
                            return super().submit(call, *args)
                        submitted.append(args)
                        first = len(submitted) == 1
                        if len(submitted) == 3:
                            all_submitted.set()

                        def run():
                            if not first:
                                first_ended.wait(30)
                                return call(*args)
                            all_submitted.wait(30)
                            try:
                                return call(*args)
                            finally:
                                first_ended.set()
                        return super().submit(run)

                def open_first(path, mode):
                    opened.append(path.name)
                    if failing:
                        raise tarfile.ReadError("damaged")
                    now[0] = 2
                    return real(path, mode)
                with mock.patch.object(archive, "ThreadPoolExecutor", LatePool), \
                        mock.patch.object(archive.time, "monotonic", lambda: now[0]), \
                        mock.patch.object(archive.tarfile, "open", open_first):
                    if failing:
                        with self.assertRaisesRegex(tarfile.ReadError, "damaged"):
                            archive.extract(pages, root, root / "cache", max_seconds=1)
                    else:
                        self.assertEqual(archive.extract(pages, root, root / "cache", max_seconds=1),
                                         {"cached": [pages[0]["doc_id"]], "missing": [],
                                          "pending": [p["doc_id"] for p in pages[1:]]})
                self.assertEqual(opened, ["xx_b1_ver01.tar.bz2"])

    def test_an_interrupt_ends_the_running_scans_between_members(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            out = root / "cache"
            pages = self.packed_archives(root, 1, pages_each=3)
            real_atomic, real_scan = archive.atomic, archive.scan
            writing_first, stops = threading.Event(), []

            def scan(path, wanted, out, stop):
                stops.append(stop)
                return real_scan(path, wanted, out, stop)

            def atomic(path, raw):
                writing_first.set()
                stops[0].wait(30)
                real_atomic(path, raw)

            def interrupted(*args, **kwargs):
                writing_first.wait(30)
                raise KeyboardInterrupt
            with mock.patch.object(archive, "scan", scan), mock.patch.object(archive, "atomic", atomic), \
                    mock.patch.object(archive, "wait", interrupted), self.assertRaises(KeyboardInterrupt):
                archive.extract(pages, root, out)
            # The page whose write had begun is whole; no later member was read.
            self.assertEqual(sorted(p.name for p in out.iterdir()),
                             [pages[0]["doc_id"] + ".provenance.json", pages[0]["doc_id"] + ".xml"])
            self.assertTrue(quality.cached_alto(str(out), pages[0]["doc_id"]))

    def test_a_thread_free_only_after_an_interrupt_opens_no_archive(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pages = self.packed_archives(root, 2)
            leaving = threading.Event()

            class LatePool(ThreadPoolExecutor):
                """Begins no scan before the pool is left."""
                def submit(self, call, *args):
                    if call.__name__ != "begin":
                        return super().submit(call, *args)
                    return super().submit(lambda: (leaving.wait(30), call(*args)))

                def __exit__(self, kind, *rest):
                    if kind is KeyboardInterrupt:
                        leaving.set()
                    return super().__exit__(kind, *rest)
            with mock.patch.object(archive, "ThreadPoolExecutor", LatePool), \
                    mock.patch.object(archive, "wait", side_effect=KeyboardInterrupt), \
                    mock.patch.object(archive.tarfile, "open") as opened, self.assertRaises(KeyboardInterrupt):
                archive.extract(pages, root, root / "cache")
            self.assertTrue(leaving.is_set())
            opened.assert_not_called()

    def test_a_failed_or_interrupted_check_does_not_wait_for_a_stalled_one(self):
        for error in (json.JSONDecodeError("damaged", "", 0), KeyboardInterrupt()):
            with self.subTest(error=type(error).__name__):
                stalled, release, begun = threading.Event(), threading.Event(), []
                self.addCleanup(release.set)

                def check(n):
                    begun.append(n)
                    if n == 0:
                        stalled.set()
                        release.wait(30)
                    elif n == 1:
                        stalled.wait(30)
                        raise error
                    else:
                        release.wait(30)
                before = set(threading.enumerate())
                with self.assertRaises(type(error)):
                    archive.check_all(check, range(100))
                left = set(threading.enumerate()) - before
                self.assertFalse(release.is_set())
                self.assertTrue(left and all(thread.daemon for thread in left))
                release.set()
                for thread in left:
                    thread.join(30)
                self.assertLessEqual(len(begun), archive.CHECK_THREADS)

    def test_a_failed_check_drops_the_rest_before_its_error_is_read(self):
        begun, ended = [], threading.Event()

        class ReadLate(queue.SimpleQueue):
            def get(self):
                ended.wait(1)  # a check after the failed one would begin while the error waits here
                return super().get()

        def check(n):
            begun.append(n)
            if n == 0:
                raise OSError("disk")
            if n == 9:
                ended.set()
        with mock.patch.object(archive, "CHECK_THREADS", 1), \
                mock.patch.object(archive.queue, "SimpleQueue", ReadLate):
            with self.assertRaises(OSError):
                archive.check_all(check, range(10))
        self.assertEqual(begun, [0])

    def test_a_damaged_receipt_still_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pages = self.packed_archives(root, 1, pages_each=3)
            archive.extract(pages, root, root / "cache")
            (root / "cache" / (pages[1]["doc_id"] + ".provenance.json")).write_text("{not json")
            with self.assertRaises(json.JSONDecodeError):
                archive.extract(pages, root, root / "cache")

    def test_supported_batch_prefix_and_both_date_layouts(self):
        for prefix in ("", "./", "xx_test_ver01/", "./xx_test_ver01/"):
            for date in ("1900/01/02", "1900-01-02"):
                with self.subTest(prefix=prefix, date=date):
                    self.assertEqual(archive.member_doc(prefix + "sn1/" + date + "/ed-1/seq-3/ocr.xml"), DOC)
        for path in ("../sn1/1900-01-02/ed-1/seq-3/ocr.xml",
                     "/sn1/1900-01-02/ed-1/seq-3/ocr.xml",
                     "sn1/1900-02-31/ed-1/seq-3/ocr.xml"):
            self.assertIsNone(archive.member_doc(path))

    def test_exact_member_cache_receipt_corruption_and_missing_page(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "xx_test_ver01.tar.bz2"
            body = b"<alto>original LoC coordinates</alto>"
            name = "./sn1/1900/01/02/ed-1/seq-3/ocr.xml"
            with tarfile.open(path, "w:bz2") as packed:
                for member, raw in [(name, body), ("../escape/ocr.xml", b"unrelated")]:
                    info = tarfile.TarInfo(member)
                    info.size = len(raw)
                    packed.addfile(info, io.BytesIO(raw))
            pages = [{"doc_id": DOC, "batch": "xx_test", "batch_version": 1},
                     {"doc_id": "sn2_1900-01-02_ed-1_seq-3", "batch": "xx_test", "batch_version": 1}]
            out = root / "cache"
            report = archive.extract(pages, root, out)
            self.assertEqual(report["cached"], [DOC])
            self.assertEqual(report["missing"], [pages[1]["doc_id"]])
            receipt = json.loads((out / (DOC + ".provenance.json")).read_text())
            self.assertEqual(receipt["member"], name)
            self.assertEqual(receipt["sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(quality.cached_alto(str(out), DOC), body)
            (out / (DOC + ".xml")).write_bytes(b"corrupt")
            with self.assertRaisesRegex(ValueError, "differs"):
                quality.cached_alto(str(out), DOC)
            archive.extract(pages[:1], root, out)
            self.assertEqual(quality.cached_alto(str(out), DOC), body)
            with mock.patch.object(archive.tarfile, "open", side_effect=AssertionError("cache reread")):
                self.assertEqual(archive.extract(pages[:1], root, out)["cached"], [DOC])
            with self.assertRaises(ValueError):
                archive.extract([{**pages[0], "batch": "../escape"}], root, out)


class SourceTest(unittest.TestCase):
    def test_source_index_skips_absent_archives_without_claiming_member_verification(self):
        rows = [
            {"doc_id": "absent", "batch": "xx_absent", "batch_version": 1},
            {"doc_id": "wrong-version", "batch": "xx_present", "batch_version": 2},
            {"doc_id": "candidate-not-member-proven", "batch": "xx_present", "batch_version": 1},
        ]
        lines = [(json.dumps(row) + "\n").encode() for row in rows]
        selected, total, retained = driver.available_source_index(
            lines, {"available_archives": ["xx_present_ver01.tar.bz2"]})
        self.assertEqual((total, retained), (3, 1))
        self.assertEqual(json.loads(selected), rows[-1])
        self.assertEqual(driver.available_source_index(lines, {"available_archives": []}), (b"", 3, 0))
        for inventory in ({}, {"available_archives": ["../xx_present_ver01.tar.bz2"]},
                          {"available_archives": ["xx_present_ver01.tar.bz2"] * 2}):
            with self.assertRaisesRegex(ValueError, "valid fresh"):
                driver.available_source_index(lines, inventory)

    def test_bounded_staging_cannot_acknowledge_unattempted_chunk_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sample = root / "sample.jsonl"
            sample.write_text(json.dumps({"doc_id": DOC}) + "\n")
            unit = root / "units" / DOC
            unit.mkdir(parents=True)
            for marker in (None, "too_large", "submitted"):
                if marker:
                    (unit / marker).touch()
                with self.assertRaisesRegex(RuntimeError, "retain READY"):
                    submit.assert_processed(root, sample)
                if marker:
                    (unit / marker).unlink()
            # A root of single pages reads no other unit's job.
            other = root / "units" / "sn1_1900-01-02_ed-1_seq-4"
            other.mkdir()
            (other / "qwen.json").write_text("partly written")
            (other / "submitted").touch()
            with self.assertRaisesRegex(RuntimeError, "retain READY"):
                submit.assert_processed(root, sample)
            for files in (("too_large", "rejected-qwen.json"), ("submitted", "qwen.json"), ("no_crops",)):
                for name in files:
                    (unit / name).touch()
                submit.assert_processed(root, sample)
                for name in files:
                    (unit / name).unlink()

    def test_a_page_sent_after_the_audit_listed_the_units_is_not_processed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sample = root / "sample.jsonl"
            sample.write_text(json.dumps({"doc_id": DOC}) + "\n")
            unit = root / "units" / DOC
            unit.mkdir(parents=True)
            (unit / "qwen.json").write_text(json.dumps({"id": DOC, "doc_id": DOC}))
            (unit / "submitted").touch()
            with self.assertRaisesRegex(RuntimeError, "retain READY"):
                submit.assert_processed(root, sample, [])
            submit.assert_processed(root, sample, [(None, None, {"id": DOC, "doc_id": DOC})])
            submit.assert_processed(root, sample)

    def test_a_held_page_is_processed_while_it_waits_for_a_bundle(self):
        # #1435: qwen stage holds an under-filled last bundle's pages under pages/, marked "held".
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sample = root / "sample.jsonl"
            sample.write_text(json.dumps({"doc_id": DOC}) + "\n")
            page = root / "pages" / DOC
            page.mkdir(parents=True)
            (page / "held").write_text("1000\n")
            # A marker with no staged job is not a disposition.
            with self.assertRaisesRegex(RuntimeError, "retain READY"):
                submit.assert_processed(root, sample)
            (page / "qwen.json").write_text(json.dumps({"id": DOC, "doc_id": DOC}))
            submit.assert_processed(root, sample)

    def test_a_bundled_page_is_processed_once_its_bundle_is_submitted(self):
        other = "sn1_1900-01-02_ed-1_seq-4"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sample = root / "sample.jsonl"
            sample.write_text("".join(json.dumps({"doc_id": d}) + "\n" for d in (DOC, other)))
            for doc in (DOC, other):
                (root / "pages" / doc).mkdir(parents=True)
                (root / "pages" / doc / "qwen.json").write_text(json.dumps({"id": doc, "doc_id": doc}))
            bundle = root / "units" / ("bundle-00001-" + DOC)
            bundle.mkdir(parents=True)
            (bundle / "qwen.json").write_text(json.dumps(
                {"id": "b" * 64, "doc_id": DOC, "pages": [{"doc_id": DOC}, {"doc_id": other}]}))
            # Staged and bundled, not yet submitted.
            with self.assertRaisesRegex(RuntimeError, "retain READY"):
                submit.assert_processed(root, sample)
            (bundle / "submitted").touch()
            # Only submitted units' jobs are read.
            (root / "units" / "bundle-00002-other").mkdir()
            (root / "units" / "bundle-00002-other" / "qwen.json").write_text("partly written")
            submit.assert_processed(root, sample)
            # A submitted job that doesn't parse names its unit.
            (root / "units" / "bundle-00002-other" / "submitted").touch()
            with self.assertRaisesRegex(RuntimeError, "bundle-00002-other has an unreadable qwen.json"):
                submit.assert_processed(root, sample)
            (root / "units" / "bundle-00002-other" / "submitted").unlink()
            # So does a submitted marker with no job beside it.
            (root / "units" / "bundle-00003-other").mkdir()
            (root / "units" / "bundle-00003-other" / "submitted").touch()
            with self.assertRaisesRegex(RuntimeError, "bundle-00003-other has no qwen.json"):
                submit.assert_processed(root, sample)
            (root / "units" / "bundle-00003-other" / "submitted").unlink()
            # A page no bundle holds needs its own terminal disposition.
            (bundle / "qwen.json").write_text(json.dumps({"id": "b" * 64, "doc_id": DOC, "pages": [{"doc_id": DOC}]}))
            with self.assertRaisesRegex(RuntimeError, other):
                submit.assert_processed(root, sample)
            page = root / "pages" / other
            # Too large for any bundle (beside its own qwen.json), or no crops.
            for name in ("too_large", "no_crops"):
                (page / name).touch()
                submit.assert_processed(root, sample)
                (page / name).unlink()
            (page / "qwen.json").unlink()
            (page / "too_large").touch()
            with self.assertRaisesRegex(RuntimeError, other):
                submit.assert_processed(root, sample)
            (page / "rejected-qwen.json").touch()
            submit.assert_processed(root, sample)

    def legacy_calls(self, root, *extra):
        """Every subprocess argv the legacy path runs."""
        self.legacy_stage(root, *extra)
        return self._calls

    def legacy_stage(self, root, *extra, units=(), pages=False):
        """The stage command the legacy path runs for a root with these single-page units."""
        plan = root / "plan.json"
        plan.write_text(json.dumps({"engine": {"image": "image", "llama": "llama", "weights": "weights"}}))
        qwen_root = root / "qwen" / "qwen-test"
        for doc in units:
            (qwen_root / "units" / doc).mkdir(parents=True, exist_ok=True)
            (qwen_root / "units" / doc / "qwen.json").write_text(json.dumps({"id": doc, "doc_id": doc}))
        if pages:
            (qwen_root / "pages").mkdir(parents=True, exist_ok=True)
        argv = ["qwen_submit.py", "--share", str(root), "--project", str(root),
                "--campaign", "qwen-test", "--engine-plan", str(plan), "--models", str(root), *extra]
        with mock.patch.object(submit, "__file__", str(root / "qwen_submit.py")), \
                mock.patch.object(sys, "argv", argv), \
                mock.patch.object(submit, "inventory", return_value={
                    "ready": 0, "fresh_pairs": 0, "unresolved_native": 0,
                    "free_bytes": 100 * 1024**3, "app_versions": [], "min_version": 0}), \
                mock.patch.object(submit, "assert_root_request_version"), \
                mock.patch.object(submit.subprocess, "run") as run, \
                mock.patch.object(submit, "assert_submitted"), \
                mock.patch.object(submit, "audit", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            submit.main()
        self._calls = [c.args[0] for c in run.call_args_list]
        return run.call_args_list[0].args[0] if run.call_args_list else None

    def test_bundle_size_defaults_to_one_page_per_unit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(self.legacy_stage(root), [
                "usnm-boinc", "qwen", "stage", "--quality-root", str(root / "quality/qwen-test"),
                "--root", str(root / "qwen/qwen-test"), "--engine-image", "image", "--engine-llama", "llama",
                "--engine-weights", "weights", "--max-pages", "100", "--gpu-timeout-secs", "14400",
                "--cpu-timeout-secs", "7200", "--bundle-size", "1", "--prompt-version", "1"])
            stage = self.legacy_stage(root, "--bundle-size", "8")
            self.assertEqual(stage[stage.index("--bundle-size") + 1], "8")
        for extra, error in ((["--bundle-size", "0"], "--bundle-size takes 1 to 32"),
                             (["--bundle-size", "33"], "--bundle-size takes 1 to 32"),
                             (["--bundle-size", "2", "--transaction", "a" * 64], "one page per unit")):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as folder, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as caught:
                self.legacy_stage(Path(folder), *extra)
            self.assertEqual(caught.exception.code, 2)
            self.assertIn(error, stderr.getvalue())

    def test_a_held_only_publication_waits_when_the_pool_cannot_take_its_bundles(self):
        # 1 page's reserve is 64 MiB, but the publication submits every pending bundle.
        for spare, published in ((1024**2, True), (-1, False)):
            with self.subTest(spare=spare), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                bundles = ["bundle-00001-a", "bundle-00002-b", "bundle-00003-c"]
                for doc in bundles:
                    unit = root / "qwen/qwen-test/units" / doc
                    unit.mkdir(parents=True)
                    with open(unit / "page.jpg", "wb") as f:
                        f.truncate(100 * 1024**2)  # sparse
                pool = 50 * 1024**3 + 300 * 1024**2 + spare
                out = io.StringIO()
                with mock.patch.object(submit, "print", lambda *a, **kw: out.write(f"{a[0]}\n"), create=True), \
                        self.assertRaises(SystemExit) if not published else contextlib.nullcontext() as caught:
                    self.legacy_stage(root, "--bundle-size", "8", "--held-only", "--phase", "publish",
                                      "--pool-free-bytes", str(pool), units=bundles)
                if published:
                    self.assertEqual([c[1:3] for c in self._calls], [["qwen", "submit"]])
                else:
                    self.assertEqual(caught.exception.code, 75)
                    decision = json.loads(out.getvalue())
                    self.assertEqual((decision["status"], decision["reason"], decision["pending_staged_units"]),
                                     ("deferred", "reserved_input_free_space", 3))

    def test_pool_free_bytes_is_checked(self):
        for extra in (["--pool-free-bytes", "-1"], ["--pool-free-bytes", "1.5"], ["--pool-free-bytes", ""],
                      ["--pool-free-bytes", "1", "--transaction", "a" * 64],
                      ["--pool-free-bytes", "1", "--inventory"]):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as folder, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as caught:
                self.legacy_stage(Path(folder), *extra)
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("--pool-free-bytes: ", stderr.getvalue())

    def test_page_records_reach_the_bundling_stage_only(self):
        # #1435: staging packs a page-v1 verdict's disagreed pages again only when told where the records are.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertNotIn("--page-records", self.legacy_stage(root, "--bundle-size", "8"))
            stage = self.legacy_stage(root, "--bundle-size", "8", "--page-records", "/project/usnmocr/qwen/pages")
            self.assertEqual(stage[stage.index("--page-records") + 1], "/project/usnmocr/qwen/pages")
        for extra in (["--page-records", "/project/usnmocr/qwen/pages"],
                      ["--bundle-size", "8", "--page-records", "relative/pages"]):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as folder, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as caught:
                self.legacy_stage(Path(folder), *extra)
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("--page-records", stderr.getvalue())

    def test_held_pages_count_in_admission_and_submission_but_not_staging(self):
        # #1435: held pages may go out with this run's bundles, so they are reserved and submitted for.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for doc in ("sn1_1900-01-01_ed-1_seq-1", "sn1_1900-01-01_ed-1_seq-2"):
                page = root / "qwen" / "qwen-test" / "pages" / doc
                page.mkdir(parents=True)
                (page / "qwen.json").write_text(json.dumps({"id": doc, "doc_id": doc}))
                (page / "held").write_text("1000\n")
            # A marker without a staged job is not counted.
            (root / "qwen" / "qwen-test" / "pages" / "stray").mkdir()
            (root / "qwen" / "qwen-test" / "pages" / "stray" / "held").write_text("1\n")
            self.assertEqual(submit.held_pages(root / "qwen" / "qwen-test"), 2)
            calls = self.legacy_calls(root, "--bundle-size", "8", "--max-pages", "5")
            stage, publish = calls[0], calls[1]
            self.assertEqual(stage[stage.index("--max-pages") + 1], "5")
            self.assertEqual(publish[publish.index("--max-units") + 1], "7")
            calls = self.legacy_calls(root, "--bundle-size", "8", "--held-only")
            self.assertEqual(calls[0][calls[0].index("--max-pages") + 1], "0")
            self.assertEqual(calls[1][calls[1].index("--max-units") + 1], "2")
        with tempfile.TemporaryDirectory() as folder:
            # Nothing held: nothing staged or submitted.
            self.assertEqual(self.legacy_calls(Path(folder), "--bundle-size", "8", "--held-only"), [])
        with tempfile.TemporaryDirectory() as folder:
            # A bundle packed by a run that stopped before submitting is sent by the drain, and counted.
            unit = Path(folder) / "qwen" / "qwen-test" / "units" / "bundle-00001-x"
            unit.mkdir(parents=True)
            (unit / "qwen.json").write_text(json.dumps({"id": "b" * 64, "doc_id": "x", "pages": [{"doc_id": "x"}]}))
            self.assertEqual(submit.unsubmitted_units(Path(folder) / "qwen" / "qwen-test"), 1)
            calls = self.legacy_calls(Path(folder), "--bundle-size", "8", "--held-only")
            self.assertEqual(calls[1][calls[1].index("--max-units") + 1], "1")
            (unit / "submitted").touch()
            self.assertEqual(submit.unsubmitted_units(Path(folder) / "qwen" / "qwen-test"), 0)
        for extra in (["--held-only"], ["--bundle-size", "8", "--held-only", "--preflight"]):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as folder, \
                    contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as caught:
                self.legacy_stage(Path(folder), *extra)
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("--held-only", stderr.getvalue())

    def test_a_bundled_campaign_has_a_root_of_its_own(self):
        for units, pages, extra, error in (
                ([DOC], False, ["--bundle-size", "8"], "a unit not named as a bundle"),
                ([DOC], False, ["--bundle-size", "8", "--preflight"], "a unit not named as a bundle"),
                ([], True, [], "staged with bundles"),
                ([], True, ["--preflight"], "staged with bundles"),
                ([DOC], False, [], None), ([], False, ["--bundle-size", "8"], None),
                ([DOC], True, ["--bundle-size", "8"], "a unit not named as a bundle"),
                ([], True, ["--bundle-size", "8"], None)):
            with self.subTest(units=units, pages=pages, extra=extra), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                if error:
                    with self.assertRaisesRegex(RuntimeError, error):
                        self.legacy_stage(root, *extra, units=units, pages=pages)
                else:
                    self.legacy_stage(root, *extra, units=units, pages=pages)
        # A single-page unit with only a marker, and no job, counts too.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            unit = root / "qwen" / "qwen-test" / "units" / DOC
            unit.mkdir(parents=True)
            (unit / "too_large").touch()
            with self.assertRaisesRegex(RuntimeError, "a unit not named as a bundle"):
                self.legacy_stage(root, "--bundle-size", "8")
        # A bundle's name runs on past its number, of five digits or more; a refusal names the unit.
        for name, error in (("bundle-00001-", r"holds bundle-00001-, a unit not named as a bundle"),
                            ("bundle-0001-" + DOC, r"holds bundle-0001-sn"),
                            ("bundle-00001-" + DOC, None), ("bundle-100000-" + DOC, None)):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                (root / "qwen" / "qwen-test" / "units" / name).mkdir(parents=True)
                if error:
                    with self.assertRaisesRegex(RuntimeError, error):
                        self.legacy_stage(root, "--bundle-size", "8", pages=True)
                else:
                    self.legacy_stage(root, "--bundle-size", "8", pages=True)

    def test_isolated_staging_artifact_never_replaces_submit_binary(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plan = root / "plan.json"
            plan.write_text(json.dumps({"engine": {"image": "image", "llama": "llama", "weights": "weights"}}))
            argv = ["qwen_submit.py", "--share", str(root), "--project", str(root),
                    "--campaign", "qwen-test", "--engine-plan", str(plan), "--models", str(root)]
            for isolated in (False, True):
                artifact = root / "usnm-boinc-stage"
                if isolated:
                    artifact.touch()
                with mock.patch.object(submit, "__file__", str(root / "qwen_submit.py")), \
                        mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(submit, "inventory", return_value={
                            "ready": 0, "fresh_pairs": 0, "unresolved_native": 0,
                            "free_bytes": 100 * 1024**3, "app_versions": [], "min_version": 0}), \
                        mock.patch.object(submit.subprocess, "run") as run, \
                        mock.patch.object(submit, "assert_submitted"), \
                        mock.patch.object(submit, "audit", return_value={}):
                    submit.main()
                self.assertEqual(run.call_args_list[0].args[0][:3],
                                 [str(artifact) if isolated else "usnm-boinc", "qwen", "stage"])
                self.assertEqual(run.call_args_list[1].args[0][:3], ["usnm-boinc", "qwen", "submit"])

    def test_inventory_remembers_rejected_source_without_counting_it_as_work(self):
        with tempfile.TemporaryDirectory() as folder:
            share = Path(folder)
            for kind in ("units", "pages"):
                unit = share / "qwen" / "campaign" / kind / DOC
                unit.mkdir(parents=True)
                (unit / "too_large").write_text("crop c01: 8193 UTF-8 bytes over 8192\n")
                (unit / "rejected-qwen.json").write_text(json.dumps({"doc_id": DOC}))
            with mock.patch.object(submit.subprocess, "check_output",
                                   return_value='{"ready": 0, "dispatched": 0}'), \
                    mock.patch.object(submit.shutil, "disk_usage",
                                      return_value=types.SimpleNamespace(free=100)):
                self.assertEqual(submit.inventory(share, share, documents_held=True)["documents"], [DOC])
                self.assertEqual(list(submit.jobs(share / "qwen")), [])
                submit.assert_submitted(share / "qwen" / "campaign")

    def test_inventory_uses_lowest_space_across_project_and_bulk_mounts(self):
        with tempfile.TemporaryDirectory() as folder:
            share = Path(folder)
            project = share / "usnmocr"
            for lowest in range(3):
                sizes = [100, 100, 100]
                sizes[lowest] = 39
                with self.subTest(lowest=lowest), \
                        mock.patch.object(submit.subprocess, "check_output",
                                          return_value='{"ready": 0, "dispatched": 0}'), \
                        mock.patch.object(submit.shutil, "disk_usage",
                                          side_effect=[types.SimpleNamespace(free=n) for n in sizes]) as usage:
                    self.assertEqual(submit.inventory(share, project)["free_bytes"], 39)
                    self.assertEqual([call.args[0] for call in usage.call_args_list],
                                     [share, share / "quality", project / "download"])

    def test_original_alto_chunk_finishes_without_shadowing_reader_map(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            camp = root / "camp"
            camp.mkdir()
            alto = b"<alto>original</alto>"
            (root / (DOC + ".xml")).write_bytes(alto)
            (root / (DOC + ".provenance.json")).write_text(json.dumps({
                "doc_id": DOC, "sha256": hashlib.sha256(alto).hexdigest()}))
            p = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1, "lccn": "sn1",
                 "date": "1900-01-02", "lang": "rus", "scan": "keep/test.jpg", "damage_rate": 0.9,
                 "bytes": 6, "sha256": hashlib.sha256(b"source").hexdigest()}
            tx = mock.Mock()
            tx.loc.return_value = ({DOC: "original text"}, True)
            tx.american_stories.return_value = {}
            tx.ours.return_value = {DOC: ("tesseract", "source", "ours")}
            args = types.SimpleNamespace(workers=1, scan_server="http://scan", alto_cache=folder)
            with mock.patch.object(quality, "prepare_page", return_value=(b"jpg", b"empty", {}, None)):
                self.assertEqual(quality.process_chunk(args, tx, [p], str(camp), folder, 1,
                                                       str(root / "done.txt"), str(root / "skipped.txt")),
                                 (1, 0, 2))
            self.assertEqual((camp / "c00001/scans" / (DOC + ".xml")).read_bytes(), alto)
            self.assertIn(".loc-provenance.json", (camp / "c00001/SHA256SUMS").read_text())

    def test_audited_history_survives_database_purge_but_changed_jobs_do_not(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            unit = root / "units" / DOC
            unit.mkdir(parents=True)
            path = unit / "qwen.json"
            job_id = "a" * 64
            path.write_text(json.dumps({"id": job_id, "doc_id": DOC}))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            response = json.dumps({job_id: {"job_sha256": digest, "workunit_id": 42}})
            with mock.patch.object(submit.subprocess, "check_output", return_value=response):
                self.assertEqual(submit.audit(root, root)["verified_new"], 1)
            with mock.patch.object(submit.subprocess, "check_output", side_effect=RuntimeError("workunit purged")):
                self.assertEqual(submit.audit(root, root), {"verified_new": 0, "verified_total": 1})
                path.write_text(path.read_text() + "\n")
                with self.assertRaisesRegex(RuntimeError, "purged"):
                    submit.audit(root, root)

    def test_nonenglish_damage_order_and_real_scan_availability(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index = root / "index.jsonl"
            docs = [f"sn{n}_1900-01-02_ed-1_seq-3" for n in range(1, 6)]
            index.write_text("".join(json.dumps({"doc_id": d, "batch": "xx_test", "bytes": 1,
                                                "sha256": "a", "format": "jp2"}) + "\n" for d in docs))
            curated = root / "curated/audit/damage/v2"
            curated.mkdir(parents=True)
            (curated / "xx_test_ver01.parquet").touch()
            values = [("eng", 0.99), ("srp", 0.8), ("rus", 0.6), (None, 0.9), ("pol", 0.1)]
            rows = [{"doc_id": d, "lang": lang, "damage_rate": rate}
                    for d, (lang, rate) in zip(docs, values)]
            pq = mock.Mock()
            pq.read_table.return_value.to_pylist.return_value = rows
            pa = types.ModuleType("pyarrow")
            pa.parquet = pq
            a = types.SimpleNamespace(index=str(index), staged="", curated=str(root / "curated"),
                                      non_english=True, order="damage", count=1,
                                      out=str(root / "out.jsonl"), scan_server="http://scan")
            # Worst foreign page's image is absent; the next available one is Russian,
            # not the more-damaged English or unknown-language page.
            with mock.patch.dict("sys.modules", {"pyarrow": pa, "pyarrow.parquet": pq}), \
                    mock.patch.object(quality, "scan_set", side_effect=lambda _, p: None if p["doc_id"] == docs[1] else "keep"):
                quality.cmd_select(a)
            chosen = json.loads(Path(a.out).read_text())
            self.assertEqual((chosen["doc_id"], chosen["lang"]), (docs[2], "rus"))

    def test_uncertain_or_missing_submit_receipts_cannot_be_cleaned_up(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            unit = root / "units" / DOC
            unit.mkdir(parents=True)
            (unit / "qwen.json").write_text(json.dumps({"doc_id": DOC}))
            for marker in (None, "submitting"):
                if marker:
                    (unit / marker).touch()
                with self.assertRaisesRegex(RuntimeError, "incomplete"):
                    submit.assert_submitted(root)
            (unit / "submitting").rename(unit / "submitted")
            submit.assert_submitted(root)

    def test_storage_and_queue_backpressure_do_not_prepare_or_fetch_sources(self):
        for pool_pct, ready, producer_gb in [(90, 0, 100), (50, 1000, 100), (0, 0, 39)]:
            with self.subTest(pool_pct=pool_pct, ready=ready), tempfile.TemporaryDirectory() as folder:
                a = types.SimpleNamespace(state=Path(folder), campaign="qwen-test",
                                          server_host="boinc.example", server_ct=903, prep_ct=902,
                                          outbox=Path(folder), min_free_gb=50, max_ready=1000, max_pending=3,
                                          max_unresolved=2000, reserve_mib=64)
                # 9,000 results of other batches: reported, since they share the feeder's slots, not counted.
                inv = {"ready": ready + 9000, "fresh_pairs": ready // 2, "unresolved_native": ready // 2,
                       "documents": [], "free_bytes": 100 * 1024**3}
                pool = {"report": [{"lv": [{"lv_size": str(100 * 1024**3), "data_percent": str(pool_pct)}]}]}
                with mock.patch.object(driver, "remote", side_effect=[json.dumps(inv), json.dumps(pool)]) as remote, \
                        mock.patch.object(driver.shutil, "disk_usage",
                                          return_value=types.SimpleNamespace(free=producer_gb * 1024**3)), \
                        mock.patch.object(driver, "command", side_effect=AssertionError("preparation started")), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    driver.tick(a)
                self.assertEqual(remote.call_count, 2)
                line = json.loads(output.getvalue().splitlines()[0])
                self.assertEqual((line["phase"], line["ready"], line["fresh_pairs"]),
                                 ("inventory", ready + 9000, ready // 2))

    def test_a_full_resolution_campaign_counts_its_own_batch_only(self):
        # A --full-res 8B campaign submits as batch 9 (#2168): its inventory asks for that batch,
        # so a half-resolution backlog can't hold it back. Xiaomi keeps asking for 108.
        for full_res, version, flags in [(False, 3, []), (True, 3, ["--crop-res", "full"]),
                                         (True, 5, ["--prompt-version", "5"]),
                                         (False, 5, ["--prompt-version", "5"])]:
            with self.subTest(full_res=full_res, version=version):
                a = types.SimpleNamespace(server_host="boinc.example", server_ct=903, full_res=full_res)
                with mock.patch.object(driver, "remote", return_value="{}") as remote:
                    driver.server_inventory(a, version)
                argv = remote.call_args.args[1]
                self.assertEqual(argv[argv.index("--inventory") + 1:], flags)
        # The tick's backpressure reads that inventory: a full campaign with its own batch idle
        # prepares even while batch 8 is full.
        class Started(Exception):
            pass
        with tempfile.TemporaryDirectory() as folder:
            a = types.SimpleNamespace(state=Path(folder), campaign="qwen-full", full_res=True,
                                      server_host="boinc.example", server_ct=903, prep_ct=902,
                                      outbox=Path(folder), min_free_gb=50, max_ready=1000, max_pending=3,
                                      max_unresolved=2000, reserve_mib=64, chunk_pages=100)
            full_inv = {"ready": 0, "fresh_pairs": 0, "unresolved_native": 0, "documents": [],
                        "free_bytes": 100 * 1024**3}
            pool = {"report": [{"lv": [{"lv_size": str(100 * 1024**3), "data_percent": "0"}]}]}

            def remote(host, argv, *rest, **kw):
                if "--inventory" in argv:
                    self.assertIn("--crop-res", argv)
                    return json.dumps(full_inv)
                return json.dumps(pool)
            with mock.patch.object(driver, "remote", side_effect=remote), \
                    mock.patch.object(driver.shutil, "disk_usage",
                                      return_value=types.SimpleNamespace(free=100 * 1024**3)), \
                    mock.patch.object(driver, "command", side_effect=Started), \
                    contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(Started):
                    driver.tick(a)

    def test_the_producer_outbox_has_its_own_free_space_floor(self):
        # the batch container's outbox is a 24 GB disk: under the server's 50 GB floor it never prepared (#2159).
        class Started(Exception):
            pass
        for producer_floor, pool_pct, producer_gb, starts in [
                (None, 0, 20, False),   # the default floor is --min-free-gb's
                (10, 0, 20, True),      # its own floor lets a small outbox prepare
                (10, 0, 9, False),      # and still holds a full one back
                (10, 60, 20, False)]:   # the server's thin pool keeps --min-free-gb
            with self.subTest(producer_floor=producer_floor, pool_pct=pool_pct, producer_gb=producer_gb), \
                    tempfile.TemporaryDirectory() as folder:
                a = types.SimpleNamespace(state=Path(folder), campaign="qwen-test",
                                          server_host="boinc.example", server_ct=903, prep_ct=902,
                                          outbox=Path(folder), min_free_gb=50, min_producer_free_gb=producer_floor,
                                          max_ready=1000, max_pending=3, max_unresolved=2000, reserve_mib=64,
                                          chunk_pages=100)
                inv = {"ready": 0, "fresh_pairs": 0, "unresolved_native": 0,
                       "documents": [], "free_bytes": 100 * 1024**3}
                pool = {"report": [{"lv": [{"lv_size": str(100 * 1024**3), "data_percent": str(pool_pct)}]}]}
                with mock.patch.object(driver, "remote", side_effect=[json.dumps(inv), json.dumps(pool)]), \
                        mock.patch.object(driver.shutil, "disk_usage",
                                          return_value=types.SimpleNamespace(free=producer_gb * 1024**3)), \
                        mock.patch.object(driver, "command", side_effect=Started), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    if starts:
                        with self.assertRaises(Started):
                            driver.tick(a)
                    else:
                        driver.tick(a)
                        self.assertIn("storage_backpressure", out.getvalue())

    def test_the_half_resolution_pages_are_the_roots_pages_no_full_root_holds(self):
        inv = {"documents": ["c", "a", "b"], "full_documents": ["b"]}
        self.assertEqual(driver.half_res_pages(inv), ["a", "c"])
        with self.assertRaises(SystemExit):
            driver.half_res_pages({"documents": ["a"]})
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "half.txt"
            a = types.SimpleNamespace(server_host="boinc.example", server_ct=903, prompt_version=5)
            with mock.patch.object(driver, "remote", return_value=json.dumps(inv)) as remote, \
                    contextlib.redirect_stdout(io.StringIO()):
                driver.write_half_res_pages(a, out)
            self.assertEqual(out.read_text(), "a\nc\n")
            self.assertIn("--inventory", remote.call_args.args[1])

    def test_ready_sources_return_without_waiting_for_new_scan_manifest(self):
        # #968 A/B: --full-res reaches the preparation only when set, and a --reread-half
        # campaign skips only the pages full-resolution roots hold.
        for full_res in (False, True):
            with tempfile.TemporaryDirectory() as folder:
                a = types.SimpleNamespace(state=Path(folder), campaign="qwen-test",
                                          server_host="boinc.example", server_ct=903, prep_ct=902,
                                          archive_host="archive.example", archives="/archives",
                                          alto_export="/cache", scan_server="http://scan.example",
                                          outbox=Path(folder), min_free_gb=50, max_ready=1000,
                                          max_pending=3, chunk_pages=100, max_archives=4, max_unresolved=2000, reserve_mib=64,
                                          yiddish_budget=None, german_budget=None, german_pages=None,
                        serbian_budget=None, serbian_pages=None, full_res=full_res,
                    reread_half=full_res)
                page = {"doc_id": DOC, "damage_rate": 0.9}
                inv = {"ready": 4000, "fresh_pairs": 0, "unresolved_native": 100,
                       "documents": ["sn0_1900-01-01_ed-1_seq-1", "sn0_1900-01-01_ed-1_seq-2"],
                       "full_documents": ["sn0_1900-01-01_ed-1_seq-2"], "free_bytes": 100 * 1024**3}
                staged = []
                pool = {"report": [{"lv": [{"lv_size": str(200 * 1024**3), "data_percent": "50"}]}]}
                receipt = {"cached": [DOC], "missing": [], "pending": []}
                archive_inventory = {"available_archives": ["xx_test_ver01.tar.bz2"]}

                def run(args, data=None):
                    if args[-1].endswith("/staged.txt"):
                        staged.append(data.decode())
                    if any("ocr_manifest.py" in arg for arg in args):
                        raise TimeoutError("scan-manifest generation must not block ready work")
                    if args[-1].endswith("/selected.jsonl") and "cat" in args:
                        return json.dumps(page).encode()
                    if "-c" in args:
                        return b"[]"
                    return b""

                with mock.patch.object(driver, "remote", side_effect=[
                        json.dumps(inv), json.dumps(pool), json.dumps(archive_inventory), json.dumps(receipt)]), \
                        mock.patch.object(driver.shutil, "disk_usage",
                                          return_value=types.SimpleNamespace(free=100 * 1024**3)), \
                        mock.patch.object(driver, "command", side_effect=run) as command, \
                        mock.patch.object(driver.urllib.request, "urlopen") as source, \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    source.return_value.__enter__.return_value.__iter__.return_value = iter([
                        b'{"doc_id":"candidate","batch":"xx_test","batch_version":1}\n'])
                    driver.tick(a)
                prepared = [call for call in command.call_args_list
                            if "run" in call.args[0] and any(
                                arg.endswith("/quality_feed.py") for arg in call.args[0])]
                self.assertEqual(len(prepared), 1)
                self.assertEqual("--full-res" in prepared[0].args[0], full_res)
                self.assertEqual(staged[0].split(), ["sn0_1900-01-01_ed-1_seq-2"] if full_res
                                 else ["sn0_1900-01-01_ed-1_seq-1", "sn0_1900-01-01_ed-1_seq-2"])
                result = next(json.loads(line) for line in output.getvalue().splitlines()
                              if json.loads(line).get("status") == "prepared")
                self.assertEqual((result["selected_for_preparation"], result["pages"]), (1, 0))

    def test_native_gate_uses_fresh_original_pairs_but_retains_capacity_and_unresolved_bounds(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plan = root / "plan.json"
            plan.write_text(json.dumps({"engine": {"image": "image", "llama": "llama", "weights": "weights"}}))
            argv = ["qwen_submit.py", "--share", str(root), "--project", str(root),
                    "--campaign", "qwen-test", "--engine-plan", str(plan), "--models", str(root)]
            base = {"ready": 4000, "fresh_pairs": 0, "unresolved_native": 100,
                    "free_bytes": 100 * 1024**3, "app_versions": [], "min_version": 0}
            for change, error in (({}, None), ({"fresh_pairs": 401}, "fresh_original_watermark"),
                                  ({"unresolved_native": 1901}, "unresolved_native_ceiling"),
                                  ({"free_bytes": 51 * 1024**3}, "reserved_input_free_space")):
                with self.subTest(change=change), mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(submit, "inventory", return_value={**base, **change}), \
                        mock.patch.object(submit.subprocess, "run") as run, \
                        mock.patch.object(submit, "assert_submitted"), \
                        mock.patch.object(submit, "audit", return_value={}):
                    if error:
                        output = io.StringIO()
                        with contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as caught:
                            submit.main()
                        self.assertEqual(caught.exception.code, 75)
                        decision = json.loads(output.getvalue())
                        self.assertEqual((decision["status"], decision["reason"]),
                                         ("deferred", error))
                        self.assertEqual(decision["phase"], "locked_recheck")
                        run.assert_not_called()
                    else:
                        submit.main()
                        self.assertEqual(run.call_count, 2)

    GUARDED = [{"plan_class": "nvidia_vulkan_8b", "platformid": 1, "version_num": 114},
               {"plan_class": "nvidia_vulkan_8b", "platformid": 1, "version_num": 117},
               {"plan_class": "amd_vulkan_8b", "platformid": 5, "version_num": 117}]

    def test_a_dispatchable_app_that_cannot_read_the_request_defers_before_any_transfer(self):
        behind = [*self.GUARDED, {"plan_class": "apple_gpu_8b", "platformid": 2, "version_num": 116}]
        for versions, minimum, version, unreadable in (
                (self.GUARDED, 0, 3, []),  # an older row the feeder doesn't load
                (self.GUARDED, 114, 3, [["nvidia_vulkan_8b", 1, 114]]),  # min_version loads it
                (self.GUARDED, 115, 2, []),
                (behind, 0, 3, [["apple_gpu_8b", 2, 116]]),
                (behind, 0, 4, [["apple_gpu_8b", 2, 116]]),
                (behind, 0, 1, [])):
            with self.subTest(minimum=minimum, version=version, n=len(versions)):
                with tempfile.TemporaryDirectory() as folder:
                    root = Path(folder)
                    plan = root / "plan.json"
                    plan.write_text("{}")
                    state = {"ready": 0, "fresh_pairs": 0, "unresolved_native": 0, "free_bytes": 10**12,
                             "app_versions": versions, "min_version": minimum}
                    argv = ["qwen_submit.py", "--share", str(root), "--project", str(root), "--preflight",
                            "--campaign", "qwen-test", "--engine-plan", str(plan), "--models", str(root),
                            "--prompt-version", str(version)]
                    output = io.StringIO()
                    with mock.patch.object(sys, "argv", argv), \
                            mock.patch.object(submit, "inventory", return_value=state), \
                            contextlib.redirect_stdout(output):
                        if unreadable:
                            with self.assertRaises(SystemExit) as caught:
                                submit.main()
                            self.assertEqual(caught.exception.code, 75)
                        else:
                            submit.main()
                    decision = json.loads(output.getvalue())
                    self.assertEqual(decision["unreadable_app_versions"], unreadable)
                    self.assertEqual(decision["status"], "deferred" if unreadable else "admitted")

    def test_a_root_keeps_one_request_version(self):
        with tempfile.TemporaryDirectory() as folder:
            share = Path(folder)
            unit = share / "qwen/qwen-test/units" / DOC
            unit.mkdir(parents=True)
            (unit / "qwen.json").write_text(json.dumps({"id": "a" * 64, "doc_id": DOC, "prompt_version": 1}))
            plan = share / "plan.json"
            plan.write_text("{}")
            state = {"ready": 0, "fresh_pairs": 0, "unresolved_native": 0, "free_bytes": 10**12,
                     "app_versions": [], "min_version": 0}
            argv = ["qwen_submit.py", "--share", str(share), "--project", str(share), "--preflight",
                    "--campaign", "qwen-test", "--engine-plan", str(plan), "--models", str(share),
                    "--prompt-version", "3"]
            with mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(submit, "inventory", return_value=state), \
                    self.assertRaisesRegex(RuntimeError, "holds request version 1"):
                submit.main()

    def test_guarded_roots_keep_yiddish_at_version_4_and_only_yiddish(self):
        for language, version, allowed in (("yid", 4, True), ("srp", 3, True), ("yid", 3, False),
                                           ("srp", 4, False), ("yid", 1, True), ("yid", 2, True)):
            with self.subTest(language=language, version=version):
                job = {"language": language, "doc_id": DOC}
                if allowed:
                    submit.assert_request_cohort(job, version)
                else:
                    with self.assertRaisesRegex(RuntimeError, "does not belong"):
                        submit.assert_request_cohort(job, version)

    def test_guarded_requests_submit_with_the_stage_binary_unless_a_submit_binary_is_set(self):
        # Until the server image is from #1437 on, versions 3 and 4 submit with the binary that
        # staged them; --submit-binary then names one binary for every version (#1449).
        for extra, version, expected in (([], "3", "/guard/usnm-boinc"), ([], "1", "usnm-boinc"),
                                         (["--submit-binary", "usnm-boinc"], "3", "usnm-boinc"),
                                         (["--submit-binary", "/image/usnm-boinc"], "1", "/image/usnm-boinc")):
            with self.subTest(extra=extra, version=version), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                plan = root / "plan.json"
                plan.write_text(json.dumps({"engine": {"image": "image", "llama": "llama", "weights": "weights"}}))
                argv = ["qwen_submit.py", "--share", str(root), "--project", str(root), "--campaign", "qwen-test",
                        "--engine-plan", str(plan), "--models", str(root), "--stage-binary", "/guard/usnm-boinc",
                        "--prompt-version", version, *extra]
                state = {"ready": 0, "fresh_pairs": 0, "unresolved_native": 0, "free_bytes": 10**12,
                         "app_versions": [], "min_version": 0}
                with mock.patch.object(sys, "argv", argv), \
                        mock.patch.object(submit, "inventory", return_value=state), \
                        mock.patch.object(submit.subprocess, "run") as run, \
                        mock.patch.object(submit, "assert_submitted"), \
                        mock.patch.object(submit, "audit", return_value={}):
                    submit.main()
                stage, publish = (call.args[0] for call in run.call_args_list)
                self.assertEqual(stage[:3], ["/guard/usnm-boinc", "qwen", "stage"])
                self.assertEqual(stage[stage.index("--prompt-version") + 1], version)
                self.assertEqual(publish[:3], [expected, "qwen", "submit"])

    def test_transactions_refuse_a_submit_binary_they_would_not_use(self):
        argv = ["qwen_submit.py", "--campaign", "qwen-test", "--engine-plan", "plan.json", "--models", "models",
                "--transaction", "a" * 64, "--submit-binary", "usnm-boinc"]
        state = {"ready": 0, "fresh_pairs": 0, "unresolved_native": 0, "free_bytes": 10**12,
                 "app_versions": [], "min_version": 0}
        with mock.patch.object(sys, "argv", argv), mock.patch.object(submit, "inventory", return_value=state), \
                mock.patch.object(submit, "run_transaction") as transaction, \
                mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            submit.main()
        transaction.assert_not_called()

    def budget_tick(self, root, budget, yiddish, others, german_budget=None, german_pages=None, retryable=(),
                    quarantine=None, finished=(), older=(), newer=(), serbian_budget=None, serbian_pages=None,
                    max_archives=4):
        """One feed tick with a stub corpus; returns the filters each select used and the
        pages it sent to `run`. A filter's refused languages are one string when one is refused.
        With `quarantine`, the campaign's quarantine is real and kept from selection there.
        `older` and `newer` are more index rows, before and after each page's own."""
        args = types.SimpleNamespace(
            state=root, outbox=root, campaign="test", prep_ct=902, server_ct=903, server_host="server",
            archive_host="archive", scan_server="http://scan", archives="/archives", alto_export="/cache",
            min_free_gb=50, max_ready=1000, max_unresolved=2000, max_pending=3, chunk_pages=100, max_archives=max_archives,
            reserve_mib=64, yiddish_budget=budget, german_budget=german_budget, german_pages=german_pages,
            serbian_budget=serbian_budget, serbian_pages=serbian_pages)
        filters, prepared = [], []
        selected = b""
        index = b""

        def command(argv, data=None):
            nonlocal selected, index
            if "tee" in argv and argv[-1].endswith("/index.jsonl"):
                index = data
            if "select" in argv:
                wanted = argv[argv.index("--language") + 1] if "--language" in argv else None
                refused = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--exclude-language"]
                filters.append((wanted, refused[0] if len(refused) == 1 else tuple(refused) or None,
                                int(argv[argv.index("--count") + 1])))
                indexed = {json.loads(line)["doc_id"] for line in index.splitlines()}
                blocked = {r["id"] for r in quality.scan_quarantine.quarantined(quarantine / "test")
                           } if quarantine else set()
                pool = [p for p in yiddish + others
                        if (wanted is None or p["lang"] == wanted) and p["lang"] not in refused
                        and p["doc_id"] in indexed
                        and quality.scan_quarantine.source_id(frozen_page(p["doc_id"])) not in blocked]
                selected = "".join(json.dumps(p) + "\n" for p in pool[:filters[-1][2]]).encode()
            if "cat" in argv:
                return selected
            if "tee" in argv and argv[-1].endswith("/pages.jsonl"):
                prepared.extend(json.loads(line) for line in data.splitlines())
            if "-c" in argv and "retryable_ids" in argv[-1]:
                return json.dumps(list(retryable)).encode()
            if "-c" in argv and "done.txt" in argv[-1]:
                return json.dumps(list(finished)).encode()
            if "-c" in argv and "import quarantined;" in argv[argv.index("-c") + 1] and quarantine:
                code, *paths = argv[argv.index("-c") + 1:]
                paths = [path.replace("/opt/usnm-quality-feed", str(HERE)).replace(
                    "/var/lib/usnm-quality-feed", str(quarantine)) for path in paths]
                return subprocess.run([sys.executable, "-c", code, *paths], check=True,
                                      capture_output=True).stdout
            return b"[]" if "-c" in argv else b""

        def remote(host, argv, data=None, user="root"):
            if "--inventory" in argv:
                return json.dumps({"fresh_pairs": 0, "unresolved_native": 0, "documents": [],
                                   "free_bytes": 10**12, "ready": 0}).encode()
            if "lvs" in argv:
                return json.dumps({"report": [{"lv": [{"lv_size": 10**12, "data_percent": 0}]}]}).encode()
            if data == b"":
                return json.dumps({"available_archives": sorted(
                    {"xx_test_ver01.tar.bz2"} | {f"{row['batch']}_ver{row['batch_version']:02d}.tar.bz2"
                                                 for row in [*older, *newer]})}).encode()
            return json.dumps({"cached": [json.loads(line)["doc_id"] for line in data.splitlines()],
                               "missing": [], "pending": []}).encode()

        rows = [{"doc_id": doc, "batch": "xx_test", "batch_version": 1, "bytes": 12, "sha256": "a" * 64}
                for doc in [DOC] + [p["doc_id"] for p in yiddish + others if p["doc_id"] != DOC]]
        listing = b"".join(json.dumps(row).encode() + b"\n" for row in [*older, *rows, *newer])
        with mock.patch.object(driver, "remote", side_effect=remote), \
                mock.patch.object(driver, "command", side_effect=command), \
                mock.patch.object(driver.shutil, "disk_usage", return_value=types.SimpleNamespace(free=10**12)), \
                mock.patch.object(driver.urllib.request, "urlopen",
                                  return_value=contextlib.closing(io.BytesIO(listing))), \
                contextlib.redirect_stdout(io.StringIO()):
            driver.tick(args)
        return filters, [p["doc_id"] for p in prepared]

    def test_yiddish_budget_makes_small_chunks_of_its_own_and_never_more(self):
        yiddish = [{"doc_id": f"sn1_1900-01-02_ed-1_seq-{n}", "lang": "yid", "damage_rate": .9}
                   for n in range(1, 40)]
        others = [{"doc_id": f"sn2_1900-01-02_ed-1_seq-{n}", "lang": "srp", "damage_rate": .8}
                  for n in range(1, 40)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            filters, pages = self.budget_tick(root, 30, yiddish, others)
            self.assertEqual(filters, [("yid", None, 30)])
            self.assertEqual(pages, [p["doc_id"] for p in yiddish[:30]])
            # The budget survives a restart: the next ticks take everything else, without Yiddish.
            filters, pages = self.budget_tick(root, 30, yiddish[30:], others)
            self.assertEqual(filters, [(None, "yid", 1000)])
            self.assertEqual(pages, [p["doc_id"] for p in others])

    def test_the_archive_limit_covers_a_budget_chunk(self):
        yiddish = [{"doc_id": f"sn1_1900-01-02_ed-1_seq-{n}", "lang": "yid", "damage_rate": .9,
                    "batch": f"batch_{n}", "batch_version": 1} for n in range(1, 4)]
        with tempfile.TemporaryDirectory() as folder:
            filters, pages = self.budget_tick(Path(folder), 3, yiddish, [], max_archives=1)
        self.assertEqual(filters[0], ("yid", None, 3))
        self.assertEqual(pages, [yiddish[0]["doc_id"]])

    def test_failed_budget_reservation_can_retry_without_spending_another_page(self):
        page = {**frozen_page(), "lang": "yid", "damage_rate": .9}
        other = {"doc_id": "sn2_1900-01-02_ed-1_seq-1", "lang": "srp", "damage_rate": .8}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "yiddish-budget.json").write_text(json.dumps([DOC]))
            retryable = {quality.scan_quarantine.source_id(page)}
            filters, chosen = self.budget_tick(root, 1, [page], [other], retryable=retryable)
            self.assertEqual(filters, [("yid", None, 1)])
            self.assertEqual(chosen, [DOC])
            self.assertEqual(json.loads((root / "yiddish-budget.json").read_text()), [DOC])
            filters, chosen = self.budget_tick(root, 1, [page], [other], retryable=())
            self.assertEqual(filters, [(None, "yid", 1000)])
            self.assertEqual(chosen, [other["doc_id"]])
            self.assertEqual(json.loads((root / "yiddish-budget.json").read_text()), [DOC])

    def test_a_budgeted_page_found_truncated_at_source_frees_its_place_for_another(self):
        yiddish = [{"doc_id": f"sn1_1900-01-02_ed-1_seq-{n}", "lang": "yid", "damage_rate": .9}
                   for n in range(1, 6)]
        truncated, replacement, replaced, rescanned, done = (page["doc_id"] for page in yiddish)
        others = [{"doc_id": "sn2_1900-01-02_ed-1_seq-1", "lang": "srp", "damage_rate": .8}]
        # The cut short page's current scan is the quarantined one, after an older batch's;
        # another page has a newer scan to prepare after its quarantined one.
        older = [{**frozen_page(truncated), "batch": "xx_old", "sha256": "c" * 64}]
        newer = [{**frozen_page(replaced), "batch_version": 2, "sha256": "c" * 64}]
        reserved = [truncated, replaced, rescanned, done]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            quarantine = root / "quarantine"
            # Every reserved page was found cut short at source in some scan: one in a scan LoC
            # has since replaced, and one that was done before.
            for doc, sha in ((truncated, "a"), (replaced, "a"), (rescanned, "b"), (done, "a")):
                page = {**frozen_page(doc), "sha256": sha * 64, "lang": "yid",
                        "scan": f"keep/xx_test/sn1/1900-01-02/1/{doc.rsplit('-', 1)[1]}.jp2"}
                quality.scan_quarantine.record_source_truncated(quarantine / "test", page, "ends early")
            budget = root / "yiddish-budget.json"
            budget.write_text(json.dumps(reserved))
            filters, chosen = self.budget_tick(root, 4, yiddish, others, quarantine=quarantine,
                                               finished=[done], older=older, newer=newer)
            self.assertEqual(filters, [("yid", None, 1)])
            self.assertEqual(chosen, [replacement])
            self.assertEqual(sorted(json.loads(budget.read_text())), sorted(reserved[1:] + [replacement]))
            # The budget is full again, so the next tick takes no Yiddish.
            filters, chosen = self.budget_tick(root, 4, yiddish, others, quarantine=quarantine,
                                               finished=[done], older=older, newer=newer)
            self.assertEqual(filters, [(None, "yid", 1000)])
            self.assertEqual(chosen, [others[0]["doc_id"]])
            self.assertEqual(sorted(json.loads(budget.read_text())), sorted(reserved[1:] + [replacement]))

    def test_a_refund_reads_a_doc_id_written_with_a_json_escape(self):
        doc = "sn1_1900-01-02_ed-1_seq-1"
        line = json.dumps(frozen_page(doc)).replace('"sn1_', '"\\u0073n1_', 1).encode()
        self.assertIn(b"\\u0073n1_", line)
        self.assertEqual(driver.truncated_reservations(
            line + b"\n", {doc}, {driver.scan_fingerprint(frozen_page(doc))}, set()), {doc})

    def test_the_budget_goes_ahead_of_a_source_request(self):
        yiddish = [{"doc_id": "sn1_1900-01-02_ed-1_seq-1", "lang": "yid", "damage_rate": .9}]
        other = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1, "bytes": 12, "sha256": "a" * 64,
                 "lang": "srp", "damage_rate": .8}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requests").mkdir()
            spec = source.specification(DOC, 1, "test")
            source.save(root / "requests" / (source.digest(spec) + ".json"),
                        {"request_id": source.digest(spec), "spec": spec, "pages": [other],
                         "pages_sha256": source.digest([other])})
            filters, pages = self.budget_tick(root, 30, yiddish, [other])
            self.assertEqual(filters, [("yid", None, 30)])
            self.assertEqual(pages, [yiddish[0]["doc_id"]])
            # With the budget spent the request carries on, without Yiddish.
            filters, pages = self.budget_tick(root, 1, [], [other])
            self.assertEqual(filters, [(None, "yid", 1000)])
            self.assertEqual(pages, [DOC])

    def test_a_source_request_never_spends_past_the_budget(self):
        page = {"doc_id": DOC, "batch": "xx_test", "batch_version": 1,
                "bytes": 12, "sha256": "a" * 64, "lang": "yid", "damage_rate": .8}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "requests").mkdir()
            (root / "yiddish-budget.json").write_text(json.dumps(["spent"]))
            spec = source.specification(page["doc_id"], 1, "test")
            source.save(root / "requests" / (source.digest(spec) + ".json"),
                        {"request_id": source.digest(spec), "spec": spec, "pages": [page],
                         "pages_sha256": source.digest([page])})
            filters, chosen = self.budget_tick(root, 1, [page], [])
            self.assertEqual(filters, [(None, "yid", 1000), (None, "yid", 1000)])
            self.assertEqual(chosen, [])
            self.assertEqual(json.loads((root / "yiddish-budget.json").read_text()), ["spent"])

    def test_no_yiddish_left_falls_through_to_the_normal_order(self):
        others = [{"doc_id": f"sn2_1900-01-02_ed-1_seq-{n}", "lang": "srp", "damage_rate": .8}
                  for n in range(1, 4)]
        with tempfile.TemporaryDirectory() as folder:
            filters, pages = self.budget_tick(Path(folder), 30, [], others)
            self.assertEqual(filters, [("yid", None, 30), (None, "yid", 1000)])
            self.assertEqual(pages, [p["doc_id"] for p in others])

    def test_german_budget_comes_after_a_spent_yiddish_budget_and_never_more(self):
        german = [{"doc_id": f"sn3_1900-01-02_ed-1_seq-{n}", "lang": "deu", "damage_rate": .9}
                  for n in range(1, 9)]
        others = [{"doc_id": f"sn2_1900-01-02_ed-1_seq-{n}", "lang": "srp", "damage_rate": .8}
                  for n in range(1, 4)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "yiddish-budget.json").write_text(json.dumps(["spent"]))
            filters, pages = self.budget_tick(root, 1, [], german + others, german_budget=5)
            self.assertEqual(filters, [("deu", None, 5)])
            self.assertEqual(pages, [p["doc_id"] for p in german[:5]])
            self.assertEqual(json.loads((root / "german-budget.json").read_text()),
                             sorted(p["doc_id"] for p in german[:5]))
            self.assertEqual(json.loads((root / "yiddish-budget.json").read_text()), ["spent"])
            # Spent: the normal order carries on without Yiddish or German.
            filters, pages = self.budget_tick(root, 1, [], german[5:] + others, german_budget=5)
            self.assertEqual(filters, [(None, ("yid", "deu"), 1000)])
            self.assertEqual(pages, [p["doc_id"] for p in others])

    def test_german_pages_limit_the_german_budget_to_a_list(self):
        german = [{"doc_id": f"sn3_1900-01-02_ed-1_seq-{n}", "lang": "deu", "damage_rate": .9}
                  for n in range(1, 9)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            listed = root / "german-pages.txt"
            listed.write_text("".join(p["doc_id"] + "\n" for p in german[4:6]))
            filters, pages = self.budget_tick(root, None, [], german, german_budget=50, german_pages=listed)
            self.assertEqual(filters, [("deu", None, 50)])
            self.assertEqual(pages, [p["doc_id"] for p in german[4:6]])

    def test_serbian_budget_comes_after_german_and_never_more(self):
        serbian = [{"doc_id": f"sn4_1930-01-02_ed-1_seq-{n}", "lang": "srp", "damage_rate": .9}
                   for n in range(1, 9)]
        others = [{"doc_id": f"sn2_1900-01-02_ed-1_seq-{n}", "lang": "pol", "damage_rate": .8}
                  for n in range(1, 4)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "yiddish-budget.json").write_text(json.dumps(["spent"]))
            (root / "german-budget.json").write_text(json.dumps(["spent"]))
            filters, pages = self.budget_tick(root, 1, [], serbian + others, german_budget=1,
                                              serbian_budget=5)
            self.assertEqual(filters, [("srp", None, 5)])
            self.assertEqual(pages, [p["doc_id"] for p in serbian[:5]])
            self.assertEqual(json.loads((root / "serbian-budget.json").read_text()),
                             sorted(p["doc_id"] for p in serbian[:5]))
            # Spent: the normal order carries on without Yiddish, German or Serbian.
            filters, pages = self.budget_tick(root, 1, [], serbian[5:] + others, german_budget=1,
                                              serbian_budget=5)
            self.assertEqual(filters, [(None, ("yid", "deu", "srp"), 1000)])
            self.assertEqual(pages, [p["doc_id"] for p in others])

    def test_serbian_pages_limit_the_serbian_budget_to_a_list(self):
        serbian = [{"doc_id": f"sn4_1930-01-02_ed-1_seq-{n}", "lang": "srp", "damage_rate": .9}
                   for n in range(1, 9)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            listed = root / "serbian-pages.txt"
            listed.write_text("".join(p["doc_id"] + "\n" for p in serbian[2:5]))
            filters, pages = self.budget_tick(root, None, [], serbian, serbian_budget=50,
                                              serbian_pages=listed)
            self.assertEqual(filters, [("srp", None, 50)])
            self.assertEqual(pages, [p["doc_id"] for p in serbian[2:5]])

    def test_without_a_budget_yiddish_keeps_its_place_in_the_normal_order(self):
        pages = [{"doc_id": f"sn{n}_1900-01-02_ed-1_seq-1", "lang": lang, "damage_rate": .8}
                 for n, lang in enumerate(("yid", "srp"), 1)]
        with tempfile.TemporaryDirectory() as folder:
            filters, chosen = self.budget_tick(Path(folder), None, pages[:1], pages[1:])
            self.assertEqual(filters, [(None, None, 1000)])
            self.assertEqual(chosen, [p["doc_id"] for p in pages])

    def test_select_filters_by_language(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            index = root / "index.jsonl"
            docs = [f"sn{n}_1900-01-02_ed-1_seq-3" for n in range(1, 4)]
            index.write_text("".join(json.dumps({"doc_id": d, "batch": "xx_test", "bytes": 1,
                                                "sha256": "a", "format": "jp2"}) + "\n" for d in docs))
            curated = root / "curated/audit/damage/v2"
            curated.mkdir(parents=True)
            (curated / "xx_test_ver01.parquet").touch()
            rows = [{"doc_id": d, "lang": lang, "damage_rate": .5}
                    for d, lang in zip(docs, ("yid", "srp", "eng"))]
            pq = mock.Mock()
            pq.read_table.return_value.to_pylist.return_value = rows
            pa = types.ModuleType("pyarrow")
            pa.parquet = pq
            for filters, expected in (({"language": "yid"}, [docs[0]]), ({"exclude_language": ["yid"]}, [docs[1]]),
                                      ({"exclude_language": ["yid", "srp"]}, []),
                                      ({}, docs[:2])):
                a = types.SimpleNamespace(index=str(index), staged="", curated=str(root / "curated"),
                                          non_english=True, order="damage", count=0,
                                          out=str(root / "out.jsonl"), scan_server=None, **filters)
                with self.subTest(filters=filters), \
                        mock.patch.dict("sys.modules", {"pyarrow": pa, "pyarrow.parquet": pq}):
                    quality.cmd_select(a)
                    chosen = [json.loads(line)["doc_id"] for line in Path(a.out).read_text().splitlines()]
                    self.assertEqual(chosen, expected)

    def test_preflight_and_locked_recheck_preserve_partial_jobs_and_hash_bound_audit(self):
        with tempfile.TemporaryDirectory() as folder:
            share = Path(folder)
            root = share / "qwen/qwen-test"
            unit = root / "units" / DOC
            unit.mkdir(parents=True)
            raw = json.dumps({"id": "a" * 64, "doc_id": DOC, "prompt_version": 1}).encode()
            (unit / "qwen.json").write_bytes(raw)
            submitted = root / "units" / "sn2_1900-01-02_ed-1_seq-3"
            submitted.mkdir()
            job = {"id": "b" * 64, "doc_id": submitted.name, "prompt_version": 1}
            old_raw = json.dumps(job).encode()
            (submitted / "qwen.json").write_bytes(old_raw)
            (submitted / "submitted").write_text("already published\n")
            old_audit = json.dumps({job["id"]: {"job_sha256": hashlib.sha256(old_raw).hexdigest(),
                                                "workunit_id": 42}}).encode()
            (root / "audit.json").write_bytes(old_audit)
            plan = share / "plan.json"
            plan.write_text(json.dumps({"engine": {"image": "image", "llama": "llama",
                                                  "weights": "weights"}}))
            argv = ["qwen_submit.py", "--share", str(share), "--project", str(share),
                    "--campaign", "qwen-test", "--engine-plan", str(plan), "--models", str(share),
                    "--max-pages", "1", "--max-ready", "200"]
            state = {"ready": 5000, "fresh_pairs": 99, "unresolved_native": 100,
                     "free_bytes": 100 * 1024**3, "app_versions": [], "min_version": 0}
            output = io.StringIO()
            with mock.patch.object(submit.subprocess, "run") as run, \
                    mock.patch.object(submit, "inventory", return_value=state), \
                    mock.patch.object(sys, "argv", [*argv, "--preflight"]), \
                    contextlib.redirect_stdout(output):
                submit.main()
            run.assert_not_called()
            decision = json.loads(output.getvalue())
            self.assertEqual(decision["status"], "admitted")
            self.assertEqual(decision["pending_staged_units"], 1)
            self.assertEqual(decision["audit_sha256"], hashlib.sha256(old_audit).hexdigest())

            for preflight in (False, True):
                output = io.StringIO()
                with mock.patch.object(submit.subprocess, "run") as run, \
                        mock.patch.object(submit, "inventory", return_value={**state, "fresh_pairs": 100}), \
                        mock.patch.object(sys, "argv", [*argv, *(["--preflight"] if preflight else [])]), \
                        contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as caught:
                    submit.main()
                self.assertEqual(caught.exception.code, 75)
                self.assertEqual(json.loads(output.getvalue())["reason"], "fresh_original_watermark")
                run.assert_not_called()
                self.assertEqual((root / "audit.json").read_bytes(), old_audit)
                self.assertEqual((unit / "qwen.json").read_bytes(), raw)
                self.assertFalse((unit / "submitted").exists())

            (unit / "submitting").write_text("uncertain\n")
            with mock.patch.object(submit, "inventory", return_value=state), \
                    mock.patch.object(sys, "argv", [*argv, "--preflight"]), \
                    self.assertRaisesRegex(RuntimeError, "Uncertain Qwen"):
                submit.main()
            (unit / "submitting").unlink()
            (submitted / "qwen.json").write_bytes(old_raw + b"\n")
            with mock.patch.object(submit, "inventory", return_value=state), \
                    mock.patch.object(sys, "argv", [*argv, "--preflight"]), \
                    self.assertRaisesRegex(RuntimeError, "Previously audited"):
                submit.main()
            (submitted / "qwen.json").write_text(json.dumps({**job, "id": "c" * 64}))
            for preflight in (False, True):
                with mock.patch.object(submit.subprocess, "run") as run, \
                        mock.patch.object(submit, "inventory", return_value={**state, "fresh_pairs": 100}), \
                        mock.patch.object(sys, "argv", [*argv, *(["--preflight"] if preflight else [])]), \
                        self.assertRaisesRegex(RuntimeError, "missing or identity changed"):
                    submit.main()
                run.assert_not_called()
                self.assertEqual((root / "audit.json").read_bytes(), old_audit)
            (submitted / "qwen.json").write_bytes(old_raw)
            sample = share / "sample.jsonl"
            sample.write_text(json.dumps({"doc_id": DOC}) + "\n")
            published = []

            def execute(args, **kwargs):
                if args[1:3] == ["qwen", "submit"] and not (unit / "submitted").exists():
                    published.append("a" * 64)
                    (unit / "submitted").write_text("new workunit\n")

            response = json.dumps({"a" * 64: {
                "job_sha256": hashlib.sha256(raw).hexdigest(), "workunit_id": 43}})
            for _ in range(2):
                with mock.patch.object(submit, "inventory", return_value=state), \
                        mock.patch.object(sys, "argv", [*argv, "--sample", str(sample)]), \
                        mock.patch.object(submit.subprocess, "run", side_effect=execute), \
                        mock.patch.object(submit.subprocess, "check_output", return_value=response):
                    submit.main()
            self.assertEqual(published, ["a" * 64])
            self.assertEqual(json.loads((root / "audit.json").read_bytes())[job["id"]],
                             json.loads(old_audit)[job["id"]])


class ArchiveHostUserTest(unittest.TestCase):
    def test_server_calls_stay_root_and_archive_calls_use_the_alias_user(self):
        with mock.patch.object(driver, "command", return_value=b"ok") as run:
            driver.remote("server", ["true"])
            driver.remote("usnm-qwen-archive", ["true"], b"", user=None)
        self.assertEqual(run.call_args_list[0].args[0][-2], "root@server")
        self.assertEqual(run.call_args_list[1].args[0][-2], "usnm-qwen-archive")

    def test_every_archive_host_call_leaves_the_user_to_the_alias(self):
        for module, host in ((driver, "a.archive_host"), (source, "args.archive_host")):
            text = inspect.getsource(module)
            calls = [m.start() for m in re.finditer(r"remote\(\s*" + re.escape(host) + ",", text)]
            self.assertTrue(calls)
            for start in calls:
                depth, i = 0, text.index("(", start)
                while True:
                    depth += {"(": 1, ")": -1}.get(text[i], 0)
                    if depth == 0:
                        break
                    i += 1
                self.assertIn("user=None", text[start:i])


if __name__ == "__main__":
    unittest.main()


class XiaomiCampaignTest(unittest.TestCase):
    """A listed Xiaomi-OCR-0 campaign (#1867): its own pages, English only at version 5."""

    def main(self, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            pages = Path(tmp) / "pages.txt"
            pages.write_text(DOC + "\n")
            argv = ["qwen_feed.py", "--campaign", "x08-eng", "--state", tmp, "--server-host", "s",
                    "--archive-host", "a", "--scan-server", "http://scan"]
            argv += [str(pages) if arg == "PAGES" else arg for arg in extra]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(driver, "tick") as tick, \
                    mock.patch.dict(os.environ, {"CTID": "901"}), contextlib.redirect_stderr(io.StringIO()):
                try:
                    driver.main()
                except SystemExit:
                    return None
            return tick.call_args.args[0]

    def test_english_is_listed_and_read_at_version_5_only(self):
        a = self.main("--pages", "PAGES", "--language", "eng", "--prompt-version", "5")
        self.assertEqual((a.language, a.prompt_version), ("eng", 5))
        self.assertIsNone(self.main("--pages", "PAGES", "--language", "eng", "--prompt-version", "3"))
        self.assertIsNone(self.main("--pages", "PAGES"))
        self.assertIsNone(self.main("--language", "fre"))
        a = self.main()
        self.assertEqual((a.pages, a.language, a.prompt_version), (None, None, 1))

    def test_listed_pages_keep_only_the_campaigns_own(self):
        rows = [{"doc_id": DOC}, {"doc_id": "sn1_1900-01-02_ed-1_seq-4"}]
        index = b"".join(json.dumps(r).encode() + b"\n" for r in rows)
        with tempfile.TemporaryDirectory() as tmp:
            listed = Path(tmp) / "pages.txt"
            listed.write_text(DOC + "\n")
            self.assertEqual(driver.listed_pages(index, listed), json.dumps(rows[0]).encode() + b"\n")

    def test_a_transaction_recipe_takes_version_5_and_nothing_past_it(self):
        self.assertEqual(submit.route(5), ("native-xiaomi", 108))
        self.assertEqual([submit.route(v) for v in (1, 2, 3, 4)], [("native-8b", 8)] * 4)
        # A full-resolution 8B root goes as batch 9, which the 6 GB class never takes (#2168);
        # Xiaomi's route doesn't depend on it.
        self.assertEqual([submit.route(v, "full") for v in (1, 2, 3, 4)], [("native-8b-full", 9)] * 4)
        self.assertEqual(submit.route(5, "full"), ("native-xiaomi", 108))
        self.assertIn(9, submit.NATIVE_BATCHES)
        # The batch-9 record: written once, refused for a root that already sent units to batch 8.
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "fresh"
            (root / "units").mkdir(parents=True)
            submit.claim_submit_batch(root, 8)
            self.assertFalse((root / submit.SUBMIT_BATCH_FILE).exists())
            submit.claim_submit_batch(root, 9)
            submit.claim_submit_batch(root, 9)
            self.assertEqual((root / submit.SUBMIT_BATCH_FILE).read_text(), "9\n")
            old = Path(folder) / "old"
            (old / "units/u1").mkdir(parents=True)
            (old / "units/u1/submitted").touch()
            with self.assertRaisesRegex(RuntimeError, "already went to batch 8"):
                submit.claim_submit_batch(old, 9)
        source = inspect.getsource(shipment.validate)
        self.assertIn('recipe["prompt_version"] not in (1, 2, 3, 4, 5)', source)
