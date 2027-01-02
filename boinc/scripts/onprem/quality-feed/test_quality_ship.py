"""Exercise the shipper's Qwen admission forwarding without network or live state."""
import json
import os
import re
import tempfile
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest

HERE = Path(__file__).resolve().parent


class ShipperTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="ship-test-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                    "SHIP_TEST_ROOT": str(self.root),
                    "SERVER_HOST": "env.example.invalid", "SERVER_CT": "903"}
        self.stub("curl", """#!/bin/sh
cat <<EOF
<server_status><database_file_states>
<results_ready_to_send>${SHIP_TEST_READY:-0}</results_ready_to_send>
<tasks_by_app><app><name>usnm_quality</name><unsent>${SHIP_TEST_QUALITY_READY:-0}</unsent></app>
<app><name>usnm_qwen</name><unsent>${SHIP_TEST_READY:-0}</unsent></app>
</tasks_by_app></database_file_states></server_status>
EOF
""")
        self.stub("tar", "#!/bin/sh\nexit 0\n")
        self.stub("mktemp", "#!/bin/sh\necho \"$SHIP_TEST_ROOT/step.err\"\n")
        self.stub("ssh", """#!/usr/bin/env python3
import json, os, shlex, subprocess, sys, time
from pathlib import Path
root = Path(os.environ["SHIP_TEST_ROOT"])
args = sys.argv[1:]
remote = next(i for i, arg in enumerate(args) if arg.startswith("root@")) + 1
# OpenSSH joins remote arguments before invoking a shell: do not accidentally
# validate a local argv list that production will never receive.
# The server's shell is bash, which also reads the $'...' that printf %q writes for a newline.
args = args[:remote] + subprocess.run(
    ["bash", "-c", "printf '%s\\\\0' " + " ".join(args[remote:])],
    capture_output=True, text=True, check=True).stdout.split("\\0")[:-1]
with (root / "calls.jsonl").open("a") as f:
    f.write(json.dumps(args) + "\\n")
if "--max-units" in args:
    if any("--files-only" in arg for arg in args):
        counter, codes = root / "copies", os.environ.get("SHIP_TEST_COPY_EXIT", "0")
    else:
        counter, codes = root / "submits", os.environ.get("SHIP_TEST_SUBMIT_EXIT", "0")
    # One exit status a call, and the last for every call after them.
    codes = codes.split(",")
    with counter.open("a") as f:
        f.write(".")
    # A chunk with a damaged unit that staging it repairs: a call that names it, or names no chunk
    # and so takes the whole campaign, fails until then.
    damaged = os.environ.get("SHIP_TEST_DAMAGED_CHUNK")
    if damaged and not (root / "repaired").exists() and (
            any(f"/{damaged}/" in arg for arg in args) or not any("/incoming/" in arg for arg in args)):
        sys.exit(1)
    call = counter.stat().st_size
    if counter.name == "copies":
        # Jobs left of every chunk the call names; SHIP_TEST_SHARED_UNITS of them hold pages of two.
        units = os.environ.get("SHIP_TEST_UNITS", "1")
        named = sum("/incoming/" in arg for arg in args)
        shared = int(os.environ.get("SHIP_TEST_SHARED_UNITS", "0")) * (named - 1)
        print(int(units) * named - shared if units.isdigit() else units)
    sys.exit(int(codes[min(call, len(codes)) - 1]))
locked = os.environ.get("SHIP_TEST_LOCKED_STEP")
only = os.environ.get("SHIP_TEST_LOCKED_CHUNK", "")
if locked and locked in args and any(only in arg for arg in args):
    print(os.environ.get("SHIP_TEST_LOCKED_MESSAGE",
                         "error: another bridge step is running on this host"), file=sys.stderr)
    sys.exit(1)
if "quality-stage" in args and not os.environ.get("SHIP_TEST_UNREPAIRABLE") and any(
        f"/{os.environ.get('SHIP_TEST_DAMAGED_CHUNK')}/" in arg for arg in args):
    (root / "repaired").touch()
if "df" in args:
    print("Avail\\n100")
    if "/srv/usnm-boinc/project/quality" in args:
        print(os.environ.get("SHIP_TEST_BULK_FREE", "100"))
    if "/srv/usnm-boinc/project/usnmocr/download" in args:
        print(os.environ.get("SHIP_TEST_BULK_FREE", "100"))
elif any("/pages/*/held" in arg for arg in args):
    sys.exit(int(os.environ.get("SHIP_TEST_HELD_EXIT", "1")))
elif "lvs" in args:
    # One size for each read in turn, the last one from then on.
    sizes = os.environ.get("SHIP_TEST_POOL_FREE_BYTES", str(100 * 1024**3)).split(",")
    reads = sum("lvs" in json.loads(line) for line in (root / "calls.jsonl").read_text().splitlines())
    time.sleep(float(os.environ.get("SHIP_TEST_POOL_SECONDS", "0")))
    if sizes[min(reads, len(sizes)) - 1] == "unreadable":
        sys.exit(5)
    print(json.dumps({"report": [{"lv": [{"lv_size": sizes[min(reads, len(sizes)) - 1], "data_percent": "0"}]}]}))
elif "/project/ops/qwen-feed/qwen_submit.py" in args:
    preflight = "--preflight" in args
    prepare = "--phase" in args and args[args.index("--phase") + 1] == "prepare"
    verify = "--phase" in args and args[args.index("--phase") + 1] == "verify"
    phase = "preflight" if preflight else "prepared" if prepare else "verified" if verify else "locked_recheck"
    code = int(os.environ.get("SHIP_TEST_PREFLIGHT_EXIT" if preflight else
                              "SHIP_TEST_PREPARE_EXIT" if prepare else
                              "SHIP_TEST_VERIFY_EXIT" if verify else "SHIP_TEST_PUBLISH_EXIT", "0"))
    if prepare and "-i" in args:
        hold = os.read(0, 5)
        (root / "hold").write_bytes(hold)
        if os.environ.get("SHIP_TEST_PREPARE_WAITS"):
            while os.read(0, 4096):
                pass
            (root / "client-gone").touch()
            sys.exit(1)
    if verify:
        if args[args.index("--campaign") + 1] == os.environ.get("SHIP_TEST_VERIFY_FAIL_ROOT"):
            sys.exit(int(os.environ.get("SHIP_TEST_VERIFY_FAIL_EXIT", "3")))
        if code == 0:
            print(json.dumps({"phase": phase, "unsent_units": int(os.environ.get("SHIP_TEST_UNSENT", "0")),
                              "verified_total": 1}))
        sys.exit(code)
    print(json.dumps({"phase": phase, "status": "deferred" if code == 75 else "admitted",
                      "reason": "fresh_original_watermark" if code == 75 else None}))
    sys.exit(code)
elif "python3" in args and "-" in args:
    sys.stdin.read()
    if "--after-submit" in args:
        # c00001 waits until so many submissions were made.
        if "c00001" in args and (root / "submits").stat().st_size < int(os.environ.get("SHIP_TEST_FREE_AFTER", "0")):
            sys.exit(3)
        print("freed 0 bytes")
    else:
        campaign = args[args.index("--campaign") + 1]
        chunk = args[args.index("--chunk") + 1]
        if os.environ.get("SHIP_TEST_RECEIVE_FAIL") == chunk:
            sys.exit(1)
        print(f"/project/quality/{campaign}/incoming/{chunk}/sample.jsonl\\trus\\t1")
""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text(body)
        path.chmod(0o755)

    def run_ship(self, extra, native=True, langs="rus\n"):
        chunk = self.root / "outbox/test/c00001"
        chunk.mkdir(parents=True, exist_ok=True)
        (chunk / "READY").write_text("1\n")
        (chunk / "langs.txt").write_text(langs)
        return subprocess.run(
            ["bash", str(HERE / "quality-ship.sh"), "--campaign", "test",
             "--engine-image", "sha256:" + "a" * 64, "--outbox", str(self.root / "outbox"),
             *(["--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models"]
               if native else []),
             *extra], env=self.env, capture_output=True, text=True, timeout=30)

    def test_qwen_watermark_default_and_override_reach_submit(self):
        for extra, expected in (([], "1000"), (["--qwen-max-ready", "20000"], "20000")):
            with self.subTest(expected=expected):
                result = self.run_ship(extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                submit = self.native_calls()[-1]
                self.assertEqual(submit[submit.index("--max-ready") + 1], expected)
                self.assertEqual(submit[submit.index("--max-pages") + 1], "1")
                script = submit[submit.index("-c") + 1]
                probe = subprocess.run(
                    ["bash", "-c", script, "sh", "printf", "locked argv survives"],
                    capture_output=True, text=True, timeout=5)
                self.assertEqual(probe.returncode, 0, probe.stderr)
                self.assertEqual(probe.stdout, "locked argv survives")

    def wait_for(self, name):
        deadline = time.monotonic() + 20
        while not (self.root / name).exists():
            self.assertLess(time.monotonic(), deadline, f"no {name}")
            time.sleep(0.02)

    def test_a_preparation_sees_its_stdin_close_only_when_the_shipper_dies(self):
        chunk = self.root / "outbox/test/c00001"
        chunk.mkdir(parents=True)
        (chunk / "READY").write_text("1\n")
        (chunk / "langs.txt").write_text("rus\n")
        shipper = subprocess.Popen(
            ["bash", str(HERE / "quality-ship.sh"), "--campaign", "test",
             "--engine-image", "sha256:" + "a" * 64, "--outbox", str(self.root / "outbox"),
             "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models"],
            env={**self.env, "SHIP_TEST_PREPARE_WAITS": "1", "HOLD": "7"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(shipper.wait)
        self.addCleanup(shipper.kill)
        self.wait_for("hold")
        time.sleep(0.3)
        self.assertFalse((self.root / "client-gone").exists())
        shipper.kill()
        self.wait_for("client-gone")
        self.assertEqual((self.root / "hold").read_bytes(), b"hold\n")
        self.assertTrue((chunk / "READY").exists())

    def ssh_targets(self):
        """The ssh destination and the pct exec container id of every recorded remote call."""
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        return {(next(a for a in c if a.startswith("root@")), c[c.index("exec") + 1]
                 if "exec" in c else None) for c in calls}

    def test_the_server_host_and_container_come_from_the_environment(self):
        self.run_ship([])
        targets = self.ssh_targets()
        self.assertEqual({host for host, _ in targets}, {"root@env.example.invalid"})
        self.assertIn("903", {ct for _, ct in targets})

    def test_server_flags_win_over_the_environment(self):
        self.run_ship(["--server-host", "flag.example.invalid", "--server-ct", "904"])
        targets = self.ssh_targets()
        self.assertEqual({host for host, _ in targets}, {"root@flag.example.invalid"})
        self.assertIn("904", {ct for _, ct in targets})
        self.assertNotIn("903", {ct for _, ct in targets})

    def test_without_a_server_host_or_container_it_says_so_and_does_nothing(self):
        for name, flag, other in (("SERVER_HOST", "--server-host", ["--server-ct", "904"]),
                                  ("SERVER_CT", "--server-ct", ["--server-host", "flag.example.invalid"])):
            with self.subTest(missing=name):
                self.env.pop("SERVER_HOST", None)
                self.env.pop("SERVER_CT", None)
                result = self.run_ship(other)
                self.assertEqual(result.returncode, 1)
                self.assertIn("error:", result.stderr)
                self.assertIn(name, result.stderr)
                self.assertIn(flag, result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())
                self.assertTrue((self.root / "outbox/test/c00001/READY").exists())

    def test_legacy_shipper_cannot_bypass_a_frozen_subset_parent(self):
        journal = self.root / "outbox/.qwen-transactions/test/c00001"
        journal.mkdir(parents=True)
        (journal / "parent.json").write_text("{}")
        result = self.run_ship([], native=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("resume with --qwen-subsets", result.stderr)
        self.assertFalse((self.root / "calls.jsonl").exists())
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())

    GUARDED = ["--prompt-version", "3", "--qwen-root", "guard-v3", "--qwen-yiddish-root", "guard-v4"]

    def submit_calls(self):
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        return [c for c in calls if "/project/ops/qwen-feed/qwen_submit.py" in c]

    def native_calls(self):
        """The calls that admit pages: all but --phase verify."""
        return [c for c in self.submit_calls() if "verify" not in c]

    def phases(self):
        return ["preflight" if "--preflight" in c else c[c.index("--phase") + 1] for c in self.submit_calls()]

    def test_by_default_chunks_keep_their_campaign_and_request_version_1(self):
        result = self.run_ship([])
        self.assertEqual(result.returncode, 0, result.stderr)
        for call in self.native_calls():
            self.assertEqual(call[call.index("--campaign") + 1], "test")
            self.assertEqual(call[call.index("--prompt-version") + 1], "1")

    def test_a_chunk_goes_to_the_root_and_version_of_its_language(self):
        for langs, root, version in (("srp\n", "guard-v3", "3"), ("srp\nspa\n", "guard-v3", "3"),
                                     ("yid\n", "guard-v4", "4")):
            with self.subTest(langs=langs):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship(self.GUARDED, langs=langs)
                self.assertEqual(result.returncode, 0, result.stderr)
                native = self.native_calls()
                self.assertEqual(len(native), 3)
                for call in self.submit_calls():
                    self.assertEqual(call[call.index("--campaign") + 1], root)
                    self.assertEqual(call[call.index("--prompt-version") + 1], version)
                text = (self.root / "calls.jsonl").read_text()
                self.assertIn(f"QUALITY_CAMPAIGN={root}", text)
                self.assertIn(f"QUALITY_GROUP={root}", text)
                self.assertIn(f"/project/quality/{root}", text)
                self.assertNotIn("QUALITY_CAMPAIGN=test", text)
                # The chunk leaves the outbox it came from.
                self.assertFalse((self.root / "outbox/test/c00001").exists())

    def test_yiddish_never_ships_at_request_version_3(self):
        for extra, langs in ((["--prompt-version", "3", "--qwen-root", "guard-v3"], "yid\n"),
                             (self.GUARDED, "srp\nyid\n"), (self.GUARDED, "")):
            with self.subTest(langs=langs):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship(extra, langs=langs)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("READY retained", result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())
                self.assertTrue((self.root / "outbox/test/c00001/READY").exists())

    def test_request_versions_and_roots_are_native_only_and_checked(self):
        for extra, native in ((["--prompt-version", "3"], False), (["--qwen-root", "x"], False),
                              (["--prompt-version", "6"], True), (["--qwen-root", "Bad_Name"], True),
                              (["--prompt-version", "3", "--qwen-allow-english"], True),
                              (["--qwen-submit-binary", "usnm-boinc"], False),
                              (["--qwen-submit-binary", "-x"], True), (["--qwen-submit-binary", "a b"], True),
                              (["--qwen-stage-binary", "/usr/local/bin/usnm-boinc"], False),
                              (["--qwen-stage-binary", "-x"], True), (["--qwen-stage-binary", "a b"], True),
                              (["--qwen-crop-rule", "block-share-60"], False),
                              (["--qwen-crop-rule", "wide"], True),
                              (["--qwen-crop-res", "full"], False),
                              (["--qwen-crop-res", "quarter"], True),
                              (["--qwen-reread-half"], True),
                              (["--qwen-reread-half", "--qwen-crop-res", "half"], True)):
            with self.subTest(extra=extra):
                result = self.run_ship(extra, native=native)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())

    def test_a_submit_binary_reaches_only_the_native_submit(self):
        # #1449: once the image submits every request version, the service names it by config.
        for extra, expected in (([], None), (["--qwen-submit-binary", "usnm-boinc"], "usnm-boinc"),
                                (["--qwen-submit-binary", "/project/ops/x/usnm-boinc"], "/project/ops/x/usnm-boinc")):
            with self.subTest(extra=extra):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship([*self.GUARDED, *extra], langs="srp\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                preflight, prepare, publish = self.native_calls()
                self.assertIn("--preflight", preflight)
                self.assertNotIn("--submit-binary", preflight)
                self.assertNotIn("--submit-binary", prepare)
                self.assertEqual(publish[publish.index("--submit-binary") + 1] if expected else None, expected)
                self.assertEqual(publish.count("--submit-binary"), 1 if expected else 0)

    def test_a_stage_binary_reaches_every_native_call(self):
        # Unset, no call names one, so qwen_submit.py keeps its sibling usnm-boinc-stage. Set (a
        # Xiaomi-OCR-0 campaign needs a weights.lock with the Xiaomi files), preflight, prepare
        # (staging and --models-only) and publish all use it.
        for extra, expected in (([], None), (["--qwen-stage-binary", "/usr/local/bin/usnm-boinc"],
                                              "/usr/local/bin/usnm-boinc")):
            with self.subTest(extra=extra):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship([*self.GUARDED, *extra], langs="srp\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.native_calls()
                self.assertEqual(len(calls), 3)
                for call in calls:
                    self.assertEqual(call.count("--stage-binary"), 1 if expected else 0)
                    if expected:
                        self.assertEqual(call[call.index("--stage-binary") + 1], expected)

    def test_crop_rule_and_resolution_reach_every_native_call(self):
        # Unset, no call names either, so a stage binary from before them keeps working and the
        # root stays a fixed-600, half-resolution root. Set, every qwen_submit.py call gets them.
        for extra, rule, res in (([], None, None),
                                 (["--qwen-crop-rule", "block-share-60", "--qwen-crop-res", "full"],
                                  "block-share-60", "full"),
                                 (["--qwen-crop-res", "half"], None, "half")):
            with self.subTest(extra=extra):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship([*self.GUARDED, *extra], langs="srp\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.native_calls()
                self.assertEqual(len(calls), 3)
                for call in calls:
                    for flag, value in (("--crop-rule", rule), ("--crop-res", res)):
                        self.assertEqual(call.count(flag), 1 if value else 0)
                        if value:
                            self.assertEqual(call[call.index(flag) + 1], value)

    def test_a_reread_reaches_every_native_call_with_full_resolution(self):
        result = self.run_ship([*self.GUARDED, "--qwen-crop-res", "full", "--qwen-reread-half"], langs="srp\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.native_calls()
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assertEqual(call.count("--reread-half"), 1)
            self.assertEqual(call[call.index("--crop-res") + 1], "full")

    def test_a_bundle_size_reaches_both_native_calls_for_the_main_root_only(self):
        # #1435: unset, neither call names a bundle size, so qwen_submit.py stages one page a unit.
        for extra, langs, expected in (([], "srp\n", None), (["--qwen-bundle-size", "8"], "srp\n", "8"),
                                       (["--qwen-bundle-size", "32"], "srp\nspa\n", "32"),
                                       (["--qwen-bundle-size", "8"], "yid\n", None)):
            with self.subTest(extra=extra, langs=langs):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship([*self.GUARDED, *extra], langs=langs)
                self.assertEqual(result.returncode, 0, result.stderr)
                native = self.native_calls()
                self.assertEqual(len(native), 3)
                for call in native:
                    self.assertEqual(call.count("--bundle-size"), 1 if expected else 0)
                    if expected:
                        self.assertEqual(call[call.index("--bundle-size") + 1], expected)
                        self.assertEqual(call[call.index("--campaign") + 1], "guard-v3")

    def test_xiaomi_version_5_and_its_english_flag_reach_every_native_call(self):
        # #1867: a listed Xiaomi-OCR-0 root at request version 5, English allowed only there.
        for extra, english in (([], False), (["--qwen-allow-english"], True)):
            with self.subTest(extra=extra):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship(["--prompt-version", "5", "--qwen-root", "x08-eng",
                                        "--qwen-bundle-size", "32", *extra], langs="eng\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                native = self.native_calls()
                self.assertEqual(len(native), 3)
                for call in native:
                    self.assertEqual(call[call.index("--prompt-version") + 1], "5")
                    self.assertEqual(call[call.index("--campaign") + 1], "x08-eng")
                    self.assertEqual("--allow-english" in call, english)
        # A Yiddish chunk rerouted to its version-4 root never carries the English flag.
        (self.root / "calls.jsonl").unlink(missing_ok=True)
        result = self.run_ship(["--prompt-version", "5", "--qwen-root", "x08-eng", "--qwen-yiddish-root",
                                "guard-v4", "--qwen-allow-english"], langs="yid\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        for call in self.native_calls():
            self.assertEqual(call[call.index("--prompt-version") + 1], "4")
            self.assertEqual(call[call.index("--campaign") + 1], "guard-v4")
            self.assertNotIn("--allow-english", call)

    def test_only_the_publication_is_told_that_the_range_is_opened_later(self):
        for extra in ([], ["--qwen-before-opening"]):
            with self.subTest(extra=extra):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship(["--prompt-version", "5", "--qwen-root", "x08-eng", *extra], langs="ger\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                told = [call for call in self.native_calls() if "--before-opening" in call]
                self.assertEqual(len(told), len(extra))
                for call in told:
                    self.assertEqual(call[call.index("--phase") + 1], "publish")

    def test_a_bundle_size_is_native_only_and_bounded(self):
        for extra, native in ((["--qwen-bundle-size", "8"], False), (["--qwen-bundle-size", "1"], True),
                              (["--qwen-bundle-size", "33"], True), (["--qwen-bundle-size", "08"], True)):
            with self.subTest(extra=extra, native=native):
                result = self.run_ship(extra, native=native)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("--qwen-bundle-size", result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())

    def test_page_records_reach_the_bundled_publication_only(self):
        # #1435: the preflight never stages, so only the staging and publishing calls name the records.
        pages = "/project/usnmocr/qwen/pages"
        for extra, langs, expected in ((["--qwen-bundle-size", "32", "--qwen-page-records", pages], "srp\n", pages),
                                       (["--qwen-bundle-size", "32", "--qwen-page-records", pages], "yid\n", None),
                                       (["--qwen-bundle-size", "32"], "srp\n", None)):
            with self.subTest(extra=extra, langs=langs):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship([*self.GUARDED, *extra], langs=langs)
                self.assertEqual(result.returncode, 0, result.stderr)
                preflight, prepare, publish = self.native_calls()
                self.assertNotIn("--page-records", preflight)
                for call in (prepare, publish):
                    self.assertEqual(call[call.index("--page-records") + 1] if expected else None, expected)
        for extra in (["--qwen-page-records", pages], ["--qwen-bundle-size", "8", "--qwen-page-records", "pages"]):
            with self.subTest(extra=extra):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship([*self.GUARDED, *extra])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("--qwen-page-records", result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())

    def test_held_pages_are_published_on_a_run_with_no_chunk(self):
        # #1435: with bundles and nothing READY, held pages whose hold ran out still go out.
        def ship(extra, held):
            (self.root / "calls.jsonl").unlink(missing_ok=True)
            (self.root / "outbox/test").mkdir(parents=True, exist_ok=True)
            env = dict(self.env, SHIP_TEST_HELD_EXIT="0" if held else "1")
            result = subprocess.run(
                ["bash", str(HERE / "quality-ship.sh"), "--campaign", "test",
                 "--engine-image", "sha256:" + "a" * 64, "--outbox", str(self.root / "outbox"),
                 "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models",
                 *self.GUARDED, *extra], env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            path = self.root / "calls.jsonl"
            return self.native_calls() if path.exists() else []
        drain = ship(["--qwen-bundle-size", "32", "--qwen-page-records", "/project/usnmocr/qwen/pages"], True)
        self.assertEqual(len(drain), 2)
        self.assertEqual([c[c.index("--phase") + 1] for c in drain], ["prepare", "publish"])
        self.assertEqual(["-i" in c for c in drain], [True, False])
        self.assertNotIn("/run/usnm-boinc-step.lock", drain[0])
        self.assertIn("/run/usnm-boinc-step.lock", drain[1])
        for call in drain:
            self.assertIn("--held-only", call)
            self.assertEqual(call[call.index("--campaign") + 1], "guard-v3")
            self.assertEqual(call[call.index("--bundle-size") + 1], "32")
            self.assertIn("--page-records", call)
        for call in drain:
            self.assertNotIn("--stage-binary", call)
        # A stage binary reaches both held-page calls too.
        staged = ship(["--qwen-bundle-size", "32", "--qwen-page-records", "/project/usnmocr/qwen/pages",
                       "--qwen-stage-binary", "/usr/local/bin/usnm-boinc"], True)
        self.assertEqual([c[c.index("--stage-binary") + 1] for c in staged], ["/usr/local/bin/usnm-boinc"] * 2)
        # Nothing held, or no bundles: no call.
        self.assertEqual(ship(["--qwen-bundle-size", "32"], False), [])
        self.assertEqual(ship([], True), [])
        # Never on a dry run.
        self.assertEqual(ship(["--qwen-bundle-size", "32", "--what-if"], True), [])

    def test_stage_and_submit_do_not_wait_for_the_step_window(self):
        # The stage has its own lock on the host, and only native publication reads the clock.
        self.stub("date", "#!/bin/bash\nexit 9\n")
        self.stub("sleep", "#!/bin/bash\necho \"$@\" >> " + str(self.root / "slept") + "\n")
        result = self.run_ship(["--step-window-minutes", "15"], native=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("waiting for the next step window", result.stderr)
        self.assertFalse((self.root / "slept").exists())
        self.assertIn("shipped 1 chunk(s)", result.stderr)

    def test_a_stage_that_stays_locked_defers_and_retains_ready(self):
        # Another stage holds the stage lock: 60 tries 30 s apart, then exit 75, no acknowledgement.
        self.env["SHIP_TEST_LOCKED_STEP"] = "quality-stage"
        self.stub("sleep", "#!/bin/bash\necho \"$@\" >> " + str(self.root / "slept") + "\n")
        result = self.run_ship(["--step-window-minutes", "15"], native=False)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("quality-stage: the lock stayed held for 30 minutes; READY retained", result.stderr)
        self.assertEqual(len((self.root / "slept").read_text().split()), 60)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertFalse(any("--after-submit" in c for c in calls))

    def run_chunks(self, names, extra=()):
        for name in names:
            chunk = self.root / "outbox/test" / name
            chunk.mkdir(parents=True, exist_ok=True)
            (chunk / "READY").write_text("1\n")
            (chunk / "langs.txt").write_text("eng\n")
        return subprocess.run(
            ["bash", str(HERE / "quality-ship.sh"), "--campaign", "test",
             "--engine-image", "sha256:" + "a" * 64, "--outbox", str(self.root / "outbox"), *extra],
            env=self.env, capture_output=True, text=True, timeout=30)

    def steps(self):
        """What each remote call did, in order: receive, stage, copy, submit or free, with its chunk."""
        out = []
        for c in (json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()):
            if "--after-submit" in c:
                out.append(("free", c[c.index("--chunk") + 1]))
            elif "python3" in c and "--chunk" in c:
                out.append(("receive", c[c.index("--chunk") + 1]))
            elif "quality-stage" in c:
                sample = next(v for v in c if v.startswith("QUALITY_SAMPLE="))
                out.append(("stage", sample.split("/")[-2]))
            elif "--max-units" in c:
                out.append(("copy" if any("--files-only" in arg for arg in c) else "submit", None))
        return out

    def test_the_next_chunk_is_received_while_this_one_stages_and_before_it_submits(self):
        result = self.run_chunks(["c00001", "c00002", "c00003"], ["--max-chunks", "3"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("shipped 3 chunk(s)", result.stderr)
        steps = self.steps()
        # Each chunk is received exactly once, before its stage, and the receive ahead is done
        # before the current chunk's submit takes the step lock.
        for n in ("c00001", "c00002", "c00003"):
            self.assertEqual(steps.count(("receive", n)), 1, steps)
            self.assertLess(steps.index(("receive", n)), steps.index(("stage", n)))
        submits = [i for i, s in enumerate(steps) if s[0] == "submit"]
        self.assertEqual(len(submits), 3)
        self.assertLess(steps.index(("receive", "c00002")), submits[0])
        self.assertLess(steps.index(("receive", "c00003")), submits[1])
        self.assertLess(submits[0], steps.index(("free", "c00001")))
        self.assertEqual(list((self.root / "outbox/test").glob("c*")), [])
        self.assertEqual(list((self.root / "outbox").glob(".receive-*")), [])

    def test_max_chunks_bounds_the_receive_ahead(self):
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "1"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(("receive", "c00002"), self.steps())
        self.assertTrue((self.root / "outbox/test/c00002/READY").exists())

    def test_a_failed_receive_ahead_is_received_again_in_its_turn(self):
        self.env["SHIP_TEST_RECEIVE_FAIL"] = "c00002"
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("c00002: receiving ahead failed", result.stderr)
        steps = self.steps()
        self.assertIn(("free", "c00001"), steps)
        self.assertEqual(steps.count(("receive", "c00002")), 2)
        self.assertNotIn(("stage", "c00002"), steps)
        self.assertFalse((self.root / "outbox/test/c00001").exists())
        self.assertTrue((self.root / "outbox/test/c00002/READY").exists())

    def test_a_copy_that_fails_is_not_received(self):
        # An earlier run's copy may still be there, so the check on the server could pass.
        self.stub("tar", "#!/bin/sh\nexit 3\n")
        result = self.run_chunks(["c00001"], [])
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertNotIn(("receive", "c00001"), self.steps())
        self.assertNotIn(("stage", "c00001"), self.steps())
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())

    def test_a_stage_that_fails_waits_for_the_receive_ahead(self):
        self.env["SHIP_TEST_LOCKED_STEP"] = "quality-stage"
        self.env["SHIP_TEST_LOCKED_MESSAGE"] = "error: the step's container ended with status 1"
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(("receive", "c00002"), self.steps())
        self.assertEqual(list((self.root / "outbox").glob(".receive-*")), [])
        for n in ("c00001", "c00002"):
            self.assertTrue((self.root / "outbox/test" / n / "READY").exists())

    def test_native_chunks_are_never_received_ahead(self):
        for name in ("c00001", "c00002"):
            chunk = self.root / "outbox/test" / name
            chunk.mkdir(parents=True, exist_ok=True)
            (chunk / "READY").write_text("1\n")
            (chunk / "langs.txt").write_text("rus\n")
        result = self.run_ship(["--max-chunks", "2"])
        self.assertEqual(result.returncode, 0, result.stderr)
        steps = self.steps()
        self.assertLess(steps.index(("free", "c00001")), steps.index(("receive", "c00002")))

    def test_submit_runs_in_the_server_under_the_step_lock_with_bounded_units(self):
        result = self.run_ship([], native=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        copy, submit = (c for c in calls if "--max-units" in c)
        # The files are checked and copied first, with no lock.
        self.assertNotIn("flock", copy)
        self.assertEqual(copy[copy.index("--root") + 1], "/project/quality/test")
        self.assertEqual(copy[copy.index("--max-units") + 1], "1")
        self.assertEqual(submit[submit.index("-w") + 1], "1800")
        self.assertIn("/run/usnm-boinc-step.lock", submit)
        self.assertEqual(submit[submit.index("--root") + 1], "/project/quality/test")
        self.assertEqual(submit[submit.index("--max-units") + 1], "1")
        self.assertFalse(any("quality-submit" in c for c in calls))
        script = submit[submit.index("-c") + 1]
        self.assertIn('usnm-boinc quality submit "$@"', script)

    def test_submit_that_stays_locked_or_fails_retains_ready(self):
        for code, message in ((75, "READY retained"), (1, "")):
            with self.subTest(code=code):
                self.env["SHIP_TEST_SUBMIT_EXIT"] = str(code)
                result = self.run_ship([], native=False)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
                calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
                self.assertFalse(any("--after-submit" in c for c in calls))

    def server_script(self, call, flags, submit_exit=0):
        """Runs what CALL hands the server container's shell, against a usnm-boinc whose
        `quality submit` has FLAGS; returns the status and the arguments of its submissions."""
        ran = self.root / "ran"
        ran.unlink(missing_ok=True)
        self.stub("usnm-boinc", f"""#!/bin/sh
case " $* " in
  *" --help "*) printf '%s\\n' "Usage: usnm-boinc quality submit" {flags} ;;
  *) echo "$*" >> "{ran}"; exit {submit_exit} ;;
esac
""")
        result = subprocess.run(call[call.index("sh"):], env=self.env, capture_output=True, text=True, timeout=30)
        return result.returncode, ran.read_text().splitlines() if ran.exists() else []

    def test_the_flags_follow_the_server_image_at_each_call(self):
        self.assertEqual(self.run_ship([], native=False).returncode, 0)
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        copy, submit = (c for c in calls if "--max-units" in c)
        where = "--root /project/quality/test --project /project/usnmocr"
        named = " --sample /project/quality/test/incoming/c00001/sample.jsonl"
        new = "--files-only --files-prechecked"
        self.assertEqual(self.server_script(copy, new), (0, [f"quality submit {where} --max-units 1{named} --files-only"]))
        # The count from before the lock doesn't bound the samples' jobs: one may have come since.
        self.assertEqual(self.server_script(submit, new),
                         (0, [f"quality submit {where}{named} --max-units 1000000 --files-prechecked"]))
        # An image from before the flags submits as it always did, and is never asked to copy.
        self.assertEqual(self.server_script(copy, ""), (64, []))
        self.assertEqual(self.server_script(submit, ""), (0, [f"quality submit --max-units 1 {where}"]))
        # Either one's failure reaches the shipper.
        self.assertEqual(self.server_script(copy, new, submit_exit=3)[0], 3)
        self.assertEqual(self.server_script(submit, new, submit_exit=3)[0], 3)

    def test_an_image_without_the_flags_submits_one_chunk_at_a_time(self):
        self.env.update(SHIP_TEST_COPY_EXIT="64", SHIP_TEST_SUBMIT_EXIT="0")
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "2", "--submit-chunks", "2"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.submits(), [("1800", "6"), ("1800", "6")])
        self.assertEqual(self.left(), [])

    def chunks_of(self, kind):
        """The chunks each `copy` or `submit` call names, in order."""
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        return [re.findall(r"/incoming/(c\d{5})/", " ".join(c)) for c in calls
                if "--max-units" in c and ("flock" in c) == (kind == "submit")]

    def test_a_damaged_unit_of_a_later_chunk_waits_for_that_chunk(self):
        # Both chunks were staged by a run whose lock stayed held, then a crash damaged a unit of the
        # second. Its bundles are there before this run stages it.
        self.env["SHIP_TEST_DAMAGED_CHUNK"] = "c00002"
        for codes, submits in (("0", [["c00001"], ["c00002"]]), ("75,0", [["c00001"], ["c00001", "c00002"]])):
            with self.subTest(codes=codes):
                for name in ("calls.jsonl", "submits", "copies", "repaired"):
                    (self.root / name).unlink(missing_ok=True)
                self.env["SHIP_TEST_SUBMIT_EXIT"] = codes
                result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
                self.assertEqual(result.returncode, 0, result.stderr)
                # The second count takes in the first chunk's jobs while that one still waits.
                self.assertEqual(self.chunks_of("copy"), submits)
                self.assertEqual(self.chunks_of("submit"), submits)
                self.assertEqual(self.left(), [])

    def test_a_unit_that_cannot_be_copied_never_holds_back_an_earlier_chunk(self):
        self.env.update(SHIP_TEST_DAMAGED_CHUNK="c00002", SHIP_TEST_UNREPAIRABLE="1",
                        SHIP_TEST_SUBMIT_EXIT="75,0")
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.chunks_of("submit"), [["c00001"], ["c00001"]])
        self.assertEqual([s for s in self.steps() if s[0] == "free"], [("free", "c00001")])
        self.assertEqual(self.left(), ["c00002"])

    def test_a_chunk_that_cannot_be_freed_yet_never_holds_back_the_chunk_it_waits_for(self):
        self.env["SHIP_TEST_FREE_AFTER"] = "2"
        # It doesn't count towards --max-chunks, or a limit of one would never reach the other.
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "1"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.chunks_of("submit"), [["c00001"], ["c00002"]])
        self.assertEqual([s for s in self.steps() if s[0] == "free"],
                         [("free", "c00001"), ("free", "c00001"), ("free", "c00002")])
        self.assertEqual(self.left(), [])
        self.assertIn("shipped 2 chunk(s)", result.stderr)

    def test_a_chunk_still_not_freed_at_the_end_keeps_ready_and_fails_the_run(self):
        self.env["SHIP_TEST_FREE_AFTER"] = "9"
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.left(), ["c00001"])
        self.assertIn("error: c00001: pages in another chunk's bundle", result.stderr)

    def submits(self):
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        return [(c[c.index("-w") + 1], c[c.index("--max-units") + 1]) for c in calls
                if "--max-units" in c and "flock" in c]

    def left(self):
        return sorted(p.parent.name for p in (self.root / "outbox/test").glob("c*/READY"))

    def test_one_hold_submits_the_chunks_staged_while_the_lock_was_held(self):
        self.env["SHIP_TEST_SUBMIT_EXIT"] = "75,75,0"
        result = self.run_chunks(["c00001", "c00002", "c00003", "c00004"],
                                 ["--max-chunks", "4", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("shipped 4 chunk(s)", result.stderr)
        # Two short tries, then the third chunk fills the group; the fourth is a group of its own.
        self.assertEqual(self.submits(), [("60", "1"), ("60", "2"), ("1800", "3"), ("1800", "1")])
        steps = [s for s in self.steps() if s[0] != "receive"]
        self.assertEqual(steps, [
            ("stage", "c00001"), ("copy", None), ("submit", None),
            ("stage", "c00002"), ("copy", None), ("submit", None),
            ("stage", "c00003"), ("copy", None), ("submit", None),
            ("free", "c00001"), ("free", "c00002"), ("free", "c00003"),
            ("stage", "c00004"), ("copy", None), ("submit", None), ("free", "c00004")])
        for n in ("c00001", "c00002", "c00003", "c00004"):
            self.assertEqual(self.steps().count(("receive", n)), 1)
        self.assertEqual(self.left(), [])

    def test_a_free_lock_is_taken_without_waiting_for_a_group(self):
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "5", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.submits(), [("60", "1"), ("1800", "1")])

    def test_a_group_whose_lock_stays_held_retains_every_chunk(self):
        self.env["SHIP_TEST_SUBMIT_EXIT"] = "75"
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "2", "--submit-chunks", "2"])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("c00001 c00002: the lock stayed held for 30 minutes; READY retained", result.stderr)
        self.assertEqual(self.left(), ["c00001", "c00002"])
        self.assertNotIn("free", [s[0] for s in self.steps()])

    def test_a_failed_submission_is_never_tried_again_in_the_run(self):
        # Status 1 may leave a unit uncertain: neither the short try nor the group repeats it.
        for codes, tries in (("1", 1), ("75,1", 2)):
            with self.subTest(codes=codes):
                shutil.rmtree(self.root / "outbox", ignore_errors=True)
                for name in ("calls.jsonl", "submits"):
                    (self.root / name).unlink(missing_ok=True)
                self.env["SHIP_TEST_SUBMIT_EXIT"] = codes
                result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "2", "--submit-chunks", "2"])
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(len(self.submits()), tries)
                self.assertEqual(self.left(), ["c00001", "c00002"])

    def test_a_later_chunks_failure_still_submits_the_staged_ones(self):
        failures = {
            "receive": {"SHIP_TEST_RECEIVE_FAIL": "c00002"},
            "stage": {"SHIP_TEST_LOCKED_STEP": "quality-stage", "SHIP_TEST_LOCKED_CHUNK": "/c00002/",
                      "SHIP_TEST_LOCKED_MESSAGE": "error: the step's container ended with status 1"},
            "copy": {"SHIP_TEST_COPY_EXIT": "0,1"},
        }
        for step, env in failures.items():
            with self.subTest(step=step):
                shutil.rmtree(self.root / "outbox", ignore_errors=True)
                for name in ("calls.jsonl", "submits", "copies"):
                    (self.root / name).unlink(missing_ok=True)
                before = dict(self.env)
                self.env.update(env, SHIP_TEST_SUBMIT_EXIT="75,0")
                result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
                self.env = before
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(self.submits(), [("60", "1"), ("1800", "1")])
                self.assertEqual(self.left(), ["c00002"])
                self.assertEqual([s for s in self.steps() if s[0] == "free"], [("free", "c00001")])

    def test_a_later_chunks_failure_is_reported_when_the_submission_is_deferred(self):
        # The service takes 75 for a success, so the failure must be the run's status.
        for codes, status in (("75", 3), ("75,4", 4)):
            with self.subTest(codes=codes):
                for name in ("calls.jsonl", "submits", "copies"):
                    (self.root / name).unlink(missing_ok=True)
                self.env.update(SHIP_TEST_COPY_EXIT="0,3", SHIP_TEST_SUBMIT_EXIT=codes)
                result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual(len(self.submits()), 2)
                self.assertEqual(self.left(), ["c00001", "c00002"])

    def test_a_later_chunks_held_stage_lock_submits_the_staged_ones_and_defers(self):
        self.env.update(SHIP_TEST_LOCKED_STEP="quality-stage", SHIP_TEST_LOCKED_CHUNK="/c00002/",
                        SHIP_TEST_SUBMIT_EXIT="75,0")
        self.stub("sleep", "#!/bin/sh\n")
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(self.left(), ["c00002"])

    def test_staged_jobs_count_towards_the_unsent_limit(self):
        # 299 unsent and two results staged pass 300: the second chunk waits, the first goes.
        self.env.update(SHIP_TEST_QUALITY_READY="299", SHIP_TEST_SUBMIT_EXIT="75,0")
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("301 results unsent (over 300); c00002 waits", result.stderr)
        self.assertEqual(self.left(), ["c00002"])

    def test_a_chunk_that_packing_split_counts_every_job(self):
        # Two jobs, where the pages alone would make one: 297 and four results pass 300.
        self.env.update(SHIP_TEST_QUALITY_READY="297", SHIP_TEST_UNITS="2", SHIP_TEST_SUBMIT_EXIT="75,0")
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("301 results unsent (over 300); c00002 waits", result.stderr)
        self.assertEqual(self.submits(), [("60", "2"), ("1800", "2")])
        self.assertEqual(self.left(), ["c00002"])

    def test_a_job_with_pages_of_two_staged_chunks_counts_once(self):
        # Three jobs each, one of them the same: five to submit, and 290 and ten results stay at 300.
        self.env.update(SHIP_TEST_QUALITY_READY="290", SHIP_TEST_UNITS="3", SHIP_TEST_SHARED_UNITS="1",
                        SHIP_TEST_SUBMIT_EXIT="75,75,0")
        result = self.run_chunks(["c00001", "c00002", "c00003"], ["--max-chunks", "3", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.submits(), [("60", "3"), ("60", "5"), ("1800", "7")])
        self.assertEqual(self.left(), [])

    def test_a_split_past_the_estimates_slack_is_submitted_whole(self):
        self.env["SHIP_TEST_UNITS"] = "9"
        self.assertEqual(self.run_ship([], native=False).returncode, 0)
        self.assertEqual(self.submits(), [("1800", "9")])

    def test_a_count_that_cannot_be_read_submits_nothing_of_that_chunk(self):
        self.env["SHIP_TEST_UNITS"] = "x"
        result = self.run_ship([], native=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("c00001: unexpected count of jobs to submit: x", result.stderr)
        self.assertEqual((self.submits(), self.left()), ([], ["c00001"]))

    def test_the_disk_floor_holds_back_a_grouped_chunk(self):
        self.env["SHIP_TEST_SUBMIT_EXIT"] = "75,0"
        # Room for the first chunk only: its stage takes the space.
        ssh = self.bin / "ssh"
        ssh.write_text(ssh.read_text().replace(
            'if "df" in args:', 'if "quality-stage" in args:\n    (root / "full").touch()\n'
            'if "df" in args and (root / "full").exists():\n    print("Avail\\n39")\nelif "df" in args:', 1))
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("39 GB free (under 40); c00002 waits", result.stderr)
        self.assertEqual(self.left(), ["c00002"])

    def test_an_unreadable_queue_still_submits_the_staged_chunk(self):
        self.env["SHIP_TEST_SUBMIT_EXIT"] = "75,0"
        curl = (self.bin / "curl").read_text()
        self.stub("curl", curl.replace("#!/bin/sh\n", "#!/bin/sh\n[ ! -e \"$SHIP_TEST_ROOT/submits\" ] || exit 7\n"))
        result = self.run_chunks(["c00001", "c00002"], ["--max-chunks", "3", "--submit-chunks", "3"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("couldn't read usnm_quality's unsent count", result.stderr)
        self.assertEqual(self.left(), ["c00002"])

    def test_submit_chunks_is_checked_and_not_for_native_qwen(self):
        for value in ("0", "", "x", "1000"):
            with self.subTest(value=value):
                result = self.run_ship(["--submit-chunks", value], native=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn("--submit-chunks: 1 to 999", result.stderr)
        result = self.run_ship(["--submit-chunks", "2"])
        self.assertEqual(result.returncode, 1)
        self.assertIn("--submit-chunks: not with --qwen-engine-plan", result.stderr)
        self.assertFalse((self.root / "calls.jsonl").exists())
        # Native Qwen submits as before, with no copying step of its own.
        self.assertEqual(self.run_ship([]).returncode, 0)
        self.assertNotIn(("copy", None), self.steps())
        self.assertEqual(self.submits(), [("1800", "6")])

    def test_a_step_that_fails_for_another_reason_is_not_deferred(self):
        self.env["SHIP_TEST_LOCKED_STEP"] = "quality-stage"
        self.env["SHIP_TEST_LOCKED_MESSAGE"] = "error: the step's container ended with status 1"
        result = self.run_ship([], native=False)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("ended with status 1", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())

    def test_native_submit_waits_for_the_step_window_too(self):
        minutes = self.root / "minutes"
        minutes.write_text("40:00\n14:30\n")
        self.stub("date", f"""#!/bin/bash
head -1 {minutes}
sed -i.bak 1d {minutes}
""")
        self.stub("sleep", "#!/bin/bash\nexit 0\n")
        result = self.run_ship(["--step-window-minutes", "15"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("waiting for the next step window"), 1)
        # At 14:30 of a 15-minute window, the lock wait ends with the window.
        submit = self.native_calls()[-1]
        # The pool read before the lock counts against it.
        self.assertIn(int(submit[submit.index("-w") + 1]), range(20, 31))

    def test_a_window_that_closes_during_the_pool_read_defers(self):
        self.stub("date", "#!/bin/bash\necho 14:59\n")
        self.env["SHIP_TEST_POOL_SECONDS"] = "1.1"
        result = self.run_ship(["--step-window-minutes", "15"])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("the step window closed; c00001 waits", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        self.assertNotIn("/run/usnm-boinc-step.lock", (self.root / "calls.jsonl").read_text())

    def test_step_window_is_off_by_default_and_checked(self):
        self.stub("date", "#!/bin/bash\nexit 9\n")
        self.assertEqual(self.run_ship([], native=False).returncode, 0)
        result = self.run_ship(["--step-window-minutes", "60"], native=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("--step-window-minutes", result.stderr)

    def test_full_watermark_defers_repeated_ticks_before_any_transfer_or_stage(self):
        self.env["SHIP_TEST_PREFLIGHT_EXIT"] = "75"
        for _ in range(2):
            result = self.run_ship(["--qwen-max-ready", "200"])
            self.assertEqual(result.returncode, 75, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "deferred")
            self.assertIn("transferred 0 pages; READY retained", result.stderr)
            self.assertNotIn("submitted,", result.stderr)
            self.assertEqual((self.root / "outbox/test/c00001/READY").read_text(), "1\n")
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        preflights = [c for c in calls if "--preflight" in c]
        self.assertEqual(len(preflights), 2)
        self.assertTrue(all(c[c.index("--max-pages") + 1] == "1"
                            and c[c.index("--max-ready") + 1] == "200" for c in preflights))
        self.assertFalse(any("tar" in c or "--step" in c or "flock" in c
                             or "--after-submit" in c for c in calls))

    def test_capacity_change_under_project_lock_retains_ready_without_acknowledgement(self):
        self.env["SHIP_TEST_PUBLISH_EXIT"] = "75"
        result = self.run_ship([])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("native publication deferred; READY retained", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(any("tar" in c for c in calls))
        self.assertTrue(any("--preflight" in c for c in calls))
        self.assertTrue(any("flock" in c and "/run/usnm-boinc-step.lock" in c for c in calls))
        self.assertFalse(any("--max-units" in c or "--after-submit" in c for c in calls))
        self.env["SHIP_TEST_PUBLISH_EXIT"] = "0"
        result = self.run_ship([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "outbox/test/c00001/READY").exists())

    def test_native_staging_runs_outside_the_step_lock_and_publication_inside_it(self):
        result = self.run_ship([])
        self.assertEqual(result.returncode, 0, result.stderr)
        preflight, prepare, publish = self.native_calls()
        self.assertIn("--preflight", preflight)
        self.assertEqual(prepare[prepare.index("--phase") + 1], "prepare")
        self.assertEqual(publish[publish.index("--phase") + 1], "publish")
        self.assertNotIn("flock", prepare)
        self.assertIn("-i", prepare)
        self.assertNotIn("-i", publish)
        self.assertNotIn("/run/usnm-boinc-step.lock", prepare)
        self.assertIn("flock", publish)
        self.assertIn("/run/usnm-boinc-step.lock", publish)
        for call in (prepare, publish):
            self.assertEqual(call[call.index("--sample") + 1], "/project/quality/test/incoming/c00001/sample.jsonl")
        self.assertLess(result.stderr.index("native staging, outside the step lock"),
                        result.stderr.index("native submission waiting for normal project mutex"))

    def add_chunk(self, name, langs):
        chunk = self.root / "outbox/test" / name
        chunk.mkdir(parents=True, exist_ok=True)
        (chunk / "READY").write_text("1\n")
        (chunk / "langs.txt").write_text(langs)

    def ship_held(self, *extra, **env):
        """A run on the outbox as it is, with guarded roots, bundles and a held page."""
        (self.root / "calls.jsonl").write_text("")
        return subprocess.run(
            ["bash", str(HERE / "quality-ship.sh"), "--campaign", "test",
             "--engine-image", "sha256:" + "a" * 64, "--outbox", str(self.root / "outbox"),
             "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models",
             *self.GUARDED, "--qwen-bundle-size", "32", *extra],
            env={**self.env, "SHIP_TEST_HELD_EXIT": "0", **env}, capture_output=True, text=True, timeout=30)

    def assert_verify(self, call, *args):
        """A --phase verify call: its arguments, and no lock or admission flag."""
        start = call.index("/project/ops/qwen-feed/qwen_submit.py") + 1
        self.assertEqual(call[start:], [*args, "--phase", "verify"])
        self.assertNotIn("flock", call)
        self.assertNotIn("/run/usnm-boinc-step.lock", call)

    def test_the_audit_runs_after_the_publication_without_the_step_lock(self):
        result = self.run_ship([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.phases(), ["preflight", "prepare", "publish", "verify"])
        self.assert_verify(self.submit_calls()[-1], "--campaign", "test", "--prompt-version", "1",
                           "--sample", "/project/quality/test/incoming/c00001/sample.jsonl")
        # It comes right after the publication, before the chunk is acknowledged.
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        publish, verify, submit, after = (next(i for i, c in enumerate(calls) if word in c)
                                          for word in ("publish", "verify", "--max-units", "--after-submit"))
        self.assertEqual(verify, publish + 1)
        self.assertLess(verify, submit)
        self.assertLess(submit, after)

    def test_a_failed_audit_keeps_the_chunk_ready_and_the_next_run_repeats_it(self):
        self.env["SHIP_TEST_VERIFY_EXIT"] = "1"
        result = self.run_ship([])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("c00001: native verification failed (1); READY retained", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        text = (self.root / "calls.jsonl").read_text()
        self.assertNotIn("--max-units", text)
        self.assertNotIn("--after-submit", text)
        owed = self.root / "outbox/.qwen-verify-test.1"
        self.assertTrue(owed.exists())
        # The next run verifies the root first, before any admission: a full queue can't keep it waiting.
        self.env.update(SHIP_TEST_VERIFY_EXIT="0", SHIP_TEST_PREFLIGHT_EXIT="75")
        (self.root / "calls.jsonl").unlink()
        self.assertEqual(self.run_ship([]).returncode, 75)
        self.assertEqual(self.phases(), ["verify", "preflight"])
        self.assert_verify(self.submit_calls()[0], "--campaign", "test", "--prompt-version", "1")
        self.assertFalse(owed.exists())
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        # Then the chunk takes its usual way, with the check of its own pages.
        self.env["SHIP_TEST_PREFLIGHT_EXIT"] = "0"
        (self.root / "calls.jsonl").unlink()
        result = self.run_ship([])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.phases(), ["preflight", "prepare", "publish", "verify"])
        self.assertIn("--sample", self.submit_calls()[-1])
        self.assertFalse((self.root / "outbox/test/c00001").exists())
        self.assertFalse(owed.exists())

    def test_a_chunks_publication_owes_a_verify_unless_it_deferred(self):
        owed = self.root / "outbox/.qwen-verify-test.1"
        for code, owes in (("75", False), ("255", True)):
            with self.subTest(code=code):
                self.env["SHIP_TEST_PUBLISH_EXIT"] = code
                self.assertEqual(self.run_ship([]).returncode, int(code))
                self.assertEqual(owed.exists(), owes)
        # A later deferral keeps what an earlier run owes, here because a unit is still unsent.
        self.env.update(SHIP_TEST_PUBLISH_EXIT="75", SHIP_TEST_UNSENT="1")
        self.assertEqual(self.run_ship([]).returncode, 75)
        self.assertEqual(self.phases()[-4:], ["verify", "preflight", "prepare", "publish"])
        self.assertTrue(owed.exists())

    def test_a_verify_stays_owed_while_an_earlier_publication_may_still_send_units(self):
        owed = self.root / "outbox/.qwen-verify-guard-v3.3"
        (self.root / "outbox/test").mkdir(parents=True)
        owed.touch()
        self.env["SHIP_TEST_UNSENT"] = "2"
        # The verify is good, but that publication can send the 2 units after it.
        result = self.ship_held(SHIP_TEST_HELD_EXIT="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("guard-v3: verified, but not every unit is known to be sent", result.stderr)
        self.assertEqual(self.phases(), ["verify"])
        self.assertTrue(owed.exists())
        self.assertEqual(self.ship_held(SHIP_TEST_PUBLISH_EXIT="75").returncode, 75)
        self.assertTrue(owed.exists())
        self.assertEqual(self.ship_held(SHIP_TEST_HELD_EXIT="1", SHIP_TEST_UNSENT="0").returncode, 0)
        self.assertEqual(self.phases(), ["verify"])
        self.assertFalse(owed.exists())

    def test_a_root_whose_owed_verify_fails_does_not_block_the_chunks_of_another_root(self):
        owed = self.root / "outbox/.qwen-verify-guard-v3.3"
        for failure, code, extra in (("3", 3, {}), ("75", 1, {}), ("3", 3, {"SHIP_TEST_PREFLIGHT_EXIT": "75"}),
                                     # The run's own error is the one it reports.
                                     ("3", 1, {"SHIP_TEST_PREFLIGHT_EXIT": "1"})):
            with self.subTest(failure=failure, extra=extra):
                self.add_chunk("c00001", "rus\n")
                self.add_chunk("c00002", "yid\n")
                owed.touch()
                result = self.ship_held(SHIP_TEST_VERIFY_FAIL_ROOT="guard-v3",
                                        SHIP_TEST_VERIFY_FAIL_EXIT=failure, **extra)
                # Not 75 either, which the service takes for success.
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(f"guard-v3: verification failed ({1 if failure == '75' else failure})", result.stderr)
                self.assertIn("c00001: guard-v3 has a verification that failed; READY retained", result.stderr)
                self.assertTrue(owed.exists())
                self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
                calls = self.submit_calls()
                roots = [c[c.index("--campaign") + 1] for c in calls]
                if extra:
                    self.assertEqual(roots, ["guard-v3", "guard-v4"])
                    self.assertTrue((self.root / "outbox/test/c00002/READY").exists())
                else:
                    self.assertEqual(roots, ["guard-v3"] + ["guard-v4"] * 4)
                    self.assertEqual(self.phases(), ["verify", "preflight", "prepare", "publish", "verify"])
                    self.assertFalse((self.root / "outbox/test/c00002").exists())
        # Held pages of the failed root stay too; those of another root's failure go.
        shutil.rmtree(self.root / "outbox/test/c00001")
        shutil.rmtree(self.root / "outbox/test/c00002")
        self.assertEqual(self.ship_held(SHIP_TEST_VERIFY_FAIL_ROOT="guard-v3").returncode, 3)
        self.assertEqual(self.phases(), ["verify"])
        owed.rename(self.root / "outbox/.qwen-verify-guard-v4.4")
        self.assertEqual(self.ship_held(SHIP_TEST_VERIFY_FAIL_ROOT="guard-v4").returncode, 3)
        self.assertEqual(self.phases(), ["verify", "prepare", "publish", "verify"])
        # The request version comes from the file's name, not from the run's default.
        self.assert_verify(self.submit_calls()[0], "--campaign", "guard-v4", "--prompt-version", "4")

    def test_a_chunk_whose_verify_fails_does_not_block_the_chunks_of_another_root(self):
        for failure, code in (("3", 3), ("75", 1)):
            with self.subTest(failure=failure):
                for name, language in (("c00001", "rus\n"), ("c00002", "rus\n"), ("c00003", "yid\n")):
                    self.add_chunk(name, language)
                result = self.ship_held("--max-chunks", "3", SHIP_TEST_VERIFY_FAIL_ROOT="guard-v3",
                                        SHIP_TEST_VERIFY_FAIL_EXIT=failure)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(f"c00001: native verification failed ({code}); READY retained", result.stderr)
                self.assertIn("c00002: guard-v3 has a verification that failed; READY retained", result.stderr)
                self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
                self.assertTrue((self.root / "outbox/test/c00002/READY").exists())
                self.assertFalse((self.root / "outbox/test/c00003").exists())
                owed = self.root / "outbox/.qwen-verify-guard-v3.3"
                self.assertTrue(owed.exists())
                owed.unlink()

    def test_a_subset_shipment_pays_the_owed_verifies_first(self):
        owed = self.root / "outbox/.qwen-verify-test.1"
        (self.root / "outbox/test").mkdir(parents=True)
        owed.touch()

        def ship(**env):
            (self.root / "calls.jsonl").write_text("")
            return subprocess.run(
                ["bash", str(HERE / "quality-ship.sh"), "--qwen-subsets", "--campaign", "test",
                 "--engine-image", "sha256:" + "a" * 64, "--outbox", str(self.root / "outbox"),
                 "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models",
                 "--min-producer-free-gb", "50"],
                env={**self.env, **env}, capture_output=True, text=True, timeout=30)

        result = ship(SHIP_TEST_VERIFY_FAIL_ROOT="test", SHIP_TEST_VERIFY_FAIL_EXIT="75")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.phases(), ["verify"])
        self.assertTrue(owed.exists())
        # With the verify paid, qwen_feed.py gets the arguments and the ship lock.
        result = ship()
        self.assertEqual(self.phases()[:1], ["verify"])
        self.assertFalse(owed.exists())
        self.assertEqual(result.returncode, 0, result.stderr)
        # It goes on with the locks the verify had: the same open files, never closed in between.
        self.stub("python3", "#!" + sys.executable + '''
import fcntl, os, sys
if not any(a.endswith("qwen_feed.py") for a in sys.argv):
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
fd, outbox = int(sys.argv[sys.argv.index("--ship-lock-fd") + 1]), sys.argv[sys.argv.index("--outbox") + 1]
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
for name in (".qwen-ship-test.lock", ".qwen-root-test.lock"):
    with open(os.path.join(outbox, name)) as other:
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("held", name)
''')
        result = ship()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["held .qwen-ship-test.lock", "held .qwen-root-test.lock"])

    @unittest.skipUnless(shutil.which("flock"), "Linux shipper uses util-linux flock")
    def test_a_run_defers_while_another_campaign_ships_to_its_root(self):
        import fcntl
        outbox = self.root / "outbox"
        outbox.mkdir()
        for name in (".qwen-ship-test.lock", ".qwen-root-guard-v3.lock", ".qwen-root-guard-v4.lock"):
            for subsets in (False, True):
                with self.subTest(name=name, subsets=subsets), (outbox / name).open("w") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.add_chunk("c00001", "rus\n")
                    result = self.ship_held(*(["--qwen-subsets"] if subsets else []))
                    self.assertEqual(result.returncode, 75, result.stderr)
                    self.assertEqual(self.phases(), [])
                    self.assertTrue((outbox / "test/c00001/READY").exists())
                    if subsets:  # the caller reads a receipt, as from qwen_feed.py
                        self.assertEqual(json.loads(result.stdout), {
                            "status": "uncertain", "phase": "ship_mutex",
                            "publication_attempted": None, "transferred_pages": 0})
                    else:
                        self.assertEqual(result.stdout, "")

    def test_what_another_campaign_owes_a_shared_root_is_verified_first(self):
        outbox = self.root / "outbox"
        self.add_chunk("c00001", "rus\n")
        shared, foreign, left = (outbox / f".qwen-verify-{n}.3" for n in ("guard-v3", "elsewhere", "old-root"))
        shared.write_text("other\n")
        foreign.write_text("other\n")  # another campaign's root: that campaign's to verify
        left.write_text("test\n")      # this campaign's root before its flags changed
        result = self.ship_held(SHIP_TEST_VERIFY_FAIL_ROOT="guard-v3", SHIP_TEST_VERIFY_FAIL_EXIT="3")
        self.assertEqual(result.returncode, 3, result.stderr)
        roots = [c[c.index("--campaign") + 1] for c in self.submit_calls()]
        self.assertEqual(roots, ["guard-v3", "old-root"])
        self.assertTrue((outbox / "test/c00001/READY").exists())
        self.assertTrue(shared.exists())
        self.assertTrue(foreign.exists())
        self.assertFalse(left.exists())

    def test_every_campaign_that_published_to_a_root_owes_its_verify(self):
        outbox = self.root / "outbox"
        owed = outbox / ".qwen-verify-guard-v3.3"
        self.add_chunk("c00001", "rus\n")
        owed.write_text("other\n")
        # This campaign's publication stops part of the way, twice: it is named once, beside the other.
        for _ in range(2):
            result = self.ship_held(SHIP_TEST_PUBLISH_EXIT="255", SHIP_TEST_UNSENT="1")
            self.assertEqual(result.returncode, 255, result.stderr)
            self.assertEqual(owed.read_text(), "other\ntest\n")
        # Either one verifies the root later, also when it no longer ships there.
        moved = outbox / ".qwen-verify-old-root.3"
        moved.write_text("test\nother\n")
        self.assertEqual(self.ship_held("--what-if").returncode, 0)
        self.assertTrue(moved.exists())
        self.ship_held()
        self.assertFalse(moved.exists())

    def test_the_producer_floor_needs_a_subset_shipment(self):
        for args in (["--min-producer-free-gb", "50"], ["--min-producer-free-gb", "x"], ["--min-producer-free-gb"]):
            with self.subTest(args=args):
                result = self.run_ship(args)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("--min-producer-free-gb", result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())

    def test_the_cpu_path_has_no_native_audit(self):
        self.assertEqual(self.run_ship([], native=False).returncode, 0)
        self.assertEqual(self.submit_calls(), [])

    def test_a_held_page_audit_that_did_not_finish_goes_first_in_the_next_run(self):
        (self.root / "outbox/test").mkdir(parents=True)
        owed = self.root / "outbox/.qwen-verify-guard-v3.3"
        args = ["--campaign", "guard-v3", "--prompt-version", "3"]

        ship = self.ship_held
        # A publication that deferred submitted nothing, so it leaves nothing to audit.
        self.assertEqual(ship(SHIP_TEST_PUBLISH_EXIT="75").returncode, 75)
        self.assertEqual(self.phases(), ["prepare", "publish"])
        self.assertFalse(owed.exists())
        # One that stopped part of the way may have submitted some units.
        self.assertEqual(ship(SHIP_TEST_PUBLISH_EXIT="255").returncode, 255)
        self.assertEqual(self.phases(), ["prepare", "publish"])
        self.assertTrue(owed.exists())
        self.assertEqual(ship("--what-if").returncode, 0)
        self.assertEqual(self.phases(), [])
        result = ship(SHIP_TEST_VERIFY_EXIT="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("guard-v3: verification failed (1)", result.stderr)
        self.assertEqual(self.phases(), ["verify"])
        self.assertTrue(owed.exists())
        # Neither a full pool nor an empty outbox with nothing held keeps it waiting.
        self.assertEqual(ship(SHIP_TEST_POOL_FREE_BYTES="1").returncode, 75)
        self.assertEqual(self.phases(), ["verify"])
        self.assert_verify(self.submit_calls()[0], *args)
        self.assertFalse(owed.exists())
        self.assertEqual(ship().returncode, 0)
        self.assertEqual(self.phases(), ["prepare", "publish", "verify"])
        self.assert_verify(self.submit_calls()[-1], *args)
        self.assertFalse(owed.exists())

    def test_a_deferred_staging_never_takes_the_step_lock(self):
        self.env["SHIP_TEST_PREPARE_EXIT"] = "75"
        result = self.run_ship([])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("native staging deferred; READY retained", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertFalse(any("/run/usnm-boinc-step.lock" in c for c in calls))
        self.assertFalse(any("--max-units" in c or "--after-submit" in c for c in calls))

    def test_uncertainty_is_not_misclassified_as_normal_preflight_backpressure(self):
        self.env["SHIP_TEST_PREFLIGHT_EXIT"] = "1"
        result = self.run_ship([])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("preflight deferred", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertFalse(any("tar" in c or "--step" in c for c in calls))

    def test_qwen_watermark_rejects_nonpositive_noninteger_and_missing_values(self):
        for value in ("0", "-1", "1.5", "oops", "", None):
            with self.subTest(value=value):
                result = self.run_ship(["--qwen-max-ready"] + ([value] if value is not None else []))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--qwen-max-ready: a positive integer", result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())

    def test_the_unresolved_limit_and_the_floor_reach_every_admission(self):
        # The server's floor never goes under its own default of 50, whatever this shipper's is.
        for extra, unresolved, floor in (
                ([], "2000", "50"), (["--min-free-gb", "0"], "2000", "50"),
                (["--max-unresolved", "10000", "--qwen-max-ready", "10000", "--min-free-gb", "80"], "10000", "80")):
            with self.subTest(extra=extra):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                result = self.run_ship(extra)
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.native_calls()
                self.assertEqual(len(calls), 3)
                for call in calls:
                    self.assertEqual(call[call.index("--max-unresolved") + 1], unresolved)
                    self.assertEqual(call[call.index("--min-free-gb") + 1], floor)

    def test_the_unresolved_limit_is_checked_before_anything_runs(self):
        for value in ("0", "-1", "1.5", "oops", "", "10001", "100000", None):
            with self.subTest(value=value):
                result = self.run_ship(["--max-unresolved"] + ([value] if value is not None else []))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--max-unresolved: 1 to 10000", result.stderr)
                self.assertFalse((self.root / "calls.jsonl").exists())

    def test_bulk_mount_floor_blocks_even_when_project_root_has_space(self):
        self.env["SHIP_TEST_BULK_FREE"] = "39"
        result = self.run_ship(["--min-free-gb", "50"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("39 GB free (under 50)", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertFalse(any("tar" in call or "/project/ops/qwen-feed/qwen_submit.py" in call
                             for call in calls))

    def test_thin_pool_reserves_inputs_above_floor_before_copy(self):
        self.env["SHIP_TEST_POOL_FREE_BYTES"] = str(50 * 1024**3 + 1024**2)
        result = self.run_ship(["--min-free-gb", "50"])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("including per-page reservation", result.stderr)
        self.assertIn("native shipment deferred; transferred 0 pages", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertFalse(any("tar" in call or "/project/ops/qwen-feed/qwen_submit.py" in call
                             for call in calls))

    def test_thin_pool_keeps_the_native_floor_whatever_min_free_gb_says(self):
        # The share's floor is the greater of 50 GiB and --min-free-gb, so the pool's is too.
        page = 64 * 1024**2
        for extra, free, ships in (([], 45 * 1024**3, False), (["--min-free-gb", "40"], 45 * 1024**3, False),
                                   (["--min-free-gb", "40"], 50 * 1024**3 + page - 1, False),
                                   (["--min-free-gb", "040"], 50 * 1024**3 + page, True),
                                   (["--min-free-gb", "60"], 60 * 1024**3 + page - 1, False)):
            with self.subTest(extra=extra, free=free):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                self.env["SHIP_TEST_POOL_FREE_BYTES"] = str(free)
                result = self.run_ship(extra)
                self.assertEqual(result.returncode, 0 if ships else 75, result.stderr)
                self.assertEqual("including per-page reservation" in result.stderr, not ships)
                self.assertEqual(len(self.native_calls()), 3 if ships else 0)

    def test_every_admission_gets_the_pool_read_just_before_it(self):
        sizes = [str(n * 1024**3) for n in (300, 250, 200)]
        self.env["SHIP_TEST_POOL_FREE_BYTES"] = ",".join(sizes)
        result = self.run_ship([])
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.native_calls()
        self.assertEqual(["--preflight" in c for c in calls], [True, False, False])
        self.assertEqual([c[c.index("--pool-free-bytes") + 1] for c in calls], sizes)

    def test_a_pool_that_shrinks_after_the_transfer_publishes_nothing(self):
        short = str(50 * 1024**3 + 1024**2)
        enough = str(100 * 1024**3)
        unread = "couldn't read the thin pool's free space"
        for later, last, code, message in (
                (short, "--preflight", 75, "native staging deferred; READY retained"),
                ("unreadable", "--preflight", 1, unread),
                (f"{enough},{short}", "prepare", 75, "native publication deferred; READY retained"),
                (f"{enough},unreadable", "prepare", 1, unread)):
            with self.subTest(later=later):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                self.env["SHIP_TEST_POOL_FREE_BYTES"] = f"{enough},{later}"
                result = self.run_ship(["--min-free-gb", "50"])
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
                calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
                self.assertTrue(any("tar" in c for c in calls))
                self.assertIn(last, self.native_calls()[-1])
                self.assertFalse(any("publish" in c or "--max-units" in c or "--after-submit" in c
                                     or "/run/usnm-boinc-step.lock" in c for c in calls))
        # The next run stops at the first read, and its held-page pass doesn't publish the staged units.
        (self.root / "calls.jsonl").unlink()
        self.env.update(SHIP_TEST_POOL_FREE_BYTES=short, SHIP_TEST_HELD_EXIT="0")
        result = self.run_ship(["--min-free-gb", "50", "--qwen-bundle-size", "32"])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertEqual(self.native_calls(), [])
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())

    def test_held_pages_wait_for_the_thin_pool(self):
        (self.root / "outbox/test").mkdir(parents=True)
        short, enough, less = (str(n * 1024**3) for n in (45, 100, 90))
        for sizes, code, message, phases in (
                (short, 75, "held pages: staging deferred", []),
                (f"{enough},{short}", 75, "held pages: publication deferred", ["prepare"]),
                (f"{enough},{less}", 0, "", ["prepare", "publish"])):
            with self.subTest(sizes=sizes):
                (self.root / "calls.jsonl").unlink(missing_ok=True)
                self.env.update(SHIP_TEST_POOL_FREE_BYTES=sizes, SHIP_TEST_HELD_EXIT="0")
                result = subprocess.run(
                    ["bash", str(HERE / "quality-ship.sh"), "--campaign", "test",
                     "--engine-image", "sha256:" + "a" * 64, "--outbox", str(self.root / "outbox"),
                     "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models",
                     *self.GUARDED, "--qwen-bundle-size", "32"],
                    env=self.env, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertIn(message, result.stderr)
                calls = self.native_calls()
                self.assertEqual([c[c.index("--phase") + 1] for c in calls], phases)
                # Admission needs the pool's size: one page's room says nothing of the pending bundles.
                self.assertEqual([c[c.index("--pool-free-bytes") + 1] for c in calls],
                                 sizes.split(",")[:len(phases)])

    def test_native_shipping_does_not_wait_for_unrelated_global_replicas(self):
        self.env["SHIP_TEST_READY"] = "5000"
        self.stub("curl", "#!/bin/sh\nexit 1\n")
        result = self.run_ship([])
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(any("/project/ops/qwen-feed/qwen_submit.py" in call for call in calls))

    def test_quality_shipping_does_not_wait_for_unrelated_gpu_work(self):
        self.env["SHIP_TEST_READY"] = "5000"
        result = self.run_ship([], native=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("shipped 1 chunk(s)", result.stderr)
        calls = [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]
        self.assertTrue(any("--max-units" in call for call in calls))

    def test_quality_queue_retains_its_own_unsent_backpressure(self):
        self.env["SHIP_TEST_QUALITY_READY"] = "301"
        result = self.run_ship([], native=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("301 results unsent (over 300)", result.stderr)
        self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
        self.assertFalse((self.root / "calls.jsonl").exists())

    def test_quality_status_failure_never_admits_or_removes_ready_chunk(self):
        for body in (
            "<server_status/>",
            "<server_status><database_file_states><tasks_by_app>"
            "<app><name>usnm_qwen</name><unsent>0</unsent></app>"
            "</tasks_by_app></database_file_states></server_status>",
            "<server_status><database_file_states><tasks_by_app>"
            "<app><name>usnm_quality</name><unsent>bad</unsent></app>"
            "</tasks_by_app></database_file_states></server_status>",
            "not XML",
        ):
            with self.subTest(body=body):
                self.stub("curl", "#!/bin/sh\nprintf '%s' '" + body + "'\n")
                result = self.run_ship([], native=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue((self.root / "outbox/test/c00001/READY").exists())
                self.assertFalse((self.root / "calls.jsonl").exists())

    @unittest.skipUnless(shutil.which("flock"), "Linux shipper uses util-linux flock")
    def test_inline_and_independent_native_shippers_cannot_clean_same_chunk(self):
        import fcntl
        outbox = self.root / "outbox"
        outbox.mkdir()
        with (outbox / ".qwen-ship-test.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.run_ship([])
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertTrue((outbox / "test/c00001/READY").exists())
        self.assertFalse((self.root / "calls.jsonl").exists())
