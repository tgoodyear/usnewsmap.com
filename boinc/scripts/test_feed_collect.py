import contextlib
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import tempfile
from pathlib import Path
import re
import shutil
import signal
import socket
import socketserver
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).parent))
import feed_collect as C
import feed_status as F

ROOT = Path(__file__).resolve().parents[2]
NOW = 1_800_000_000


def core(tick):
    """A controller tick without its failure reason and signals (#1698), which have their own tests."""
    return {key: value for key, value in tick.items()
            if key not in (*C.SIGNAL_FIELDS, "dead_letters_last_day", "reason", "same_error_in_a_row", "failed_last_hour",
                          "last_hour_reason", "step", "last_hour_step", "last_ok_at", "skipped_at", "tick_p50_s", "tick_n", "cap_rates", "cap_latest")}


@contextlib.contextmanager
def fixture():
    root = Path(tempfile.mkdtemp(prefix="feed-fixture-"))
    try:
        yield root
    finally:
        shutil.rmtree(root)


@contextlib.contextmanager
def server_fixture():
    if not shutil.which("php"):
        raise unittest.SkipTest("PHP unavailable")
    with fixture() as root:
        (root / "html/inc").mkdir(parents=True)
        (root / "config.xml").write_text(
            "<boinc><config><db_passwd>fixture-only-secret</db_passwd>"
            "<one_result_per_host_per_wu/></config></boinc>")
        (root / "plan_class_spec.xml").write_text(
            "<plan_classes><plan_class><name>intel</name><min_wu_id>2</min_wu_id>"
            "<max_wu_id>10</max_wu_id></plan_class></plan_classes>")
        (root / "window.env").write_text("ENABLED_UNTIL=1800086400\nMAX_ADMISSIONS=3\n")
        (root / "html/inc/boinc_db.inc").write_text("""<?php
class Result {
    private $rows;
    function __construct($rows) { $this->rows=$rows; }
    function fetch_assoc() { return array_shift($this->rows); }
}
class BoincDb {
    static $instance = null;
    static function get_aux($dbnum) { if ($dbnum !== 1) throw new Exception(); self::$instance = new BoincDb(); }
    function do_query($sql) {
        if (preg_match('/^(SET SESSION TRANSACTION READ ONLY|START TRANSACTION WITH CONSISTENT SNAPSHOT|ROLLBACK)$/',$sql)) return true;
        if (!str_starts_with($sql,'SELECT /*+ MAX_EXECUTION_TIME(5000) */')) throw new Exception('not a bounded read');
        if (str_contains($sql,'COALESCE(MAX')) return new Result([
            ['name'=>'usnm_ocr','id'=>'1','min_version'=>'0','last_workunit'=>'1799999990'],
            ['name'=>'usnm_qwen','id'=>'6','min_version'=>'117','last_workunit'=>'1799999995']]);
        return new Result([]);
    }
}
""")
        yield root


def version(app="usnm_qwen", plan="intel", gpu="intel_gpu"):
    return {"app": app, "version_num": 117, "plan_class": plan, "platform": "linux",
            "cpus": 1, "gpu": gpu, "gpu_count": 1 if gpu else 0}


def host(identity=9, count=1):
    return {"host_id": identity, "versions": [version(), version("usnm_ocr", "docker", None)],
            "cpus": 1, "idle_cpu": 1, "idle_gpu": {"intel_gpu": count}, "memory_bytes": 1000, "disk_bytes": 1000}


def database():
    return {"minimum_versions": {"usnm_ocr": 0, "usnm_qwen": 117},
            "host_preferences": {str(h): {"apps": list(C.APP_NAMES), "blocked": []} for h in (9, 10)},
            "versions": [version(), version("usnm_ocr", "docker", None)],
            "plans": {"intel": {"min_wu_id": "2", "max_wu_id": "10", "min_batch": "8", "max_batch": "8",
                                "avg_ncpus": "1", "gpu_type": "intel"},
                      "docker": {}},
            "units": [{"id": 5, "app": "usnm_qwen", "batch": 8, "app_version_num": 117,
                       "hr_class": 0, "assignments": 0, "hosts": [], "unsent": 2,
                       "rsc_memory_bound": 10, "rsc_disk_bound": 10}]}


@contextlib.contextmanager
def client_rpc_fixture():
    operations = []
    answers = {
        "auth1": "<nonce>nonce</nonce>",
        "auth2": "<authorized/>",
        "get_state": """<client_state><platform_name>linux</platform_name>
<project><master_url>https://boinc.usnewsmap.com/</master_url><hostid>9</hostid></project>
<host_info><p_ncpus>4</p_ncpus><m_nbytes>1000</m_nbytes></host_info>
<coprocs><coproc_intel_gpu><count>1</count></coproc_intel_gpu></coprocs>
<app_version><app_name>usnm_ocr</app_name><version_num>117</version_num><plan_class>docker</plan_class><avg_ncpus>1</avg_ncpus></app_version>
</client_state>""",
        "get_cc_status": "<cc_status><task_suspend_reason>0</task_suspend_reason><gpu_suspend_reason>0</gpu_suspend_reason></cc_status>",
        "get_global_prefs_working": "<global_preferences><max_ncpus_pct>50</max_ncpus_pct></global_preferences>",
        "get_messages": "<msgs/>",
        "get_disk_usage": "<disk_usage_summary><project><disk_usage>600</disk_usage></project><d_free>900</d_free><d_boinc>100</d_boinc><d_allowed>1000</d_allowed></disk_usage_summary>",
    }

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            buffer = b""
            while True:
                chunk = self.request.recv(65536)
                if not chunk:
                    return
                buffer += chunk
                if b"\x03" not in buffer:
                    continue
                message, buffer = buffer.split(b"\x03", 1)
                op = C.xml(message)[0].tag
                operations.append(op)
                self.request.sendall(("<boinc_gui_rpc_reply>" + answers[op] + "</boinc_gui_rpc_reply>").encode() + b"\x03")

    with fixture() as root, socketserver.TCPServer(("127.0.0.1", 0), Handler) as rpc:
        (root / "gui_rpc_auth.cfg").write_text("secret")
        thread = threading.Thread(target=rpc.serve_forever)
        thread.start()
        try:
            yield root, rpc.server_address[1], answers, operations
        finally:
            rpc.shutdown()
            thread.join()


def queued_task(resources="", result_fields=""):
    return f"""<workunit><name>queued</name><app_name>usnm_ocr</app_name>
<rsc_memory_bound>100</rsc_memory_bound>{resources}</workunit>
<result><wu_name>queued</wu_name><version_num>117</version_num>
<plan_class>docker</plan_class><state>1</state>{result_fields}</result>"""


class EligibilityTests(unittest.TestCase):
    def test_cpu_only_live_policy_cannot_inherit_a_cached_gpu_resource_type(self):
        with server_fixture() as root:
            for selector in ("", "<gpu_type/>", "<gpu_type>nvidia</gpu_type>", "<gpu_type>intel</gpu_type>"):
                (root / "plan_class_spec.xml").write_text(
                    "<plan_classes><plan_class><name>intel</name><avg_ncpus>1</avg_ncpus>"
                    f"<ngpus>1</ngpus>{selector}</plan_class></plan_classes>")
                live = C.server(root, root / "window.env")["plans"]["intel"]
                for empty in (True, False):
                    with self.subTest(selector=selector, empty=empty):
                        db = database()
                        db["plans"]["intel"] = live
                        if empty:
                            db["units"] = []
                        if selector == "<gpu_type>intel</gpu_type>":
                            self.assertEqual(C.supply(db, [host()], "gpu"),
                                             {"idle": 1, "eligible": 0 if empty else 1})
                        else:
                            reason = "eligibility unavailable" if "nvidia" in selector else "live_resource_type_mismatch"
                            with self.assertRaisesRegex(ValueError, reason):
                                C.supply(db, [host()], "gpu")

    def test_opencl_requires_rpc_support_and_compatible_memory_evidence(self):
        with client_rpc_fixture() as (root, port, answers, _):
            original = answers["get_state"]
            for flag, prop, minimum, expected in (
                ("0", False, "0", "opencl_support_unavailable"),
                (None, True, "0", "opencl_support_unavailable"),
                ("1", False, "0", "opencl_memory_unavailable"),
                ("1", True, "0", None),
                ("1", True, "3000", "eligibility unavailable"),
                ("1", True, "1000", "opencl_memory_profile_unavailable"),
            ):
                with self.subTest(flag=flag, properties=prop, minimum=minimum):
                    support = f"<have_opencl>{flag}</have_opencl>" if flag is not None else ""
                    properties = """<coproc_opencl><global_mem_size>2000000000</global_mem_size>
<opencl_device_version>OpenCL 2.0 fixture</opencl_device_version></coproc_opencl>""" if prop else ""
                    answers["get_state"] = original.replace("<count>1</count>",
                        f"<count>1</count><available_ram>8000000000</available_ram>{support}{properties}")
                    observed = C.client(root, port)
                    db, h = database(), host()
                    h.update({key: observed[key] for key in ("gpu_memory", "gpu_capabilities", "gpu_devices")})
                    db["plans"]["intel"].update(opencl="1", min_gpu_ram_mb=minimum)
                    if expected:
                        with self.assertRaisesRegex(ValueError, expected):
                            C.supply(db, [h], "gpu")
                    else:
                        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
                        db["plans"]["intel"]["min_opencl_version"] = "201"
                        with self.assertRaisesRegex(ValueError, "eligibility unavailable"):
                            C.supply(db, [h], "gpu")
                        db["plans"]["intel"]["min_opencl_version"] = "200"
                        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
            answers["get_state"] = answers["get_state"].replace(
                "<available_ram>8000000000</available_ram>", "<available_ram>2000000000</available_ram>")
            observed = C.client(root, port)
            h.update({key: observed[key] for key in ("gpu_memory", "gpu_capabilities", "gpu_devices")})
            self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})

    def test_every_idle_gpu_type_needs_an_installed_and_live_profile(self):
        db, h = database(), host()
        db["units"].append(dict(db["units"][0], id=6))
        h["idle_gpu"]["NVIDIA"] = 1
        with self.assertRaisesRegex(ValueError, "eligibility unavailable"):
            C.supply(db, [h], "gpu")
        db["host_preferences"]["9"]["blocked"] = ["NVIDIA"]
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
        db["host_preferences"]["9"]["blocked"] = []
        nvidia = version(plan="nvidia", gpu="NVIDIA")
        h["versions"].append(nvidia)
        db["plans"]["nvidia"] = {"gpu_type": "nvidia", "avg_ncpus": "1"}
        with self.assertRaisesRegex(ValueError, "eligibility unavailable"):
            C.supply(db, [h], "gpu")
        db["versions"].append(dict(nvidia, platform="incompatible"))
        with self.assertRaisesRegex(ValueError, "eligibility unavailable"):
            C.supply(db, [h], "gpu")
        db["versions"][-1]["platform"] = "linux"
        h.update(cpus=2, idle_cpu=2)
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 2})

    def test_cpu_demand_must_match_live_fixed_and_host_specific_multicore_policy(self):
        db, h = database(), host()
        db["units"][0]["app"] = "usnm_ocr"
        h.update(cpus=2, idle_cpu=2)
        h["versions"][1]["cpus"] = 2
        db["plans"]["docker"]["avg_ncpus"] = "1"
        with self.assertRaisesRegex(ValueError, "live CPU demand"):
            C.supply(db, [h], "cpu")
        h["versions"][1]["cpus"] = 1
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 2, "eligible": 1})
        db["plans"]["docker"] = {"max_threads": "4"}
        h.update(cpus=6, idle_cpu=6)
        with self.assertRaisesRegex(ValueError, "live CPU demand"):
            C.supply(db, [h], "cpu")
        h["versions"][1]["cpus"] = 4
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        h.update(cpus=2, idle_cpu=2)
        with self.assertRaisesRegex(ValueError, "live CPU demand"):
            C.supply(db, [h], "cpu")
        h["versions"][1]["cpus"] = 2
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        del h["cpus"]
        with self.assertRaisesRegex(ValueError, "CPU capacity unavailable"):
            C.supply(db, [h], "cpu")

    def test_a_host_with_the_docker_and_line_versions_evaluates_cleanly(self):
        # #1621: a host that has both 106/docker and 108/docker_lines installed. The classes'
        # CPU demand is the same, so this isn't a mixed profile, and each unit counts only for
        # the version that can serve it: line jobs are batch 1621, and targeted (so not counted).
        import xml.etree.ElementTree as ET
        live = {p.findtext("name"): {c.tag: c.text or "" for c in p}
                for p in ET.parse(ROOT / "boinc/project/plan_class_spec.xml").findall("plan_class")}
        db, h = database(), host()
        db["plans"] = {"docker": live["docker"], "docker_lines": live["docker_lines"], "intel": db["plans"]["intel"]}
        docker = dict(version("usnm_ocr", "docker", None), version_num=106)
        lines = dict(version("usnm_ocr", "docker_lines", None), version_num=108)
        db["versions"] = [version(), docker, lines]
        h.update(versions=[version(), docker, lines], docker=True, client_version=80211, idle_cpu=2, cpus=2)
        unit = {"app": "usnm_ocr", "hr_class": 0, "assignments": 0, "hosts": [], "unsent": 1,
                "rsc_memory_bound": 10, "rsc_disk_bound": 10}
        db["units"] = [dict(unit, id=20, batch=0, app_version_num=106),
                       dict(unit, id=21, batch=1621, app_version_num=108),
                       dict(unit, id=22, batch=1621, app_version_num=108, assignments=1),
                       dict(unit, id=23, batch=0, app_version_num=108)]
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 2, "eligible": 2})
        self.assertEqual(C.host_profile(h, lines, db)[:4], (0, 2**63, 1621, 1621))
        db["units"] = db["units"][2:]
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 2, "eligible": 0})

    def test_an_idle_cpu_that_no_loaded_version_can_reach_has_no_slot(self):
        # 28 Nov: host 10 (no Docker, one idle CPU) had only 106/docker installed, and every
        # usnm_ocr class the server loads needs Docker. That is no slot, not unknown: cpu_shortage
        # had gone unknown and the collection check fired for it.
        import xml.etree.ElementTree as ET
        live = {p.findtext("name"): {c.tag: c.text or "" for c in p}
                for p in ET.parse(ROOT / "boinc/project/plan_class_spec.xml").findall("plan_class")}
        db = database()
        db["plans"] = {"docker": live["docker"], "docker_lines": live["docker_lines"], "intel": db["plans"]["intel"]}
        docker = dict(version("usnm_ocr", "docker", None), version_num=106)
        lines = dict(version("usnm_ocr", "docker_lines", None), version_num=108)
        db["versions"] = [version(), docker, lines]
        db["units"] = [{"id": 20, "app": "usnm_ocr", "batch": 0, "app_version_num": 0, "hr_class": 0,
                        "assignments": 0, "hosts": [], "unsent": 3, "rsc_memory_bound": 10, "rsc_disk_bound": 10}]
        busy = host()
        busy.update(versions=[version(), docker], docker=True, client_version=80213, idle_cpu=1, cpus=1)
        bare = host(10)
        bare.update(versions=[version(), docker], docker=False, client_version=80213, idle_cpu=1, cpus=1)
        self.assertTrue(C.cpu_work_ruled_out(bare, "usnm_ocr", db))
        self.assertEqual(C.supply(db, [busy, bare], "cpu"), {"idle": 1, "eligible": 1})
        # A loaded class it could take stays unknown: a non-Docker class the host doesn't have yet.
        db["plans"]["plain"] = {"avg_ncpus": "1"}
        db["versions"].append(dict(version("usnm_ocr", "plain", None), version_num=109))
        self.assertFalse(C.cpu_work_ruled_out(bare, "usnm_ocr", db))
        with self.assertRaisesRegex(ValueError, "eligibility unavailable for idle device"):
            C.supply(db, [busy, bare], "cpu")
        db["versions"].pop()
        # Nothing loaded proves nothing: every version below the app's minimum, or a second
        # installed platform the server has no usnm_ocr version for.
        db["minimum_versions"]["usnm_ocr"] = 200
        self.assertFalse(C.cpu_work_ruled_out(bare, "usnm_ocr", db))
        db["minimum_versions"]["usnm_ocr"] = 0
        other = dict(docker, platform="windows_x86_64")
        bare["versions"].append(other)
        self.assertFalse(C.cpu_work_ruled_out(bare, "usnm_ocr", db))
        with self.assertRaisesRegex(ValueError, "eligibility unavailable for idle device"):
            C.supply(db, [busy, bare], "cpu")
        bare["versions"].remove(other)
        self.assertTrue(C.cpu_work_ruled_out(bare, "usnm_ocr", db))
        # So does a host with no installed CPU version to name its platform.
        bare["versions"] = [version()]
        with self.assertRaisesRegex(ValueError, "eligibility unavailable for idle device"):
            C.supply(db, [busy, bare], "cpu")

    def test_policy_validation_cannot_be_bypassed_by_empty_or_rejected_stock(self):
        for resource, plan_name in (("cpu", "docker"), ("gpu", "intel")):
            for key, value in (("project_prefs_tag", "opt_in"), ("unmodeled_gate", "1"),
                               ("max_threads", "invalid"), ("mem_usage_per_cpu_mb", "10")):
                for empty in (True, False):
                    with self.subTest(resource=resource, policy=key, empty=empty):
                        db = database()
                        db["plans"][plan_name][key] = value
                        db["units"] = [] if empty else [dict(db["units"][0], hosts=[9])]
                        with self.assertRaises(ValueError):
                            C.supply(db, [host()], resource)

    def test_mixed_gpu_profiles_cannot_fill_fractional_slots_with_full_gpu_work(self):
        db, h = database(), host()
        db["units"].append(dict(db["units"][0], id=6))
        half = dict(version(plan="half"), gpu_count=.5)
        h["versions"].append(half)
        db["versions"].append(half)
        db["plans"]["half"] = {"min_batch": "2", "max_batch": "2", "ngpus": ".5",
                               "avg_ncpus": "1", "gpu_type": "intel"}
        with self.assertRaisesRegex(ValueError, "mixed GPU resource profiles"):
            C.supply(db, [h], "gpu")
        half["gpu_count"] = 1
        db["plans"]["half"]["ngpus"] = "1"
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
        half.update(gpu="NVIDIA", gpu_count=.5)
        db["plans"]["half"]["ngpus"] = ".5"
        db["plans"]["half"]["gpu_type"] = "nvidia"
        h["idle_gpu"]["NVIDIA"] = 1
        h.update(cpus=3, idle_cpu=3)
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 3, "eligible": 1})

    def test_live_gpu_profile_must_match_installed_usage_even_without_stock(self):
        for field, value in (("ngpus", "2"), ("ngpus", "-1"), ("ngpus", "nan"),
                             ("avg_ncpus", "2"), ("gpu_utilization_tag", "fraction")):
            for empty in (False, True):
                db = database()
                db["plans"]["intel"][field] = value
                if empty:
                    db["units"] = []
                with self.subTest(field=field, value=value, empty=empty), self.assertRaises(ValueError):
                    C.supply(db, [host()], "gpu")
        db, h = database(), host(count=2)
        db["plans"]["intel"]["ngpus"] = "2"
        h["versions"][0]["gpu_count"] = 2
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
        db["plans"]["intel"]["ngpus"] = "0"
        h["versions"][0]["gpu_count"] = 1
        h.update(cpus=2, idle_cpu=2)
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 1})

    def test_cumulative_disk_budget_is_checked_per_host_not_per_workunit(self):
        db, h = database(), host()
        h.update(cpus=2, idle_cpu=2)
        db["units"] = [dict(db["units"][0], id=i, app="usnm_ocr", rsc_disk_bound=600) for i in (5, 6)]
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        db["units"][1]["rsc_disk_bound"] = 500
        with self.assertRaisesRegex(ValueError, "cumulative host disk budget"):
            C.supply(db, [h], "cpu")
        db["units"][1]["rsc_disk_bound"] = 600
        h["disk_bytes"] = 1200
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 2, "eligible": 2})
        self.assertEqual(C.supply(db, [host(9), host(10)], "cpu"), {"idle": 2, "eligible": 2})

    def test_gpu_cpu_demand_caps_uniform_allocation_and_rejects_mixed_overcommit(self):
        db, h = database(), host(count=2)
        db["units"].append(dict(db["units"][0], id=6))
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
        h.update(cpus=2, idle_cpu=2)
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 2})
        nvidia = dict(version(plan="nvidia", gpu="NVIDIA"), cpus=2)
        h["versions"].append(nvidia)
        h["idle_gpu"] = {"intel_gpu": 1, "NVIDIA": 1}
        db["versions"].append(nvidia)
        db["plans"]["nvidia"] = {"gpu_type": "nvidia", "avg_ncpus": "2"}
        with self.assertRaisesRegex(C.SupplyUnknown, "mixed_resource_packing"):
            C.supply(db, [h], "gpu")
        h.update(cpus=3, idle_cpu=3)
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 2})
        # A CPU-app exclusion must not remove CPU support for permitted GPU work.
        h.update(idle_cpu=0, available_cpu=3)
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 2})
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 0, "eligible": 0})

        db, h = database(), host(count=2)
        h.update(cpus=4, idle_cpu=4)
        alternate = dict(version(plan="alternate"), cpus=2)
        db["plans"]["alternate"] = {"avg_ncpus": "2", "gpu_type": "intel"}
        db["versions"].append(alternate)
        h["versions"].append(alternate)
        db["units"].append(dict(db["units"][0], id=6))
        # Versions on one device with different CPU demands count at the larger one (a
        # lower bound), not as unknown; one that wouldn't fit still refuses.
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 2})
        h.update(cpus=3, idle_cpu=3)
        with self.assertRaisesRegex(C.SupplyUnknown, "mixed_resource_packing"):
            C.supply(db, [h], "gpu")

    def test_gpu_memory_differing_by_plan_counts_at_the_largest_demand(self):
        # Two plan classes for one card with different GPU memory (as usnm_qwen's are): the card
        # is counted at the larger demand, a lower bound, instead of reporting unknown.
        db, h = database(), host(count=1)
        db["plans"]["intel"]["gpu_ram_used_mb"] = "1000"
        big = version(plan="big")
        db["plans"]["big"] = {"avg_ncpus": "1", "gpu_type": "intel", "gpu_ram_used_mb": "3000"}
        db["versions"].append(big)
        h["versions"].append(big)
        h.update(cpus=4, idle_cpu=4, gpu_devices={"intel_gpu": 1}, gpu_memory={"intel_gpu": 4e9})
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
        # 2 GB holds the smaller task but not the larger: counted as no slot, not as unknown.
        h["gpu_memory"] = {"intel_gpu": 2e9}
        self.assertEqual(C.supply(db, [h], "gpu")["idle"], 0)

    def test_cumulative_ram_caps_uniform_allocation_and_rejects_mixed_packing(self):
        db, h = database(), host()
        h.update(cpus=2, idle_cpu=2)
        db["units"] = [dict(db["units"][0], id=i, app="usnm_ocr", rsc_memory_bound=600) for i in (5, 6)]
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        db["units"][1]["rsc_memory_bound"] = 500
        with self.assertRaisesRegex(C.SupplyUnknown, "mixed_resource_packing"):
            C.supply(db, [h], "cpu")
        h["memory_bytes"] = 1100
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 2, "eligible": 2})

    def test_fractional_gpu_memory_requires_provable_single_device_packing(self):
        db, h = database(), host()
        h.update(cpus=2, idle_cpu=2, gpu_devices={"intel_gpu": 1}, gpu_memory={"intel_gpu": 1000})
        h["versions"][0]["gpu_count"] = .5
        db["plans"]["intel"].update(ngpus=".5", gpu_ram_used_mb=".0006")
        db["units"].append(dict(db["units"][0], id=6))
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
        h["gpu_memory"]["intel_gpu"] = 1200
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 2})
        for evidence in ({"gpu_devices": {"intel_gpu": 2}},
                         {"used_gpu": {"intel_gpu": .5}},
                         {"gpu_memory": {}}, {"gpu_devices": {}}):
            with self.subTest(evidence=evidence), self.assertRaisesRegex(C.SupplyUnknown, "gpu_memory_packing"):
                C.supply(db, [h | evidence], "gpu")

    def test_minimum_gpu_ram_is_the_task_reservation_unless_explicitly_overridden(self):
        db, h = database(), host()
        h.update(cpus=2, idle_cpu=2, gpu_devices={"intel_gpu": 1}, gpu_memory={"intel_gpu": 8e9})
        h["versions"][0]["gpu_count"] = .5
        db["plans"]["intel"].update(ngpus=".5", min_gpu_ram_mb="6000")
        db["units"].append(dict(db["units"][0], id=6))
        for explicit in (None, "0"):
            if explicit is not None:
                db["plans"]["intel"]["gpu_ram_used_mb"] = explicit
            with self.subTest(explicit=explicit):
                self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
                for evidence in ({"gpu_devices": {"intel_gpu": 2}},
                                 {"used_gpu": {"intel_gpu": .5}}):
                    with self.assertRaisesRegex(C.SupplyUnknown, "gpu_memory_packing"):
                        C.supply(db, [h | evidence], "gpu")
        db["plans"]["intel"]["gpu_ram_used_mb"] = "1000"
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 2})

    def test_maximum_gpu_ram_excludes_cards_above_the_ceiling(self):
        # nvidia_vulkan_6gb_8b's max_gpu_ram_mb, in the scheduler's MiB: a 6 GB card is
        # eligible and an 8 GB card, which the full 8B class takes, is not.
        db, h = database(), host()
        h.update(cpus=2, idle_cpu=2, gpu_devices={"intel_gpu": 1})
        db["plans"]["intel"].update(min_gpu_ram_mb="5500", max_gpu_ram_mb="6999")
        for memory, eligible in ((6144 * 1048576, 1), (6999 * 1048576, 1),
                                 (7000 * 1048576, 0), (8192 * 1048576, 0)):
            with self.subTest(memory=memory):
                h["gpu_memory"] = {"intel_gpu": memory}
                profile = C.host_profile(h, h["versions"][0], db)
                self.assertEqual(profile is not None, bool(eligible))
                if eligible:
                    self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})

    def test_gpu_shortage_uses_resource_eligible_capacity_with_empty_or_plentiful_stock(self):
        db, h = database(), host()
        stock = [dict(db["units"][0], id=i) for i in range(2, 10)]
        h["idle_cpu"] = 0
        for units in ([], stock):
            db["units"] = units
            with self.subTest(stock=len(units)):
                self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 0, "eligible": 0})
        h["idle_cpu"] = 1
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 1, "eligible": 1})
        db["units"] = []
        supply = C.supply(db, [h], "gpu")
        self.assertEqual(supply, {"idle": 1, "eligible": 0})
        previous = {}
        for elapsed in range(0, 1801, 60):
            document, previous = F.evaluate({"supply": {"gpu": supply}}, previous,
                                            NOW + elapsed, 1000 + elapsed, "boot", "cfg")
        self.assertEqual(next(c for c in document["checks"] if c["code"] == "gpu_shortage")["state"], "firing")

    def test_candidate_budgets_stop_construction_before_scanning_remaining_stock(self):
        db = database()
        db["plans"]["intel"]["max_wu_id"] = "0"
        # Units of different kinds (here by disk bound): like units are counted once a slot.
        db["units"] = [dict(db["units"][0], id=i, rsc_disk_bound=i) for i in range(2, 102)]
        with patch.object(C, "MAX_MATCH_EDGES", 2), patch.object(C, "eligible", wraps=C.eligible) as eligible:
            with self.assertRaisesRegex(C.SupplyUnknown, "candidate_edge_budget"):
                C.supply(db, [host()], "gpu")
            self.assertEqual(eligible.call_count, 3)
        for unit in db["units"]:
            unit["hosts"] = [9]
        with patch.object(C, "MAX_PROFILE_CHECKS", 2), patch.object(C, "eligible", wraps=C.eligible) as eligible:
            with self.assertRaisesRegex(C.SupplyUnknown, "candidate_scan_budget"):
                C.supply(db, [host()], "gpu")
            self.assertEqual(eligible.call_count, 2)
        db["units"] = []
        with patch.object(C, "MAX_MATCH_EDGES", 2), self.assertRaisesRegex(C.SupplyUnknown, "candidate_slot_budget"):
            C.supply(db, [host(count=3)], "gpu")

    def test_a_deep_queue_of_like_units_costs_the_match_one_unit_a_slot(self):
        # 8 Dec 2026: the queue target is 10,000 unsent workunits. Scanned one by one against every
        # idle slot they spent the candidate budgets and the shortage checks went unknown.
        db = database()
        db["units"] = [{"id": i, "app": "usnm_ocr", "batch": 0, "app_version_num": 0, "hr_class": 0,
                        "assignments": 0, "hosts": [], "unsent": 1, "rsc_memory_bound": 10,
                        "rsc_disk_bound": 10} for i in range(1, 10001)]
        hosts = [host(9), host(10)]
        with patch.object(C, "MAX_MATCH_EDGES", 4), patch.object(C, "eligible", wraps=C.eligible) as eligible:
            self.assertEqual(C.supply(db, hosts, "cpu"), {"idle": 2, "eligible": 2})
            self.assertEqual(eligible.call_count, 4)
        # One unit a slot is not enough when its hosts already hold it: the next of its kind is kept.
        db["units"][0]["hosts"] = [9, 10]
        self.assertEqual(C.supply(db, hosts, "cpu"), {"idle": 2, "eligible": 2})
        self.assertEqual(C.supply(db, [], "cpu"), {"idle": 0, "eligible": 0})

    def test_units_on_each_side_of_a_profile_range_are_kept_apart(self):
        # The only unit inside the plan class's workunit range is the last of 31 otherwise alike.
        db = database()
        inside = dict(db["units"][0], unsent=1)
        db["units"] = [dict(inside, id=i) for i in range(11, 41)] + [inside]
        self.assertEqual([u["id"] for u in C.distinct_stock(db["units"], [(host(), [(version(), (2, 10, 8, 8, {117}))],
                                                                   {"intel_gpu": 1})])], [11, 5])
        self.assertEqual(C.supply(db, [host()], "gpu"), {"idle": 1, "eligible": 1})
        db["units"] = [dict(inside, id=i, batch=b) for i, b in ((3, 7), (4, 9), (6, 8))]
        self.assertEqual(C.supply(db, [host()], "gpu"), {"idle": 1, "eligible": 1})

    def test_the_kept_units_give_the_match_of_the_whole_queue(self):
        # A mixed queue, matched with the kept units and with every unit.
        base = database()["units"][0]
        mixed = []
        for i in range(2, 62):
            mixed.append(dict(base, id=i, batch=8 if i % 5 else 7, unsent=1 + i % 2,
                              hosts=[[], [9], [10], [9, 10]][i % 4], assignments=1 if i % 13 == 0 else 0,
                              hr_class=1 if i % 17 == 0 else 0, rsc_disk_bound=10 if i % 3 else 2000))
        for limit, counts in ((10, (1, 1)), (10, (3, 2)), (40, (2, 4)), (61, (6, 6)), (61, (0, 3))):
            with self.subTest(limit=limit, counts=counts):
                db = database()
                db["plans"]["intel"]["max_wu_id"] = str(limit)
                db["units"] = [dict(u, hosts=list(u["hosts"])) for u in mixed]
                hosts = [host(9, counts[0]) | {"cpus": 8, "idle_cpu": 8}, host(10, counts[1]) | {"cpus": 8, "idle_cpu": 8}]
                kept = C.supply(db, hosts, "gpu")
                with patch.object(C, "distinct_stock", lambda units, prepared: units):
                    self.assertEqual(C.supply(db, hosts, "gpu"), kept)
                self.assertLessEqual(kept["eligible"], kept["idle"])

    def test_the_server_inventory_may_list_a_queue_past_the_10000_job_target(self):
        document = CollectionTests.documents(CollectionTests())["/server"]
        unit = document["units"][0]
        for rows in (8001, 24000):
            document["units"] = [dict(unit, id=i) for i in range(1, rows + 1)]
            C.fresh(document, NOW, "server")
        document["units"].append(dict(unit, id=24001))
        with self.assertRaisesRegex(ValueError, "inventory limit"):
            C.fresh(document, NOW, "server")

    def test_shared_results_and_one_replica_per_host_are_not_double_counted(self):
        db = database()
        h = host(9, 2) | {"cpus": 2, "idle_cpu": 2}
        self.assertEqual(C.supply(db, [h], "gpu"), {"idle": 2, "eligible": 1})
        self.assertEqual(C.supply(db, [host(9), host(10)], "gpu"), {"idle": 2, "eligible": 2})
        db["units"][0]["unsent"] = 1
        self.assertEqual(C.supply(db, [host(9), host(10)], "gpu")["eligible"], 1)

    def test_a_host_with_an_older_installed_version_still_counts_for_the_loaded_one(self):
        # #1687: on 9 Nov 107 was published while hosts had only 106 installed. That made
        # host_profile None, "host application eligibility unavailable", and collection fired.
        db, h = database(), host()
        db["units"][0].update(app="usnm_ocr", app_version_num=0, batch=0, id=1)
        newer = dict(version("usnm_ocr", "docker", None), version_num=118)
        db["versions"].append(newer)
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        # Units pinned to the installed 117 aren't sent once 118 outranks it: the shortage is real.
        db["units"][0]["app_version_num"] = 117
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 0})
        db["units"][0]["app_version_num"] = 118
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        # With min_version at 117 the feeder loads both, and either pin is sent.
        db["minimum_versions"]["usnm_ocr"] = 117
        for pin in (0, 117, 118):
            db["units"][0]["app_version_num"] = pin
            self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        db["minimum_versions"]["usnm_ocr"] = 118
        db["units"][0]["app_version_num"] = 117
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 0})
        # Holding 118 (deprecated, so not listed) brings 117 back.
        db["minimum_versions"]["usnm_ocr"] = 0
        db["versions"].remove(newer)
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        # A host with only the held 118 installed counts for 117, its platform and plan class's.
        h["versions"][1] = dict(h["versions"][1], version_num=118)
        self.assertEqual(C.supply(db, [h], "cpu"), {"idle": 1, "eligible": 1})
        # Nothing published for its platform: still unavailable, never a healthy zero.
        db["versions"] = [v for v in db["versions"] if v["app"] != "usnm_ocr"]
        with self.assertRaisesRegex(ValueError, "eligibility unavailable"):
            C.supply(db, [h], "cpu")

    def test_policy_host_batch_memory_platform_and_version_constraints(self):
        for field, value in [("id", 11), ("batch", 2), ("hosts", [9]),
                             ("app_version_num", 118), ("app_version_num", 116),
                             ("assignments", 1), ("hr_class", 2),
                             ("rsc_memory_bound", 1001), ("rsc_disk_bound", 1001)]:
            db = database()
            db["units"][0][field] = value
            with self.subTest(field=field):
                self.assertEqual(C.supply(db, [host()], "gpu")["eligible"], 0)
        db = database()
        db["plans"]["intel"]["min_wu_id"] = "2"
        db["plans"]["intel"]["max_wu_id"] = "0"
        self.assertEqual(C.supply(db, [host()], "gpu")["eligible"], 1)
        db["plans"]["intel"]["max_wu_id"] = "1"
        self.assertEqual(C.supply(db, [host()], "gpu")["eligible"], 0)
        db["plans"]["intel"]["project_prefs_tag"] = "opt_in"
        with self.assertRaises(ValueError):
            C.supply(db, [host()], "gpu")

    def test_no_gpu_is_zero_capacity_not_unknown_and_no_versions_is_unknown(self):
        h = host()
        h["idle_gpu"] = {}
        self.assertEqual(C.supply(database(), [h], "gpu"), {"idle": 0, "eligible": 0})
        h = host()
        h["versions"] = []
        with self.assertRaises(ValueError):
            C.supply(database(), [h], "gpu")

    def test_account_app_selection_and_venue_are_authoritative(self):
        apps = [{"id": 1, "name": "usnm_ocr"}, {"id": 6, "name": "usnm_qwen"}]
        rows = [{"id": 9, "venue": "home", "project_prefs": """<project_preferences>
<apps_selected><app_id>1</app_id></apps_selected>
<venue name="home"><apps_selected><app_id>6</app_id></apps_selected><no_cuda>1</no_cuda></venue>
</project_preferences>"""}]
        preferences = C.host_preferences(rows, apps)
        self.assertEqual(preferences["9"], {"apps": ["usnm_qwen"], "blocked": ["NVIDIA"], "fallback": False})
        db = database()
        db["host_preferences"] = preferences
        self.assertEqual(C.supply(db, [host()], "cpu"), {"idle": 0, "eligible": 0})

    def test_stock_nested_project_specific_preferences_override_the_default_venue(self):
        apps = [{"id": 1, "name": "usnm_ocr"}, {"id": 6, "name": "usnm_qwen"}]
        raw = """<project_preferences>
<project_specific><apps_selected><app_id>1</app_id></apps_selected></project_specific>
<venue name="home"><no_cuda>1</no_cuda><project_specific>
<apps_selected><app_id>6</app_id></apps_selected>
<allow_non_preferred_apps>0</allow_non_preferred_apps>
</project_specific></venue></project_preferences>"""
        row = {"id": 9, "venue": "home", "project_prefs": raw}
        prefs = C.host_preferences([row], apps)
        self.assertEqual(prefs["9"], {"apps": ["usnm_qwen"], "blocked": ["NVIDIA"], "fallback": False})
        db = database() | {"host_preferences": prefs}
        self.assertEqual(C.supply(db, [host()], "cpu"), {"idle": 0, "eligible": 0})
        self.assertEqual(C.supply(db, [host()], "gpu"), {"idle": 1, "eligible": 1})
        row["venue"] = ""
        self.assertEqual(C.host_preferences([row], apps)["9"]["apps"], ["usnm_ocr"])
        row.update(venue="home", project_prefs=raw.replace(
            "<allow_non_preferred_apps>0", "<allow_non_preferred_apps>1"))
        db["host_preferences"] = C.host_preferences([row], apps)
        self.assertTrue(db["host_preferences"]["9"]["fallback"])
        with self.assertRaisesRegex(ValueError, "non-preferred fallback"):
            C.supply(db, [host()], "gpu")
        row["project_prefs"] = raw.replace("<venue name=\"home\">", '<venue name="home"><apps_selected/>')
        with self.assertRaisesRegex(ValueError, "ambiguous project-specific"):
            C.host_preferences([row], apps)


class ControllerTests(unittest.TestCase):
    def observe(self, events=(), native=(), **status):
        properties = {"LoadState": "loaded", "SubState": "dead", "Result": "success",
                      "ExecMainStartTimestampMonotonic": 100000000,
                      "ExecMainExitTimestampMonotonic": 120000000}
        properties.update(status)
        entries = [{"__REALTIME_TIMESTAMP": str(at * 1000000), **entry} for at, entry in native]
        entries.extend({
            "__REALTIME_TIMESTAMP": str(at * 1000000), "MESSAGE": json.dumps(event),
        } for at, event in events)
        journal = "\n".join(json.dumps(entry) for entry in
                            sorted(entries, key=lambda e: int(e["__REALTIME_TIMESTAMP"]))).encode()
        systemd = "\n".join(f"{key}={value}" for key, value in properties.items()).encode()
        with patch.object(C, "run", side_effect=[journal, systemd]), \
                patch.object(C.time, "time", return_value=NOW):
            return C.controller("usnm-boinc-priority-controller.service")

    def run_lines(self, *runs):
        """Journal entries for finished controller runs: (end, invocation or None, outcome),
        outcome "ok", "slow", "failed" (a JSON failure line and systemd's line a second later)
        or "native" (systemd's line alone)."""
        entries = []
        for at, invocation, outcome in runs:
            # (json id, systemd id) for a run whose lines carry different ids.
            invocation, native_id = invocation if isinstance(invocation, tuple) else (invocation, invocation)
            ids = {"_SYSTEMD_INVOCATION_ID": invocation} if invocation else {}
            if outcome in ("ok", "slow"):
                entries.append((at, {**ids, "MESSAGE": json.dumps({"event": "boinc_batch_tick", "timings": {
                    "tick_seconds": 901 if outcome == "slow" else 30}})}))
            if outcome == "failed":
                entries.append((at, {**ids, "MESSAGE": json.dumps({"event": "boinc_batch_failure", "error": "x",
                                                                     "timings": {"tick_seconds": 30}})}))
            if outcome in ("failed", "native"):
                entries.append((at + 1, {"MESSAGE_ID": "d9b373ed55a64feb8242e02dbe79a49c",
                                         "UNIT": "usnm-boinc-priority-controller.service",
                                         "UNIT_RESULT": "exit-code", "MESSAGE": "Failed.",
                                         **({"INVOCATION_ID": native_id} if native_id else {})}))
        return entries

    def test_failed_in_a_row_counts_finished_runs_since_the_last_good_one(self):
        for runs, expected in (
                # Each run's JSON and systemd lines are one run, with or without invocation ids.
                ([(NOW - 900, "a", "ok"), (NOW - 600, "b", "failed")], 1),
                ([(NOW - 900, None, "ok"), (NOW - 600, None, "failed")], 1),
                # Mixed: the JSON line without an id and systemd's with one are still one run.
                ([(NOW - 900, "a", "ok"), (NOW - 600, ("", "b"), "failed")], 1),
                ([(NOW - 900, "a", "failed"), (NOW - 600, "b", "failed")], 2),
                ([(NOW - 900, None, "failed"), (NOW - 600, None, "native")], 2),
                # A slow run is not a failure (tick_trend judges durations).
                ([(NOW - 900, "a", "slow"), (NOW - 600, "b", "failed")], 1),
                ([(NOW - 900, "a", "slow"), (NOW - 600, "b", "slow")], 0),
                # A good run between failures starts the count again.
                ([(NOW - 1200, "a", "failed"), (NOW - 900, "b", "ok"), (NOW - 600, "c", "failed")], 1),
                ([(NOW - 1200, "a", "failed"), (NOW - 900, "b", "failed"), (NOW - 600, "c", "ok")], 0)):
            with self.subTest(runs=runs):
                tick = self.observe(native=self.run_lines(*runs))
                self.assertEqual(tick["failed_in_a_row"], expected)

    def test_a_failed_controller_whose_runs_left_the_window_is_unknown(self):
        # Failed twice, then stopped: those runs aged out, so its count can't be trusted.
        with self.assertRaisesRegex(ValueError, "no recent completed controller tick"):
            self.observe(native=self.run_lines((NOW - 3000, "a", "failed")), SubState="failed", Result="exit-code")
        with self.assertRaisesRegex(ValueError, "no recent completed controller tick"):
            self.observe(SubState="failed", Result="exit-code")
        tick = self.observe(native=self.run_lines((NOW - 900, "a", "failed"), (NOW - 300, "b", "failed")),
                            SubState="failed", Result="exit-code")
        self.assertEqual((tick["ok"], tick["failed_in_a_row"]), (False, 2))

    def test_a_streak_without_the_maintenance_time_is_rejected(self):
        document = {"schema_version": 1, "source": "controller", "observed_at": NOW,
                    "tick": {"ok": True, "seconds": 1, "finished_at": NOW, "failed_in_a_row": 0}}
        with self.assertRaisesRegex(ValueError, "invalid integer"):
            C.fresh(document, NOW, "controller")
        document["tick"]["maintenance_failure_at"] = 0
        C.fresh(document, NOW, "controller")

    def test_three_failures_between_observations_fire_and_a_recovery_clears(self):
        previous, states = {}, []
        for elapsed, runs in ((0, [(NOW - 900, "a", "ok")]),
                              (60, [(NOW - 900, "a", "ok"), (NOW - 600, "b", "failed"), (NOW - 300, "c", "failed"),
                                    (NOW - 30, "d", "failed")]),
                              (660, [(NOW - 600, "b", "failed"), (NOW - 30, "d", "failed"), (NOW + 600, "e", "ok")])):
            with patch.object(C.time, "time", return_value=NOW + elapsed):
                tick = self.observe(native=self.run_lines(*runs))
            document, previous = F.evaluate({"tick": tick}, previous, NOW + elapsed, 1000 + elapsed, "boot", "cfg")
            previous = json.loads(json.dumps(previous))
            states.append(next(c for c in document["checks"] if c["code"] == "controller_tick")["state"])
        self.assertEqual(states, ["healthy", "firing", "healthy"])

    def test_journal_read_keeps_long_tick_lines(self):
        # journalctl -o json nulls fields over 4096 bytes unless --all is given; a real
        # successful tick line is about 5.5 KB, so without it only failures were visible.
        events = [(NOW - 5, {"event": "boinc_batch_tick", "timings": {"tick_seconds": 1}})]
        with patch.object(C, "run") as run:
            run.side_effect = [b"\n".join(json.dumps({"__REALTIME_TIMESTAMP": str(at * 1000000),
                                                      "MESSAGE": json.dumps(event)}).encode()
                                          for at, event in events),
                               b"LoadState=loaded\nSubState=dead\nResult=success\n"
                               b"ExecMainStartTimestampMonotonic=1\nExecMainExitTimestampMonotonic=2"]
            with patch.object(C.time, "time", return_value=NOW):
                tick = C.controller("usnm-boinc-priority-controller.service")
        self.assertIn("--all", run.call_args_list[0].args[0])
        self.assertIs(tick["ok"], True)

    def test_native_failures_survive_successful_or_running_restart_and_acknowledgement(self):
        for message_id, field, result in (
            ("d9b373ed55a64feb8242e02dbe79a49c", "UNIT_RESULT", "exit-code"),
            ("be02cf6855d2428ba40df7e9d022f03d", "JOB_RESULT", "dependency"),
        ):
            for running in (False, True):
                with self.subTest(message_id=message_id, running=running):
                    entry = {"MESSAGE_ID": message_id, "UNIT": "usnm-boinc-priority-controller.service",
                             field: result, "MESSAGE": "Native failure without application JSON or timings."}
                    events = [(NOW - 5, {"event": "boinc_batch_tick", "timings": {"tick_seconds": 1}})]
                    status = {"SubState": "running", "ExecMainStartTimestampMonotonic": 1000000000,
                              "ExecMainExitTimestampMonotonic": 0} if running else {}
                    with patch.object(C.time, "clock_gettime", return_value=1001):
                        tick = self.observe(events, native=[(NOW - 10, entry)], **status)
                    self.assertEqual(tick["last_failure_at"], NOW - 10)
                    self.assertEqual(tick["controller_failure_at"], NOW - 10)
                    # Counted once, as the first of two (test_feed_status): not firing on its own.
                    previous = {}
                    for elapsed, expected in ((0, "healthy"), (60, "healthy")):
                        document, previous = F.evaluate({"tick": tick}, previous, NOW + elapsed,
                                                        1000 + elapsed, "boot", "cfg")
                        self.assertEqual(next(c for c in document["checks"]
                                              if c["code"] == "controller_tick")["state"], expected)
                        previous = json.loads(json.dumps(previous))

    def test_native_failure_identity_and_invalid_evidence(self):
        events = [(NOW - 5, {"event": "boinc_batch_tick", "timings": {"tick_seconds": 1}})]
        entry = {"MESSAGE_ID": "d9b373ed55a64feb8242e02dbe79a49c",
                 "UNIT": "unrelated.service", "UNIT_RESULT": "exit-code", "MESSAGE": "Failed."}
        self.assertEqual(self.observe(events, native=[(NOW - 10, entry)])["last_failure_at"], 0)
        entry["UNIT"] = "usnm-boinc-priority-controller.service"
        del entry["UNIT_RESULT"]
        with self.assertRaisesRegex(ValueError, "invalid native controller failure evidence"):
            self.observe(events, native=[(NOW - 10, entry)])
        entry["MESSAGE_ID"] = "0e4284a0caca4bfc81c0bb6786972673"
        entry["UNIT_RESULT"] = "exec-condition"
        self.assertEqual(self.observe(events, native=[(NOW - 10, entry)])["last_failure_at"], 0)

    def test_running_tick_uses_systemd_clock_despite_prior_suspend(self):
        # Past the 15-minute limit a running tick waits; past the hour's hang limit it fires (#1698).
        for elapsed, expected in ((10, "healthy"), (901, "healthy"), (3600, "healthy"), (3601, "firing")):
            with self.subTest(elapsed=elapsed), \
                    patch.object(C.time, "CLOCK_BOOTTIME", -1, create=True), \
                    patch.object(C.time, "clock_gettime", side_effect=lambda clock:
                                 1000 + elapsed + (7200 if clock != C.time.CLOCK_MONOTONIC else 0)):
                tick = self.observe(SubState="running", ExecMainStartTimestampMonotonic=1000000000,
                                    ExecMainExitTimestampMonotonic=0)
                self.assertEqual(tick["seconds"], elapsed)
                document, _ = F.evaluate({"tick": tick}, {}, NOW, 1000 + elapsed, "boot", "cfg")
                self.assertEqual(next(c for c in document["checks"]
                                      if c["code"] == "controller_tick")["state"], expected)

    def test_a_failure_nothing_follows_stays_evidence_through_the_wait_and_then_fires(self):
        # Review: one failed main tick and no run after it. Past the 900 s freshness the source
        # used to go unknown (controller_tick unknown, `collection` alerting during the wait);
        # it is kept through the 30-minute wait and fires when that runs out, then goes unknown.
        failure = {"event": "boinc_batch_failure", "schema_version": 1, "error": "handoff/claim failed",
                   "timings": {"tick_seconds": 572}}
        status = {"SubState": "failed", "Result": "exit-code"}
        for age, expected in ((1000, "healthy"), (1799, "healthy"), (1800, "firing"), (2699, "firing")):
            with self.subTest(age=age):
                tick = self.observe([(NOW - age, {**failure, "at": NOW - age})], **status)
                self.assertEqual((tick["ok"], tick["failed_in_a_row"]), (False, 1))
                document = {"schema_version": 1, "source": "controller", "observed_at": NOW, "tick": tick}
                C.fresh(document, NOW, "controller")
                checks, _ = F.evaluate({"tick": tick}, {}, NOW, 1000, "boot", "cfg")
                # Judged, never unknown, so the controller adds nothing to `collection`.
                state = {c["code"]: c["state"] for c in checks["checks"]}
                self.assertEqual(state["controller_tick"], expected)
        with self.assertRaises(C.NoRecentTick):
            self.observe([(NOW - 2701, {**failure, "at": NOW - 2701})], **status)

    def test_a_plan_skipped_since_its_failure_waits_for_its_next_real_tick(self):
        # 28 Nov: native-feed-7 failed once, then every run was skipped for a held-page archive.
        # Those runs exited 0 without a tick line: the failure stayed newest, none succeeded in the
        # window, and plan_tick fired for hours on a plan that had not run since.
        failure = {"event": "boinc_batch_failure", "schema_version": 1, "at": NOW - 800,
                   "error": "uncertain server submission blocks fresh allocation",
                   "timings": {"tick_seconds": 57}}
        skipped = {"event": "boinc_batch_skipped", "schema_version": 1, "at": NOW - 60,
                   "plan": "native-feed-7", "reason": "held_archive_running"}
        failed = self.observe([(NOW - 800, failure)])
        self.assertIsNone(failed["skipped_at"])
        tick = self.observe([(NOW - 800, failure), (NOW - 60, skipped)])
        self.assertEqual((tick["failed_in_a_row"], tick["last_ok_at"], tick["skipped_at"]), (1, None, NOW - 60))
        # 30 minutes after the failure (evaluated then, on the same reading), only the unskipped fires.
        for facts_tick, expected in ((failed, "firing"), (tick, "healthy")):
            document, _ = F.evaluate({"tick": facts_tick}, {}, NOW + 1000, 1000, "boot", "cfg")
            self.assertEqual(next(c for c in document["checks"] if c["code"] == "controller_tick")["state"],
                             expected)
        # The plan's next real tick that fails again counts: no success since the skip, and 30
        # minutes since that failure.
        again = self.observe([(NOW - 4000, failure), (NOW - 3000, skipped), (NOW - 10, failure)])
        self.assertEqual((again["failed_in_a_row"], again["skipped_at"]), (2, NOW - 3000))
        for at, expected in ((NOW, "healthy"), (NOW + 1790, "firing")):
            document, _ = F.evaluate({"tick": again}, {}, at, 1000, "boot", "cfg")
            self.assertEqual(next(c for c in document["checks"] if c["code"] == "controller_tick")["state"],
                             expected)

    def test_failure_without_timings_survives_systemd_fallback_and_recovery(self):
        events = [(NOW - 10, {"event": "boinc_batch_failure", "schema_version": 1,
                             "at": NOW - 10, "error": "fixture early failure"})]
        failed = self.observe(events, SubState="failed", Result="exit-code")
        self.assertEqual(core(failed), {"ok": False, "seconds": 20, "finished_at": NOW, "last_failure_at": NOW - 10,
                                  "controller_failure_at": NOW - 10, "maintenance_failure_at": 0,
                                  "failed_in_a_row": 1})
        self.assertIsNone(failed["last_ok_at"])
        events.append((NOW - 5, {"event": "boinc_batch_tick", "schema_version": 1,
                                "at": NOW - 5, "timings": {"tick_seconds": 12}}))
        recovered = self.observe(events)
        self.assertEqual(core(recovered), {"ok": True, "seconds": 12, "finished_at": NOW - 5, "last_failure_at": NOW - 10,
                                     "controller_failure_at": NOW - 10, "maintenance_failure_at": 0,
                                     "failed_in_a_row": 0})
        self.assertEqual(recovered["last_ok_at"], NOW - 5)
        # One failed tick that the next recovers doesn't fire (three in a row do: test_feed_status).
        previous = {}
        for elapsed, expected in ((0, "healthy"), (60, "healthy")):
            document, previous = F.evaluate({"tick": recovered}, previous, NOW + elapsed,
                                            1000 + elapsed, "boot", "cfg")
            self.assertEqual(next(c for c in document["checks"]
                                  if c["code"] == "controller_tick")["state"], expected)

    def test_a_slow_tick_is_not_a_failure_whatever_follows_it(self):
        # A tick over the 15-minute limit finished: it counts for tick_trend, not as a failed run, and
        # it is a success for "no success for 30 minutes".
        for seconds in (900, 901, 2400):
            for running in (False, True):
                with self.subTest(seconds=seconds, running=running):
                    events = [(NOW - 10, {"event": "boinc_batch_tick", "schema_version": 1,
                                         "timings": {"tick_seconds": seconds}})]
                    status = {}
                    if running:
                        status = {"SubState": "running", "ExecMainStartTimestampMonotonic": 1000000000,
                                  "ExecMainExitTimestampMonotonic": 0}
                    else:
                        events.append((NOW - 5, {"event": "boinc_batch_tick", "schema_version": 1,
                                                "timings": {"tick_seconds": 1}}))
                    with patch.object(C.time, "clock_gettime", return_value=1001):
                        tick = self.observe(events, **status)
                    self.assertEqual((tick["last_failure_at"], tick["failed_in_a_row"]), (0, 0))
                    self.assertEqual(tick["last_ok_at"], NOW - 5 if not running else NOW - 10)
                    previous = {}
                    for elapsed in (0, 60):
                        document, previous = F.evaluate({"tick": tick}, previous, NOW + elapsed,
                                                        1000 + elapsed, "boot", "cfg")
                        checked = next(c for c in document["checks"] if c["code"] == "controller_tick")
                        self.assertEqual(checked["state"], "healthy")
                        previous = json.loads(json.dumps(previous))


class FailureReasonTests(unittest.TestCase):
    """#1698: the newest failure's class and its repeats, never its text."""

    def observe(self, events):
        return ControllerTests.observe(self, events)

    def failure(self, error):
        return {"event": "boinc_batch_failure", "schema_version": 1, "error": error,
                "timings": {"tick_seconds": 30}}

    def test_scheduler_errors_map_to_a_fixed_class(self):
        for error, expected in (
                ("dispatch inventory limit; reconcile drained journals", "cap_reached"),
                ("too many claimed pages; archive drained history first", "cap_reached"),
                ("page 1234 is already allocated to another plan (queue-feed-10); reconcile the allocation "
                 "before export (archive_history.py reconcile, #1685)", "ownership_conflict"),
                ("claimed a page already in this plan with a different message", "ownership_conflict"),
                ("hand-off storage failed; inspect the execution privately before retrying", "handoff_failed"),
                ("hand-off storage read failed: TimeoutError", "handoff_failed"),
                ("bridge/submit failed; inspect the execution privately before retrying", "step_failed"),
                ("handoff/collect failed; inspect the execution privately before retrying", "step_failed"),
                ("server status fetch failed; inspect the endpoint privately", "status_fetch"),
                ("BlockingIOError", "lock_busy"),
                ("stale/concurrent inventory; another controller may be active", "lock_busy"),
                ("uncertain server submission blocks fresh allocation", "uncertain_submission"),
                ("terminal BOINC failure: p1 (job abc); dead-letter it with --dead-letter-failed (#1154) "
                 "or reconcile it by hand", "terminal_failure"),
                ("a result is held for review", "held_result"),
                ("immutable allocation changed; drain/reconcile before an operator migration", "other"),
                (None, "other"), (42, "other")):
            with self.subTest(error=error):
                self.assertEqual(C.failure_reason(error), expected)
                self.assertIn(expected, C.FAILURE_REASONS)

    def test_failure_step_is_a_listed_label_never_the_text(self):
        for error, expected in (
                ("handoff/read-journals failed; inspect the execution privately before retrying", "handoff/read-journals"),
                ("handoff/lock-acquire failed; inspect the execution privately before retrying", "handoff/lock-acquire"),
                ("bridge/batch-inventory failed; inspect the execution privately before retrying", "bridge/batch-inventory"),
                ("cached scan push failed; inspect the execution privately before retrying", "scan-push"),
                ("batch journal inventory failed; inspect the execution privately before retrying", "journal-inventory"),
                ("bridge/made-up-step failed; inspect the execution privately before retrying", "other"),
                ("hand-off storage failed; inspect the execution privately before retrying", None),
                ("a result is held for review", None), (None, None), (42, None)):
            with self.subTest(error=error):
                self.assertEqual(C.failure_step(error), expected)
                self.assertIn(expected or "other", C.FAILURE_STEPS)
        tick = {"ok": True, "seconds": 1, "finished_at": NOW, "step": "handoff/claim"}
        for key, bad in (("step", "handoff/claim failed: free text"), ("last_hour_step", "x")):
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, "failure step"):
                    C.validate_tick({**tick, key: bad}, NOW)

    def test_reason_and_same_error_in_a_row_without_the_text(self):
        cap = "dispatch inventory limit; reconcile drained journals"
        ok = {"event": "boinc_batch_tick", "timings": {"tick_seconds": 30}}
        tick = self.observe([(NOW - 1200, ok), (NOW - 900, self.failure(cap)), (NOW - 600, self.failure(cap)),
                             (NOW - 300, self.failure(cap))])
        self.assertEqual((tick["failed_in_a_row"], tick["reason"], tick["same_error_in_a_row"]),
                         (3, "cap_reached", 3))
        self.assertNotIn("reconcile", json.dumps(tick))
        document, _ = F.evaluate({"tick": tick}, {}, NOW, 1000, "boot", "cfg")
        checked = next(c for c in document["checks"] if c["code"] == "controller_tick")
        self.assertEqual((checked["state"], checked["reason"], checked["sticky"]), ("firing", "cap_reached", True))
        self.assertNotIn("reconcile", json.dumps(document))
        # The same error naming another page still repeats; another error stops the count.
        conflict = "page %d is already allocated to another plan (queue-feed-10); reconcile"
        tick = self.observe([(NOW - 900, self.failure(cap)), (NOW - 600, self.failure(conflict % 1)),
                             (NOW - 300, self.failure(conflict % 22))])
        self.assertEqual((tick["failed_in_a_row"], tick["reason"], tick["same_error_in_a_row"]),
                         (3, "ownership_conflict", 2))
        self.assertNotIn("queue-feed-10", json.dumps(tick))
        # A slow run finished: it is a good run, and ends the count like any other.
        slow = {"event": "boinc_batch_tick", "timings": {"tick_seconds": 901}}
        tick = self.observe([(NOW - 900, self.failure(cap)), (NOW - 600, slow), (NOW - 300, self.failure(cap))])
        self.assertEqual((tick["failed_in_a_row"], tick["same_error_in_a_row"]), (1, 1))
        # A good run clears both.
        tick = self.observe([(NOW - 600, self.failure(cap)), (NOW - 300, ok)])
        self.assertEqual((tick["failed_in_a_row"], tick["reason"], tick["same_error_in_a_row"]), (0, None, 0))

    def test_fresh_accepts_only_a_listed_class(self):
        tick = {"ok": False, "seconds": 1, "finished_at": NOW, "failed_in_a_row": 1, "maintenance_failure_at": 0}
        document = {"schema_version": 1, "source": "controller", "observed_at": NOW, "tick": tick}
        C.fresh(document, NOW, "controller")  # a collector from before #1698
        for reason in C.FAILURE_REASONS + (None,):
            C.fresh(document | {"tick": tick | {"reason": reason, "same_error_in_a_row": 1}}, NOW, "controller")
        for bad in ({"reason": "dispatch inventory limit; reconcile drained journals", "same_error_in_a_row": 1},
                    {"reason": "cap_reached"}, {"reason": "cap_reached", "same_error_in_a_row": -1}):
            with self.subTest(bad=bad), self.assertRaises((ValueError, KeyError, TypeError)):
                C.fresh(document | {"tick": tick | bad}, NOW, "controller")


class SignalTests(unittest.TestCase):
    """#1698: cap warnings and the tick line's own fields, from the controller's journal."""

    def observe(self, events):
        return ControllerTests.observe(self, events)

    def tick_line(self, plan, draining=False, published=0, conflicts=0, pending=10, seconds=30):
        return {"event": "boinc_batch_tick", "schema_version": 1, "plan": plan, "draining": draining,
                "newly_published": published, "ownership_conflicts": conflicts, "observed_pending": pending,
                "collection_backlog": 0, "timings": {"tick_seconds": seconds}}

    def warning(self, cap, count, limit=10000):
        return {"event": "boinc_batch_cap_warning", "schema_version": 1, "cap": cap, "count": count,
                "limit": limit, "message": f"{cap} at {count} of {limit}"}

    def test_caps_keep_the_largest_share_in_the_window(self):
        tick = self.observe([(NOW - 900, self.warning("dispatch_journals", 9608)),
                             (NOW - 600, self.warning("dispatch_journals", 9400)),
                             (NOW - 600, self.warning("bridge_journals", 9480)),
                             (NOW - 500, self.warning("bad cap", 9999)),
                             (NOW - 300, self.tick_line("queue-feed-12"))])
        self.assertEqual(tick["caps"], {"dispatch_journals": {"count": 9608, "limit": 10000},
                                        "bridge_journals": {"count": 9480, "limit": 10000}})
        # A warning is not a tick: it neither ends a run nor counts as one.
        self.assertEqual((tick["ok"], tick["failed_in_a_row"]), (True, 0))

    def test_live_plans_report_conflicts_progress_and_the_tick_trend(self):
        lines = [(NOW - 7000, self.tick_line("queue-feed-12", published=4)),
                 (NOW - 3000, self.tick_line("queue-feed-12", conflicts=2)),
                 (NOW - 3000, self.tick_line("queue-feed-11", draining=True, conflicts=9, pending=5400, published=1)),
                 (NOW - 600, self.tick_line("queue-feed-12", conflicts=1, pending=7, seconds=700)),
                 (NOW - 300, self.tick_line("queue-feed-11", draining=True, conflicts=9, pending=5400))]
        tick = self.observe(lines)
        # The latest live tick: a draining plan's conflicts and backlog aren't the live plan's.
        self.assertEqual(tick["ownership_conflicts"], 1)
        self.assertEqual(tick["progress"], {"published_at": NOW - 7000, "first_tick_at": NOW - 7000, "pending": 7})
        # Ticks of the last hour only, every plan's.
        self.assertEqual(tick["tick_p90_s"], 700)
        document = {"schema_version": 1, "source": "controller", "observed_at": NOW, "tick": tick}
        C.fresh(document, NOW, "controller")
        facts = {"tick": tick, "controller_signals": True}
        checks = {c["code"]: c for c in F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")[0]["checks"]}
        self.assertEqual(checks["ownership_conflict"]["state"], "firing")
        self.assertEqual(checks["controller_progress"]["state"], "healthy")  # published 7,000 s ago
        # Four ticks in the hour, median 30 s: far under twice the baseline.
        self.assertEqual((tick["tick_p50_s"], tick["tick_n"]), (30, 4))
        self.assertEqual(checks["tick_trend"]["state"], "healthy")
        checks = {c["code"]: c for c in F.evaluate(facts, {}, NOW + 200, 1000, "boot", "cfg")[0]["checks"]}
        self.assertEqual(checks["controller_progress"]["state"], "firing")
        # A scheduler from before #1685 reports no conflicts: not reported, never zero.
        old = [(at, {k: v for k, v in line.items() if k != "ownership_conflicts"}) for at, line in lines]
        tick = self.observe(old)
        self.assertEqual((tick["ownership_conflicts"], tick["progress"]["pending"]), (None, None))

    def test_a_median_over_twice_the_baseline_pends_the_trend_and_a_rate_comes_from_two_warnings(self):
        lines = [(NOW - 3000, self.tick_line("queue-feed-12", seconds=1500)),
                 (NOW - 1500, self.tick_line("queue-feed-12", seconds=1400)),
                 (NOW - 300, self.tick_line("queue-feed-12", seconds=30)),
                 (NOW - 3000, self.warning("dispatch_journals", 9000)),
                 (NOW - 1200, self.warning("dispatch_journals", 9300)),
                 (NOW - 300, self.warning("dispatch_journals", 9500)),
                 (NOW - 3000, self.warning("claims", 8100)),
                 (NOW - 2900, self.warning("claims", 8000))]
        tick = self.observe(lines)
        self.assertEqual((tick["tick_p50_s"], tick["tick_n"]), (1400, 3))
        # 500 journals in 2,700 s; the first and last warning of the cap, whatever came between.
        self.assertEqual(tick["caps"]["dispatch_journals"], {"count": 9500, "limit": 10000})
        self.assertEqual((tick["cap_rates"], tick["cap_latest"]), ({"dispatch_journals": 666.7}, {"dispatch_journals": 9500}))  # claims: two warnings 100 s apart, no rate
        C.fresh({"schema_version": 1, "source": "controller", "observed_at": NOW, "tick": tick}, NOW, "controller")
        facts = {"tick": tick, "controller_signals": True}
        checks = {c["code"]: c for c in F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")[0]["checks"]}
        self.assertEqual(checks["tick_trend"]["state"], "pending")  # 1,400 s is over 2 x 660 s; fires after an hour
        self.assertEqual((checks["controller_cap"]["state"], checks["controller_cap"]["per_hour"],
                          checks["controller_cap"]["hours_to_cap"]), ("firing", 666.7, 0.7))

    def test_failures_alternating_with_good_ticks_never_fire(self):
        # Copilot on #1699: an 800 s failure between 30 s successes never made a streak. They fire
        # nothing now (#2054: three in a row, or no success for 30 minutes), but every tick's
        # duration still counts in the trend and the hour's failures stay in the line.
        lines = []
        for i in range(12):
            at = NOW - 3300 + 300 * i
            if i % 2:
                lines.append((at, self.tick_line("queue-feed-12")))
            else:
                lines.append((at, {"event": "boinc_batch_failure", "schema_version": 1, "error": "x",
                                   "timings": {"tick_seconds": 800}}))
        tick = self.observe(lines)
        self.assertEqual((tick["failed_in_a_row"], tick["failed_last_hour"], tick["tick_p90_s"]), (0, 6, 800))
        self.assertEqual((tick["reason"], tick["last_hour_reason"]), (None, "other"))
        facts = {"tick": tick, "controller_signals": True}
        checks = {c["code"]: c for c in F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")[0]["checks"]}
        self.assertEqual((checks["controller_tick"]["state"], checks["controller_tick"]["failed_last_hour"]),
                         ("healthy", 6))
        self.assertEqual(checks["tick_trend"]["state"], "healthy")
        # Three in the hour is still below the threshold.
        tick = self.observe(lines[6:])
        self.assertEqual(tick["failed_last_hour"], 3)
        checks = {c["code"]: c for c in F.evaluate({"tick": tick}, {}, NOW, 1000, "boot", "cfg")[0]["checks"]}
        self.assertEqual(checks["controller_tick"]["state"], "healthy")

    def test_fresh_rejects_malformed_signals(self):
        tick = self.observe([(NOW - 300, self.tick_line("queue-feed-12")),
                             (NOW - 200, self.warning("claims", 8100))])
        document = {"schema_version": 1, "source": "controller", "observed_at": NOW, "tick": tick}
        C.fresh(deepcopy(document), NOW, "controller")
        for field, bad in (("caps", {"claims": {"count": 1, "limit": 0}}), ("caps", {"a b": {"count": 1, "limit": 2}}),
                           ("caps", {"claims": {"count": 1}}), ("caps", []),
                           ("ownership_conflicts", -1), ("ownership_conflicts", "1"),
                           ("progress", {"published_at": None}),
                           ("progress", {"published_at": NOW + 99, "first_tick_at": None, "pending": 0}),
                           ("tick_p90_s", float("nan")), ("tick_p90_s", -1)):
            with self.subTest(field=field, bad=bad), self.assertRaises((ValueError, KeyError, TypeError)):
                C.fresh(deepcopy(document) | {"tick": tick | {field: bad}}, NOW, "controller")
        partial = {k: v for k, v in tick.items() if k != "tick_p90_s"}
        with self.assertRaises(KeyError):
            C.fresh(document | {"tick": partial}, NOW, "controller")

    def test_dead_letters_are_the_newest_ticks(self):
        def line(**fields):
            return self.tick_line("queue-feed-12") | fields
        for newest, expected in (({"dead_letters_last_day": 7}, 7), ({}, None), ({"dead_letters_last_day": "7"}, None)):
            tick = self.observe([(NOW - 900, line(dead_letters_last_day=90)), (NOW - 300, line(**newest))])
            self.assertEqual(tick["dead_letters_last_day"], expected)
            document = {"schema_version": 1, "source": "controller", "observed_at": NOW, "tick": tick}
            C.fresh(deepcopy(document), NOW, "controller")
        older = line()  # of a scheduler that reports neither
        del older["ownership_conflicts"]
        tick = self.observe([(NOW - 900, line(dead_letters_last_day=90)), (NOW - 300, older)])
        self.assertIsNone(tick["dead_letters_last_day"])
        # A failed tick says nothing of it.
        failure = {"event": "boinc_batch_failure", "error": "hand-off storage failed"}
        tick = self.observe([(NOW - 900, line(dead_letters_last_day=90)), (NOW - 300, failure)])
        self.assertEqual(tick["dead_letters_last_day"], 90)
        with self.assertRaises(ValueError):
            C.fresh(document | {"tick": tick | {"dead_letters_last_day": -1}}, NOW, "controller")

    def test_the_signal_checks_are_opt_in_in_the_config(self):
        docs = CollectionTests.documents(self)
        config = {"server": "/server", "controller": "/controller"}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertIs(C.collect(config)["controller_signals"], False)
            self.assertIs(C.collect(config | {"controller_signals": True})["controller_signals"], True)
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"controller_signals": value})
            self.assertIsNone(C.collect(config)["dead_letters_a_day"])
            self.assertEqual(C.collect(config | {"dead_letters_a_day": 50})["dead_letters_a_day"], 50)
            for value in (0, True, "50"):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"dead_letters_a_day": value})


class MaintenanceTests(unittest.TestCase):
    """The held-page archive (#835) pauses the controller daily; its failures are the controller's."""

    ARCHIVE = "usnm-boinc-held-archive.service"

    def observe(self, events=(), native=(), archive=None, unit="usnm-boinc-priority-controller.service", **status):
        properties = {"LoadState": "loaded", "SubState": "dead", "Result": "success",
                      "ExecMainStartTimestampMonotonic": 100000000,
                      "ExecMainExitTimestampMonotonic": 120000000}
        properties.update(status)
        entries = [{"__REALTIME_TIMESTAMP": str(at * 1000000), **entry} for at, entry in native]
        entries.extend({"__REALTIME_TIMESTAMP": str(at * 1000000), "MESSAGE": json.dumps(event),
                        "_SYSTEMD_UNIT": unit} for at, unit, event in events)
        journal = "\n".join(json.dumps(entry) for entry in
                            sorted(entries, key=lambda e: int(e["__REALTIME_TIMESTAMP"]))).encode()
        outputs = [journal, "\n".join(f"{k}={v}" for k, v in properties.items()).encode()]
        if archive is not None:
            outputs.append("\n".join(f"{k}={v}" for k, v in archive.items()).encode())
        with patch.object(C, "run", side_effect=outputs) as run, \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            tick = C.controller(unit, (self.ARCHIVE,))
        return tick, run

    def test_both_journals_are_read_and_an_archive_failure_is_the_controllers(self):
        tick_line = (NOW - 5, "usnm-boinc-priority-controller.service",
                     {"event": "boinc_batch_tick", "timings": {"tick_seconds": 3}})
        failure = {"MESSAGE_ID": "d9b373ed55a64feb8242e02dbe79a49c", "UNIT": self.ARCHIVE,
                   "UNIT_RESULT": "exit-code", "MESSAGE": "Failed with result 'exit-code'."}
        tick, run = self.observe([tick_line], native=[(NOW - 60, failure)])
        argv = run.call_args_list[0].args[0]
        self.assertEqual([argv[i + 1] for i, a in enumerate(argv) if a == "-u"],
                         ["usnm-boinc-priority-controller.service", self.ARCHIVE])
        self.assertEqual((tick["ok"], tick["seconds"], tick["last_failure_at"]), (True, 3, NOW - 60))
        self.assertEqual((tick["controller_failure_at"], tick["maintenance_failure_at"]), (0, NOW - 60))
        # The controller kept ticking, so one failed archive is no alert on its own (controller_cap and
        # the missing-tick checks watch what it leaves behind); with no success for 30 minutes it is.
        self.assertEqual(tick["last_ok_at"], NOW - 5)
        for last_ok, expected in ((NOW - 5, "healthy"), (NOW - 1800, "firing")):
            document, _ = F.evaluate({"tick": {**tick, "last_ok_at": last_ok}}, {}, NOW, 1000, "boot", "cfg")
            self.assertEqual(next(c for c in document["checks"] if c["code"] == "controller_tick")["state"], expected)

    def test_the_archives_own_lines_are_not_ticks(self):
        lines = [(NOW - 5, self.ARCHIVE, {"event": "boinc_batch_failure", "error": "not the controller's"}),
                 (NOW - 4, "usnm-boinc-priority-controller.service",
                  {"event": "boinc_batch_tick", "timings": {"tick_seconds": 2}})]
        tick, _ = self.observe(lines)
        self.assertEqual((tick["ok"], tick["last_failure_at"]), (True, 0))

    def test_an_overdue_tick_is_paused_while_the_archive_runs_and_for_15_minutes_after(self):
        old = [(NOW - 3600, "usnm-boinc-priority-controller.service",
                {"event": "boinc_batch_tick", "timings": {"tick_seconds": 2}})]
        for archive, paused in (
                ({"LoadState": "loaded", "SubState": "start", "ExecMainStartTimestampMonotonic": 1000000000,
                  "ExecMainExitTimestampMonotonic": 0}, True),
                ({"LoadState": "loaded", "SubState": "dead", "ExecMainStartTimestampMonotonic": 1000000000,
                  "ExecMainExitTimestampMonotonic": 4200000000}, True),
                ({"LoadState": "loaded", "SubState": "dead", "ExecMainStartTimestampMonotonic": 1000000000,
                  "ExecMainExitTimestampMonotonic": 4000000000}, False),
                ({"LoadState": "not-found"}, False)):
            with self.subTest(archive=archive):
                if paused:
                    tick, _ = self.observe(old, archive=archive)
                    self.assertEqual(core(tick), {"ok": None, "seconds": 0, "finished_at": NOW, "last_failure_at": 0,
                                            "controller_failure_at": 0, "maintenance_failure_at": 0,
                                            "failed_in_a_row": 0, "paused_by": self.ARCHIVE})
                    document, _ = F.evaluate({"tick": tick}, {}, NOW, 1000, "boot", "cfg")
                    self.assertEqual(next(c for c in document["checks"]
                                          if c["code"] == "controller_tick")["state"], "healthy")
                else:
                    with self.assertRaisesRegex(ValueError, "no recent completed controller tick"):
                        self.observe(old, archive=archive)

    def test_another_plans_unit_is_not_the_live_plans(self):
        # One unit per plan (#1690): a native or draining plan's failed ticks, in its own unit,
        # never count towards the live plan's streak, and systemd is asked about the live unit.
        main = "usnm-boinc-priority-controller@main.service"
        native = "usnm-boinc-priority-controller@native-feed-3.service"
        lines = [(NOW - 300 + n, native, {"event": "boinc_batch_failure", "error": "hand-off storage failed"})
                 for n in range(3)]
        lines.append((NOW - 4, main, {"event": "boinc_batch_tick", "timings": {"tick_seconds": 2}}))
        tick, run = self.observe(lines, unit=main)
        self.assertEqual((tick["ok"], tick["failed_in_a_row"], tick["controller_failure_at"]), (True, 0, 0))
        self.assertEqual(run.call_args_list[1].args[0][:3], ["systemctl", "show", main])

    def test_the_live_plans_unit_is_the_default(self):
        with patch.object(C, "controller", return_value={"ok": True}) as controller, \
                tempfile.TemporaryDirectory() as folder:
            self.assertEqual(C.main(["controller", "--output", str(Path(folder) / "controller.json")]), 0)
        controller.assert_called_once_with("usnm-boinc-priority-controller@main.service", (), fresh_s=900)

    def test_archive_runs_are_each_archive_units_latest_run_without_its_name(self):
        # #835: main's archive, a native plan's and a hand-run one. Monotonic 5000 is NOW.
        listing = ("usnm-boinc-held-archive.service loaded inactive dead Archive\n"
                   "usnm-boinc-held-archive-native-feed-4.service loaded activating start Archive\n"
                   "usnm-held-archive-queue-feed-11.service loaded inactive dead Archive\n"
                   "usnm-boinc-held-archive.timer loaded active waiting Archive\n"
                   "usnm-boinc-archive-report.service loaded inactive dead Report\n").encode()

        def show(sub, start, end, load="loaded"):
            return (f"LoadState={load}\nSubState={sub}\nExecMainStartTimestampMonotonic={start}\n"
                    f"ExecMainExitTimestampMonotonic={end}\n").encode()
        outputs = {"usnm-boinc-held-archive.service": show("dead", 1000000000, 4000000000),
                   "usnm-boinc-held-archive-native-feed-4.service": show("start", 4400000000, 0),
                   "usnm-held-archive-queue-feed-11.service": show("dead", 0, 0)}

        def run(argv, **_):
            return listing if argv[1] == "list-units" else outputs[argv[2]]
        with patch.object(C, "run", side_effect=run) as called, \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            runs = C.archive_runs((self.ARCHIVE,))
        # The one that never ran is left out; neither the timer nor the report is an archive.
        self.assertEqual(runs, [[NOW - 4000, NOW - 1000], [NOW - 600, None]])
        self.assertEqual(sorted(c.args[0][2] for c in called.call_args_list if c.args[0][1] == "show"),
                         sorted(outputs))
        document = {"schema_version": 1, "source": "controller", "observed_at": NOW,
                    "tick": {"ok": True, "seconds": 5, "finished_at": NOW}, "archive_runs": runs}
        C.fresh(deepcopy(document), NOW, "controller")
        for bad in ({}, [[NOW]], [[NOW + 1, None]], [[NOW - 5, NOW - 6]], [[NOW - 5, NOW + 1]], [["1", None]],
                    [[NOW - 5, NOW, "other"]], [[NOW - 5, NOW, False]], [[NOW, None]] * (C.MAX_ARCHIVE_RUNS + 1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                C.fresh(deepcopy(document) | {"archive_runs": bad}, NOW, "controller")

    def test_archive_runs_report_one_entry_for_a_run_two_units_share(self):
        listing = ("usnm-boinc-held-archive.service loaded inactive dead Archive\n"
                   "usnm-boinc-held-archive@main.service loaded activating start Archive\n").encode()
        shown = (b"LoadState=loaded\nSubState=start\nExecMainStartTimestampMonotonic=4400000000\n"
                 b"ExecMainExitTimestampMonotonic=0\n")

        def run(argv, **_):
            return listing if argv[1] == "list-units" else shown
        with patch.object(C, "run", side_effect=run), \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            self.assertEqual(C.archive_runs(), [[NOW - 600, None]])

    def test_archive_runs_report_an_alongside_runs_pause_not_its_bridge_step(self):
        # held-archive.sh --alongside pauses the controller for the dispatch only. Counting the
        # whole run would excuse usnm_ocr_no_work while the controller ticks.
        kind = C.ARCHIVE_PAUSE
        cases = {  # invocation: (systemd's state, start and end, result, the file, the entry)
            "a" * 32: ("start", 4000, 0, "success", f"{NOW - 900} {NOW - 700}\n", [NOW - 900, NOW - 700, kind]),
            "b" * 32: ("start", 4100, 0, "success", f"{NOW - 100}\n", [NOW - 100, None, kind]),
            "c" * 32: ("start", 4200, 0, "success", "", None),  # nothing paused yet
            "d" * 32: ("dead", 1000, 4000, "success", f"{NOW - 3500} {NOW - 3300}\n",
                       [NOW - 3500, NOW - 3300, kind]),
            "e" * 32: ("dead", 1100, 4001, "exit-code", f"{NOW - 3400}\n", [NOW - 3400, NOW - 999, True]),
            # A file it can't make sense of counts the whole run, as no file does.
            "f" * 32: ("dead", 1200, 4002, "success", "soon\n", [NOW - 3800, NOW - 998]),
            "1" * 32: ("dead", 1300, 4003, "success", f"{NOW - 1010} {NOW - 1020}\n", [NOW - 3700, NOW - 997]),
            "2" * 32: ("dead", 1400, 4004, "success", None, [NOW - 3600, NOW - 996]),
            # A second's rounding never puts a pause in the future.
            "3" * 32: ("start", 4300, 0, "success", f"{NOW - 200} {NOW + 1}\n", [NOW - 200, NOW, kind]),
            # Every pause of a run, and only the last may be open.
            "4" * 32: ("start", 1500, 0, "success", f"{NOW - 3000} {NOW - 2700}\n{NOW - 90}\n",
                       [NOW - 3000, NOW - 2700, kind], [NOW - 90, None, kind]),
            "5" * 32: ("dead", 1600, 4005, "exit-code", f"{NOW - 2900} {NOW - 2600}\n{NOW - 1500}\n",
                       [NOW - 2900, NOW - 2600, True], [NOW - 1500, NOW - 995, True]),
            "6" * 32: ("dead", 1700, 4006, "success", f"{NOW - 2800}\n{NOW - 1500} {NOW - 1400}\n",
                       [NOW - 3300, NOW - 994])}
        expected = [entry for case in cases.values() for entry in case[5:] if entry]
        units = {f"usnm-boinc-held-archive-native-feed-{n}.service": invocation for n, invocation in enumerate(cases)}

        def run(argv, **_):
            if argv[1] == "list-units":
                return "".join(f"{unit} loaded inactive dead Archive\n" for unit in units).encode()
            invocation = units[argv[2]]
            sub, start, end, result = cases[invocation][:4]
            return (f"LoadState=loaded\nSubState={sub}\nExecMainStartTimestampMonotonic={start * 10**6}\n"
                    f"ExecMainExitTimestampMonotonic={end * 10**6}\nResult={result}\n"
                    f"InvocationID={invocation}\n").encode()
        with tempfile.TemporaryDirectory() as folder, patch.object(C, "run", side_effect=run), \
                patch.object(C, "MAX_ARCHIVE_RUNS", len(expected)), \
                patch.object(C, "ARCHIVE_PAUSES_DIR", Path(folder)), \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            for invocation, case in cases.items():
                if case[4] is not None:
                    (Path(folder) / invocation).write_text(case[4])
            runs = C.archive_runs()
            C.validate_archive_runs(runs, NOW)
        self.assertCountEqual(runs, expected)

    def test_archive_runs_drop_the_oldest_pauses_past_the_limit(self):
        def run(argv, **_):
            if argv[1] == "list-units":
                return b"usnm-boinc-held-archive.service loaded activating start Archive\n"
            return (f"LoadState=loaded\nSubState=start\nExecMainStartTimestampMonotonic={1000 * 10**6}\n"
                    f"ExecMainExitTimestampMonotonic=0\nResult=success\nInvocationID={'a' * 32}\n").encode()
        pauses = [[NOW - 3900 + 100 * n, NOW - 3890 + 100 * n] for n in range(C.MAX_ARCHIVE_RUNS + 3)]
        with tempfile.TemporaryDirectory() as folder, patch.object(C, "run", side_effect=run), \
                patch.object(C, "ARCHIVE_PAUSES_DIR", Path(folder)), \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            (Path(folder) / ("a" * 32)).write_text("".join(f"{start} {end}\n" for start, end in pauses))
            self.assertEqual(C.archive_runs(), [[*pause, C.ARCHIVE_PAUSE] for pause in pauses[3:]])

    def test_archive_runs_keep_an_open_pause_beside_a_full_list_of_whole_runs(self):
        invocations = {f"usnm-boinc-held-archive-native-feed-{n}.service": f"{n:032x}"
                       for n in range(C.MAX_ARCHIVE_RUNS + 1)}

        def run(argv, **_):
            if argv[1] == "list-units":
                return "".join(f"{unit} loaded inactive dead Archive\n" for unit in invocations).encode()
            n = int(invocations[argv[2]], 16)
            state = ("start", 1005, 0) if n == 0 else ("dead", 1000 + 100 * n, 1050 + 100 * n)
            return ("LoadState=loaded\nSubState=%s\nExecMainStartTimestampMonotonic=%d000000\n"
                    "ExecMainExitTimestampMonotonic=%d000000\nResult=success\n" % state
                    + f"InvocationID={invocations[argv[2]]}\n").encode()
        with tempfile.TemporaryDirectory() as folder, patch.object(C, "run", side_effect=run), \
                patch.object(C, "ARCHIVE_PAUSES_DIR", Path(folder)), \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            # One pause that has ended and one still open, both older than any of the 16 whole runs.
            (Path(folder) / f"{0:032x}").write_text(f"{NOW - 3990} {NOW - 3980}\n{NOW - 3970}\n")
            runs = C.archive_runs()
            C.validate_archive_runs(runs, NOW)
        whole = [[NOW - 4000 + 100 * n, NOW - 3950 + 100 * n] for n in range(1, C.MAX_ARCHIVE_RUNS + 1)]
        self.assertEqual(runs, [[NOW - 3970, None, C.ARCHIVE_PAUSE]] + whole[1:])

    def test_archive_runs_leave_out_a_run_that_paused_nothing(self):
        # #2131: a --skip-if-idle dry run can take minutes, and the run then ends with nothing to
        # archive. It paused nothing, so it must not excuse usnm_ocr_no_work; nor does a queued run.
        units = {"usnm-boinc-held-archive.service": ("dead", 1000000000, 4000000000, "a" * 32),
                 "usnm-boinc-held-archive-native-feed-4.service": ("dead", 4000000000, 4400000000, "b" * 32),
                 "usnm-boinc-held-archive-native-feed-5.service": ("start", 4500000000, 0, "c" * 32),
                 "usnm-boinc-held-archive-native-feed-6.service": ("start", 4600000000, 0, "d" * 32)}
        listing = "".join(f"{unit} loaded inactive dead Archive\n" for unit in units).encode()

        def run(argv, **_):
            if argv[1] == "list-units":
                return listing
            sub, start, end, invocation = units[argv[2]]
            return (f"LoadState=loaded\nSubState={sub}\nExecMainStartTimestampMonotonic={start}\n"
                    f"ExecMainExitTimestampMonotonic={end}\nResult=success\nInvocationID={invocation}\n").encode()
        with tempfile.TemporaryDirectory() as folder, patch.object(C, "run", side_effect=run), \
                patch.object(C, "ARCHIVE_QUEUED_DIR", Path(folder) / "queued.d"), \
                patch.object(C, "ARCHIVE_NO_PAUSE_DIR", Path(folder) / "no-pause.d"), \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            everything = [[NOW - 4000, NOW - 1000], [NOW - 1000, NOW - 600], [NOW - 500, None], [NOW - 400, None]]
            self.assertEqual(C.archive_runs(), everything)  # no marker directory at all
            (Path(folder) / "queued.d").mkdir()
            (Path(folder) / "no-pause.d").mkdir()
            self.assertEqual(C.archive_runs(), everything)
            # A 400-second run that ended idle, and one still reading its dry run or waiting for a lock.
            (Path(folder) / "no-pause.d" / ("b" * 32)).touch()
            (Path(folder) / "queued.d" / ("c" * 32)).touch()
            # Another run's marker, and one that is no invocation ID, change nothing.
            (Path(folder) / "no-pause.d" / ("e" * 32)).touch()
            (Path(folder) / "queued.d" / "x").touch()
            self.assertEqual(C.archive_runs(), [[NOW - 4000, NOW - 1000], [NOW - 400, None]])

    def test_archive_runs_are_opt_in_and_never_replace_the_tick(self):
        tick = {"ok": True, "seconds": 5, "finished_at": NOW}
        with fixture() as root:
            output = root / "controller.json"
            for argv, runs, expected in ((["--archive-runs"], [[NOW - 60, None]], [[NOW - 60, None]]),
                                         (["--archive-runs"], OSError("x"), None), ([], [[NOW - 60, None]], None)):
                with self.subTest(argv=argv), patch.object(C, "controller", return_value=tick), \
                        patch.object(C, "archive_runs", side_effect=runs if isinstance(runs, Exception) else None,
                                     return_value=runs) as read, \
                        patch.object(C.time, "time", return_value=NOW):
                    self.assertEqual(C.main(["controller", *argv, "--maintenance-unit", self.ARCHIVE,
                                             "--output", str(output)]), 0)
                    document = json.loads(output.read_text())
                    self.assertEqual((document["tick"], document.get("archive_runs")), (tick, expected))
                    self.assertEqual(read.called, bool(argv))
                    if argv:
                        read.assert_called_once_with((self.ARCHIVE,))
        # The evaluator gets them with the tick.
        docs = CollectionTests.documents(self)
        docs["/controller"]["archive_runs"] = [[NOW - 60, None]]
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            facts = C.collect({"server": "/server", "controller": "/controller"})
        self.assertEqual(facts["archive_runs"], [[NOW - 60, None]])
        self.assertEqual(F.MAX_ARCHIVE_RUNS, C.MAX_ARCHIVE_RUNS)

    def test_archive_runs_ride_along_with_a_stale_controller_tick(self):
        # An archive pauses the controller, so its source reports no_recent_controller_tick while a run
        # needs reporting (#835): the tick stays unknown, only the runs reach the evaluator.
        tick = {"ok": True, "seconds": 5, "finished_at": NOW}
        with fixture() as root:
            output = root / "controller.json"
            for argv, expected in ((["--archive-runs"], [[NOW - 60, None]]), ([], None)):
                with self.subTest(argv=argv), patch.object(C, "controller", side_effect=C.NoRecentTick()), \
                        patch.object(C, "archive_runs", return_value=[[NOW - 60, None]]), \
                        patch.object(C.time, "time", return_value=NOW):
                    C.main(["controller", *argv, "--output", str(output)])  # an error document exits 1
                    document = json.loads(output.read_text())
                    self.assertEqual((document["error"], "tick" in document, document.get("archive_runs")),
                                     (C.NO_RECENT_TICK, False, expected))
        for runs, expected in (([[NOW - 60, None]], [[NOW - 60, None]]), (None, None),
                               ([[NOW + 60, None]], None), ("bad", None)):
            docs = CollectionTests.documents(self)
            docs["/controller"] = {"schema_version": 1, "source": "controller", "observed_at": NOW,
                                   "error": C.NO_RECENT_TICK}
            if runs is not None:
                docs["/controller"]["archive_runs"] = runs
            with self.subTest(runs=runs), patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                    patch.object(C.time, "time", return_value=NOW):
                facts = C.collect({"server": "/server", "controller": "/controller"})
            self.assertEqual(facts["sources"]["controller"],
                             {"observed_at": None, "state": "unknown", "reason": C.NO_RECENT_TICK})
            self.assertEqual((facts.get("archive_runs"), "tick" in facts), (expected, False))
            self.assertIn("controller", facts["errors"])

    def test_the_main_timers_state_is_opt_in_and_rides_along_with_a_stale_tick(self):
        # #2118: --timer-state adds timer_active for --unit's own timer, with a tick or without one.
        main, tick = "usnm-boinc-priority-controller@main.service", {"ok": True, "seconds": 5, "finished_at": NOW}
        for output, expected in (("LoadState=loaded\nActiveState=active\n", True),
                                 ("LoadState=loaded\nActiveState=inactive\n", False),
                                 ("LoadState=loaded\nActiveState=failed\n", False),
                                 ("LoadState=not-found\nActiveState=inactive\n", None),
                                 ("LoadState=loaded\n", None), ("", None)):
            with self.subTest(output=output), patch.object(C, "run", return_value=output.encode()) as run:
                self.assertIs(C.timer_active(main), expected)
                self.assertEqual(run.call_args.args[0][:3],
                                 ["systemctl", "show", "usnm-boinc-priority-controller@main.timer"])
        with fixture() as root:
            output = root / "controller.json"
            for argv, state, expected in ((["--timer-state"], False, False), (["--timer-state"], True, True),
                                          (["--timer-state"], None, None), (["--timer-state"], OSError("x"), None),
                                          ([], False, None)):
                for ticked in (True, False):
                    with self.subTest(argv=argv, state=state, ticked=ticked), \
                            patch.object(C, "controller", return_value=tick,
                                         side_effect=None if ticked else C.NoRecentTick()), \
                            patch.object(C, "reported_tick_age", return_value=1234), \
                            patch.object(C, "timer_active", return_value=state,
                                         side_effect=state if isinstance(state, Exception) else None) as read, \
                            patch.object(C.time, "time", return_value=NOW):
                        C.main(["controller", *argv, "--unit", main, "--output", str(output)])
                        document = json.loads(output.read_text())
                        self.assertEqual((document.get("tick"), document.get("error"), document.get("timer_active")),
                                         (tick, None, expected) if ticked else (None, C.NO_RECENT_TICK, expected))
                        self.assertEqual(read.called, bool(argv))
                        if argv:
                            read.assert_called_once_with(main)

    def test_archive_timers_counts_the_enabled_ones_and_when_the_first_stopped(self):
        # #2052: on 19 Nov 2026 a cutover left the archive timers stopped, and nothing said so.
        states = {"usnm-boinc-held-archive.timer": ("active", 0),
                  "usnm-boinc-held-archive@native-feed-4.timer": ("inactive", 4000),
                  "usnm-boinc-held-archive@native-feed-7.timer": ("failed", 3000),
                  "usnm-boinc-held-archive-native-feed-8.timer": ("active", 2000)}

        def show(argv, **_):
            state, left = states[argv[2]]
            return f"ActiveState={state}\nInactiveEnterTimestampMonotonic={left * 1000000}\n".encode()

        with fixture() as root, patch.object(C, "TIMER_WANTS", root), patch.object(C, "run", side_effect=show), \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=5000):
            self.assertEqual(C.archive_timers(), {"enabled": 0, "stopped": 0, "stopped_since": None})
            (root / "usnm-boinc-priority-controller@main.timer").touch()
            for name in states:
                (root / name).symlink_to("/nonexistent/" + name)  # a link to a missing unit still counts
            self.assertEqual(C.archive_timers(), {"enabled": 4, "stopped": 2, "stopped_since": NOW - 2000})
            # Never active since boot: stopped since boot.
            states["usnm-boinc-held-archive.timer"] = ("inactive", 0)
            self.assertEqual(C.archive_timers(), {"enabled": 4, "stopped": 3, "stopped_since": NOW - 5000})
            with patch.object(C, "run", return_value=b""), self.assertRaises(ValueError):
                C.archive_timers()
        with fixture() as root, patch.object(C, "TIMER_WANTS", root / "missing"), self.assertRaises(OSError):
            C.archive_timers()

    def test_archive_timer_stopped_is_opt_in_and_rides_along_with_a_stale_tick(self):
        record = {"enabled": 5, "stopped": 1, "stopped_since": NOW - 100}
        tick = {"ok": True, "seconds": 5, "finished_at": NOW}
        with fixture() as root:
            output = root / "controller.json"
            for argv, read, expected in ((["--archive-timer-state"], record, record),
                                         (["--archive-timer-state"], OSError("x"), None), ([], record, None)):
                for ticked in (True, False):
                    with self.subTest(argv=argv, read=read, ticked=ticked), \
                            patch.object(C, "controller", return_value=tick,
                                         side_effect=None if ticked else C.NoRecentTick()), \
                            patch.object(C, "reported_tick_age", return_value=1234), \
                            patch.object(C, "archive_timers", side_effect=[read]) as reader, \
                            patch.object(C.time, "time", return_value=NOW):
                        C.main(["controller", *argv, "--output", str(output)])
                        document = json.loads(output.read_text())
                        self.assertEqual((document.get("tick"), document.get("archive_timers")),
                                         (tick if ticked else None, expected))
                        self.assertEqual(reader.called, bool(argv))
        config = {"server": "/server", "controller": "/controller"}
        watched = config | {"archive_timer_stopped": True}
        docs = CollectionTests.documents(self)
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("archive_timer_stopped", C.collect(config))
            self.assertEqual(C.collect(watched)["archive_timer_stopped"], {"timers": None})
            docs["/controller"]["archive_timers"] = record
            self.assertEqual(C.collect(watched)["archive_timer_stopped"], {"timers": record})
            self.assertNotIn("archive_timer_stopped", C.collect(config))
            bad = (None, [], {"enabled": 5}, record | {"stopped": 6}, record | {"stopped": 0},
                   record | {"stopped_since": None}, record | {"stopped_since": NOW + 1},
                   record | {"enabled": C.MAX_ARCHIVE_TIMERS + 1}, record | {"name": "x"})
            for value in bad:
                with self.subTest(value=value):
                    docs["/controller"]["archive_timers"] = value
                    facts = C.collect(watched)
                    self.assertEqual(facts["sources"]["controller"]["reason"], "unavailable_or_invalid")
                    self.assertEqual(facts["archive_timer_stopped"], {"timers": None})
            envelope = {"schema_version": 1, "source": "controller", "observed_at": NOW, "error": C.NO_RECENT_TICK}
            for fields, expected in (({"archive_timers": record}, record), ({}, None),
                                     *(({"archive_timers": value}, None) for value in bad),
                                     ({"archive_timers": record, "observed_at": NOW - C.MAX_AGE - 1}, None),
                                     ({"archive_timers": record, "error": "source unavailable"}, None)):
                with self.subTest(fields=fields):
                    docs["/controller"] = envelope | fields
                    self.assertEqual(C.collect(watched)["archive_timer_stopped"], {"timers": expected})
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"archive_timer_stopped": value})

    def test_main_timer_stopped_is_opt_in_and_reads_the_timer_and_the_unsent_ocr_work(self):
        config = {"server": "/server", "controller": "/controller"}
        watched = config | {"main_timer_stopped": True}
        envelope = {"schema_version": 1, "source": "controller", "observed_at": NOW, "error": C.NO_RECENT_TICK}
        docs = CollectionTests.documents(self)
        qwen = docs["/server"]["units"][0]
        self.assertEqual(qwen["app"], "usnm_qwen")
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("main_timer_stopped", C.collect(config))
            # A controller source without --timer-state: the state is not reported. Qwen work is not OCR work.
            self.assertEqual(C.collect(watched)["main_timer_stopped"], {"timer_active": None, "unsent": 0})
            for active in (True, False):
                docs["/controller"]["timer_active"] = active
                self.assertEqual(C.collect(watched)["main_timer_stopped"], {"timer_active": active, "unsent": 0})
                self.assertNotIn("main_timer_stopped", C.collect(config))
            docs["/server"]["units"] += [dict(qwen, id=qwen["id"] + 1, app="usnm_ocr", unsent=2),
                                         dict(qwen, id=qwen["id"] + 2, app="usnm_ocr", unsent=3)]
            self.assertEqual(C.collect(watched)["main_timer_stopped"], {"timer_active": False, "unsent": 5})
            # The state rides in the no-recent-tick envelope a stopped timer leaves, fresh and well formed only.
            for fields, expected in (({"timer_active": False}, False), ({"timer_active": True}, True), ({}, None),
                                     ({"timer_active": "inactive"}, None), ({"timer_active": 0}, None),
                                     ({"timer_active": False, "observed_at": NOW - C.MAX_AGE - 1}, None),
                                     ({"timer_active": False, "observed_at": NOW + 1}, None)):
                with self.subTest(fields=fields):
                    docs["/controller"] = envelope | fields
                    facts = C.collect(watched)
                    self.assertEqual(facts["main_timer_stopped"], {"timer_active": expected, "unsent": 5})
                    self.assertEqual(facts["sources"]["controller"]["state"], "unknown")
            # A state that is not true or false fails the controller source, like any malformed field.
            docs["/controller"] = CollectionTests.documents(self)["/controller"] | {"timer_active": "inactive"}
            facts = C.collect(watched)
            self.assertEqual(facts["sources"]["controller"]["reason"], "unavailable_or_invalid")
            self.assertEqual(facts["main_timer_stopped"], {"timer_active": None, "unsent": 5})
            # No server source: the unsent count is not known.
            docs["/controller"]["timer_active"] = False
            docs["/server"] = {"schema_version": 1, "source": "server", "observed_at": NOW,
                               "error": "source unavailable"}
            self.assertEqual(C.collect(watched)["main_timer_stopped"], {"timer_active": False, "unsent": None})
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"main_timer_stopped": value})

    def test_a_main_timer_left_stopped_with_nothing_unsent_fires_after_its_hold(self):
        # #2118: the archive stops main's timer for a batch and a failed run can leave it stopped. Two
        # 40-minute pauses with a 10-minute gap between them, then the timer stays off. While a tick is
        # recent the source reports it with the state. After that it reports no recent tick with the state.
        config = {"server": "/server", "controller": "/controller", "main_timer_stopped": True}
        left_off = NOW + 3000
        state, states = {}, {}
        for at in range(NOW, left_off + F.MAIN_TIMER_STOPPED_HOLD_S + 60, 60):
            active = 2400 <= at - NOW < 3000
            docs = CollectionTests.documents(self)
            for doc in docs.values():
                doc["observed_at"] = at
            docs["/server"]["units"] = [unit for unit in docs["/server"]["units"] if unit["app"] != "usnm_ocr"]
            if active or at - NOW < 900:
                docs["/controller"]["tick"]["finished_at"] = at
                docs["/controller"]["timer_active"] = active
            else:
                docs["/controller"] = {"schema_version": 1, "source": "controller", "observed_at": at,
                                       "error": C.NO_RECENT_TICK, "timer_active": False}
            with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                    patch.object(C.time, "time", return_value=at):
                facts = C.collect(config)
            document, state = F.evaluate(facts, json.loads(json.dumps(state)), at, 10000 + at - NOW, "boot", "cfg")
            check = {check["code"]: check for check in document["checks"]}["main_timer_stopped"]
            self.assertEqual(check["state"], "healthy" if active else "pending" if at < left_off + 5400 else "firing")
            states.setdefault(check["state"], at)
        self.assertEqual(states, {"pending": NOW, "healthy": NOW + 2400,
                                  "firing": left_off + F.MAIN_TIMER_STOPPED_HOLD_S})
        self.assertEqual((check["reason"], check["unsent"], check["threshold_s"]), ("timer_stopped", 0, 5400))

    def test_an_archive_that_leaves_mains_timer_off_alerts(self):
        # #2118: on 23 Nov 2026 usnm_ocr sat at 0 unsent while an archive kept main's timer stopped.
        # Here the timer stays stopped after the run. The run's 15 minutes of grace over, main's overdue
        # tick is no pause while another plan's timer still runs: no_recent_controller_tick.
        main = "usnm-boinc-priority-controller@main.service"
        timers = {"usnm-boinc-priority-controller@main.timer": "inactive",
                  "usnm-boinc-priority-controller@native-feed-3.timer": "active"}
        tick = {"__REALTIME_TIMESTAMP": str((NOW - 3600) * 1000000), "_SYSTEMD_UNIT": main,
                "MESSAGE": json.dumps({"event": "boinc_batch_tick", "timings": {"tick_seconds": 2}})}

        def systemd(archive_end):
            def run(argv, **_):
                if argv[0] == "journalctl":
                    return json.dumps(tick).encode()
                if argv[1] == "list-units":
                    return "".join(f"{n} loaded x y d\n" for n in timers if "*.timer" in argv[-1]).encode()
                if argv[2] in timers:
                    return f"LoadState=loaded\nActiveState={timers[argv[2]]}\n".encode()
                start, end = (100000000, 120000000) if argv[2] == main else (1000000000, archive_end)
                sub = "start" if argv[2] == self.ARCHIVE and not archive_end else "dead"
                return (f"LoadState=loaded\nSubState={sub}\nResult=success\nExecMainStartTimestampMonotonic={start}\n"
                        f"ExecMainExitTimestampMonotonic={end}\n").encode()
            return run

        # The grace includes its last second (_running_or_just_ended): 900 s after the end is still a pause.
        for archive_end, paused in ((0, True), (4100000000, True), (4099000000, False)):
            with self.subTest(archive_end=archive_end), \
                    patch.object(C, "run", side_effect=systemd(archive_end)), \
                    patch.object(C.time, "time", return_value=NOW), \
                    patch.object(C.time, "clock_gettime", return_value=5000), \
                    patch.object(C, "MAINTENANCE_MARKER", Path("/nonexistent/marker")):
                if paused:
                    self.assertEqual(C.controller(main, (self.ARCHIVE,))["paused_by"], self.ARCHIVE)
                else:
                    with self.assertRaises(C.NoRecentTick):
                        C.controller(main, (self.ARCHIVE,))

        # The monitor, once a minute: the newest usnm_ocr workunit came as the run began, with pages
        # still queued. While the run lasts and for 15 minutes after, the controller source reports the
        # pause; from then, no recent tick. Both carry the run.
        latest, start, end, grace = NOW, NOW + 60, NOW + 1200, 900
        state, fired = {}, {}
        for at in range(latest, latest + F.ARCHIVE_WORKUNIT_MAX_AGE_S + 60, 60):
            docs = CollectionTests.documents(self)
            for doc in docs.values():
                doc["observed_at"] = at
            docs["/server"]["last_workunits"]["usnm_ocr"] = latest
            runs = [[start, None if at < end else end]] if at >= start else []
            if at <= end + grace:
                docs["/controller"] = {"schema_version": 1, "source": "controller", "observed_at": at,
                                       "tick": {"ok": None, "seconds": 0, "finished_at": at,
                                                "paused_by": self.ARCHIVE}, "archive_runs": runs}
            else:
                docs["/controller"] = {"schema_version": 1, "source": "controller", "observed_at": at,
                                       "error": C.NO_RECENT_TICK, "archive_runs": runs}
            with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                    patch.object(C.time, "time", return_value=at):
                facts = C.collect({"server": "/server", "controller": "/controller", "backlog": "/backlog",
                                   "clients": ["/own"]})
            document, state = F.evaluate(facts, json.loads(json.dumps(state)), at, 10000 + at - NOW, "boot", "cfg")
            checks = {check["code"]: check for check in document["checks"]}
            if at <= end + grace:
                self.assertEqual([c for c in checks.values() if c["state"] in ("unknown", "firing")], [])
            for code, check in checks.items():
                if check["state"] == "firing":
                    fired.setdefault(code, at)
        # The missing tick three evaluations after the first one past the grace (minute-aligned, so a
        # minute after it ends); the missing work one hold after the run, well before the newest
        # workunit is ARCHIVE_WORKUNIT_MAX_AGE_S old.
        self.assertEqual(fired, {"collection": end + grace + 60 + F.COLLECTION_HOLD_S,
                                 "usnm_ocr_no_work": end + F.NO_WORK_HOLD_S})

    def test_a_maintenance_unit_must_be_another_service(self):
        for maintenance in (("usnm-boinc-priority-controller.service",), ("bad unit",), ("x.timer",)):
            with self.subTest(maintenance=maintenance), self.assertRaisesRegex(ValueError, "invalid unit"):
                C.controller("usnm-boinc-priority-controller.service", maintenance)


class CollectionTests(unittest.TestCase):
    def test_trials_are_neither_queued_work_nor_a_sign_of_a_submit(self):
        # Trials of new Tesseract models run in usnm_ocr in batch 7301. The two reads in SQLite.
        apps, units = (re.search(r"\$%s = rows\(\"(.*?)\"(?:, \d+)?\);" % name, C.PHP, re.S)[1]
                       for name in ("apps", "units"))
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
CREATE TABLE app (id INTEGER, name TEXT, min_version INTEGER);
CREATE TABLE workunit (id INTEGER, appid INTEGER, batch INTEGER, create_time INTEGER, app_version_num INTEGER,
 hr_class INTEGER, rsc_memory_bound REAL, rsc_disk_bound REAL, canonical_resultid INTEGER, error_mask INTEGER);
CREATE TABLE result (workunitid INTEGER, hostid INTEGER, server_state INTEGER, sent_time INTEGER, outcome INTEGER);
CREATE TABLE assignment (workunitid INTEGER);
INSERT INTO app VALUES (1, 'usnm_ocr', 0), (6, 'usnm_qwen', 117);
INSERT INTO workunit VALUES (10, 1, 0, 100, 0, 0, 1, 1, 0, 0), (11, 1, 1, 110, 0, 0, 1, 1, 0, 0),
 (12, 1, 7301, 900, 115, 0, 1, 1, 0, 0);
INSERT INTO result VALUES (10, 0, 2, 0, 0), (11, 0, 2, 0, 0), (12, 0, 2, 0, 0);
""")
            self.assertEqual(sorted(db.execute(apps)), [("usnm_ocr", 1, 0, 110), ("usnm_qwen", 6, 117, 0)])
            units = units.replace("JSON_ARRAYAGG", "json_group_array")
            self.assertEqual([row[:3] for row in db.execute(units)], [("usnm_ocr", 10, 0), ("usnm_ocr", 11, 1)])

    def test_inventory_counts_assignments_in_one_pass(self):
        # assignment has no index on workunitid: a subquery per unsent workunit reads the whole
        # table each time, and the read passed its 5 s limit as the queue grew (8 Dec 2026).
        units = C.PHP[C.PHP.index("$units = rows("):C.PHP.index("$db->do_query('ROLLBACK')")]
        self.assertEqual(units.count("assignment"), 2)  # the derived table and the column
        self.assertIn("LEFT JOIN (SELECT workunitid,COUNT(*) AS n FROM assignment GROUP BY workunitid) x", units)
        self.assertNotRegex(units, r"FROM assignment \w+ WHERE")
        self.assertIn("IFNULL(MAX(x.n),0) AS assignments", units)
        # The fixture's database tells the apps read by this text; the units read must not hold it.
        self.assertNotIn("COALESCE(MAX", units)

    def documents(self):
        def doc(source, **fields):
            return {"schema_version": 1, "source": source, "observed_at": NOW, **fields}
        return {
            "/server": doc("server", **database(), enabled_until=NOW + 86400,
                           last_workunits={"usnm_ocr": NOW, "usnm_qwen": NOW}),
            "/controller": doc("controller", tick={"ok": True, "seconds": 20, "finished_at": NOW}),
            "/backlog": doc("backlog", backlogs={"usnm_ocr": 1, "usnm_qwen": 2}),
            "/own": doc("client", **host()),
            "/volunteer": doc("client", **host(5, 100)),
        }

    def test_actual_http_sources_stale_unavailable_and_own_inventory(self):
        docs = self.documents()
        requests = []
        truncated = {}
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(200 if self.path in docs else 503)
                if self.path in truncated:
                    body = json.dumps(docs[self.path]).encode()
                    if truncated[self.path] == "chunked":
                        self.send_header("Transfer-Encoding", "chunked")
                        body = b"20\r\n{\"truncated\":true}"
                    else:
                        self.send_header("Content-Length", str(len(body) + 1))
                    self.end_headers()
                    self.wfile.write(body)
                    self.close_connection = True
                    return
                self.end_headers()
                self.wfile.write(json.dumps(docs.get(self.path, {})).encode())
            def log_message(self, *_):
                pass
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
            thread = threading.Thread(target=http.serve_forever)
            thread.start()
            try:
                root = f"http://127.0.0.1:{http.server_port}"
                config = {k: root + "/" + k for k in ("server", "controller", "backlog")}
                config["clients"] = [root + "/own"]
                with patch.object(C.time, "time", return_value=NOW):
                    facts = C.collect(config)
                    self.assertEqual(facts["supply"]["gpu"], {"idle": 1, "eligible": 1})
                    self.assertNotIn("/volunteer", requests)
                    for encoding in ("chunked", "length"):
                        with self.subTest(encoding=encoding):
                            truncated["/controller"] = encoding
                            broken = C.collect(config)
                            self.assertEqual(broken["errors"], ["controller"])
                            self.assertEqual(broken["sources"]["controller"]["reason"], "http_protocol_error")
                            self.assertEqual(broken["supply"]["gpu"], {"idle": 1, "eligible": 1})
                            document, _ = F.evaluate(broken, {}, NOW, 1000, "boot", "cfg")
                            self.assertEqual(next(c for c in document["checks"]
                                                  if c["code"] == "controller_tick")["state"], "unknown")
                    truncated.clear()
                    self.assertEqual(C.collect(config)["errors"], [])
                    docs["/own"]["observed_at"] = NOW - 181
                    self.assertNotIn("supply", C.collect(config))
                    docs["/own"]["observed_at"] = NOW + 1
                    self.assertIn("client_0", C.collect(config)["errors"])
                    del docs["/server"]
                    self.assertNotIn("enabled_until", C.collect(config))
            finally:
                http.shutdown()
                thread.join()

    def test_only_a_missing_tick_is_excused_by_a_rotation_window(self):
        # #1687: the controller source names "no recent tick" apart from every other failure,
        # and the evaluator's rotation window excuses only that one.
        rotation = {"reason": "roll", "started_at": NOW - 60, "until": NOW + 3600}
        base = self.documents()
        for error, excused in ((C.NO_RECENT_TICK, True), ("source unavailable", False), (None, False)):
            with self.subTest(error=error):
                docs = json.loads(json.dumps(base))
                if error:
                    docs["/controller"] = {"schema_version": 1, "source": "controller",
                                           "observed_at": NOW, "error": error}
                else:
                    docs["/controller"]["tick"]["finished_at"] = NOW - 901   # stale evidence
                config = {"server": "/server", "controller": "/controller", "backlog": "/backlog",
                          "clients": ["/own"]}
                with patch.object(C, "read_source", side_effect=lambda path: docs[path]), \
                        patch.object(C.time, "time", return_value=NOW):
                    facts = C.collect(config)
                self.assertEqual(facts["errors"], ["controller"])
                self.assertEqual(facts["sources"]["controller"]["reason"] == C.NO_RECENT_TICK, excused)
                state = {}
                for at in range(0, 300, 60):
                    document, state = F.evaluate(facts, state, NOW + at, 1000 + at, "boot", "cfg", rotation)
                collection = next(c for c in document["checks"] if c["code"] == "collection")
                self.assertEqual(collection["state"], "healthy" if excused else "firing")
        # The controller source writes the reason itself when no tick finished lately.
        with patch.object(C, "controller", side_effect=C.NoRecentTick()), \
                tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "controller.json"
            self.assertEqual(C.main(["controller", "--output", str(out)]), 1)
            self.assertEqual(json.loads(out.read_text())["error"], C.NO_RECENT_TICK)
        self.assertEqual(F.NO_RECENT_TICK, C.NO_RECENT_TICK)

    def test_unconfigured_clients_and_backlog_are_unknown_never_healthy(self):
        docs = self.documents()
        with patch.object(C, "read_source", side_effect=lambda path: docs[path]) as read, \
                patch.object(C.time, "time", return_value=NOW):
            for config in ({"server": "/server", "controller": "/controller"},
                           {"server": "/server", "controller": "/controller", "backlog": None, "clients": []}):
                with self.subTest(config=config):
                    facts = C.collect(config)
                    self.assertEqual(facts["sources"]["backlog"],
                                     {"observed_at": None, "state": "unknown", "reason": "not_configured"})
                    self.assertCountEqual(facts["errors"], [
                        "backlog", "cpu_no_own_clients_configured", "gpu_no_own_clients_configured"])
                    self.assertNotIn("supply", facts)
                    document, _ = F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")
                    checks = {c["code"]: c for c in document["checks"]}
                    for resource in ("cpu", "gpu"):
                        check = checks[resource + "_shortage"]
                        self.assertEqual((check["state"], check["reason"]), ("unknown", "no_own_clients_configured"))
                    for app in F.APP_NAMES:
                        self.assertEqual(checks[app + "_no_work"]["state"], "unknown")
                    self.assertEqual(checks["controller_tick"]["state"], "healthy")
                    self.assertFalse(document["healthy"])
            self.assertEqual({call.args[0] for call in read.call_args_list}, {"/server", "/controller"})

    def test_feeder_allocation_is_opt_in_and_invalid_reports_fail_the_server_source(self):
        docs = self.documents()
        config = {"server": "/server", "controller": "/controller"}
        guarded = config | {"feeder_allocation": True}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("feeder_allocation", C.collect(config))
            self.assertEqual(C.collect(guarded)["feeder_allocation"]["reason"], "not_reported")
            report = {"status": "drift", "reason": "registry_changed", "app_ids": [3, 7]}
            docs["/server"]["feeder_allocation"] = report
            facts = C.collect(guarded)
            self.assertEqual(facts["feeder_allocation"], report)
            self.assertNotIn("feeder_allocation", C.collect(config))
            for bad in (report | {"status": "fine"}, report | {"reason": "a b"}, report | {"app_ids": [-1]},
                        report | {"app_ids": "3"}, report | {"extra": 1}, "drift"):
                with self.subTest(bad=bad):
                    docs["/server"]["feeder_allocation"] = bad
                    facts = C.collect(guarded)
                    self.assertIn("server", facts["errors"])
                    self.assertEqual(facts["feeder_allocation"]["reason"], "server_unavailable")
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"feeder_allocation": value})

    def test_the_handoff_r2_copy_record_is_the_status_files_last_run(self):
        line = ('{"event":"boinc_handoff_r2_copy","result":"%s","rclone_exit":%d,'
                '"started":"2026-11-13T15:17:02Z","finished":"2026-11-13T15:19:40Z","bucket":"b"}\n')
        from datetime import datetime, timezone
        finished = int(datetime(2026, 11, 13, 15, 19, 40, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as folder:
            status = Path(folder) / "status.json"
            self.assertEqual(C.handoff_r2_copy(status),
                             {"status": "unknown", "reason": "status_missing", "finished_at": None})
            for result, code in (("ok", 0), ("failed", 3)):
                status.write_text(line % (result, code))
                self.assertEqual(C.handoff_r2_copy(status),
                                 {"status": result, "reason": "copy_" + result, "finished_at": finished})
            for bad in ("", "[]", "{}", line.replace("boinc_handoff_r2_copy", "other") % ("ok", 0),
                        line % ("busy", 0), line.replace("15:19:40Z", "15:19:40") % ("ok", 0),
                        line.replace('"2026-11-13T15:19:40Z"', "1") % ("ok", 0), "x" * 5000):
                with self.subTest(bad=bad[:40]):
                    status.write_text(bad)
                    self.assertEqual(C.handoff_r2_copy(status)["status"], "unknown")
                    self.assertIn(C.handoff_r2_copy(status)["reason"], ("status_invalid", "status_unreadable"))
            # A completion time before 1970 or after now is not a copy status (a future one would
            # keep a stopped copy fresh).
            for stamp in ("1969-12-31T23:59:59Z", "2026-11-13T15:19:41Z", "9999-01-01T00:00:00Z"):
                with self.subTest(stamp=stamp), patch.object(C.time, "time", return_value=finished):
                    status.write_text(line.replace("2026-11-13T15:19:40Z", stamp) % ("ok", 0))
                    self.assertEqual(C.handoff_r2_copy(status),
                                     {"status": "unknown", "reason": "status_invalid", "finished_at": None})
            with patch.object(C.time, "time", return_value=finished):
                status.write_text(line % ("ok", 0))
                self.assertEqual(C.handoff_r2_copy(status)["finished_at"], finished)
            status.unlink()
            status.mkdir()
            self.assertEqual(C.handoff_r2_copy(status)["reason"], "status_unreadable")
            # The server source reports it only when asked to, and passes the file through.
            with patch.object(C, "server", return_value={}) as server, patch.object(C, "fresh"):
                C.main(["server", "--project", folder, "--window-env", folder, "--output",
                        str(Path(folder) / "server.json"), "--handoff-r2-status", str(status)])
            self.assertEqual(server.call_args.kwargs, {"handoff_r2_status": status,
                                                       "handoff_r2_timer_unit": C.HANDOFF_R2_TIMER,
                                                       "admission_journal": False,
                                                       "root_disk_path": None,
                                                       "wrapper_stops_file": None})

    def test_handoff_r2_copy_follows_the_timer_before_the_status_file(self):
        line = ('{"event":"boinc_handoff_r2_copy","result":"%s","rclone_exit":%d,'
                '"started":"2026-11-13T15:17:02Z","finished":"2026-11-13T15:19:40Z","bucket":"b"}\n')
        shown = {
            "installed and enabled": b"LoadState=loaded\nActiveState=active\nUnitFileState=enabled\n",
            "installed, not enabled": b"LoadState=loaded\nActiveState=inactive\nUnitFileState=disabled\n",
            "masked": b"LoadState=masked\nActiveState=inactive\nUnitFileState=masked\n",
            "not installed": b"LoadState=not-found\nActiveState=inactive\nUnitFileState=\n",
        }
        with tempfile.TemporaryDirectory() as folder:
            status = Path(folder) / "status.json"

            def copy(state):
                with patch.object(C, "run", return_value=shown[state]) as run:
                    record = C.handoff_r2_copy(status, C.HANDOFF_R2_TIMER)
                self.assertEqual(run.call_args.args[0][:3], ["systemctl", "show", C.HANDOFF_R2_TIMER])
                return record

            # Not installed, or installed and off: not configured, whatever the file holds.
            off = {"status": "off", "finished_at": None}
            for text in (None, line % ("failed", 3)):
                if text is not None:
                    status.write_text(text)
                self.assertEqual(copy("not installed"), off | {"reason": "timer_not_installed"})
                self.assertEqual(copy("installed, not enabled"), off | {"reason": "timer_off"})
                self.assertEqual(copy("masked"), off | {"reason": "timer_off"})
            status.unlink()
            # On: no file is a missing status, and a file is read as before.
            self.assertEqual(copy("installed and enabled")["reason"], "status_missing")
            status.write_text(line % ("failed", 3))
            self.assertEqual(copy("installed and enabled")["status"], "failed")
            status.write_text(line % ("ok", 0))
            self.assertEqual(copy("installed and enabled")["status"], "ok")
            # systemd that can't answer is unknown, not off.
            with patch.object(C, "run", side_effect=OSError):
                self.assertEqual(C.handoff_r2_copy(status, C.HANDOFF_R2_TIMER),
                                 {"status": "unknown", "reason": "timer_unreadable", "finished_at": None})
            with patch.object(C, "run", return_value=b"LoadState=error\n"):
                self.assertEqual(C.handoff_r2_copy(status, C.HANDOFF_R2_TIMER)["reason"], "timer_unreadable")

    def test_the_root_disk_record_is_what_statvfs_reports(self):
        with tempfile.TemporaryDirectory() as folder:
            usage = os.statvfs(folder)
            record = C.root_disk(Path(folder))
            self.assertEqual((record["status"], record["reason"], record["total_bytes"]),
                             ("ok", "measured", usage.f_blocks * usage.f_frsize))
            self.assertTrue(0 <= record["free_bytes"] <= record["total_bytes"])
            fake = os.statvfs_result((4096, 4096, 1000, 400, 300, 0, 0, 0, 0, 255))
            with patch.object(C.os, "statvfs", return_value=fake):
                self.assertEqual(C.root_disk(Path(folder)), {"status": "ok", "reason": "measured",
                                                             "free_bytes": 300 * 4096, "total_bytes": 1000 * 4096})
            unknown = {"status": "unknown", "reason": "disk_unreadable", "free_bytes": None, "total_bytes": None}
            self.assertEqual(C.root_disk(Path(folder) / "missing"), unknown)
            with patch.object(C.os, "statvfs", side_effect=PermissionError):
                self.assertEqual(C.root_disk(Path(folder)), unknown)
            # The server source reports it only when asked to, and passes the path through.
            with patch.object(C, "server", return_value={}) as server, patch.object(C, "fresh"):
                C.main(["server", "--project", folder, "--window-env", folder, "--output",
                        str(Path(folder) / "server.json"), "--root-disk", "/"])
            self.assertEqual(server.call_args.kwargs["root_disk_path"], Path("/"))

    def test_server_root_disk_is_opt_in_and_invalid_records_fail_the_server_source(self):
        docs = self.documents()
        config = {"server": "/server", "controller": "/controller"}
        watched = config | {"server_root_disk": True}
        gb = 1024**3
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("server_root_disk", C.collect(config))
            self.assertNotIn("server_root_disk_limits", C.collect(config))
            facts = C.collect(watched)
            self.assertEqual(facts["server_root_disk"], {"status": "unknown", "reason": "not_reported",
                                                         "free_bytes": None, "total_bytes": None})
            self.assertEqual(facts["server_root_disk_limits"], {"min_free_bytes": 50 * gb})
            self.assertEqual(C.collect(watched | {"server_root_disk_min_free_gb": 120})["server_root_disk_limits"],
                             {"min_free_bytes": 120 * gb})
            record = {"status": "ok", "reason": "measured", "free_bytes": 80 * gb, "total_bytes": 900 * gb}
            for good in (record, record | {"free_bytes": 0}, record | {"free_bytes": 900 * gb},
                         {"status": "unknown", "reason": "disk_unreadable", "free_bytes": None, "total_bytes": None}):
                docs["/server"]["root_disk"] = good
                self.assertEqual(C.collect(watched)["server_root_disk"], good)
                self.assertNotIn("server_root_disk", C.collect(config))
            for bad in (record | {"status": "fine"}, record | {"reason": "a b"}, record | {"free_bytes": None},
                        record | {"total_bytes": None}, record | {"free_bytes": -1}, record | {"free_bytes": "1"},
                        record | {"free_bytes": 1.5}, record | {"free_bytes": 900 * gb + 1}, record | {"extra": 1},
                        record | {"status": "unknown"}, "ok"):
                with self.subTest(bad=bad):
                    docs["/server"]["root_disk"] = bad
                    facts = C.collect(watched)
                    self.assertIn("server", facts["errors"])
                    self.assertEqual(facts["server_root_disk"]["reason"], "server_unavailable")
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"server_root_disk": value})
            for value in (0, 1000001, "50", 50.0, True, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"server_root_disk_min_free_gb": value})

    def stop_rows(self, *rows):
        """Rows as the wrapper-stops PHP prints them, from (app, version, host, {counts})."""
        return [{"app": app, "version": version, "host": identity, "results": 100, "pause_failed": 0,
                 "unhandled": 0, "brief": 0, "not_stopped": 0, "not_removed": 0} | counts
                for app, version, identity, counts in rows]

    def test_wrapper_faults_ignore_old_versions_and_name_the_worst_fault(self):
        # #2796: 1.06 fails a quarter of its pauses. That is the known bug, not a new one.
        old = ("usnm_ocr", 106, 9, {"results": 20000, "pause_failed": 5387, "unhandled": 5387})
        versions, fault = C.wrapper_faults(self.stop_rows(old, old[:2] + (10, {"unhandled": 1})))
        self.assertIsNone(fault)
        self.assertEqual([(v["app"], v["version"], v["hosts"], v["results"], v["unhandled"]) for v in versions],
                         [("usnm_ocr", 106, 2, 20100, 5388)])
        self.assertEqual(C.wrapper_faults([]), ([], None))
        # A few are tasks that finished as they were paused, and brief failures recovered.
        for counts in ({"unhandled": 4}, {"unhandled": 5, "results": 501}, {"brief": 100, "pause_failed": 100}):
            self.assertIsNone(C.wrapper_faults(self.stop_rows(("usnm_ocr", 114, 9, counts)))[1])
        # A version built without the patch, over all its hosts; an unknown app counts as patched.
        for app, version in (("usnm_ocr", 114), ("usnm_gold", 110), ("usnm_new", 100)):
            _, fault = C.wrapper_faults(self.stop_rows(old, (app, version, 9, {"unhandled": 3}),
                                                       (app, version, 10, {"unhandled": 2})))
            self.assertEqual(fault, {"reason": "pause_failure_unhandled", "results": 5, "hosts": [9, 10],
                                     "versions": [f"{app} {version}"]})
        # One task that kept running is enough, whatever the version, and comes first.
        rows = [("usnm_ocr", 114, 9, {"unhandled": 50, "not_removed": 2}), ("usnm_gold", 110, 10, {"not_stopped": 1})]
        self.assertEqual(C.wrapper_faults(self.stop_rows(*rows))[1],
                         {"reason": "container_not_stopped", "results": 1, "hosts": [10], "versions": ["usnm_gold 110"]})
        self.assertEqual(C.wrapper_faults(self.stop_rows(rows[0]))[1]["reason"], "container_not_removed")
        with self.assertRaises(ValueError):
            C.wrapper_faults(self.stop_rows(("usnm_ocr", 114, 9, {"unhandled": "1"})))

    def test_the_wrapper_stops_scan_continues_from_the_last_one_and_keeps_its_file_when_it_fails(self):
        now, settled = NOW + 0.5, NOW - C.WRAPPER_STOPS_SETTLE_S
        rows = self.stop_rows(("usnm_ocr", 114, 9, {"not_stopped": 1}))
        with tempfile.TemporaryDirectory() as folder, patch.object(C.time, "time", return_value=now), \
                contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()) as errors:
            path = Path(folder) / "wrapper-stops.json"
            command = ["wrapper-stops", "--project", folder, "--output", str(path)]
            for last, since in ((None, settled - 86400), (settled - 90000, settled - 90000),
                                (settled - 30 * 86400, settled - 7 * 86400), (NOW + 5, settled - 86400),
                                ("soon", settled - 86400)):
                with self.subTest(last=last), patch.object(C, "php", return_value={"rows": rows}) as php:
                    if last is not None:
                        path.write_text(json.dumps({"until": last}))
                    self.assertEqual(C.main(command), 0)
                    self.assertEqual(php.call_args.args[-2:], (str(since), str(settled)))
                    scan = json.loads(path.read_text())
                    self.assertEqual((scan["since"], scan["until"], scan["fault"]["hosts"]), (since, settled, [9]))
            # The ids of the computers are in the file only.
            self.assertEqual(json.loads(printed.getvalue().splitlines()[-1])["fault"],
                             {"reason": "container_not_stopped", "results": 1, "hosts": 1, "versions": ["usnm_ocr 114"]})
            before = path.read_bytes()
            for answer in ({"side_effect": C.SourceFailed("database_query_timeout")}, {"return_value": {"rows": [{}]}},
                           {"return_value": []}):
                with patch.object(C, "php", **answer):
                    self.assertEqual(C.main(command), 1)
                self.assertEqual(path.read_bytes(), before)
            self.assertEqual(errors.getvalue().splitlines(), ["wrapper-stops: database_query_timeout",
                                                              "wrapper-stops: inventory_invalid",
                                                              "wrapper-stops: inventory_invalid"])

    def test_the_wrapper_stops_record_has_no_host_and_never_fails_the_server_source(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(C.time, "time", return_value=NOW):
            path = Path(folder) / "wrapper-stops.json"
            empty = {"until": None, "results": 0, "hosts": 0, "versions": []}
            self.assertEqual(C.wrapper_stops(path), {"status": "unknown", "reason": "scan_missing"} | empty)
            scan = {"schema_version": 1, "source": "wrapper-stops", "observed_at": NOW, "since": NOW - 86400,
                    "until": NOW - 60, "versions": [], "fault": None}
            path.write_text(json.dumps(scan))
            self.assertEqual(C.wrapper_stops(path), {"status": "ok", "reason": "no_fault"} | empty | {"until": NOW - 60})
            fault = {"reason": "container_not_stopped", "results": 3, "hosts": [9, 10], "versions": ["usnm_ocr 114"]}
            path.write_text(json.dumps(scan | {"fault": fault}))
            self.assertEqual(C.wrapper_stops(path), {"status": "fault", "reason": "container_not_stopped",
                                                     "until": NOW - 60, "results": 3, "hosts": 2,
                                                     "versions": ["usnm_ocr 114"]})
            for bad in ("", "[]", "null", json.dumps(scan | {"until": NOW + 60}), json.dumps(scan | {"source": "server"}),
                        json.dumps(scan | {"fault": {}}), json.dumps(scan | {"fault": fault | {"reason": "other"}}),
                        json.dumps(scan | {"fault": fault | {"versions": ["a b c"]}})):
                with self.subTest(bad=bad):
                    path.write_text(bad)
                    self.assertEqual(C.wrapper_stops(path)["reason"], "scan_invalid")
            path.unlink()
            path.mkdir()
            self.assertEqual(C.wrapper_stops(path)["reason"], "scan_unreadable")
            with patch.object(C, "server", return_value={}) as server, patch.object(C, "fresh"):
                C.main(["server", "--project", folder, "--window-env", folder, "--output",
                        str(Path(folder) / "server.json"), "--wrapper-stops", str(path)])
            self.assertEqual(server.call_args.kwargs["wrapper_stops_file"], path)

    def test_wrapper_stops_is_opt_in_and_invalid_records_fail_the_server_source(self):
        docs = self.documents()
        config = {"server": "/server", "controller": "/controller"}
        watched = config | {"wrapper_stops": True}
        fault = {"status": "fault", "reason": "container_not_stopped", "until": NOW - 60, "results": 3, "hosts": 2,
                 "versions": ["usnm_ocr 114"]}
        ok = {"status": "ok", "reason": "no_fault", "until": NOW - 60, "results": 0, "hosts": 0, "versions": []}
        unknown = ok | {"status": "unknown", "reason": "scan_missing", "until": None}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("wrapper_stops", C.collect(config))
            self.assertEqual(C.collect(watched)["wrapper_stops"], unknown | {"reason": "not_reported"})
            for good in (fault, ok, unknown):
                docs["/server"]["wrapper_stops"] = good
                self.assertEqual(C.collect(watched)["wrapper_stops"], good)
                self.assertNotIn("wrapper_stops", C.collect(config))
            for bad in (fault | {"status": "bad"}, fault | {"reason": "no_fault"}, ok | {"reason": "container_not_stopped"},
                        fault | {"until": None}, unknown | {"until": NOW}, fault | {"until": NOW + 60},
                        fault | {"results": 0}, fault | {"hosts": 4}, ok | {"results": 1}, fault | {"versions": "x"},
                        fault | {"versions": ["usnm_ocr 114"] * 21}, fault | {"versions": ["<b> 1"]},
                        fault | {"extra": 1}, "ok"):
                with self.subTest(bad=bad):
                    docs["/server"]["wrapper_stops"] = bad
                    facts = C.collect(watched)
                    self.assertIn("server", facts["errors"])
                    self.assertEqual(facts["wrapper_stops"]["reason"], "server_unavailable")
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"wrapper_stops": value})

    def test_the_wrapper_stops_scan_looks_for_what_the_wrapper_prints(self):
        # The scan would find nothing, and stay healthy, if a message in the wrapper changed.
        patcher = (ROOT / "boinc/scripts/patch-wrapper-suspend.py").read_text().replace("\\'", "'")
        for text in ("can't stop the container; trying again", "can't stop the container; not exiting yet",
                     "can't remove the container; trying again", "stopped the container's processes instead",
                     "killed the container; it will start again"):
            with self.subTest(text=text):
                self.assertIn(text, patcher)
                self.assertIn(text, C.WRAPPER_STOPS_PHP)

    def test_the_wrapper_stops_php_counts_each_kind_of_output(self):
        failed = "pause command failed: -1\n"
        suspend, leave = "can't stop the container; trying again\n", "can't stop the container; not exiting yet\n"
        remove = "can't remove the container; trying again\n"
        outputs = {
            1: "finished\n", 2: failed, 3: failed + "stopped the container's processes instead\n",
            4: failed + "killed the container; it will start again from its checkpoint\n",
            5: failed + suspend * 4, 6: failed + suspend * 5, 7: leave * 9, 8: leave * 10,
            9: remove * 4, 10: remove * 5, 11: "unpause command failed: -1\n",
            12: failed + "stopped the container's processes instead\n" + failed,
            13: failed + "unpause command failed: -1\n", 14: None,
            # Brief failures, each followed by a stop that worked, are not one long one.
            15: (failed + suspend * 2 + "running docker command: unpause x\n") * 5,
            16: (suspend * 2 + "killed the container; it will start again from its checkpoint\n") * 5,
            17: (leave * 6 + "docker_wrapper 22 starting\n") * 3,
            18: suspend * 2 + "running docker command: start x\n" + (failed + suspend) * 5,
            # After the first freeze the wrapper doesn't say that a later one worked, so these add up.
            19: failed + "stopped the container's processes instead\n" + suspend * 6}
        with server_fixture() as root:
            (root / "html/inc/boinc_db.inc").write_text("""<?php
// The test runner's PHP may have no mysqli.
if (!class_exists('mysqli_sql_exception')) { class mysqli_sql_exception extends RuntimeException {} }
class Result {
    private $rows;
    function __construct($rows) { $this->rows=$rows; }
    function fetch_assoc() { return array_shift($this->rows); }
}
class BoincDb {
    static $instance = null;
    static function get_aux($dbnum) { if ($dbnum !== 1) throw new Exception(); self::$instance = new BoincDb(); }
    function base_errno() { return 3024; }
    function do_query($sql) {
        if ($sql === 'SET SESSION TRANSACTION READ ONLY') return true;
        if (!str_starts_with($sql,'SELECT /*+ MAX_EXECUTION_TIME(60000) */')) throw new Exception('not a bounded read');
        $outputs = json_decode(file_get_contents(__DIR__.'/outputs.json'), true);
        if ($outputs === null) throw new Exception('no answers');
        if (isset($outputs['errno'])) throw new mysqli_sql_exception('text', $outputs['errno']);
        if (!$outputs) return false;
        if (preg_match('/received_time >= 100 AND received_time < 200 /',$sql))
            return new Result(array_map(fn($id) => ['id'=>(string)$id], array_keys($outputs)));
        if (!preg_match('/r\.id IN \(([0-9,]+)\)$/',$sql,$m)) throw new Exception('unexpected query');
        $rows = [];
        foreach (explode(',',$m[1]) as $id)
            $rows[] = ['app'=>'usnm_ocr','app_version_num'=>'114','hostid'=>$id > 1000 ? '10' : '9','stderr_out'=>$outputs[$id]];
        return new Result($rows);
    }
}
""")
            answers = root / "html/inc/outputs.json"
            scan = lambda: C.php(C.WRAPPER_STOPS_PHP, root, None, None, 30, "100", "200")["rows"]
            counted = {"pause_failed": 0, "unhandled": 0, "brief": 0, "not_stopped": 0, "not_removed": 0}
            expected = {2: {"pause_failed": 1, "unhandled": 1}, 3: {"pause_failed": 1}, 4: {"pause_failed": 1},
                        5: {"pause_failed": 1, "brief": 1}, 6: {"pause_failed": 1, "not_stopped": 1}, 7: {"brief": 1},
                        8: {"not_stopped": 1}, 10: {"not_removed": 1}, 12: {"pause_failed": 1, "unhandled": 1},
                        13: {"pause_failed": 1, "unhandled": 1}, 15: {"pause_failed": 1, "brief": 1},
                        16: {"brief": 1}, 17: {"brief": 1}, 18: {"pause_failed": 1, "not_stopped": 1},
                        19: {"pause_failed": 1, "not_stopped": 1}}
            for identity, text in outputs.items():
                with self.subTest(identity=identity):
                    answers.write_text(json.dumps({identity: text}))
                    self.assertEqual(scan(), [{"app": "usnm_ocr", "version": 114, "host": 9, "results": 1}
                                              | counted | expected.get(identity, {})])
            # More than one group of results, on two hosts.
            answers.write_text(json.dumps({identity: failed for identity in range(800, 1250)}))
            self.assertEqual([(row["host"], row["results"], row["unhandled"]) for row in scan()],
                             [(9, 201, 201), (10, 249, 249)])
            # do_query() returns false or, with PHP 8.1 and later, throws.
            for answer, reason in (("{}", "database_query_timeout"), ('{"errno": 3024}', "database_query_timeout"),
                                   ('{"errno": 1146}', "database_query_failed"), ("", "inventory_php_error")):
                with self.subTest(answer=answer), self.assertRaises(C.SourceFailed) as error:
                    answers.write_text(answer)
                    scan()
                self.assertEqual(error.exception.reason, reason)

    def test_the_handoff_r2_interval_sets_the_alert_limits(self):
        docs = self.documents()
        config = {"server": "/server", "controller": "/controller", "handoff_r2_copy": True}
        docs["/server"]["handoff_r2_copy"] = {"status": "off", "reason": "timer_off", "finished_at": None}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            facts = C.collect(config)
            self.assertEqual(facts["handoff_r2_copy"]["status"], "off")
            self.assertEqual(facts["handoff_r2_limits"], {"max_age_s": 7200, "failed_hold_s": 2700})
            self.assertEqual(C.collect(config | {"handoff_r2_interval_s": 600})["handoff_r2_limits"],
                             {"max_age_s": 2400, "failed_hold_s": 900})
            self.assertNotIn("handoff_r2_limits", C.collect({k: v for k, v in config.items() if k != "handoff_r2_copy"}))
            for value in (59, 86401, "1800", 1800.0, True, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"handoff_r2_interval_s": value})

    def test_handoff_r2_copy_is_opt_in_and_invalid_records_fail_the_server_source(self):
        docs = self.documents()
        config = {"server": "/server", "controller": "/controller"}
        watched = config | {"handoff_r2_copy": True}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("handoff_r2_copy", C.collect(config))
            self.assertEqual(C.collect(watched)["handoff_r2_copy"],
                             {"status": "unknown", "reason": "not_reported", "finished_at": None})
            for record in ({"status": "ok", "reason": "copy_ok", "finished_at": NOW - 60},
                           {"status": "failed", "reason": "copy_failed", "finished_at": NOW - 60},
                           {"status": "unknown", "reason": "status_missing", "finished_at": None}):
                docs["/server"]["handoff_r2_copy"] = record
                self.assertEqual(C.collect(watched)["handoff_r2_copy"], record)
                self.assertNotIn("handoff_r2_copy", C.collect(config))
            record = {"status": "ok", "reason": "copy_ok", "finished_at": NOW - 60}
            for bad in (record | {"status": "fine"}, record | {"reason": "a b"}, record | {"finished_at": None},
                        record | {"finished_at": -1}, record | {"finished_at": "1"},
                        record | {"finished_at": NOW + 1}, record | {"extra": 1},
                        record | {"status": "unknown"}, "ok"):
                with self.subTest(bad=bad):
                    docs["/server"]["handoff_r2_copy"] = bad
                    facts = C.collect(watched)
                    self.assertIn("server", facts["errors"])
                    self.assertEqual(facts["handoff_r2_copy"]["reason"], "server_unavailable")
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"handoff_r2_copy": value})

    def test_general_admission_is_opt_in_and_invalid_reports_fail_the_server_source(self):
        docs = self.documents()
        config = {"server": "/server", "controller": "/controller"}
        journalled = config | {"general_admission": True}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("general_admission", C.collect(config))
            self.assertEqual(C.collect(journalled)["general_admission"]["reason"], "not_reported")
            report = {"status": "closed", "reason": "closed_without_journal", "plan_classes": ["intel_vulkan_8b"]}
            docs["/server"]["general_admission"] = report
            self.assertEqual(C.collect(journalled)["general_admission"], report)
            self.assertNotIn("general_admission", C.collect(config))
            for bad in (report | {"status": "open"}, report | {"reason": "a b"}, report | {"plan_classes": [3]},
                        report | {"plan_classes": "intel_vulkan_8b"}, report | {"plan_classes": []},
                        report | {"status": "match"}, report | {"extra": 1}, "closed"):
                with self.subTest(bad=bad):
                    docs["/server"]["general_admission"] = bad
                    facts = C.collect(journalled)
                    self.assertIn("server", facts["errors"])
                    self.assertEqual(facts["general_admission"]["reason"], "server_unavailable")
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"general_admission": value})

    def test_a_class_the_newest_journal_left_general_and_the_policy_bounds_is_closed(self):
        # #1715: on 9 Nov 2026 a refresh from an older image rebuilt intel_vulkan_8b closed
        # (min_wu_id 2, max_wu_id 1) a day after --general opened it, and nothing recorded it.
        open_plans = {"nvidia_vulkan_8b": {"name": "nvidia_vulkan_8b"},
                      "intel_vulkan_8b": {"name": "intel_vulkan_8b"},
                      "amd_vulkan_8b": {"name": "amd_vulkan_8b", "min_wu_id": "2", "max_wu_id": "1"}}
        refreshed = open_plans | {"intel_vulkan_8b": {"name": "intel_vulkan_8b", "min_wu_id": "2", "max_wu_id": "1"}}
        match = {"status": "match", "reason": "policy_matches_journal", "plan_classes": []}
        with fixture() as root:
            self.assertEqual(C.general_admission(root, refreshed),
                             {"status": "match", "reason": "no_journal", "plan_classes": []})
            journal = root / C.ADMISSION_JOURNAL
            journal.mkdir(parents=True)
            self.assertEqual(C.general_admission(root, refreshed)["reason"], "no_journal")

            def write(name, admitted, at, mode="general"):
                (journal / name).write_text(json.dumps({
                    "plan_class": "intel_vulkan_8b", "admission_mode": mode, "general_admission": admitted,
                    "original_xml": "<plan_classes/>"}))
                os.utime(journal / name, (at, at))

            write("b.json", ["nvidia_vulkan_8b", "intel_vulkan_8b"], 200)
            write("z.json", ["nvidia_vulkan_8b"], 100)  # older, though its name sorts last
            self.assertEqual(C.general_admission(root, open_plans), match)
            closed = {"status": "closed", "reason": "closed_without_journal", "plan_classes": ["intel_vulkan_8b"]}
            self.assertEqual(C.general_admission(root, refreshed), closed)
            # Only an upper or a lower bound, or the class gone from the policy, is closed too.
            for plan in ({"name": "intel_vulkan_8b", "max_wu_id": "9"}, {"name": "intel_vulkan_8b", "min_wu_id": "9"}):
                self.assertEqual(C.general_admission(root, open_plans | {"intel_vulkan_8b": plan}), closed)
            self.assertEqual(C.general_admission(root, {"nvidia_vulkan_8b": {}}), closed)
            self.assertEqual(C.general_admission(root, {})["plan_classes"], ["intel_vulkan_8b", "nvidia_vulkan_8b"])
            # A journalled window or stop for the class is the newest record and no longer lists it.
            write("a.json", ["nvidia_vulkan_8b"], 300, "closed")
            self.assertEqual(C.general_admission(root, refreshed), match)
            # The tool's general_intent wins over that record's own general_admission: a window
            # for another class journalled after the refresh closed Intel still means Intel open.
            (journal / "c.json").write_text(json.dumps({
                "plan_class": "amd_vulkan_8b", "admission_mode": "bounded", "general_admission": ["nvidia_vulkan_8b"],
                "general_intent": ["intel_vulkan_8b", "nvidia_vulkan_8b"], "original_xml": "<plan_classes/>"}))
            os.utime(journal / "c.json", (310, 310))
            self.assertEqual(C.general_admission(root, refreshed), closed)
            self.assertEqual(C.general_admission(root, open_plans), match)
            (journal / "c.json").write_text(json.dumps({"general_admission": ["intel_vulkan_8b"], "general_intent": []}))
            os.utime(journal / "c.json", (310, 310))
            self.assertEqual(C.general_admission(root, refreshed), match)
            (journal / "c.json").write_text(json.dumps({"general_admission": [], "general_intent": "intel_vulkan_8b"}))
            os.utime(journal / "c.json", (310, 310))
            self.assertEqual(C.general_admission(root, refreshed)["reason"], "journal_invalid")
            (journal / "c.json").unlink()
            # Other files, directories and symlinks in the journal directory are not records.
            (journal / "notes.txt").write_text("x")
            (journal / "d.json").mkdir()
            (journal / "link.json").symlink_to(journal / "b.json")
            for name in ("notes.txt", "d.json"):
                os.utime(journal / name, (900, 900))
            self.assertEqual(C.general_admission(root, refreshed), match)
            for at, text in ((400, "{"), (500, "[]"), (600, '{"general_admission": "intel_vulkan_8b"}'),
                             (700, '{"general_admission": ["a b"]}'), (800, '{"admission_mode": "general"}')):
                (journal / "bad.json").write_text(text)
                os.utime(journal / "bad.json", (at, at))
                self.assertEqual(C.general_admission(root, open_plans),
                                 {"status": "unknown", "reason": "journal_invalid", "plan_classes": []})
            with patch.object(C, "MAX_ADMISSION_JOURNALS", 2):
                self.assertEqual(C.general_admission(root, open_plans)["reason"], "journal_too_large")
            with patch.object(C.os, "scandir", side_effect=PermissionError):
                self.assertEqual(C.general_admission(root, open_plans),
                                 {"status": "unknown", "reason": "journal_unreadable", "plan_classes": []})

    def unsendable(self, units, plans=None, versions=None, minimum=0):
        """unsendable_work over (id, batch, pin, age in hours, extra fields) workunits of usnm_qwen."""
        data = {"minimum_versions": {"usnm_ocr": 0, "usnm_qwen": minimum},
                "plans": plans or {"apple_gpu_x08": {"min_batch": "108", "max_batch": "108", "min_wu_id": "2",
                                                     "max_wu_id": "1"}},
                "versions": [{"app": "usnm_qwen", "platform": "mac", "plan_class": plan, "version_num": number}
                             for plan, number in versions or [("apple_gpu_x08", 120)]],
                "units": [{"app": "usnm_qwen", "id": uid, "batch": batch, "app_version_num": pin, "unsent": 1,
                           "assignments": 0} | dict(*extra) for uid, batch, pin, _, *extra in units]}
        record = C.unsendable_work(data, {unit[0]: NOW - int(unit[3] * 3600) for unit in units}, NOW)
        C.validate_unsendable(record, NOW)
        return record

    def test_work_submitted_while_every_class_was_closed_is_unsendable_after_the_grace_time(self):
        record = self.unsendable([(50, 108, 0, 700), (51, 108, 0, 800, {"unsent": 2}), (52, 108, 0, 5.9)])
        self.assertEqual(record, {
            "status": "ok", "reason": None, "workunits": 2, "results": 3, "oldest_created_at": NOW - 800 * 3600,
            "groups": [{"app": "usnm_qwen", "batch": 108, "workunits": 2, "results": 3,
                        "oldest_created_at": NOW - 800 * 3600}],
            "sendable": {"usnm_ocr": 0, "usnm_qwen": 0}})
        # Just at the limit is not yet over it.
        self.assertEqual(self.unsendable([(50, 108, 0, C.UNSENDABLE_GRACE_S / 3600)])["workunits"], 0)

    def test_work_left_below_a_moved_window_is_unsendable(self):
        plans = {"apple_gpu_x08": {"min_batch": "108", "max_batch": "108", "min_wu_id": "60", "max_wu_id": "90"},
                 "amd_vulkan_x08": {"min_batch": "108", "max_batch": "108", "min_wu_id": "2", "max_wu_id": "1"}}
        versions = [("apple_gpu_x08", 120), ("amd_vulkan_x08", 120)]
        units = [(59, 108, 0, 200), (60, 108, 0, 200), (90, 108, 0, 200), (91, 108, 0, 200), (70, 110, 0, 200)]
        record = self.unsendable(units, plans, versions)
        self.assertEqual((record["workunits"], record["sendable"]["usnm_qwen"]), (3, 2))
        self.assertEqual([(g["batch"], g["workunits"]) for g in record["groups"]], [(108, 2), (110, 1)])
        # Another open class that takes them is enough, and so is a version without a plan class.
        plans["amd_vulkan_x08"] = {"max_wu_id": "0"}
        self.assertEqual(self.unsendable(units, plans, versions)["workunits"], 0)
        plans["amd_vulkan_x08"] = {"max_wu_id": "1"}
        self.assertEqual(self.unsendable(units, plans, versions + [("", 120)])["workunits"], 0)

    def test_unsendable_work_follows_pins_and_the_apps_min_version(self):
        plans = {"open": {}}
        units = [(10, 108, 0, 200), (11, 108, 119, 200), (12, 108, 120, 200), (13, 108, 121, 200)]
        versions = [("open", 119), ("open", 120)]
        # Without min_version only the highest version is loaded; with it, every one from there up.
        for minimum, stuck in ((0, 2), (119, 1), (120, 2), (121, 4)):
            with self.subTest(minimum=minimum):
                self.assertEqual(self.unsendable(units, plans, versions, minimum)["workunits"], stuck)

    def test_a_class_without_batch_bounds_takes_only_the_schedulers_own_batch(self):
        for name, plan, taken in (("docker", {"docker": ""}, 1), ("docker_mt_2b", {"docker": ""}, 12),
                                  ("docker_nvidia_cuda_8b", {"docker": ""}, 18),
                                  ("docker_intel_opencl_4b", {"docker": ""}, 104),
                                  ("nvidia_cuda_8b", {}, 8), ("mt", {}, 2), ("nvidia_cuda_2b", {}, 2)):
            with self.subTest(name=name):
                units = [(50 + batch, batch, 0, 200) for batch in (0, 1, 2, 8, 12, 18, 104, 108)]
                record = self.unsendable(units, {name: plan}, [(name, 120)])
                self.assertEqual({g["batch"] for g in record["groups"]}, {1, 2, 8, 12, 18, 104, 108} - {taken})
        # Any bound of its own replaces that table.
        for bound in ({"min_batch": "1"}, {"max_batch": "200"}):
            record = self.unsendable([(50, 108, 0, 200)], {"docker": {"docker": ""} | bound}, [("docker", 120)])
            self.assertEqual(record["workunits"], 0)

    def test_the_batch_rule_matches_the_schedulers_shared_table(self):
        table = json.loads((ROOT / "boinc/scripts/batch-rule-cases.json").read_text())
        for case in table["cases"]:
            plan = {key: str(case[key]) for key in ("min_batch", "max_batch") if case[key]}
            if case["docker"]:
                plan["docker"] = ""
            with self.subTest(case=case):
                ranges = C.batch_ranges(case["name"], plan)
                self.assertEqual([b for b in table["batches"] if any(low <= b <= high for low, high in ranges)],
                                 case["takes"])

    def test_versions_of_a_deprecated_app_or_platform_are_not_read(self):
        query = re.search(r'\$versions = rows\("(.*?)"\);', Path(C.__file__).read_text(), re.S).group(1)
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE app (id INT, name TEXT, deprecated INT);
                CREATE TABLE platform (id INT, name TEXT, deprecated INT);
                CREATE TABLE app_version (id INT, appid INT, version_num INT, platformid INT, plan_class TEXT,
                                          deprecated INT);
                INSERT INTO app VALUES (6,'usnm_qwen',0),(7,'usnm_ocr',1);
                INSERT INTO platform VALUES (1,'linux',0),(2,'old',1);
                INSERT INTO app_version VALUES (1,6,120,1,'',0),(2,6,120,1,'',1),(3,6,120,2,'',0),(4,7,120,1,'',0);
            """)
            self.assertEqual([row[1] for row in db.execute(query)], [1])

    def test_unsendable_work_leaves_out_targeted_units_and_survives_an_odd_policy(self):
        units = [(50, 108, 0, 700, {"assignments": 1}), (51, 108, 0, 700)]
        record = self.unsendable(units)
        # The targeted unit is in neither count, whether or not a version could take it.
        self.assertEqual((record["workunits"], record["sendable"]["usnm_qwen"]), (1, 0))
        record = self.unsendable(units, {"open": {}}, [("open", 120)])
        self.assertEqual((record["workunits"], record["sendable"]["usnm_qwen"]), (0, 1))
        # A live version whose class the policy doesn't have takes nothing and hides nothing.
        gone = self.unsendable([(50, 108, 0, 700), (51, 109, 0, 700)], {"open": {"max_batch": "108"}},
                               [("open", 120), ("dropped", 120)])
        self.assertEqual((gone["status"], gone["workunits"], gone["sendable"]["usnm_qwen"]), ("ok", 1, 1))
        self.assertEqual(self.unsendable(units, {"open": {}}, [("dropped", 120)])["workunits"], 1)
        odd = self.unsendable(units, {"apple_gpu_x08": {"min_wu_id": "many"}})
        self.assertEqual((odd["status"], odd["reason"], odd["sendable"]), ("unknown", "policy_unsupported", None))
        many = self.unsendable([(50 + n, 200 + n, 0, 700) for n in range(C.MAX_UNSENDABLE_GROUPS + 5)])
        self.assertEqual((many["workunits"], len(many["groups"])),
                         (C.MAX_UNSENDABLE_GROUPS + 5, C.MAX_UNSENDABLE_GROUPS))

    def test_the_server_source_reports_unsendable_work_without_the_creation_times(self):
        with server_fixture() as root:
            php = root / "html/inc/boinc_db.inc"
            text = php.read_text()
            row = ("['app'=>'usnm_qwen','id'=>'%d','batch'=>'108','create_time'=>'%d','app_version_num'=>'0',"
                   "'hr_class'=>'0','rsc_memory_bound'=>'1','rsc_disk_bound'=>'1','unsent'=>'1',"
                   "'assignments'=>'0','hosts'=>null]")
            units = ",".join(row % (uid, NOW - 30 * 86400) for uid in (5, 50))
            versions = ("['app'=>'usnm_qwen','id'=>'1','version_num'=>'117','plan_class'=>'intel',"
                        "'platform'=>'linux']")
            php.write_text(text.replace("return new Result([]);", (
                f"if (str_contains($sql,'w.create_time,w.app_version_num')) return new Result([{units}]);\n"
                f"if (str_contains($sql,'FROM app_version')) return new Result([{versions}]);\n"
                "return new Result([]);")))
            with patch.object(C.time, "time", return_value=NOW):
                result = C.server(root, root / "window.env")
            # The fixture's one class takes workunits 2 to 10.
            self.assertEqual((result["unsendable_work"]["workunits"], result["unsendable_work"]["sendable"]),
                             (1, {"usnm_ocr": 0, "usnm_qwen": 1}))
            self.assertNotIn("create_time", result["units"][0])
            # A live version whose class the policy no longer has reaches collect() as the fault.
            policy = root / "plan_class_spec.xml"
            policy.write_text(policy.read_text().replace(">intel<", ">other<"))
            with patch.object(C.time, "time", return_value=NOW):
                result = C.server(root, root / "window.env") | {
                    "schema_version": 1, "source": "server", "observed_at": NOW}
                self.assertEqual(result["versions"], [])
                docs = self.documents() | {"/server": json.loads(json.dumps(result))}
                with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])):
                    facts = C.collect({"server": "/server", "controller": "/controller", "unsendable_work": True})
            self.assertNotIn("server", facts["errors"])
            self.assertEqual((facts["unsendable_work"]["status"], facts["unsendable_work"]["workunits"]), ("ok", 2))

    def test_unsendable_work_is_opt_in_and_absent_from_an_older_source(self):
        docs = self.documents()
        config = {"server": "/server", "controller": "/controller"}
        watched = config | {"unsendable_work": True, "main_timer_stopped": True}
        good = self.unsendable([(50, 108, 0, 700)]) | {"sendable": {"usnm_ocr": 7, "usnm_qwen": 0}}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            self.assertNotIn("unsendable_work", C.collect(config))
            facts = C.collect(watched)
            self.assertEqual((facts["unsendable_work"]["status"], facts["unsendable_work"]["reason"]),
                             ("unknown", "not_reported"))
            self.assertNotIn("sendable", facts["main_timer_stopped"])
            self.assertNotIn("server", facts["errors"])
            docs["/server"]["unsendable_work"] = good
            facts = C.collect(watched)
            self.assertEqual(facts["unsendable_work"], good)
            # Beside the total of unsent work, whose meaning stays.
            self.assertEqual(facts["main_timer_stopped"], {"timer_active": None, "unsent": 0, "sendable": 7})
            self.assertNotIn("unsendable_work", C.collect(config))
            for bad in ("x", good | {"extra": 1}, good | {"status": "bad"}, good | {"reason": "x"},
                        good | {"workunits": 0}, good | {"results": 0}, good | {"groups": []},
                        good | {"groups": good["groups"] * 17}, good | {"sendable": {"usnm_ocr": 1}},
                        good | {"oldest_created_at": NOW + 1}, good | {"status": "unknown", "reason": "x"}):
                with self.subTest(bad=bad):
                    docs["/server"]["unsendable_work"] = bad
                    facts = C.collect(watched)
                    self.assertIn("server", facts["errors"])
                    self.assertEqual(facts["unsendable_work"]["reason"], "server_unavailable")
            for value in ("yes", 1, None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    C.collect(config | {"unsendable_work": value})

    def test_php_server_reports_general_admission_only_when_asked(self):
        with server_fixture() as root:
            output = root / "status.json"
            args = ["server", "--project", str(root), "--window-env", str(root / "window.env"),
                    "--output", str(output)]
            self.assertEqual(C.main(args), 0)
            self.assertNotIn("general_admission", json.loads(output.read_text()))
            self.assertEqual(C.main(args + ["--admission-journal"]), 0)
            self.assertEqual(json.loads(output.read_text())["general_admission"],
                             {"status": "match", "reason": "no_journal", "plan_classes": []})
            journal = root / C.ADMISSION_JOURNAL
            journal.mkdir(parents=True)
            (journal / "a.json").write_text(json.dumps({"general_admission": ["not_in_this_policy"]}))
            self.assertEqual(C.main(args + ["--admission-journal"]), 0)
            document = json.loads(output.read_text())
            self.assertEqual(document["general_admission"], {
                "status": "closed", "reason": "closed_without_journal", "plan_classes": ["not_in_this_policy"]})
            self.assertEqual(C.fresh(document | {"observed_at": NOW}, NOW, "server")["general_admission"],
                             document["general_admission"])

    def test_a_paused_own_client_is_zero_idle_capacity_not_unknown(self):
        docs = self.documents()
        own = docs["/own"]
        docs["/own"] = dict(own, idle_cpu=0, available_cpu=0, memory_bytes=0, disk_bytes=0, paused=True,
                            idle_gpu={vendor: 0 for vendor in own["idle_gpu"]})
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        config["clients"] = ["/own"]
        for fallback in (False, True):
            prefs = docs["/server"]["host_preferences"][str(own["host_id"])]
            prefs["fallback"] = fallback
            with self.subTest(fallback=fallback), patch.object(C.time, "time", return_value=NOW), \
                    patch.object(C, "read_source", side_effect=lambda path: docs[path]):
                facts = C.collect(config)
                document, _ = F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")
                checks = {c["code"]: c for c in document["checks"]}
                for code in ("cpu_shortage", "gpu_shortage"):
                    self.assertEqual((checks[code]["state"], checks[code]["idle_slots"]), ("healthy", 0))

    def test_client_bindings_must_match_the_reported_host(self):
        docs = self.documents()
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        with patch.object(C, "read_source", side_effect=lambda path: docs[path]), \
                patch.object(C.time, "time", return_value=NOW):
            config["clients"] = [{"location": "/own", "host_id": 9}]
            facts = C.collect(config)
            self.assertEqual(facts["errors"], [])
            self.assertEqual(facts["supply"]["gpu"], {"idle": 1, "eligible": 1})
            config["clients"] = [{"location": "/own", "host_id": 12}]
            facts = C.collect(config)
            self.assertEqual(facts["sources"]["client_0"],
                             {"observed_at": None, "state": "unknown", "reason": "host_binding_mismatch"})
            self.assertEqual(facts["errors"], ["client_0"])
            self.assertNotIn("supply", facts)
        for clients in ("/own", [{"location": "/own"}], [{"location": "/own", "host_id": 0}],
                        [{"location": "/own", "host_id": True}], [{"location": "", "host_id": 9}],
                        ["/own", {"location": "/own", "host_id": 9}],
                        [{"location": "/own", "host_id": 9}, {"location": "/cpu-own", "host_id": 9}],
                        [f"/own-{i}" for i in range(33)]):
            with self.subTest(clients=clients), self.assertRaises(ValueError):
                C.own_clients({"clients": clients})

    def test_expected_gpus_is_opt_in_and_names_bound_own_clients(self):
        docs = self.documents()
        docs["/ten"] = dict(docs["/own"], host_id=10)
        for path in ("/own", "/ten"):
            docs[path].pop("gpu_devices", None)
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        config["clients"] = [{"location": "/own", "host_id": 9}, {"location": "/ten", "host_id": 10}]
        watched = config | {"expected_gpus": {"9": ["NVIDIA", "intel_gpu"]}}
        healthy = {"missing": [], "hosts": 0, "unknown": None}
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            # A source that doesn't send its devices is unknown, never a fault.
            self.assertEqual(C.collect(watched)["gpu_unusable"], healthy | {"unknown": "not_reported"})
            docs["/own"]["gpu_devices"] = {"NVIDIA": 1, "intel_gpu": 1}
            self.assertEqual(C.collect(watched)["gpu_unusable"], healthy)
            # Without the key nothing changes, also when a GPU is gone.
            for devices, missing in (({"intel_gpu": 1}, ["host 9: NVIDIA"]),
                                     ({"NVIDIA": 0, "intel_gpu": 1}, ["host 9: NVIDIA"]),
                                     ({}, ["host 9: NVIDIA", "host 9: intel_gpu"])):
                docs["/own"]["gpu_devices"] = devices
                with self.subTest(devices=devices):
                    facts = C.collect(watched)
                    self.assertEqual(facts.pop("gpu_unusable"), {"missing": missing, "hosts": 1, "unknown": None})
                    self.assertEqual(facts, C.collect(config))
            # Another host that can't be judged doesn't hide the fault, and alone it is unknown.
            both = config | {"expected_gpus": {"9": ["NVIDIA"], "10": ["NVIDIA"]}}
            del docs["/ten"]
            self.assertEqual(C.collect(both)["gpu_unusable"],
                             {"missing": ["host 9: NVIDIA"], "hosts": 1, "unknown": "client_unavailable"})
            docs["/own"]["gpu_devices"] = {"NVIDIA": 1}
            self.assertEqual(C.collect(both)["gpu_unusable"], healthy | {"unknown": "client_unavailable"})
            # A stale document, or one from another host, is no evidence either.
            docs["/own"]["gpu_devices"] = {}
            one = config | {"expected_gpus": {"9": ["NVIDIA"]}}
            for change in ({"observed_at": NOW - 3600}, {"host_id": 12}):
                with self.subTest(change=change), patch.dict(docs, {"/own": docs["/own"] | change}):
                    self.assertEqual(C.collect(one)["gpu_unusable"], healthy | {"unknown": "client_unavailable"})
            for value in (None, True, [], {}, {"11": ["NVIDIA"]}, {9: ["NVIDIA"]}, {"9": []}, {"9": "NVIDIA"},
                          {"9": ["nvidia"]}, {"9": ["NVIDIA", "NVIDIA"]}, {"9": [["NVIDIA"]]}):
                with self.subTest(value=value), self.assertRaisesRegex(ValueError, "expected_gpus"):
                    C.collect(config | {"expected_gpus": value})
            with self.assertRaisesRegex(ValueError, "expected_gpus"):  # no verified binding
                C.collect(config | {"clients": ["/own"], "expected_gpus": {"9": ["NVIDIA"]}})

    def test_only_a_gpu_the_client_does_not_detect_is_unusable(self):
        # 10 Nov: a restarted client found no usable GPU and its GPU tasks waited for it.
        expected = {"client_0": (9, ["intel_gpu"])}
        with client_rpc_fixture() as (root, port, answers, _):
            base, status = answers["get_state"], answers["get_cc_status"]
            gone = re.sub(r"<coprocs>.*?</coprocs>", "<coprocs></coprocs>", base, flags=re.S)
            self.assertNotEqual(gone, base)
            lost = queued_task("", "<coproc_missing/>") + "</client_state>"
            paused = status.replace(">0</task_suspend_reason", ">1</task_suspend_reason")
            for state, cc_status, missing in (
                    (base, status, []),
                    (base, paused, []),
                    (base, status.replace(">0</gpu_suspend_reason", ">1</gpu_suspend_reason"), []),
                    (base.replace("</hostid>", "</hostid><no_rsc_pref>intel_gpu</no_rsc_pref>"), status, []),
                    (base.replace("</hostid>", "</hostid><no_rsc_config>intel_gpu</no_rsc_config>"), status, []),
                    (gone, status, ["host 9: intel_gpu"]),
                    (gone, paused, ["host 9: intel_gpu"]),
                    (gone.replace("</client_state>", lost), status, ["host 9: intel_gpu"])):
                answers["get_state"], answers["get_cc_status"] = state, cc_status
                with self.subTest(state=state, status=cc_status):
                    self.assertEqual(C.unusable_gpus(expected, {"client_0": C.client(root, port)})["missing"], missing)

    def unproven_documents(self):
        """Host 9 proven, host 10 (the GPU host on 10 Nov) busy with tasks it can't count (#1698)."""
        docs = self.documents()
        docs["/ten"] = dict(docs["/own"], **host(10))
        docs["/ten"].update(idle_cpu=0, available_cpu=0, memory_bytes=0, disk_bytes=0, idle_gpu={"intel_gpu": 0},
                            capacity_unproven=True, unproven="active_task_resource_usage_unavailable")
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        return docs, config

    def test_an_unproven_host_is_excluded_and_shortage_judged_from_the_others(self):
        docs, config = self.unproven_documents()
        config["clients"] = [{"location": "/own", "host_id": 9}, {"location": "/ten", "host_id": 10}]
        excluded = [{"source": "client_1", "host_id": 10, "reason": "active_task_resource_usage_unavailable"}]
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            facts = C.collect(config)
            self.assertEqual(facts["errors"], [])
            self.assertEqual(facts["sources"]["client_1"],
                             {"observed_at": NOW, "state": "fresh", "unproven": "active_task_resource_usage_unavailable"})
            self.assertEqual(facts["supply"]["gpu"], {"idle": 1, "eligible": 1})
            self.assertEqual(facts["excluded_hosts"], excluded)
            _, previous = F.evaluate(facts, {}, NOW - 60, 940, "boot", "cfg")
            document, _ = F.evaluate(facts, previous, NOW, 1000, "boot", "cfg")
            checks = {c["code"]: c for c in document["checks"]}
            for code in ("cpu_shortage", "gpu_shortage"):
                self.assertEqual(checks[code]["excluded_hosts"], excluded)
                self.assertNotIn("cause", checks[code])
            self.assertEqual((checks["gpu_shortage"]["state"], checks["collection"]["state"]), ("healthy", "healthy"))
            self.assertFalse([c["code"] for c in document["checks"] if c["state"] == "unknown"])
            # A real shortage on the proven host still shows.
            docs["/server"]["units"][0]["unsent"] = 0
            document, _ = F.evaluate(C.collect(config), {}, NOW, 1000, "boot", "cfg")
            gpu = next(c for c in document["checks"] if c["code"] == "gpu_shortage")
            self.assertEqual((gpu["state"], gpu["idle_slots"], gpu["eligible_results"]), ("pending", 1, 0))
            # The excluded host's own slots never count, even if a document claimed some.
            docs["/server"]["units"][0]["unsent"] = 2
            docs["/ten"].update(idle_gpu={"intel_gpu": 1}, idle_cpu=1, available_cpu=1, memory_bytes=1000,
                               disk_bytes=1000)
            self.assertEqual(C.collect(config)["supply"]["gpu"], {"idle": 1, "eligible": 1})
            # Without the exclusion host 10 is just another own host.
            for key in ("capacity_unproven", "unproven"):
                del docs["/ten"][key]
            facts = C.collect(config)
            self.assertNotIn("excluded_hosts", facts)
            self.assertEqual(facts["supply"]["gpu"], {"idle": 2, "eligible": 2})

    def test_every_own_host_unproven_is_unknown_with_the_clients_cause(self):
        docs, config = self.unproven_documents()
        config["clients"] = ["/ten"]
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            facts = C.collect(config)
        self.assertNotIn("supply", facts)
        self.assertEqual(facts["supply_errors"], {"cpu": "no_proven_clients", "gpu": "no_proven_clients"})
        self.assertCountEqual(facts["errors"], ["cpu_no_proven_clients", "gpu_no_proven_clients"])
        previous = {}
        for minute in range(5):
            document, previous = F.evaluate(facts, previous, NOW + 60 * minute, 1000 + 60 * minute, "boot", "cfg")
        checks = {c["code"]: c for c in document["checks"]}
        for code in ("cpu_shortage", "gpu_shortage"):
            self.assertEqual((checks[code]["state"], checks[code]["reason"], checks[code]["cause"]),
                             ("unknown", "no_proven_clients", "source:clients"))
            self.assertEqual(checks[code]["excluded_hosts"][0]["host_id"], 10)
        # One source:clients alert row, as before #1698; collection adds nothing uncovered.
        self.assertEqual((checks["collection"]["state"], checks["collection"]["uncovered"]), ("firing", 0))

    def test_the_client_retry_is_skipped_when_the_shared_budget_is_spent(self):
        def run(budget_left):
            calls = []

            def failing(*args):
                calls.append(1)
                raise OSError("down")
            clock = iter([0, C.CLIENT_BUDGET_S - budget_left])
            with fixture() as root, patch.object(C, "client", failing), patch.object(C.time, "sleep"), \
                    patch.object(C.time, "monotonic", lambda: next(clock)):
                C.main(["client", "--data-dir", str(root), "--port", "1", "--output", str(root / "c.json")])
            return len(calls)
        self.assertEqual(run(C.CLIENT_RETRY_MIN_S + 5), 2)
        self.assertEqual(run(C.CLIENT_RETRY_MIN_S - 5), 1)

    def test_an_unreachable_client_is_still_an_error(self):
        docs, config = self.unproven_documents()
        config["clients"] = ["/own", "/down"]
        with fixture() as root:
            (root / "gui_rpc_auth.cfg").write_text("secret")
            with socket.socket() as closed:
                closed.bind(("127.0.0.1", 0))
                port = closed.getsockname()[1]
            output = root / "client.json"
            with patch.object(C.time, "time", return_value=NOW):
                self.assertEqual(C.main(["client", "--data-dir", str(root), "--port", str(port),
                                         "--output", str(output)]), 1)
            docs["/down"] = json.loads(output.read_text())
        self.assertEqual(docs["/down"]["error"], "source unavailable")
        self.assertNotIn("capacity_unproven", docs["/down"])
        with patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                patch.object(C.time, "time", return_value=NOW):
            facts = C.collect(config)
        self.assertEqual(facts["sources"]["client_1"]["state"], "unknown")
        self.assertNotIn("supply", facts)
        document, _ = F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")
        gpu = next(c for c in document["checks"] if c["code"] == "gpu_shortage")
        self.assertEqual((gpu["state"], gpu["cause"]), ("unknown", "source:clients"))

    def test_fresh_takes_unproven_capacity_only_as_a_pair_with_a_listed_reason(self):
        docs, _ = self.unproven_documents()
        good = docs["/ten"]
        self.assertIs(C.fresh(deepcopy(good), NOW, "client")["capacity_unproven"], True)
        for bad in ({"capacity_unproven": False}, {"capacity_unproven": 1}, {"unproven": "client_restarted"},
                    {"unproven": None}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "invalid unproven capacity"):
                C.fresh(dict(good, **bad), NOW, "client")
        for key in ("capacity_unproven", "unproven"):
            alone = dict(good)
            del alone[key]
            with self.subTest(alone=key), self.assertRaisesRegex(ValueError, "invalid unproven capacity"):
                C.fresh(alone, NOW, "client")
        # A source from before #1698 still sends the error, and stays unknown with its reason.
        with self.assertRaisesRegex(C.SupplyUnknown, "active_task_resource_usage_unavailable"):
            C.fresh({"schema_version": 1, "source": "client", "observed_at": NOW,
                     "error": "active_task_resource_usage_unavailable"}, NOW, "client")

    def test_disk_is_shared_between_cpu_and_gpu_allocations(self):
        docs = self.documents()
        docs["/own"].update(cpus=2, idle_cpu=2)
        docs["/server"]["units"][0]["rsc_disk_bound"] = 600
        docs["/server"]["units"].append(dict(docs["/server"]["units"][0], id=6, app="usnm_ocr"))
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        config["clients"] = ["/own"]
        with patch.object(C, "read_source", side_effect=lambda path: docs[path]), \
                patch.object(C.time, "time", return_value=NOW):
            facts = C.collect(config)
            self.assertEqual(facts["supply"], {})
            self.assertCountEqual(facts["errors"], ["cpu_shared_disk_budget", "gpu_shared_disk_budget"])
            docs["/own"]["disk_bytes"] = 1200
            facts = C.collect(config)
            self.assertEqual(facts["errors"], [])
            self.assertEqual(facts["supply"], {"cpu": {"idle": 1, "eligible": 1},
                                              "gpu": {"idle": 1, "eligible": 1}})

    def test_shared_cpu_and_ram_overlap_are_unknown_then_recover_without_hiding_shortage(self):
        docs = self.documents()
        docs["/server"]["units"].append(dict(docs["/server"]["units"][0], id=6, app="usnm_ocr"))
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        config["clients"] = ["/own"]
        with patch.object(C, "read_source", side_effect=lambda path: docs[path]), \
                patch.object(C.time, "time", return_value=NOW):
            for reason, updates in (("shared_cpu_budget", {}),
                                    ("shared_memory_budget", {"cpus": 2, "idle_cpu": 2, "memory_bytes": 15})):
                docs["/own"].update(updates)
                facts = C.collect(config)
                self.assertEqual(facts["supply"], {})
                document, _ = F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")
                for resource in ("cpu", "gpu"):
                    check = next(c for c in document["checks"] if c["code"] == resource + "_shortage")
                    self.assertEqual((check["state"], check["reason"]), ("unknown", reason))
                    self.assertIsNone(check["eligible_results"])
            docs["/own"]["memory_bytes"] = 20
            facts = C.collect(config)
            self.assertEqual(facts["errors"], [])
            self.assertEqual(facts["supply"]["cpu"], {"idle": 1, "eligible": 1})
            cpu_stock = docs["/server"]["units"].pop()
            limited = C.collect(config)
            self.assertEqual(limited["supply_errors"]["cpu"], "shared_capacity_unproven")
            self.assertNotIn("cpu", limited["supply"])
            docs["/server"]["units"].append(cpu_stock)
            # A separate CPU host has genuine free capacity: its shortage must
            # still fire, without counting CPU support reserved by the GPU host.
            docs["/server"]["host_preferences"]["9"]["apps"] = ["usnm_qwen"]
            docs["/server"]["host_preferences"]["10"]["apps"] = ["usnm_ocr"]
            docs["/cpu-own"] = docs["/own"] | host(10) | {"cpus": 2, "idle_cpu": 2, "idle_gpu": {}}
            config["clients"].append("/cpu-own")
            facts = C.collect(config)
            previous = {}
            for elapsed in range(0, 1801, 60):
                document, previous = F.evaluate(facts, previous, NOW + elapsed, 1000 + elapsed, "boot", "cfg")
            checks = {c["code"]: c for c in document["checks"]}
            self.assertEqual(checks["cpu_shortage"]["state"], "firing")
            self.assertEqual(checks["gpu_shortage"]["state"], "healthy")

    def test_missing_gpu_profile_is_unknown_without_poisoning_cpu_evidence(self):
        docs = self.documents()
        docs["/own"]["idle_gpu"]["NVIDIA"] = 1
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        config["clients"] = ["/own"]
        with patch.object(C, "read_source", side_effect=lambda path: docs[path]), \
                patch.object(C.time, "time", return_value=NOW):
            facts = C.collect(config)
            self.assertEqual(facts["errors"], ["gpu_eligibility"])
            self.assertIn("cpu", facts["supply"])
            self.assertNotIn("gpu", facts["supply"])
            docs["/server"]["host_preferences"]["9"]["blocked"] = ["NVIDIA"]
            recovered = C.collect(config)
            self.assertEqual(recovered["errors"], [])
            self.assertEqual(recovered["supply"]["gpu"], {"idle": 1, "eligible": 1})

    def test_late_source_forces_shared_completion_freshness(self):
        for delay, expected in ((5, "fresh"), (15, "unknown")):
            with self.subTest(delay=delay):
                docs = self.documents()
                docs["/server"]["observed_at"] = NOW - 175
                config = {name: "/" + name for name in ("server", "controller", "backlog")}
                config["clients"] = ["/own"]
                clock = [NOW]
                early_validation = threading.Event()
                real_fresh = C.fresh

                def read(path):
                    if path == "/own":
                        early_validation.wait(.1)
                        clock[0] = NOW + delay
                    return docs[path]

                def validate(document, now, kind):
                    if kind == "server":
                        early_validation.set()
                    return real_fresh(document, now, kind)

                with patch.object(C, "read_source", side_effect=read), \
                        patch.object(C, "fresh", side_effect=validate), \
                        patch.object(C.time, "time", side_effect=lambda: clock[0]):
                    facts = C.collect(config)
                self.assertEqual(facts["observed_at"], NOW + delay)
                self.assertEqual(facts["sources"]["server"]["state"], expected)
                self.assertEqual("enabled_until" in facts, expected == "fresh")
                self.assertEqual(facts["sources"]["controller"]["state"], "fresh")

    def test_slow_allocation_cannot_renew_expired_source_evidence(self):
        docs = self.documents()
        docs["/server"]["observed_at"] = NOW - 175
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        config["clients"] = ["/own"]
        clock = [NOW]
        real_supply = C.supply

        def allocate(*args):
            result = real_supply(*args)
            clock[0] = NOW + 15
            return result

        with patch.object(C, "read_source", side_effect=lambda path: docs[path]), \
                patch.object(C, "supply", side_effect=allocate), \
                patch.object(C.time, "time", side_effect=lambda: clock[0]):
            facts = C.collect(config)
        self.assertEqual(facts["observed_at"], NOW + 15)
        self.assertEqual(facts["sources"]["server"]["reason"], "stale_at_completion")
        self.assertNotIn("supply", facts)
        self.assertNotIn("enabled_until", facts)
        self.assertTrue(facts["tick"]["ok"])

    def test_slow_allocation_drops_expired_archive_runs_from_a_stale_tick_envelope(self):
        # The runs of a no_recent_controller_tick envelope get the same completion check (#835): once
        # expired they are dropped, and the controller's reason stays no_recent_controller_tick.
        for delay, expected in ((0, [[NOW - 60, None]]), (15, None)):
            docs = self.documents()
            docs["/controller"] = {"schema_version": 1, "source": "controller", "observed_at": NOW - 175,
                                   "error": C.NO_RECENT_TICK, "archive_runs": [[NOW - 60, None]]}
            config = {name: "/" + name for name in ("server", "controller", "backlog")}
            config["clients"] = ["/own"]
            clock = [NOW]
            real_supply = C.supply

            def allocate(*args):
                result = real_supply(*args)
                clock[0] = NOW + delay
                return result

            with self.subTest(delay=delay), \
                    patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs[path])), \
                    patch.object(C, "supply", side_effect=allocate), \
                    patch.object(C.time, "time", side_effect=lambda: clock[0]):
                facts = C.collect(config)
            self.assertEqual(facts.get("archive_runs"), expected)
            self.assertEqual(facts["sources"]["controller"]["reason"], C.NO_RECENT_TICK)
            self.assertIn("controller", facts["errors"])

    def test_monitor_does_not_replace_completion_time_with_later_publication_time(self):
        with fixture() as root:
            config = root / "config.json"
            config.write_text("{}")
            facts = {"observed_at": NOW, "enabled_until": NOW + 21601}
            with patch.object(C, "collect", return_value=facts), \
                    patch.object(F.time, "time", return_value=NOW + 1000), \
                    contextlib.redirect_stdout(io.StringIO()):
                document = F.monitor(config, root / "state")
            self.assertEqual(document["observed_at"], NOW)
            self.assertEqual(next(c for c in document["checks"]
                                  if c["code"] == "qwen_refill_window")["state"], "healthy")

    def test_monitor_reads_the_maintenance_file_until_it_expires_or_is_damaged(self):
        with fixture() as root:
            config, state_dir = root / "config.json", root / "state"
            config.write_text("{}")
            state_dir.mkdir()
            facts = {"tick": {"ok": False, "seconds": 1, "maintenance_failure_at": 0, "failed_in_a_row": 3}}
            with patch.object(C, "collect", side_effect=lambda _: dict(facts, observed_at=int(F.time.time()))), \
                    patch.object(F.time, "time", return_value=NOW) as wall, \
                    contextlib.redirect_stdout(io.StringIO()):
                def tick(at):
                    wall.return_value = at
                    checks = F.monitor(config, state_dir)["checks"]
                    return next(c for c in checks if c["code"] == "controller_tick")["state"]

                self.assertEqual(tick(NOW), "firing")
                F.start_maintenance(state_dir, 1, "rollout", ["controller_tick"], NOW)
                self.assertEqual((tick(NOW + 59), tick(NOW + 60)), ("pending", "firing"))
                F.start_maintenance(state_dir, 1, "rollout", ["controller_tick"], NOW + 60)
                self.assertEqual(tick(NOW + 61), "pending")
                (state_dir / F.MAINTENANCE_FILE).write_bytes(b'{"checks": ["\xff')
                self.assertEqual(tick(NOW + 62), "firing")

    def test_wrong_json_shapes_are_source_local_and_recover(self):
        with fixture() as root:
            docs = self.documents()
            paths = {name: root / (name[1:] + ".json") for name in docs}
            for name, value in docs.items():
                paths[name].write_text(json.dumps(value))
            config = {name: str(paths["/" + name]) for name in ("server", "controller", "backlog")}
            config["clients"] = [str(paths["/own"])]
            cases = [(name, value) for name in ("/server", "/controller", "/backlog", "/own")
                     for value in (None, [])]
            cases += [
                ("/server", dict(docs["/server"], host_preferences=[])),
                ("/server", dict(docs["/server"], plans={"intel": []})),
                ("/controller", dict(docs["/controller"], tick=[])),
                ("/own", dict(docs["/own"], gpu_capabilities={"intel_gpu": None})),
            ]
            for name, value in cases:
                with self.subTest(source=name, value=value), patch.object(C.time, "time", return_value=NOW):
                    paths[name].write_text(json.dumps(value))
                    facts = C.collect(config)
                    source = "client_0" if name == "/own" else name[1:]
                    self.assertEqual(facts["errors"], [source])
                    self.assertEqual(facts["sources"][source]["state"], "unknown")
                    document, _ = F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")
                    checks = {c["code"]: c["state"] for c in document["checks"]}
                    if name != "/server":
                        self.assertEqual(checks["qwen_refill_window"], "healthy")
                    if name != "/controller":
                        self.assertEqual(checks["controller_tick"], "healthy")
                    paths[name].write_text(json.dumps(docs[name]))
                    self.assertEqual(C.collect(config)["errors"], [])

    def test_failure_acknowledgement_waits_for_all_publication_steps(self):
        class FailedFlush(io.StringIO):
            def flush(self):
                raise OSError("fixture flush failure")

        for stage in ("feed-health.json", "feed-health.prom", "flush", "duration.json"):
            with self.subTest(stage=stage), fixture() as root:
                config = root / "config.json"
                config.write_text("{}")
                state_dir = root / "state"
                facts = {"tick": {"ok": True, "seconds": 1, "last_failure_at": 0}}
                real_write = F.atomic_text

                def write(path, value):
                    if path.name == stage:
                        raise OSError("fixture publication failure")
                    return real_write(path, value)

                with patch.object(C, "collect", side_effect=lambda _: dict(facts, observed_at=int(F.time.time()))), \
                        patch.object(F.time, "time", return_value=NOW) as wall:
                    with contextlib.redirect_stdout(io.StringIO()):
                        F.monitor(config, state_dir)
                    before = (state_dir / "duration.json").read_bytes()
                    facts["tick"]["last_failure_at"] = NOW + 10
                    wall.return_value = NOW + 60
                    output = FailedFlush() if stage == "flush" else io.StringIO()
                    with patch.object(F, "atomic_text", side_effect=write), \
                            contextlib.redirect_stdout(output), self.assertRaises(OSError):
                        F.monitor(config, state_dir)
                    self.assertEqual((state_dir / "duration.json").read_bytes(), before)
                    for elapsed, expected in ((120, "firing"), (180, "healthy")):
                        wall.return_value = NOW + elapsed
                        emitted = io.StringIO()
                        with contextlib.redirect_stdout(emitted):
                            document = F.monitor(config, state_dir)
                        self.assertEqual(next(c for c in document["checks"]
                                              if c["code"] == "controller_tick")["state"], expected)
                        self.assertEqual(json.loads(emitted.getvalue()), document)
                        self.assertEqual(json.loads((state_dir / "feed-health.json").read_text()), document)
                        self.assertIn(f'check="controller_tick",state="{expected}"}} 1',
                                      (state_dir / "feed-health.prom").read_text())
                        self.assertEqual(json.loads((state_dir / "duration.json").read_text())["last_failure_at"],
                                         NOW + 10)

    def test_actual_process_limits_and_failed_read(self):
        self.assertEqual(C.run([sys.executable, "-c", "print('observed')"]), b"observed\n")
        with self.assertRaises(ValueError):
            C.run([sys.executable, "-c", "print('x'*2000)"], limit=100)
        with self.assertRaises(ValueError):
            C.run([sys.executable, "-c", "raise SystemExit(2)"])
        with patch.object(C, "TIMEOUT", .05), self.assertRaises(TimeoutError):
            C.run([sys.executable, "-c", "import time; time.sleep(2)"])
        with patch.object(C, "TIMEOUT", .05), self.assertRaises(TimeoutError):
            C.run([sys.executable, "-c", "import os,time; os.close(1); time.sleep(2)"])

    def test_exited_process_leader_does_not_leave_its_child_running(self):
        for mode, error in (("timeout", TimeoutError), ("overflow", ValueError),
                            ("failure", ValueError), ("success", None)):
            with self.subTest(mode=mode), fixture() as root, socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                listener.settimeout(2)
                code = f"""
import os
from pathlib import Path
import socket
import time
leader = os.getpid()
child = os.fork()
if child:
    Path("child.pid").write_text(str(child))
    os._exit(2 if {mode!r} == "failure" else 0)
while os.getppid() == leader:
    time.sleep(.01)
with socket.create_connection({listener.getsockname()!r}, timeout=2) as connection:
    connection.sendall(b"ready")
    if {mode!r} == "overflow":
        os.write(1, b"x" * 2000)
    elif {mode!r} != "timeout":
        os.close(1)
    time.sleep(30)
"""
                stopped = False
                try:
                    with patch.object(C, "TIMEOUT", 2):
                        if error:
                            with self.assertRaises(error):
                                C.run([sys.executable, "-c", code], cwd=root, limit=100)
                        else:
                            self.assertEqual(C.run([sys.executable, "-c", code], cwd=root, limit=100), b"")
                    connection, _ = listener.accept()
                    with connection:
                        connection.settimeout(2)
                        with connection.makefile("rb") as stream:
                            self.assertEqual(stream.read(5), b"ready")
                            try:
                                self.assertEqual(stream.read(1), b"")
                            except TimeoutError:
                                self.fail("collector left its exited leader's child running")
                            stopped = True
                finally:
                    if not stopped and (root / "child.pid").exists():
                        try:
                            os.kill(int((root / "child.pid").read_text()), signal.SIGKILL)
                        except ProcessLookupError:
                            pass

    def test_atomic_output_replaces_success_with_explicit_unknown(self):
        with fixture() as root:
            output = root / "status.json"
            F.atomic_json(output, {"old": "success"})
            with patch.object(C, "controller", side_effect=ValueError("private secret")):
                self.assertEqual(C.main(["controller", "--output", str(output)]), 1)
            result = json.loads(output.read_text())
            self.assertEqual(result["error"], "source unavailable")
            self.assertNotIn("private", output.read_text())
            self.assertFalse(output.with_suffix(".json.new").exists())

    def test_actual_evaluator_process_restart_preserves_duration_and_updates_json_metrics(self):
        with fixture() as root:
            docs = self.documents()
            now = int(time.time())
            config = {}
            for name, value in docs.items():
                value["observed_at"] = now
                if value["source"] == "controller":
                    value["tick"]["finished_at"] = now
                if value["source"] == "server":
                    value["last_workunits"] = {app: now - 20 for app in C.APP_NAMES}
                    value["enabled_until"] = now + 86400
                path = root / (name[1:] + ".json")
                path.write_text(json.dumps(value))
                config[name[1:]] = str(path)
            config["clients"] = [config.pop("own")]
            config.pop("volunteer")
            config_path = root / "config.json"
            config_path.write_text(json.dumps(config))
            args = [sys.executable, str(Path(F.__file__)), "--config", str(config_path),
                    "--state-dir", str(root / "state")]
            # The 15 s default is for a source in production; on a busy runner the evaluator can
            # take longer to start. The limit here only stops a hang.
            first = json.loads(C.run(args, timeout=600))
            # Held three minutes (COLLECTION_HOLD_S): the first unknown evaluation is pending.
            self.assertEqual(next(c for c in first["checks"] if c["code"] == "collection")["state"], "pending")
            time.sleep(1.05)
            args[2:4] = [f"--config={config_path}"]
            second = json.loads(C.run(args, timeout=600))
            self.assertEqual(next(c for c in second["checks"] if c["code"] == "collection")["state"], "healthy")
            self.assertGreater(next(c for c in second["checks"] if c["code"] == "usnm_ocr_no_work")["duration_s"], 0)
            self.assertEqual(json.loads((root / "state/feed-health.json").read_text()), second)
            self.assertIn("boinc_feed_observed_at_seconds", (root / "state/feed-health.prom").read_text())

    def test_backlog_reads_real_ready_and_selection_files_without_assuming_empty(self):
        with fixture() as root:
            requests, outbox = root / "requests", root / "campaign"
            requests.mkdir()
            outbox.mkdir()
            from datetime import datetime, timezone
            checked = datetime.now(timezone.utc).isoformat()
            view = root / "view.json"
            view.write_text(json.dumps({"azure": {"queues_stale": False, "queues": {
                "checked_at": checked, "counts": {"ocr-priority": 0, "ocr-bulk": 2}}}}))
            self.assertIsNone(C.backlog(str(view), requests, outbox)["backlogs"]["usnm_qwen"])
            chunk = outbox / "c00001"
            chunk.mkdir()
            (chunk / "READY").write_text("1")
            self.assertGreater(C.backlog(str(view), requests, outbox)["backlogs"]["usnm_qwen"], 0)
            (chunk / "READY").unlink()
            selected = root / "selected.jsonl"
            selected.write_text("")
            self.assertEqual(C.backlog(str(view), requests, outbox, selected)["backlogs"]["usnm_qwen"], 0)
            os.utime(selected, (0, 0))
            self.assertIsNone(C.backlog(str(view), requests, outbox, selected)["backlogs"]["usnm_qwen"])

    def test_php_server_process_reads_existing_database_contract_and_policy(self):
        with server_fixture() as root:
            result = C.server(root, root / "window.env")
            self.assertEqual(result["last_workunits"]["usnm_qwen"], NOW - 5)
            self.assertEqual(result["enabled_until"], NOW + 86400)
            self.assertEqual(result["plans"]["intel"]["max_wu_id"], "10")

    def test_feeder_guard_reports_exit_codes_and_rejects_invalid_output(self):
        drift = {"event": "boinc_feeder_slot_guard", "schema_version": 1, "status": "drift",
                 "reason": "registry_changed", "added_app_ids": [7], "removed_app_ids": [3],
                 "weight_changed_app_ids": [7]}
        unknown = {"event": "boinc_feeder_slot_guard", "schema_version": 1, "status": "unknown",
                   "reason": "database_unavailable"}
        with fixture() as root:
            guard = root / "guard.py"
            cases = [
                (drift, 1, {"status": "drift", "reason": "registry_changed", "app_ids": [3, 7]}),
                (unknown, 2, {"status": "unknown", "reason": "database_unavailable", "app_ids": []}),
                (drift, 3, C.GUARD_UNAVAILABLE),
                (drift | {"event": "other"}, 1, C.GUARD_UNAVAILABLE),
                (drift | {"schema_version": True}, 1, C.GUARD_UNAVAILABLE),
                (drift | {"status": "fine"}, 1, C.GUARD_UNAVAILABLE),
                (drift | {"reason": "not a name"}, 1, C.GUARD_UNAVAILABLE),
                (drift | {"added_app_ids": [-1]}, 1, C.GUARD_UNAVAILABLE),
                (drift | {"removed_app_ids": "3"}, 1, C.GUARD_UNAVAILABLE),
            ]
            for report, code, expected in cases:
                with self.subTest(report=report, code=code):
                    guard.write_text(f"import json, sys\nprint(json.dumps({report!r}))\nsys.exit({code})\n")
                    self.assertEqual(C.feeder_allocation(str(guard), root), expected)
            guard.unlink()
            self.assertEqual(C.feeder_allocation(str(guard), root), C.GUARD_UNAVAILABLE)
            # The image's guard, outside its container, is a valid unknown report.
            real = ROOT / "boinc/images/server/feeder-slot-guard.py"
            result = C.feeder_allocation(str(real), root)
            self.assertEqual(result["status"], "unknown")
            self.assertNotEqual(result, C.GUARD_UNAVAILABLE)

    def test_feeder_guard_runs_in_the_container_like_its_systemd_unit(self):
        match = (b'{"event":"boinc_feeder_slot_guard","reason":"allocation_matches_registry",'
                 b'"schema_version":1,"status":"match"}')
        guard = "/usr/local/lib/usnm-boinc/feeder-slot-guard.py"
        with patch.object(C, "run", return_value=match) as run:
            result = C.feeder_allocation(guard, "/host/project", container="usnm-boinc-server")
        self.assertEqual(result, {"status": "match", "reason": "allocation_matches_registry", "app_ids": []})
        argv = run.call_args.args[0]
        self.assertEqual(run.call_args.kwargs, {"limit": 65536, "exits": (0, 1, 2)})
        unit = (ROOT / "boinc/scripts/onprem/usnm-feeder-slot-guard.service").read_text()
        self.assertIn("ExecStart=/usr/bin/" + " ".join(argv) + "\n", unit)

    def test_php_server_reports_feeder_allocation_only_with_a_guard(self):
        with server_fixture() as root:
            guard = root / "guard.py"
            guard.write_text("import sys\nprint('{\"event\":\"boinc_feeder_slot_guard\",\"reason\":"
                             "\"reload_changed_app_order_or_weights\",\"schema_version\":1,"
                             "\"status\":\"drift\"}')\nsys.exit(1)\n")
            output = root / "status.json"
            args = ["server", "--project", str(root), "--window-env", str(root / "window.env"),
                    "--output", str(output)]
            self.assertEqual(C.main(args), 0)
            self.assertNotIn("feeder_allocation", json.loads(output.read_text()))
            self.assertEqual(C.main(args + ["--feeder-guard", str(guard)]), 0)
            document = json.loads(output.read_text())
            self.assertEqual(document["feeder_allocation"], {
                "status": "drift", "reason": "reload_changed_app_order_or_weights", "app_ids": []})
            # The fixture database's workunits are dated relative to NOW.
            self.assertEqual(C.fresh(document | {"observed_at": NOW}, NOW, "server")["feeder_allocation"],
                             document["feeder_allocation"])
            guard.write_text("raise SystemExit(2)\n")
            self.assertEqual(C.main(args + ["--feeder-guard", str(guard)]), 0)
            self.assertEqual(json.loads(output.read_text())["feeder_allocation"], C.GUARD_UNAVAILABLE)

    def test_container_config_resolves_when_host_config_symlink_is_broken(self):
        with server_fixture() as root:
            host_project = root / "host-mount"
            host_project.mkdir()
            shutil.copyfile(root / "plan_class_spec.xml", host_project / "plan_class_spec.xml")
            (host_project / "config.xml").symlink_to(root / "unmounted-shm/config.xml")
            (root / "shm").mkdir()
            (root / "config.xml").rename(root / "shm/config.xml")
            (root / "config.xml").symlink_to(root / "shm/config.xml")
            real_run = C.run
            outputs = []

            def container_run(argv, cwd=None, **limits):
                self.assertEqual(argv[:5], ["podman", "exec", "--workdir",
                                           "/project/usnmocr/html/inc", "fixture-server"])
                self.assertIsNone(cwd)
                self.assertEqual(limits, {"exits": (0, C.PHP_FAILURE_EXIT), "timeout": C.INVENTORY_TIMEOUT})
                output = real_run(argv[5:], cwd=root / "html/inc", **limits)
                outputs.append(output)
                self.assertNotIn(b"fixture-only-secret", output)
                self.assertNotIn(b"<boinc", output)
                return output

            self.assertTrue((host_project / "config.xml").is_symlink())
            self.assertFalse((host_project / "config.xml").exists())
            with patch.object(C, "run", side_effect=container_run):
                result = C.server(host_project, root / "window.env", container="fixture-server")
            self.assertEqual(len(outputs), 1)
            self.assertEqual(result["last_workunits"]["usnm_qwen"], NOW - 5)
            self.assertEqual(result["plans"]["intel"]["max_wu_id"], "10")
            self.assertNotIn("fixture-only-secret", json.dumps(result))

    def test_php_server_config_failure_replaces_success_without_exporting_secrets(self):
        with server_fixture() as root:
            output = root / "status.json"
            args = ["server", "--project", str(root), "--window-env", str(root / "window.env"),
                    "--output", str(output)]
            # Each failure is its fixed code, never the PHP error text.
            configs = {
                "missing": (None, "scheduler_config_invalid"),
                "disabled": ("<boinc><config><one_result_per_host_per_wu>0</one_result_per_host_per_wu></config></boinc>",
                             "one_result_per_host_missing"),
                "absent": ("<boinc><config/></boinc>", "one_result_per_host_missing"),
                "malformed": ("<boinc><config>fixture-only-secret", "scheduler_config_invalid"),
                "oversized": (" " * (C.MAX_BYTES + 1), "scheduler_config_invalid"),
            }
            for name, (config, reason) in configs.items():
                with self.subTest(config=name):
                    F.atomic_json(output, {"old": "success"})
                    if config is None:
                        (root / "config.xml").unlink()
                    else:
                        (root / "config.xml").write_text(config)
                    self.assertEqual(C.main(args), 1)
                    self.assertEqual(json.loads(output.read_text())["error"], reason)
                    self.assertNotIn("fixture-only-secret", output.read_text())
                    self.assertNotIn("old", json.loads(output.read_text()))

    def test_php_flag_matches_native_scheduler_raw_tokens(self):
        with server_fixture() as root:
            tag = "one_result_per_host_per_wu"
            for value in ("0", "", "<![CDATA[]]>", "<![CDATA[1]]>", "<disabled/>", "&#49;"):
                with self.subTest(value=value):
                    (root / "config.xml").write_text(f"<boinc><config><{tag}>{value}</{tag}></config></boinc>")
                    with self.assertRaises(ValueError):
                        C.server(root, root / "window.env")
            for raw in (f"<boinc><{tag}/><config/></boinc>",
                        f"<boinc><config><{tag}/><{tag}/></config></boinc>",
                        f"<boinc><config/><config><{tag}/></config></boinc>"):
                with self.subTest(config=raw):
                    (root / "config.xml").write_text(raw)
                    with self.assertRaises(ValueError):
                        C.server(root, root / "window.env")
            for flag in (f"<{tag}/>", f"<{tag}> \n1\t </{tag}>"):
                with self.subTest(flag=flag):
                    (root / "config.xml").write_text(f"<boinc><config>{flag}</config></boinc>")
                    self.assertEqual(C.server(root, root / "window.env")["enabled_until"], NOW + 86400)

    def test_php_server_rejects_config_changed_during_database_read(self):
        with server_fixture() as root:
            with (root / "html/inc/boinc_db.inc").open("a") as source:
                source.write("file_put_contents('../../config.xml', '<boinc/>');\n")
            with self.assertRaisesRegex(C.SourceFailed, "^config_changed$"):
                C.server(root, root / "window.env")

    def test_php_server_names_the_failed_database_stage(self):
        # A failed read is its fixed code after BOINC's own "Database Error" line (11 Nov 2026).
        cases = {
            "timeout": ("return $this->fail(3024);", "database_query_timeout"),
            "other": ("return $this->fail(1146);", "database_query_failed"),
            "row limit": ("return new Result(array_fill(0, 24001, ['id'=>'1']));", "database_row_limit"),
            # PHP 8.1+ mysqli throws instead of do_query() returning false.
            "thrown timeout": ("throw new mysqli_sql_exception('timed out', 3024);", "database_query_timeout"),
            "thrown other": ("throw new mysqli_sql_exception('no such table', 1146);", "database_query_failed"),
        }
        for name, (units, reason) in cases.items():
            with self.subTest(case=name), server_fixture() as root:
                inc = root / "html/inc/boinc_db.inc"
                inc.write_text(inc.read_text().replace(
                    "        return new Result([]);\n    }",
                    "        if (str_contains($sql,'COUNT(*) AS unsent')) { " + units + " }\n"
                    "        return new Result([]);\n    }\n"
                    "    private $errno = 0;\n"
                    "    function fail($errno) { $this->errno = $errno; echo \"Database Error<br>\\n\"; return null; }\n"
                    "    function base_errno() { return $this->errno; }")
                    + "\nif (!class_exists('mysqli_sql_exception')) { class mysqli_sql_exception extends RuntimeException {} }\n")
                with self.assertRaisesRegex(C.SourceFailed, "^%s$" % reason):
                    C.server(root, root / "window.env")
                output = root / "status.json"
                self.assertEqual(C.main(["server", "--project", str(root), "--window-env", str(root / "window.env"),
                                         "--output", str(output)]), 1)
                self.assertEqual(json.loads(output.read_text())["error"], reason)

    def test_php_server_reports_an_unreachable_database_without_an_error_page(self):
        # get() would print BOINC's error page and exit 0; get_aux() leaves a null instance.
        with server_fixture() as root:
            inc = root / "html/inc/boinc_db.inc"
            inc.write_text(inc.read_text().replace("self::$instance = new BoincDb();", "self::$instance = null;"))
            with self.assertRaisesRegex(C.SourceFailed, "^database_unavailable$"):
                C.server(root, root / "window.env")

    def test_server_stages_outside_php_have_their_own_codes(self):
        with server_fixture() as root:
            real_run = C.run
            for error, reason in ((TimeoutError("source timeout"), "inventory_timeout"),
                                  (ValueError("source command failed"), "inventory_command_failed")):
                with self.subTest(reason=reason), patch.object(C, "run", side_effect=error):
                    with self.assertRaisesRegex(C.SourceFailed, "^%s$" % reason):
                        C.server(root, root / "window.env")
            for output, reason in ((b"not json", "inventory_invalid"), (b"[]", "inventory_invalid"),
                                   (b'{"feed_failure": "text from elsewhere"}', "inventory_php_error")):
                with self.subTest(output=output), patch.object(C, "run", return_value=output):
                    with self.assertRaisesRegex(C.SourceFailed, "^%s$" % reason):
                        C.server(root, root / "window.env")
            (root / "window.env").write_text("ENABLED_UNTIL=1\nENABLED_UNTIL=2\n")
            with self.assertRaisesRegex(C.SourceFailed, "^window_invalid$"):
                C.server(root, root / "window.env")
            (root / "window.env").write_text("ENABLED_UNTIL=1800086400\n")

            def rewrite_policy(argv, **limits):
                (root / "plan_class_spec.xml").write_text("<plan_classes/>")
                return real_run(argv, **limits)
            with patch.object(C, "run", side_effect=rewrite_policy):
                with self.assertRaisesRegex(C.SourceFailed, "^policy_changed$"):
                    C.server(root, root / "window.env")
            (root / "plan_class_spec.xml").write_text("<plan_classes><plan_class><name>a</name></plan_class>"
                                                      "<plan_class><name>a</name></plan_class></plan_classes>")
            with self.assertRaisesRegex(C.SourceFailed, "^policy_invalid$"):
                C.server(root, root / "window.env")
            (root / "plan_class_spec.xml").unlink()
            with self.assertRaisesRegex(C.SourceFailed, "^policy_unreadable$"):
                C.server(root, root / "window.env")

    def test_the_evaluator_carries_the_server_failure_code_and_nothing_else(self):
        for error, reason in (("database_query_timeout", "database_query_timeout"),
                              ("source unavailable", "unavailable_or_invalid"),
                              ("free text from a host", "unavailable_or_invalid")):
            with self.subTest(error=error):
                document = {"schema_version": 1, "source": "server", "observed_at": NOW, "error": error}
                with patch.object(C, "read_source", return_value=document), \
                        patch.object(C.time, "time", return_value=NOW):
                    facts = C.collect({"server": "/server", "controller": "/controller"})
                self.assertEqual(facts["sources"]["server"], {"observed_at": None, "state": "unknown",
                                                              "reason": reason})

    def test_an_old_or_future_document_is_stale_and_an_invalid_one_is_not(self):
        old, future = NOW - C.MAX_AGE - 1, NOW + 5
        valid = {"usnm_ocr": 1, "usnm_qwen": 2}
        for observed_at, backlogs, error, reason in (
                (old, valid, None, "stale"), (future, valid, None, "stale"),
                ("x", valid, None, "unavailable_or_invalid"),
                # Malformed and expired is still malformed: age never hides a broken payload.
                (old, [], None, "unavailable_or_invalid"),
                (old, None, "free text", "unavailable_or_invalid")):
            with self.subTest(observed_at=observed_at, backlogs=backlogs, error=error):
                document = {"schema_version": 1, "source": "backlog", "observed_at": observed_at}
                document.update({"error": error} if error else {"backlogs": backlogs})
                with patch.object(C, "read_source", return_value=document), \
                        patch.object(C.time, "time", return_value=NOW):
                    facts = C.collect({"server": "/server", "backlog": "/backlog", "controller": "/controller"})
                source = facts["sources"]["backlog"]
                self.assertEqual((source["observed_at"], source["state"], source["reason"]), (None, "unknown", reason))
                # The document's own time shows how old it is; an invalid one has none to show.
                self.assertEqual(source.get("last_observed_at"), observed_at if reason == "stale" else None)

    def test_an_expired_controller_valid_when_published_is_stale(self):
        # The publisher stamps the envelope before a running tick finishes (+5), and a tick can be
        # nearly as old as the 900 s it may be when published (-800); a future tick is invalid.
        observed = NOW - C.MAX_AGE - 1
        for finished, reason in ((observed + 5, "stale"), (observed - 800, "stale"),
                                 (observed + C.MAX_AGE + 60, "unavailable_or_invalid")):
            with self.subTest(finished=finished - observed):
                document = {"schema_version": 1, "source": "controller", "observed_at": observed,
                            "tick": {"ok": True, "seconds": 20, "finished_at": finished}}
                with patch.object(C, "read_source", return_value=document), \
                        patch.object(C.time, "time", return_value=NOW):
                    facts = C.collect({"server": "/server", "controller": "/controller"})
                source = facts["sources"]["controller"]
                self.assertEqual((source["state"], source["reason"]), ("unknown", reason))
                self.assertEqual(source.get("last_observed_at"), observed if reason == "stale" else None)

    def test_loopback_rpc_reads_only_and_never_uses_volunteer_hosts(self):
        with client_rpc_fixture() as (root, port, answers, operations):
            result = C.client(root, port, root / "client.session.json")
            self.assertEqual(result["host_id"], 9)
            self.assertEqual(result["idle_cpu"], 2)
            self.assertEqual(result["disk_bytes"], 300)
            self.assertEqual(sorted(operations), sorted(answers))  # every request is a read
            self.assertNotIn("secret", json.dumps(result))
            answers["get_state"] = answers["get_state"].replace("</client_state>", """
<workunit><name>finished</name><app_name>usnm_ocr</app_name></workunit>
<result><wu_name>finished</wu_name><version_num>117</version_num><plan_class>docker</plan_class><state>4</state></result>
</client_state>""")
            self.assertEqual(C.client(root, port)["idle_cpu"], 2)
            answers["get_state"] = answers["get_state"].replace(
                "<state>4</state>", "<state>1</state>").replace(
                "<name>finished</name>", "<name>finished</name><rsc_memory_bound>100</rsc_memory_bound>")
            result = C.client(root, port)
            self.assertEqual((result["idle_cpu"], result["memory_bytes"]), (1, 400))
            answers["get_state"] = answers["get_state"].replace(
                "<rsc_memory_bound>100</rsc_memory_bound>", "")
            with self.assertRaisesRegex(ValueError, "occupied task memory unavailable"):
                C.client(root, port)
            answers["get_state"] = answers["get_state"].replace("<state>1</state>", "<state>4</state>")
            answers["get_state"] = answers["get_state"].replace("</project>",
                "<no_rsc_pref>CPU</no_rsc_pref><no_rsc_config>intel_gpu</no_rsc_config></project>")
            result = C.client(root, port)
            self.assertEqual(result["idle_cpu"], 0)
            self.assertEqual(result["available_cpu"], 2)
            self.assertEqual(result["idle_gpu"]["intel_gpu"], 0)

    def test_workunit_resource_records_replace_version_records_for_each_project(self):
        with client_rpc_fixture() as (root, port, answers, _):
            base = answers["get_state"]
            coproc = "<coproc><type>intel_gpu</type><count>.5</count></coproc>"
            for resources, gpu_version, expected in (
                    ("<avg_ncpus>2</avg_ncpus>", False, (0, 1)),
                    ("<avg_ncpus>2</avg_ncpus>", True, (0, 1)),
                    ("<avg_ncpus>.25</avg_ncpus>" + coproc, False, (1.75, .5)),
                    ("<avg_ncpus>0</avg_ncpus>" + coproc, False, (2, .5))):
                with self.subTest(resources=resources, gpu_version=gpu_version):
                    state = base.replace("</app_version>", coproc + "</app_version>") if gpu_version else base
                    answers["get_state"] = state.replace("</client_state>", queued_task(resources) + "</client_state>")
                    observed = C.client(root, port)
                    self.assertEqual((observed["available_cpu"], observed["idle_gpu"]["intel_gpu"]), expected)
                    self.assertEqual(observed["memory_bytes"], 400)
            other = """<project><master_url>https://other.invalid/</master_url><hostid>7</hostid></project>
<app_version><app_name>usnm_ocr</app_name><version_num>117</version_num><plan_class>docker</plan_class>
<avg_ncpus>.25</avg_ncpus><coproc><type>intel_gpu</type><count>.25</count></coproc></app_version>"""
            other += queued_task("<avg_ncpus>.5</avg_ncpus><coproc><type>intel_gpu</type><count>.75</count></coproc>")
            answers["get_state"] = base.replace("</client_state>", queued_task() + other + "</client_state>")
            observed = C.client(root, port)
            self.assertEqual((observed["available_cpu"], observed["idle_gpu"]["intel_gpu"], observed["memory_bytes"]),
                             (.5, .25, 300))

    def test_started_tasks_count_at_their_records_only_in_a_trusted_client_session(self):
        with client_rpc_fixture() as (root, port, answers, operations):
            base = answers["get_state"]
            running = queued_task("", "<active_task><active_task_state>1</active_task_state></active_task>")
            session = root / "client.session.json"
            projects = root / "projects"
            config = projects / "boinc.usnewsmap.com" / "app_config.xml"
            first = "<msgs><msg><seqno>1</seqno><body>Starting BOINC client</body></msg></msgs>"
            reread = "<msgs><msg><seqno>{}</seqno><body>Re-reading cc_config.xml</body></msg></msgs>"
            quiet = "<msgs><msg><seqno>{}</seqno><body>Requesting new tasks</body></msg></msgs>"

            # The fixture answers whatever seqno was asked; each call passes what the client
            # would send after the saved cursor.
            def observe(messages="<msgs/>", started="2000"):
                answers["get_messages"] = messages
                stats = f"<time_stats><client_start_time>{started}</client_start_time></time_stats>" if started else ""
                answers["get_state"] = base.replace("</client_state>", stats + running + "</client_state>")
                observed = C.client(root, port, session)
                if observed.get("capacity_unproven"):
                    # Published with what it proves and no idle capacity (#1698), never an error.
                    self.assertEqual(observed["unproven"], "active_task_resource_usage_unavailable")
                    self.assertEqual((observed["host_id"], observed["available_cpu"]), (9, 0))
                    return None
                return observed["available_cpu"]

            def reset(config_mtime=None):
                shutil.rmtree(projects, ignore_errors=True)
                session.unlink(missing_ok=True)
                projects.mkdir()
                (projects / "job_log.txt").write_text("")
                if config_mtime is not None:
                    config.parent.mkdir()
                    config.write_text("<app_config/>")
                    os.utime(config, (config_mtime, config_mtime))

            reset()
            self.assertEqual(observe(first), 1)                # whole session logged, no reread
            self.assertEqual(observe(quiet.format(2)), 1)      # new messages follow the cursor
            self.assertEqual(observe(), 1)
            self.assertEqual(json.loads(session.read_text())["cursor"], 2)
            for case, setup, calls in (
                    ("log rotated before first sight", None, [quiet.format(7)]),
                    ("reread before first sight", None,
                     [first.replace("</msgs>", reread.format(2)[6:])]),
                    ("reread between polls", None, [first, reread.format(2), "<msgs/>"]),
                    ("messages rotated out between polls", None, [first, quiet.format(9), "<msgs/>"]),
                    ("config newer than start", 3000, [first]),
                    ("unparseable seqno", None, [first, "<msgs><msg><seqno>x</seqno></msg></msgs>"])):
                with self.subTest(case=case):
                    reset(setup)
                    results = [observe(call) for call in calls]
                    self.assertIsNone(results[-1])
            for started in ("", "nan"):
                with self.subTest(started=started):
                    reset()
                    self.assertIsNone(observe(first, started=started))
            reset(1000)
            self.assertEqual(observe(first), 1)                # config loaded at start, unchanged
            for change in ("edit", "delete"):
                with self.subTest(change=change):
                    reset(1000)
                    self.assertEqual(observe(first), 1)
                    if change == "edit":
                        os.utime(config, (1500, 1500))
                    else:
                        config.unlink()
                    self.assertIsNone(observe())               # changed in-session: never trusted again
                    self.assertIsNone(observe())
                    self.assertEqual(observe(first, started="4000"), 1)  # a client restart is a new session
            reset()
            with patch.object(C.Path, "iterdir", side_effect=PermissionError):
                self.assertIsNone(observe(first))
            reset()
            answers["get_messages"] = first
            other = """<project><master_url>https://other.invalid/</master_url><hostid>7</hostid></project>
<app_version><app_name>usnm_ocr</app_name><version_num>117</version_num><plan_class>docker</plan_class>
<avg_ncpus>1</avg_ncpus></app_version>""" + running
            answers["get_state"] = base.replace("</client_state>", "<time_stats><client_start_time>2000"
                                                "</client_start_time></time_stats>" + other + "</client_state>")
            # Another project's started task stays unproven.
            self.assertEqual(C.client(root, port, session)["unproven"], "active_task_resource_usage_unavailable")
            answers["get_state"] = base.replace("</client_state>", running + "</client_state>")
            # No session record: never trusted.
            self.assertEqual(C.client(root, port)["unproven"], "active_task_resource_usage_unavailable")

    def test_paused_clients_have_no_idle_capacity_rather_than_unknown(self):
        with client_rpc_fixture() as (root, port, answers, _):
            base_state, base_status = answers["get_state"], answers["get_cc_status"]
            suspended_task = queued_task("", "<suspended_via_gui/>")
            for state, status, cpu, gpu in (
                    (base_state, base_status.replace(">0</task_suspend_reason", ">1</task_suspend_reason"), 0, 0),
                    (base_state.replace("</hostid>", "</hostid><dont_request_more_work/>"), base_status, 0, 0),
                    (base_state.replace("</hostid>", "</hostid><suspended_via_gui/>").replace(
                        "</client_state>", suspended_task + "</client_state>"), base_status, 0, 0),
                    (base_state, base_status.replace(">0</gpu_suspend_reason", ">1</gpu_suspend_reason"), 2, 0)):
                answers["get_state"], answers["get_cc_status"] = state, status
                with self.subTest(state=state, status=status):
                    observed = C.client(root, port)
                    self.assertEqual((observed["idle_cpu"], observed["available_cpu"],
                                      observed["idle_gpu"]["intel_gpu"]), (cpu, cpu, gpu))
                    self.assertEqual(observed["paused"], cpu == 0)
                    self.assertEqual(observed["host_id"], 9)
                    C.fresh(dict(observed, schema_version=1, source="client", observed_at=NOW), NOW, "client")
            answers["get_state"], answers["get_cc_status"] = base_state, "<cc_status/>"
            with self.assertRaisesRegex(ValueError, "client status unavailable"):
                C.client(root, port)

    def assert_unproven(self, observed, reason):
        """What an unproven client still publishes (#1698): host, versions and devices, no idle capacity."""
        self.assertEqual((observed["capacity_unproven"], observed["unproven"]), (True, reason))
        self.assertEqual((observed["host_id"], observed["cpus"], observed["gpu_devices"]), (9, 2, {"intel_gpu": 1}))
        self.assertTrue(observed["versions"])
        self.assertEqual((observed["idle_cpu"], observed["available_cpu"], observed["memory_bytes"],
                          observed["disk_bytes"], observed["idle_gpu"]), (0, 0, 0, 0, {"intel_gpu": 0}))
        self.assertNotIn("used_gpu", observed)
        self.assertNotIn("error", observed)
        C.fresh(dict(observed, schema_version=1, source="client", observed_at=NOW), NOW, "client")

    def test_unprovable_task_reservations_publish_the_host_as_unproven_and_recover(self):
        with client_rpc_fixture() as (root, port, answers, _):
            base = answers["get_state"]
            coproc = "<coproc><type>intel_gpu</type><count>.5</count></coproc>"
            for resources in ("<avg_ncpus>-1</avg_ncpus>", "<avg_ncpus>nan</avg_ncpus>",
                              "<avg_ncpus>1</avg_ncpus>" + coproc * 2,
                              "<avg_ncpus>1</avg_ncpus><coproc><type>intel_gpu</type></coproc>",
                              "<avg_ncpus>1</avg_ncpus><coproc><type>absent_gpu</type><count>1</count></coproc>"):
                with self.subTest(resources=resources):
                    answers["get_state"] = base.replace("</client_state>", queued_task(resources) + "</client_state>")
                    self.assert_unproven(C.client(root, port), "task_resource_usage_unavailable")
            answers["get_state"] = base.replace("</client_state>", queued_task("", "<coproc_missing/>") + "</client_state>")
            self.assert_unproven(C.client(root, port), "task_resource_usage_unavailable")
            # A task the source can't account for at all is still an error, not unproven.
            answers["get_state"] = base.replace("</client_state>", queued_task().replace(
                "<version_num>117</version_num>", "<version_num>999</version_num>", 1) + "</client_state>")
            with self.assertRaisesRegex(ValueError, "unaccounted client task"):
                C.client(root, port)
            for active in ("<active_task/>", "<active_task><active_task_state>1</active_task_state></active_task>",
                           "<active_task><active_task_state>9</active_task_state></active_task>"):
                fields = active + "<resources>0.25 CPUs + 0.25 Intel GPUs</resources>"
                answers["get_state"] = base.replace(
                    "</client_state>", queued_task("<avg_ncpus>2</avg_ncpus>", fields) + "</client_state>")
                with self.subTest(active=active):
                    self.assert_unproven(C.client(root, port), "active_task_resource_usage_unavailable")
            output = root / "client.json"
            args = ["client", "--data-dir", str(root), "--port", str(port), "--output", str(output)]
            docs = self.documents()
            config = {name: "/" + name for name in ("server", "controller", "backlog")}
            config["clients"] = ["/own"]
            with patch.object(C.time, "time", return_value=NOW):
                self.assertEqual(C.main(args), 0)
                docs["/own"] = json.loads(output.read_text())
                self.assertEqual(docs["/own"]["unproven"], "active_task_resource_usage_unavailable")
                with patch.object(C, "read_source", side_effect=lambda path: docs[path]):
                    facts = C.collect(config)
                self.assertEqual(facts["sources"]["client_0"]["state"], "fresh")
                # The only own client is unproven: unknown, waiting on the clients, as before #1698.
                document, _ = F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")
                checks = {c["code"]: c for c in document["checks"]}
                self.assertEqual((checks["cpu_shortage"]["state"], checks["gpu_shortage"]["state"],
                                  checks["controller_tick"]["state"]), ("unknown", "unknown", "healthy"))
                self.assertEqual(checks["gpu_shortage"]["cause"], "source:clients")
                answers["get_state"] = answers["get_state"].replace(
                    "<active_task_state>9</active_task_state>", "<active_task_state>0</active_task_state>")
                self.assertEqual(C.main(args), 0)
                recovered = json.loads(output.read_text())
                self.assertNotIn("error", recovered)
                self.assertEqual(recovered["available_cpu"], 0)
                answers["get_state"] = answers["get_state"].replace(
                    "<active_task_state>0</active_task_state>", "<active_task_state>1</active_task_state>").replace(
                    "<state>1</state>", "<state>4</state>")
                self.assertEqual(C.main(args), 0)
                self.assertEqual(json.loads(output.read_text())["available_cpu"], 2)

    @unittest.skipUnless(os.environ.get("USNM_FEED_DASH_BINARY"), "set USNM_FEED_DASH_BINARY for binary rehearsal")
    def test_python_observations_to_real_dashboard_http_and_durable_monitor(self):
        with fixture() as root:
            with socket.socket() as available:
                available.bind(("127.0.0.1", 0))
                port = available.getsockname()[1]
            address = f"http://127.0.0.1:{port}"
            docs = self.documents()
            docs.pop("/volunteer")
            docs["/client-own"] = docs.pop("/own")
            now = int(time.time())
            for value in docs.values():
                value["observed_at"] = now
            docs["/server"]["enabled_until"] = now - 1
            docs["/server"]["last_workunits"] = {app: now - 4000 for app in C.APP_NAMES}
            docs["/controller"]["tick"] = {"ok": False, "seconds": 2, "finished_at": now}
            args = [os.environ["USNM_FEED_DASH_BINARY"], "--listen", f"127.0.0.1:{port}",
                    "--allow", "127.0.0.1", "--scans", str(root), "--manifests", "none",
                    "--state-dir", str(root / "dashboard"),
                    "--feed-health", str(root / "monitor/feed-health.json")]
            for source in docs:
                args += ["--feed-push", source[1:] + "=127.0.0.1"]
            with (root / "dashboard.log").open("w") as log:
                process = subprocess.Popen(args, stdout=log, stderr=log)
                try:
                    for _ in range(100):
                        try:
                            with C.urllib.request.urlopen(address + "/healthz", timeout=.2):
                                break
                        except OSError:
                            if process.poll() is not None:
                                self.fail((root / "dashboard.log").read_text())
                            time.sleep(.05)
                    else:
                        self.fail("dashboard not responsive")
                    for source, value in docs.items():
                        request = C.urllib.request.Request(address + "/api/feed-source" + source,
                            data=json.dumps(value).encode(), method="PUT",
                            headers={"Content-Type": "application/json"})
                        with C.urllib.request.urlopen(request, timeout=2) as response:
                            self.assertEqual(response.status, 204)
                    source_dir = root / "dashboard/feed-sources"
                    config = {name: str(source_dir / (name + ".json"))
                              for name in ("server", "controller", "backlog")}
                    config["clients"] = [str(source_dir / "client-own.json")]
                    (root / "config.json").write_text(json.dumps(config))
                    command = [sys.executable, F.__file__, "--config", str(root / "config.json"),
                               "--state-dir", str(root / "monitor")]
                    document = json.loads(C.run(command))
                    view = C.read_source(address + "/api/view.json")
                    self.assertEqual(view["feed"]["observed_at"], document["observed_at"])
                    checks = {c["code"]: c["state"] for c in view["feed"]["checks"]}
                    self.assertEqual(checks["qwen_refill_window"], "firing")
                    self.assertEqual(checks["controller_tick"], "firing")
                    with C.urllib.request.urlopen(address, timeout=2) as response:
                        self.assertIn(b"BOINC feed / stale data", response.read())
                    (source_dir / "client-own.json").write_text("{}")
                    C.run(command)
                    view = C.read_source(address + "/api/view.json")
                    self.assertTrue(view["feed"]["stale"])
                    self.assertEqual(next(c for c in view["feed"]["checks"] if c["code"] == "gpu_shortage")["state"], "unknown")
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


class DbBackupTests(unittest.TestCase):
    """The dbbackup source: replica threads, the newest R2 objects and the last drill."""

    def doc(self, **parts):
        value = {"schema_version": 1, "source": "dbbackup", "observed_at": NOW,
                 "replica": {"io_running": True, "sql_running": True, "lag_s": 0},
                 "r2": {"newest_dump_at": NOW - 3600, "newest_binlog_at": NOW - 60, "checked_at": NOW - 100},
                 "drill": {"pass": True, "finished_at": NOW - 86400}}
        value.update(parts)
        return value

    def test_validation_keeps_fixed_codes_and_expires_an_old_listing(self):
        self.assertEqual(C.fresh(self.doc(), NOW, "dbbackup")["r2"]["checked_at"], NOW - 100)
        old = C.fresh(self.doc(r2={"newest_dump_at": NOW, "newest_binlog_at": NOW,
                                   "checked_at": NOW - C.R2_MAX_AGE_S - 1}), NOW, "dbbackup")
        self.assertEqual(old["r2"], {"error": "r2_unavailable"})
        failed = C.fresh(self.doc(replica={"error": "replica_unavailable"}, drill={"error": "drill_missing"}),
                         NOW, "dbbackup")
        self.assertEqual(failed["drill"], {"error": "drill_missing"})
        for bad in ({"replica": {"error": "Access denied for user"}},
                    {"replica": {"io_running": "Yes", "sql_running": True, "lag_s": 0}},
                    {"r2": {"newest_dump_at": NOW + 3600, "newest_binlog_at": NOW, "checked_at": NOW}},
                    {"drill": {"pass": True, "finished_at": NOW, "log": "text"}},
                    {"drill": {"error": "drill_missing", "detail": "x"}}):
            with self.subTest(bad=bad), self.assertRaises((ValueError, KeyError, TypeError)):
                C.fresh(self.doc(**bad), NOW, "dbbackup")

    def test_collect_passes_the_parts_on_only_when_configured(self):
        with fixture() as root:
            docs = {"server": {"schema_version": 1, "source": "server", "observed_at": NOW, **database(),
                               "enabled_until": NOW + 86400, "last_workunits": {"usnm_ocr": NOW, "usnm_qwen": NOW}},
                    "controller": {"schema_version": 1, "source": "controller", "observed_at": NOW,
                                   "tick": {"ok": True, "seconds": 20, "finished_at": NOW}},
                    "dbbackup": self.doc()}
            for name, value in docs.items():
                (root / (name + ".json")).write_text(json.dumps(value))
            config = {name: str(root / (name + ".json")) for name in ("server", "controller")}
            with patch.object(C.time, "time", return_value=NOW):
                facts = C.collect(config)
                self.assertFalse(facts["dbbackup_checks"])
                self.assertNotIn("dbbackup", facts)
                config["dbbackup"] = str(root / "dbbackup.json")
                facts = C.collect(config)
                self.assertTrue(facts["dbbackup_checks"])
                self.assertEqual(facts["dbbackup"]["drill"], {"pass": True, "finished_at": NOW - 86400})
                (root / "dbbackup.json").write_text("{}")
                facts = C.collect(config)
                self.assertEqual(facts["sources"]["dbbackup"]["state"], "unknown")
                self.assertNotIn("dbbackup", facts)

    def test_source_reads_r2_every_five_minutes_and_reports_each_part_on_its_own(self):
        from datetime import datetime, timedelta, timezone

        def stamp(t):
            # rclone's --time-format layout, in another zone than UTC.
            return datetime.fromtimestamp(t, timezone(timedelta(hours=-5))).isoformat()

        with fixture() as root:
            calls = root / "calls"
            rclone = root / "rclone"
            # A stand-in for rclone lsf: the dump tree, the binlog UUIDs, one UUID's binlogs.
            rclone.write_text("""#!/bin/sh
echo x >> %s
case "$*" in
  *--dirs-only*) echo 'c09909ee-ccf7-11f1-9d4c-8a409c169b6c/'; echo 'not-a-uuid/' ;;
  *--use-server-modtime*r2:bucket/dump/*) echo '%s;2026/20261111T082000Z.json'; echo '%s;2026/20261111T082000Z.sql.gz'; echo '%s;2099/evil.json' ;;
  *--use-server-modtime*r2:bucket/binlog/*) echo '%s;binlog.000041.gz'; echo '%s;binlog.000042.gz'; echo '%s;binlog.1+a[x].gz' ;;
esac
""" % (calls, *(stamp(t) for t in (NOW - 7200, NOW - 7000, NOW + 99999, NOW - 900, NOW - 120, NOW + 99999))))
            rclone.chmod(0o755)
            env = root / "r2.env"
            env.write_text("R2_ACCESS_KEY_ID=a\nR2_SECRET_ACCESS_KEY=b\nR2_ENDPOINT=https://r2.example\n")
            drill = root / "drill.json"
            cache = root / "dbbackup.r2.json"
            result = C.dbbackup(root / "missing.cnf", rclone, "bucket", env, drill, cache, NOW)
            self.assertEqual(result["replica"], {"error": "replica_unavailable"})
            self.assertEqual(result["r2"], {"newest_dump_at": NOW - 7200, "newest_binlog_at": NOW - 120,
                                            "checked_at": NOW})
            self.assertEqual(result["drill"], {"error": "drill_missing"})
            self.assertEqual(len(calls.read_text().splitlines()), 3)
            drill.write_text(json.dumps({"pass": False, "finished_at": NOW - 60, "event": "boinc_db_restore_drill"}))
            again = C.dbbackup(root / "missing.cnf", rclone, "bucket", env, drill, cache, NOW + 299)
            self.assertEqual(again["r2"]["checked_at"], NOW)
            self.assertEqual(again["drill"], {"pass": False, "finished_at": NOW - 60})
            self.assertEqual(len(calls.read_text().splitlines()), 3)
            C.dbbackup(root / "missing.cnf", rclone, "bucket", env, drill, cache, NOW + 300)
            self.assertEqual(len(calls.read_text().splitlines()), 6)
            drill.write_text("not json")
            self.assertEqual(C.dbbackup(root / "missing.cnf", rclone, "bucket", env, drill, cache, NOW + 300)["drill"],
                             {"error": "drill_unreadable"})
            env.write_text("R2_ACCESS_KEY_ID=a\n")
            cache.unlink()
            self.assertEqual(C.dbbackup(root / "missing.cnf", rclone, "bucket", env, drill, cache, NOW)["r2"],
                             {"error": "r2_unavailable"})
            C.fresh({"schema_version": 1, "source": "dbbackup", "observed_at": NOW, **result}, NOW, "dbbackup")

if __name__ == "__main__":
    unittest.main()


class CohortTests(unittest.TestCase):
    """The server source's record of the native Qwen cohort controller (#1441)."""
    UNIT = "usnm-qwen-cohort-auto.service"

    def journal(self, runs, finished=(), failed=()):
        """finished and failed: (invocation, time) pairs, or times (one invocation each)."""
        entries = []
        for invocation, at, report in runs:
            entries.append({"__REALTIME_TIMESTAMP": str(at * 1000000), "_SYSTEMD_INVOCATION_ID": invocation,
                            "_TRANSPORT": "journal", "SYSLOG_IDENTIFIER": "podman", "MESSAGE": "container exec"})
            for line in json.dumps(report, indent=2).splitlines():
                entries.append({"__REALTIME_TIMESTAMP": str(at * 1000000), "_SYSTEMD_INVOCATION_ID": invocation,
                                "_TRANSPORT": "stdout", "SYSLOG_IDENTIFIER": "flock", "MESSAGE": line})
        def pair(item):
            return item if isinstance(item, tuple) else ("run-%d" % item, item)
        for invocation, at in map(pair, finished):
            for message_id in ("7ad2d189f7e94e70a38c781354912448", "39f53479d3a045ac8e11786248231fbf"):
                entries.append({"__REALTIME_TIMESTAMP": str(at * 1000000), "MESSAGE_ID": message_id,
                                "UNIT": self.UNIT, "INVOCATION_ID": invocation})
        for invocation, at in map(pair, failed):
            entries.append({"__REALTIME_TIMESTAMP": str(at * 1000000), "MESSAGE_ID": "d9b373ed55a64feb8242e02dbe79a49c",
                            "UNIT": self.UNIT, "UNIT_RESULT": "exit-code", "INVOCATION_ID": invocation})
            entries.append({"__REALTIME_TIMESTAMP": str(at * 1000000), "MESSAGE_ID": "be02cf6855d2428ba40df7e9d022f03d",
                            "UNIT": self.UNIT, "JOB_RESULT": "failed", "INVOCATION_ID": invocation})
        entries.sort(key=lambda entry: int(entry["__REALTIME_TIMESTAMP"]))
        return "\n".join(json.dumps(entry) for entry in entries).encode()

    def observe(self, journal, unit="SubState=dead\nResult=success\nLoadState=loaded", timer="ActiveState=active"):
        with patch.object(C, "run", side_effect=[journal, unit.encode(), timer.encode()]) as run, \
                patch.object(C.time, "time", return_value=NOW):
            record = C.cohort(self.UNIT, "usnm-qwen-cohort-auto.timer")
        self.assertIn("--all", run.call_args_list[0].args[0])
        return record

    def report(self, fresh=0, skipped=(), status="no-fresh-verified-pairs"):
        return {"at": NOW, "status": status, "admitted_unique": 592, "limit": 700, "fresh_pairs_in_scan": fresh,
                "currently_eligible_unsent_replicas": 0, "native_gpu_inflight": {"9": 0},
                "per_host_buffer_limit": 10, "out_of_cohort_skipped": list(skipped), "open_peer_readers": [[1]]}

    def test_reports_are_reassembled_per_run_and_the_backlog_spans_half_an_hour(self):
        record = self.observe(self.journal([("a", NOW - 1700, self.report(5, [1, 2])),
                                            ("b", NOW - 2000, self.report(9)),
                                            ("c", NOW - 60, self.report(0))], finished=[NOW - 59]))
        self.assertEqual(record["report"]["admissible_backlog"], 3)  # 5 fresh less 2 out of cohort; b is too old
        self.assertEqual(record["report"]["fresh_pairs_in_scan"], 0)  # the latest run
        self.assertEqual((record["result"], record["report_at"], record["last_completed_at"]),
                         ("ok", NOW - 60, NOW - 59))
        self.assertNotIn("open_peer_readers", record["report"])
        C.validate_cohort(record, NOW)

    def test_failures_running_runs_and_no_report(self):
        record = self.observe(self.journal([], failed=[NOW - 30]), unit="SubState=dead\nResult=exit-code\nLoadState=loaded",
                              timer="ActiveState=inactive")
        self.assertEqual((record["result"], record["timer_active"], record["last_failure_at"], record["report"],
                          record["failure_streak"], record["failing_since"]),
                         ("failed", False, NOW - 30, None, 1, NOW - 30))
        # Each finished run counts once (systemd logs two messages per outcome); the streak is the
        # failures since the last success, and survives a run in progress.
        record = self.observe(self.journal([], finished=[NOW - 300], failed=[NOW - 180, NOW - 120, NOW - 60]),
                              unit="SubState=start\nResult=success\nLoadState=loaded")
        self.assertEqual((record["result"], record["failure_streak"], record["failing_since"],
                          record["last_completed_at"]), ("running", 3, NOW - 180, NOW - 300))
        record = self.observe(self.journal([], finished=[NOW - 30], failed=[NOW - 180, NOW - 120]))
        self.assertEqual((record["failure_streak"], record["failing_since"]), (0, None))
        self.assertEqual(self.observe(b"", unit="SubState=start\nResult=success\nLoadState=loaded")["result"], "running")
        self.assertEqual(self.observe(b"", unit="LoadState=not-found"), {"error": "cohort_unavailable"})
        self.assertEqual(self.observe(b"not json"), {"error": "cohort_unavailable"})

    def test_a_reconciled_report_is_skipped_and_a_bad_record_never_costs_the_server_source(self):
        reconciled = {"status": "reconciled-exact-published-intent", "window": [1, 2], "admitted_unique": 600,
                      "apply": True}
        record = self.observe(self.journal([("a", NOW - 120, self.report(2)), ("b", NOW - 60, reconciled)],
                                           finished=[NOW - 59]))
        self.assertEqual((record["report"]["status"], record["report_at"]), ("no-fresh-verified-pairs", NOW - 120))
        docs = CollectionTests.documents(CollectionTests())
        docs["/server"]["cohort"] = dict(record, result="sideways")
        C.fresh(docs["/server"], NOW, "server")
        self.assertEqual(docs["/server"]["cohort"], {"error": "cohort_unavailable"})

    def test_validation_rejects_malformed_records(self):
        good = self.observe(self.journal([("a", NOW - 60, self.report(1))], finished=[NOW - 59]))
        for change in ({"result": "maybe"}, {"timer_active": 1}, {"report_at": NOW + 5}, {"extra": 1},
                       {"report": dict(good["report"], status="bad status!")},
                       {"report": dict(good["report"], admitted_unique=-1)},
                       {"report": dict(good["report"], native_gpu_inflight=[1])},
                       {"report": dict(good["report"], surprise=1)},
                       {"failure_streak": 2}, {"failing_since": NOW - 5}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                C.validate_cohort(dict(good, **change), NOW)
        with self.assertRaises(ValueError):
            C.validate_cohort({"error": "other"}, NOW)
        C.validate_cohort({"error": "cohort_unavailable"}, NOW)

    def test_the_cohort_record_reaches_the_evaluator_only_with_the_opt_in(self):
        docs = CollectionTests.documents(CollectionTests())
        docs["/server"]["cohort"] = self.observe(self.journal([("a", NOW - 60, self.report(0))], finished=[NOW - 59]))
        config = {name: "/" + name for name in ("server", "controller", "backlog")}
        config["clients"] = ["/own"]
        for opt_in in (False, True):
            with self.subTest(opt_in=opt_in), patch.object(C.time, "time", return_value=NOW), \
                    patch.object(C, "read_source", side_effect=lambda path: docs[path]):
                facts = C.collect(dict(config, qwen_admission=opt_in))
                document, _ = F.evaluate(facts, {}, NOW, 1000, "boot", "cfg")
            checked = next(c for c in document["checks"] if c["code"] == "usnm_qwen_no_work")
            self.assertEqual(facts["qwen_admission"], opt_in)
            if opt_in:
                self.assertEqual((checked["state"], checked["backlog"]), ("healthy", 0))
        with self.assertRaisesRegex(ValueError, "qwen_admission"):
            C.collect(dict(config, qwen_admission="yes"))


TIMER_5MIN = "{ OnBootUSec=5min ; next_elapse=x } { OnUnitInactiveUSec=5min ; next_elapse=x }"
TIMER_30MIN = "{ OnBootUSec=30min ; next_elapse=x } { OnUnitInactiveUSec=30min ; next_elapse=x }"


class PlanTickTests(unittest.TestCase):
    """Every other plan's tick health (#1690), in both unit layouts."""
    MAIN = "usnm-boinc-priority-controller.service"
    MAIN_AFTER = "usnm-boinc-priority-controller@main.service"
    QUEUE = "usnm-boinc-priority-controller@queue-feed-10.service"
    NATIVE_AFTER = "usnm-boinc-priority-controller@native-feed-3.service"
    NATIVE = "usnm-boinc-native-feed@native-feed-3.service"
    DRAIN = "usnm-boinc-drain.service"
    NAMES = ("queue-feed-10", "native-feed-3", "main")

    @staticmethod
    def tick(plan="p", draining=False, pending=0, backlog=0, paused=None, native=False):
        event = {"event": "boinc_batch_tick", "plan": plan, "draining": draining, "observed_pending": pending,
                 "collection_backlog": backlog, "ownership_conflicts": 0, "timings": {"tick_seconds": 30}}
        if native:
            event["native"] = {"hosts": [1], "paused": paused}
        return event

    def failed_runs(self, *ends, error="hand-off storage failed"):
        """Failed runs ending at `ends`: a failure line and systemd's line a second later."""
        entries = []
        for n, at in enumerate(ends):
            entries.append((at, {"_SYSTEMD_INVOCATION_ID": "f%d" % n, "MESSAGE": json.dumps(
                {"event": "boinc_batch_failure", "error": error, "timings": {"tick_seconds": 30}})}))
        return entries

    def host(self, units, listed=None, broken=()):
        """A fake `run` for a host whose plan units are `units`: {unit: {"events": [(at, event)],
        "entries": [(at, journal entry)], "status": {...}}}. `listed` is what systemctl list-units
        prints (default: every unit's service and timer); `broken` units fail to read."""
        listing = "\n".join(f"{unit} loaded active waiting x" for unit in (listed if listed is not None else
                            [u for unit in units for u in (unit, unit.replace(".service", ".timer"))]))

        def run(argv, **kwargs):
            if argv[:2] == ["systemctl", "list-units"]:
                return listing.encode()
            unit = argv[argv.index("-u") + 1] if "-u" in argv else argv[2]
            if unit.endswith(".timer"):
                return ("TimersMonotonic=" + units[unit.replace(".timer", ".service")].get("timer", "")).encode()
            if unit in broken:
                raise TimeoutError("source timeout")
            record = units[unit]
            if argv[0] == "journalctl":
                rows = [{"__REALTIME_TIMESTAMP": str(at * 1000000), "MESSAGE": json.dumps(event)}
                        for at, event in record.get("events", ())]
                rows += [{"__REALTIME_TIMESTAMP": str(at * 1000000), **entry} for at, entry in record.get("entries", ())]
                return "\n".join(json.dumps(row) for row in sorted(
                    rows, key=lambda row: int(row["__REALTIME_TIMESTAMP"]))).encode()
            properties = {"LoadState": "loaded", "SubState": "dead", "Result": "success",
                          "ExecMainStartTimestampMonotonic": 100000000, "ExecMainExitTimestampMonotonic": 120000000,
                          **record.get("status", {})}
            return "\n".join(f"{key}={value}" for key, value in properties.items()).encode()
        return run

    def observe(self, units, main=MAIN, at=NOW, **kwargs):
        with patch.object(C, "run", side_effect=self.host(units, **kwargs)), \
                patch.object(C.time, "time", return_value=at):
            return C.plan_ticks(main)

    def healthy(self, **kwargs):
        return {"events": [(NOW - 20, self.tick(**kwargs))]}

    def failing(self, runs=3, **kwargs):
        return {"events": [(NOW - 700, self.tick())], "entries": self.failed_runs(*[NOW - 60 * n for n in range(runs, 0, -1)]),
                "status": {"SubState": "failed", "Result": "exit-code"}, **kwargs}

    def evaluate(self, plans, previous=None, elapsed=0, **facts):
        document = {"schema_version": 1, "source": "controller", "observed_at": NOW + elapsed,
                    "tick": {"ok": True, "seconds": 5, "finished_at": NOW + elapsed}, "plans": plans, **facts}
        C.fresh(document, NOW + elapsed, "controller")
        checks, state = F.evaluate({"tick": document["tick"], **{k: v for k, v in document.items() if k.startswith("plans")}},
                                   previous or {}, NOW + elapsed, 1000 + elapsed, "boot", "cfg")
        self.assertFalse([c for c in checks["checks"] if c["code"].startswith("plan_")])
        return {check["code"]: check for check in checks.get("plan_checks", ()) + checks["checks"]}, \
            json.loads(json.dumps(state))

    def test_two_plans_one_failing_alerts_only_for_that_plan(self):
        plans = self.observe({self.QUEUE: self.failing(), self.NATIVE_AFTER: self.healthy(native=True)})
        self.assertEqual({plan["id"] for plan in plans}.__len__(), 2)
        checks, _ = self.evaluate(plans)
        failing = {code: check for code, check in checks.items() if code.startswith("plan_tick:") and check["state"] == "firing"}
        self.assertEqual(len(failing), 1)
        (check,) = failing.values()
        self.assertEqual((check["failed_in_a_row"], check["reason"], check["kind"]), (3, "handoff_failed", "queue"))
        healthy = [c for code, c in checks.items() if code.startswith("plan_tick:") and c["state"] == "healthy"]
        # A healthy plan is logged as its state alone: the line is one syslog message.
        self.assertEqual([(c["kind"], "failed_in_a_row" in c) for c in healthy], [("native", False)])
        self.assertEqual(checks["controller_tick"]["state"], "healthy")
        self.assertEqual((checks["plan_discovery"]["plans"], checks["plan_discovery"]["active"]), (2, 2))

    def test_one_plans_failure_neither_hides_nor_resets_anothers(self):
        plans = lambda queue, native: self.observe({self.QUEUE: queue, self.NATIVE_AFTER: native})
        # The queue plan has failed once; then the native plan fails twice. Each has its own count.
        one = self.failing(runs=1)
        both = plans(one, self.failing(runs=3, events=[(NOW - 700, self.tick(native=True))]))
        checks, state = self.evaluate(both)
        by_kind = {c["kind"]: c for code, c in checks.items() if code.startswith("plan_tick:")}
        self.assertEqual((by_kind["queue"]["state"], by_kind["native"]["state"]), ("healthy", "firing"))
        self.assertEqual((by_kind["queue"]["failed_in_a_row"], by_kind["native"]["failed_in_a_row"]), (1, 3))
        # The native plan recovers; the queue plan's second failure fires on its own count.
        again = plans(self.failing(runs=3), self.healthy(native=True))
        checks, _ = self.evaluate(again, state, elapsed=60)
        by_kind = {c["kind"]: c for code, c in checks.items() if code.startswith("plan_tick:")}
        self.assertEqual((by_kind["queue"]["state"], by_kind["native"]["state"]), ("firing", "healthy"))

    def test_the_same_error_in_a_row_is_sticky_per_plan(self):
        plans = self.observe({self.QUEUE: {**self.failing(runs=3)}, self.NATIVE_AFTER: self.failing(
            runs=2, events=[(NOW - 700, self.tick(native=True))])})
        checks, _ = self.evaluate(plans)
        sticky = {c["kind"]: c["sticky"] for code, c in checks.items() if code.startswith("plan_tick:")}
        self.assertEqual(sticky, {"queue": True, "native": False})

    def test_a_paused_native_plan_is_a_state_with_its_age_not_a_failure(self):
        paused = {"at": NOW - 5400, "reason": "collect left a native result unpublished (host 7 job 123)", "jobs": ["j1"]}
        plans = self.observe({self.NATIVE: self.healthy(native=True, paused=paused, pending=3)})
        (plan,) = plans
        self.assertEqual((plan["kind"], plan["state"], plan["paused_at"]), ("native", "paused", NOW - 5400))
        checks, _ = self.evaluate(plans)
        (check,) = [c for code, c in checks.items() if code.startswith("plan_tick:")]
        self.assertEqual((check["state"], check["plan_state"], check["paused_age_s"]), ("healthy", "paused", 5400))
        self.assertEqual(checks["plan_discovery"]["paused"], 1)
        self.assertNotIn("host 7", json.dumps(plans))
        self.assertIn('boinc_feed_paused_age_s{check="%s"} 5400' % check["code"],
                      F.metrics({"observed_at": NOW, "checks": [check]}))
        # Resumed: the next tick has no pause.
        resumed = self.observe({self.NATIVE: self.healthy(native=True)})
        self.assertEqual((resumed[0]["state"], resumed[0]["paused_at"]), ("active", None))

    def test_a_paused_plan_whose_ticks_fail_still_alerts(self):
        paused = {"at": NOW - 60, "reason": "x", "jobs": []}
        plan = self.failing(runs=3, events=[(NOW - 700, self.tick(native=True, paused=paused))])
        checks, _ = self.evaluate(self.observe({self.NATIVE: plan}))
        (check,) = [c for code, c in checks.items() if code.startswith("plan_tick:")]
        self.assertEqual((check["state"], check["plan_state"]), ("firing", "paused"))

    def test_a_drain_is_draining_until_nothing_is_pending_then_drained_and_quiet(self):
        for kwargs, state in (({"pending": 40}, "draining"), ({"backlog": 2}, "draining"), ({}, "drained")):
            with self.subTest(state=state):
                plans = self.observe({self.QUEUE: self.healthy(draining=True, **kwargs)})
                self.assertEqual((plans[0]["kind"], plans[0]["state"]), ("drain", state))
                checks, _ = self.evaluate(plans)
                (check,) = [c for code, c in checks.items() if code.startswith("plan_tick:")]
                self.assertEqual((check["state"], check["plan_state"]), ("healthy", state))

    def test_a_plan_without_a_recent_tick_is_idle_not_unknown_or_firing(self):
        old = {"events": [(NOW - 3000, self.tick())], "timer": TIMER_5MIN}
        plans = self.observe({self.QUEUE: old})
        self.assertEqual((plans[0]["state"], plans[0]["tick"]), ("active", None))
        checks, _ = self.evaluate(plans)
        (check,) = [c for code, c in checks.items() if code.startswith("plan_tick:")]
        self.assertEqual(check["state"], "healthy")
        plans = self.observe({self.QUEUE: {}})
        self.assertEqual(plans[0]["state"], "idle")
        self.assertEqual(self.evaluate(plans)[0]["plan_discovery"]["idle"], 1)

    def test_a_plan_that_disappears_takes_its_check_and_its_timer_with_it(self):
        units = {self.QUEUE: self.failing(), self.NATIVE_AFTER: self.healthy(native=True)}
        checks, state = self.evaluate(self.observe(units))
        codes = {code for code in checks if code.startswith("plan_tick:")}
        self.assertEqual(len(codes), 2)
        firing = next(code for code in codes if checks[code]["state"] == "firing")
        self.assertIn(firing, state["conditions"])
        # The failing plan is retired: its unit and timer are gone from systemd.
        retired = self.observe(units, listed=[self.NATIVE_AFTER, self.NATIVE_AFTER.replace(".service", ".timer")])
        checks, state = self.evaluate(retired, state, elapsed=60)
        self.assertEqual({code for code in checks if code.startswith("plan_tick:")}, codes - {firing})
        self.assertNotIn(firing, state["conditions"])
        self.assertEqual(checks["plan_discovery"]["plans"], 1)
        # A plan added later is found with nothing configured, and starts from nothing.
        checks, _ = self.evaluate(self.observe(units), state, elapsed=120)
        self.assertEqual(checks[firing]["duration_s"], 0)

    def test_before_the_migration_the_native_and_draining_plans_are_found_by_their_units(self):
        units = {self.NATIVE: self.healthy(native=True), self.DRAIN: self.failing(),
                 "usnm-boinc-priority-controller@x.service": self.healthy()}
        listed = [self.NATIVE.replace(".service", ".timer"), self.NATIVE, self.DRAIN, self.DRAIN.replace(".service", ".timer"),
                  self.MAIN, self.MAIN.replace(".service", ".timer"), "usnm-boinc-held-archive.service",
                  "usnm-boinc-native-feed@.service"]
        plans = self.observe(units, listed=listed)
        self.assertEqual(sorted((p["kind"], p["state"]) for p in plans), [("drain", "active"), ("native", "active")])
        # The shared service is the live plan's, never a plan of its own.
        self.assertEqual(len(plans), 2)
        checks, _ = self.evaluate(plans)
        self.assertEqual(sorted(c["state"] for code, c in checks.items() if code.startswith("plan_tick:")),
                         ["firing", "healthy"])

    def test_after_the_migration_every_plan_but_main_is_a_template_instance(self):
        units = {self.QUEUE: self.healthy(draining=True), self.NATIVE_AFTER: self.healthy(native=True),
                 self.MAIN_AFTER: self.healthy()}
        listed = [name for unit in units for name in (unit, unit.replace(".service", ".timer"))]
        plans = self.observe(units, main=self.MAIN_AFTER, listed=listed)
        self.assertEqual(sorted((p["kind"], p["state"]) for p in plans), [("drain", "drained"), ("native", "active")])
        # The same host read with the old main name finds @main as one more plan.
        self.assertEqual(len(self.observe(units, main=self.MAIN, listed=listed)), 3)

    def test_one_failure_waits_for_the_plans_next_run_and_fires_within_its_window(self):
        # Review: the wait comes from the timer (cadence + 5 minutes), never past the window, so a
        # plan that fails once and then doesn't run is still alerted on before its tick leaves the
        # window, and a slow timer isn't alerted on before its next run.
        TIMER_90MIN = "{ OnBootUSec=90min ; next_elapse=x } { OnUnitInactiveUSec=90min ; next_elapse=x }"
        for timer, recovery, healthy_at, firing_at in ((TIMER_5MIN, 600, 500, 700),
                                                       (TIMER_30MIN, 2100, 2000, 2200),
                                                       (TIMER_90MIN, 5700, 5600, 5800)):
            with self.subTest(recovery=recovery):
                plan = self.failing(runs=1, timer=timer)
                plan["entries"] = self.failed_runs(NOW)
                plan["events"] = [(NOW - 100, self.tick(draining=True, pending=4))]
                for elapsed, state in ((healthy_at, "healthy"), (firing_at, "firing")):
                    plans = self.observe({self.DRAIN: plan}, at=NOW + elapsed)
                    self.assertEqual(plans[0]["tick"]["recovery_s"], recovery)
                    checks, _ = self.evaluate(plans, elapsed=elapsed)
                    (check,) = [c for code, c in checks.items() if code.startswith("plan_tick:")]
                    self.assertEqual((elapsed, check["state"], check["failed_in_a_row"]), (elapsed, state, 1))

    def test_a_plan_on_a_slow_timer_keeps_alerting_between_its_ticks(self):
        # A drain on a 30-minute timer, failing: the last failure is 38 minutes old, then 48. One
        # failure waits for the next run and five minutes (35 minutes); these have had it.
        drain = self.failing(runs=3, timer=TIMER_30MIN)
        drain["entries"] = self.failed_runs(NOW - 3500, NOW - 1700)
        drain["events"] = [(NOW - 5000, self.tick(draining=True, pending=4))]
        state = {}
        for elapsed in (600, 1200):
            plans = self.observe({self.DRAIN: drain}, at=NOW + elapsed)
            self.assertEqual(plans[0]["window_s"], 3900)
            checks, state = self.evaluate(plans, state, elapsed=elapsed)
            (check,) = [c for code, c in checks.items() if code.startswith("plan_tick:")]
            self.assertEqual((elapsed, check["state"], check["failed_in_a_row"]), (elapsed, "firing", 2))
        # The same failures on a 5-minute timer have left the 15-minute window by then.
        quick = {**drain, "timer": TIMER_5MIN}
        self.assertEqual(self.observe({self.QUEUE: quick}, at=NOW + 1200)[0]["window_s"], 900)
        self.assertIsNone(self.observe({self.QUEUE: quick}, at=NOW + 1200)[0]["tick"])
        # Once the failures are older than the window the plan is no longer judged.
        self.assertIsNone(self.observe({self.DRAIN: drain}, at=NOW + 3000)[0]["tick"])

    def test_the_window_follows_the_timer_with_a_documented_fallback(self):
        for timer, window in ((TIMER_5MIN, 900), (TIMER_30MIN, 3900),
                              ("{ OnUnitActiveUSec=1h 30min ; next_elapse=x }", 6900),
                              ("{ OnUnitInactiveUSec=1d ; next_elapse=x }", 6900),
                              ("{ OnBootUSec=5min ; next_elapse=x }", C.PLAN_FALLBACK_WINDOW_S), ("", C.PLAN_FALLBACK_WINDOW_S)):
            with self.subTest(timer=timer):
                self.assertEqual(self.observe({self.DRAIN: {"timer": timer}})[0]["window_s"], window)
        with patch.object(C, "run", side_effect=OSError):
            self.assertEqual(C.plan_window(self.DRAIN), C.PLAN_FALLBACK_WINDOW_S)

    def live_document(self, timer, age, at=NOW):
        """What the controller source writes when the live plan's newest tick ended `age` seconds ago."""
        units = {self.MAIN: {"events": [(at - age, self.tick())], "timer": timer}}
        host = self.host(units)

        def run(argv, **kwargs):
            if argv[0] == "systemctl" and argv[1] == "show" and "ActiveState" in argv:
                return b"LoadState=loaded\nActiveState=active\n"
            return host(argv, **kwargs)

        with patch.object(C, "run", side_effect=run), patch.object(C.time, "time", return_value=at), \
                patch.object(C, "MAINTENANCE_MARKER", Path("/nonexistent/marker")), \
                tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()):
            output = Path(folder) / "controller.json"
            code = C.main(["controller", "--unit", self.MAIN, "--output", str(output)])
            return code, json.loads(output.read_text())

    def test_the_live_plans_limit_follows_its_timer(self):
        # #1698: with ticks set further apart than 15 minutes, a planned wait read as no recent tick.
        for timer, window in ((TIMER_5MIN, 900), (TIMER_30MIN, 3900), ("", 900)):
            with self.subTest(timer=timer):
                code, document = self.live_document(timer, window)
                self.assertEqual((code, document["tick"]["ok"], document["tick_window_s"]), (0, True, window))
                C.fresh(document, NOW, "controller")
                if window > 900:
                    # The evaluator reads the document up to MAX_AGE later.
                    C.fresh(document, NOW + C.MAX_AGE, "controller")
                code, document = self.live_document(timer, window + 1)
                self.assertEqual((code, document["error"]), (1, C.NO_RECENT_TICK))

    def test_the_evaluator_bounds_the_live_plans_limit(self):
        tick = {"ok": True, "seconds": 5, "finished_at": NOW - 1000}
        document = {"schema_version": 1, "source": "controller", "observed_at": NOW, "tick": tick}
        C.fresh({**document, "tick_window_s": 3900}, NOW, "controller")
        # A source from before the field keeps the fixed 15 minutes.
        with self.assertRaises(ValueError):
            C.fresh(document, NOW, "controller")
        for window in (899, 6901, 3900.0, True, None, "3900"):
            with self.subTest(window=window), self.assertRaises(ValueError):
                C.fresh({**document, "tick_window_s": window}, NOW, "controller")

    def test_a_tick_waiting_on_the_tick_lock_is_not_a_hang_and_a_slow_one_is_not_a_failure(self):
        running = {"events": [(NOW - 5000, self.tick())], "status": {
            "SubState": "running", "ExecMainStartTimestampMonotonic": 1000000000, "ExecMainExitTimestampMonotonic": 0}}
        for waited, state in ((1750, "healthy"), (F.PLAN_HANG_S, "healthy"), (F.PLAN_HANG_S + 1, "firing")):
            with self.subTest(waited=waited), patch.object(C.time, "clock_gettime", return_value=1000 + waited):
                checks, _ = self.evaluate(self.observe({self.QUEUE: running}))
                (check,) = [c for code, c in checks.items() if code.startswith("plan_tick:")]
                self.assertEqual(check["state"], state)
        self.assertGreater(F.PLAN_HANG_S, 1800)
        # A finished tick is a good run however long it took (tick_trend judges durations).
        for seconds, failed in ((983, 0), (1233, 0), (1860, 0)):
            event = {**self.tick(), "timings": {"tick_seconds": seconds}}
            plans = self.observe({self.QUEUE: {"events": [(NOW - 30, event)]}})
            self.assertEqual(plans[0]["tick"]["failed_in_a_row"], failed)

    def test_a_successful_surya_tick_clears_the_streak_and_sets_the_plan_state(self):
        surya = {"event": "boinc_surya_tick", "plan": "s", "draining": False, "timings": {"tick_seconds": 40}}
        plan = self.failing(runs=3, events=[(NOW - 20, surya)])
        (entry,) = self.observe({self.QUEUE: plan})
        self.assertEqual((entry["state"], entry["tick"]["failed_in_a_row"]), ("active", 0))
        slow = {**surya, "timings": {"tick_seconds": 1900}}
        (entry,) = self.observe({self.QUEUE: {"events": [(NOW - 20, slow)]}})
        self.assertEqual(entry["tick"]["failed_in_a_row"], 0)
        (entry,) = self.observe({self.QUEUE: {"events": [(NOW - 20, {**surya, "draining": True})]}})
        self.assertEqual((entry["kind"], entry["state"]), ("drain", "draining"))

    def test_a_plan_tick_aging_while_the_document_is_collected_does_not_drop_it(self):
        plans = self.observe({self.QUEUE: self.healthy()})
        old = {**plans[0], "tick": {**plans[0]["tick"], "finished_at": NOW - plans[0]["window_s"] + 5}}
        C.validate_plans([old], NOW + 120)
        with self.assertRaises(ValueError):
            C.validate_plans([old], NOW + 120 + C.MAX_AGE)

    def test_a_plan_in_both_layouts_is_two_entries_and_the_document_still_validates(self):
        units = {self.NATIVE: self.healthy(native=True), self.NATIVE_AFTER: self.healthy(native=True)}
        plans = self.observe(units, main=self.MAIN_AFTER)
        self.assertEqual(len({plan["id"] for plan in plans}), 2)
        self.evaluate(plans)
        with patch.object(C.hashlib, "sha256") as digest:
            digest.return_value.hexdigest.return_value = "0123456789abcdef" * 4
            plans = self.observe(units, main=self.MAIN_AFTER)
        self.assertEqual(sorted(len(plan["id"]) for plan in plans), [8, 16])
        self.evaluate(plans)

    def test_every_instance_name_the_scheduler_accepts_is_found(self):
        names = ("Native-1", "-drain", "a" * 64)
        units = {f"usnm-boinc-priority-controller@{name}.service": self.healthy() for name in names}
        self.assertEqual(len(self.observe(units)), 3)
        too_long = {f"usnm-boinc-priority-controller@{'a' * 65}.service": self.healthy(),
                    "usnm-boinc-priority-controller@bad_name.service": self.healthy()}
        self.assertEqual(self.observe(too_long), [])

    def test_plans_not_reached_within_the_budget_are_unknown_and_nothing_more_is_read(self):
        units = {self.QUEUE: self.healthy(), self.NATIVE_AFTER: self.healthy(native=True)}
        reads = []
        fake = self.host(units)
        with patch.object(C, "run", side_effect=lambda argv, **kw: reads.append(argv[:2]) or fake(argv, **kw)), \
                patch.object(C, "PLAN_BUDGET_S", 0), patch.object(C.time, "time", return_value=NOW):
            plans = C.plan_ticks(self.MAIN)
        self.assertEqual([plan["state"] for plan in plans], ["unknown", "unknown"])
        self.assertEqual(reads, [["systemctl", "list-units"]])
        self.assertIsNone(C.READ_DEADLINE)
        C.validate_plans(plans, NOW)
        # While the plans are read, a read that would start after the deadline never does.
        with patch.object(C, "READ_DEADLINE", time.monotonic() - 1), patch.object(C.subprocess, "Popen") as popen:
            with self.assertRaises(TimeoutError):
                C.run(["true"])
        popen.assert_not_called()

    def test_no_plan_name_leaves_the_host(self):
        units = {self.QUEUE: self.failing(), self.NATIVE_AFTER: self.healthy(native=True, paused={"at": NOW - 9, "reason": "r"})}
        plans = self.observe(units)
        checks, _ = self.evaluate(plans)
        text = json.dumps([plans, checks])
        for name in ("queue-feed-10", "native-feed-3", "usnm-boinc"):
            self.assertNotIn(name, text)
        self.assertTrue(all(re.fullmatch(r"plan_tick:[0-9a-f]{8}|plan_discovery|[a-z_]+", code) for code in checks))

    def test_an_unreadable_plan_is_unknown_and_the_others_are_still_read(self):
        units = {self.QUEUE: self.healthy(), self.NATIVE_AFTER: self.failing()}
        plans = self.observe(units, broken=(self.QUEUE,))
        self.assertEqual(sorted(p["state"] for p in plans), ["active", "unknown"])
        checks, _ = self.evaluate(plans)
        self.assertEqual(sorted(c["state"] for code, c in checks.items() if code.startswith("plan_tick:")),
                         ["firing", "unknown"])

    def test_discovery_failing_is_reported_without_replacing_the_live_plans_tick(self):
        with fixture() as root:
            output = root / "controller.json"
            tick = {"ok": True, "seconds": 5, "finished_at": NOW}
            for fails, key in ((False, "plans"), (True, "plans_error")):
                with patch.object(C, "controller", return_value=tick), \
                        patch.object(C, "plan_ticks", side_effect=OSError("x") if fails else None, return_value=[]), \
                        patch.object(C.time, "time", return_value=NOW):
                    C.main(["controller", "--discover-plans", "--output", str(output)])
                document = json.loads(output.read_text())
                self.assertEqual((document["tick"], key in document), (tick, True))
            self.assertEqual(document["plans_error"], C.PLANS_ERROR)
            with patch.object(C, "controller", return_value=tick), patch.object(C.time, "time", return_value=NOW):
                C.main(["controller", "--output", str(output)])
            self.assertNotIn("plans", json.loads(output.read_text()))
        document = {"tick": tick, "plans_error": C.PLANS_ERROR}
        evaluated, _ = F.evaluate(document, {}, NOW, 1000, "boot", "cfg")
        discovery = next(c for c in evaluated["plan_checks"] if c["code"] == "plan_discovery")
        self.assertEqual((discovery["state"], discovery["reason"]), ("unknown", C.PLANS_ERROR))

    def test_a_document_without_plans_changes_nothing(self):
        document, _ = F.evaluate({"tick": {"ok": True, "seconds": 5}}, {}, NOW, 1000, "boot", "cfg")
        self.assertNotIn("plan_checks", document)
        self.assertFalse([c for c in document["checks"] if c["code"].startswith("plan_")])

    def test_malformed_plan_documents_are_rejected(self):
        good = {"id": "0123abcd", "kind": "queue", "state": "active", "paused_at": None, "tick": None, "error": None,
                "window_s": 900}
        C.validate_plans([good], NOW)
        for bad in ({"id": "queue-feed-10"}, {"window_s": 60}, {"window_s": 9000}, {"kind": "other"}, {"state": "paused"}, {"state": "unknown"},
                    {"state": "paused", "paused_at": NOW + 5}, {"extra": 1},
                    {"tick": {"ok": True, "seconds": 1, "finished_at": NOW}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                C.validate_plans([{**good, **bad}], NOW)
        with self.assertRaises(ValueError):
            C.validate_plans([good, good], NOW)
        with self.assertRaises(ValueError):
            C.validate_plans([{**good, "id": "%08x" % n} for n in range(C.MAX_PLANS + 1)], NOW)

    def test_the_plans_ride_beside_the_checks_the_dashboard_knows_and_the_alert_reads_both(self):
        plans = self.observe({self.QUEUE: self.failing(), self.NATIVE_AFTER: self.healthy(native=True)})
        document, _ = F.evaluate({"tick": {"ok": True, "seconds": 5}, "plans": plans}, {}, NOW, 1000, "boot", "cfg")
        known = {"qwen_refill_window", "usnm_ocr_no_work", "usnm_qwen_no_work", "cpu_shortage", "gpu_shortage",
                 "controller_tick", "collection"}
        self.assertTrue({c["code"] for c in document["checks"]} <= known)
        self.assertEqual(len(document["plan_checks"]), 3)
        self.assertFalse(document["healthy"] and any(c["state"] == "firing" for c in document["plan_checks"]))
        self.assertLess(len(json.dumps(document)), 4000)
        module = (ROOT / "infra/modules/boinc-feed-alerts.bicep").read_text()
        self.assertIn("array_concat(Feed.checks, iff(isnull(Feed.plan_checks), dynamic([]), Feed.plan_checks))", module)

    def test_the_status_pause_marks_match_the_collectors(self):
        self.assertEqual(F.ARCHIVE_PAUSE, C.ARCHIVE_PAUSE)

    def test_the_status_states_match_the_collectors(self):
        self.assertEqual(F.PLAN_STATES_SEEN, C.PLAN_STATES)


class PausedByValidationTests(unittest.TestCase):
    def test_only_paused_by_forms_on_a_paused_tick_pass(self):
        paused = {"ok": None, "seconds": 0, "finished_at": NOW}
        for good in (C.PAUSED_TIMERS, C.PAUSED_MARKER, "usnm-boinc-held-archive@queue-feed-13.service"):
            with self.subTest(good=good):
                C.validate_tick({**paused, "paused_by": good}, NOW)
        for bad in (True, ["x"], "free text", "", 1):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "pause"):
                    C.validate_tick({**paused, "paused_by": bad}, NOW)
        with self.assertRaisesRegex(ValueError, "pause"):
            C.validate_tick({"ok": True, "seconds": 5, "finished_at": NOW, "paused_by": C.PAUSED_MARKER}, NOW)


class PausedAndReasonTests(unittest.TestCase):
    def systemd(self, units, timers):
        """A fake systemctl: `units` maps archive unit -> (SubState, start, end, *invocation); `timers` maps timer -> ActiveState."""
        def run(argv, **_):
            if argv[1] == "list-units":
                names = timers if "usnm-boinc-priority-controller@*.timer" in argv else units
                return "".join(f"{n} loaded x y d\n" for n in names).encode()
            name = argv[2]
            if name in timers:
                return f"LoadState=loaded\nActiveState={timers[name]}\n".encode()
            sub, start, end, *invocation = units.get(name, ("dead", 0, 0))
            return (f"LoadState=loaded\nSubState={sub}\nExecMainStartTimestampMonotonic={start}\n"
                    f"ExecMainExitTimestampMonotonic={end}\n"
                    + "".join(f"InvocationID={value}\n" for value in invocation)).encode()
        return run

    def paused(self, units, timers, marker=None, maintenance=(), monotonic=5000):
        unit = "usnm-boinc-priority-controller@main.service"
        with patch.object(C, "run", side_effect=self.systemd(units, timers)), \
                patch.object(C.time, "time", return_value=NOW), \
                patch.object(C.time, "clock_gettime", return_value=monotonic), \
                patch.object(C, "MAINTENANCE_MARKER", marker or Path("/nonexistent/marker")):
            return C.paused_by(maintenance, unit)

    def test_per_plan_held_archive_unit_pauses(self):
        unit = "usnm-boinc-held-archive@main.service"
        timers = {"usnm-boinc-priority-controller@main.timer": "active"}
        self.assertEqual(self.paused({unit: ("start", 4400000000, 0)}, timers), unit)
        self.assertIsNone(self.paused({unit: ("dead", 1000000000, 2000000000)}, timers))

    def test_a_run_that_recorded_its_pauses_pauses_only_then(self):
        # The controller ticks beside the rest of an --alongside run, so an overdue tick is not its doing.
        timers = {"usnm-boinc-priority-controller@main.timer": "active"}
        run = "a" * 32
        running, ended = ("start", 1000 * 10**6, 0, run), ("dead", 1000 * 10**6, 4990 * 10**6, run)
        for name, state, record, pausing in (
                ("in a pause", running, f"{NOW - 3000} {NOW - 2900}\n{NOW - 20}\n", True),
                ("just paused", running, f"{NOW - 930} {NOW - 900}\n", True),
                ("bridging", running, f"{NOW - 3000} {NOW - 901}\n", False),
                ("nothing paused yet", running, "", False),
                ("ended long after its last pause", ended, f"{NOW - 3000} {NOW - 2900}\n", False),
                ("ended in a pause", ended, f"{NOW - 3000}\n", True),
                ("no record", running, None, True), ("no record, just ended", ended, None, True),
                ("a bad record", running, "soon\n", True)):
            for unit, maintenance in (("usnm-boinc-held-archive@main.service", ()),
                                      ("usnm-boinc-held-archive.service", ("usnm-boinc-held-archive.service",))):
                with self.subTest(name=name, unit=unit), tempfile.TemporaryDirectory() as folder, \
                        patch.object(C, "ARCHIVE_PAUSES_DIR", Path(folder)):
                    if record is not None:
                        (Path(folder) / run).write_text(record)
                    self.assertEqual(self.paused({unit: state}, timers, maintenance=maintenance),
                                     unit if pausing else None)

    def test_a_run_that_is_queued_or_had_nothing_to_archive_pauses_nothing(self):
        timers = {"usnm-boinc-priority-controller@main.timer": "active"}
        unit = "usnm-boinc-held-archive@main.service"
        for marker in ("ARCHIVE_QUEUED_DIR", "ARCHIVE_NO_PAUSE_DIR"):
            with self.subTest(marker=marker), tempfile.TemporaryDirectory() as folder, \
                    patch.object(C, marker, Path(folder)):
                (Path(folder) / ("a" * 32)).touch()
                self.assertIsNone(self.paused({unit: ("start", 4400 * 10**6, 0, "a" * 32)}, timers))

    def test_stopped_controller_timers_pause_but_one_active_does_not(self):
        main = "usnm-boinc-priority-controller@main.timer"
        other = "usnm-boinc-priority-controller@native-feed-3.timer"
        self.assertEqual(self.paused({}, {main: "inactive", other: "inactive"}), C.PAUSED_TIMERS)
        self.assertIsNone(self.paused({}, {main: "inactive", other: "active"}))
        self.assertIsNone(self.paused({}, {}))

    def test_a_unit_that_never_finishes_stops_pausing_after_the_longest_pause(self):
        # #1698: it used to hide a missing tick for as long as it ran.
        main = "usnm-boinc-priority-controller@main.timer"
        unit = "usnm-boinc-held-archive@main.service"
        listed = "usnm-boinc-held-archive.service"
        longest = C.MAINTENANCE_PAUSE_MAX_S
        for name, maintenance in ((unit, ()), (listed, (listed,))):
            for timer in ("active", "inactive"):
                for seconds, pausing in ((longest, name), (longest + 1, None)):
                    with self.subTest(name=name, timer=timer, seconds=seconds):
                        running = {name: ("start", 1000 * 10**6, 0)}
                        # The unit's own stopped timers must not take the pause's place.
                        self.assertEqual(self.paused(running, {main: timer}, maintenance=maintenance,
                                                     monotonic=1000 + seconds), pausing)
        # Another unit's own short pause still counts beside it, and so does the marker file.
        both = {listed: ("start", 1000 * 10**6, 0), unit: ("start", (1000 + longest) * 10**6, 0)}
        self.assertEqual(self.paused(both, {main: "inactive"}, maintenance=(listed,),
                                     monotonic=1060 + longest), unit)
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "maintenance"
            marker.write_text("")
            os.utime(marker, (NOW - 60, NOW - 60))
            self.assertEqual(self.paused({listed: ("start", 1000 * 10**6, 0)}, {main: "inactive"}, marker,
                                         (listed,), monotonic=1001 + longest), C.PAUSED_MARKER)
        # Once it ends, the controller gets its 15 minutes to tick again.
        ended = {listed: ("dead", 1000 * 10**6, (1060 + longest) * 10**6)}
        self.assertEqual(self.paused(ended, {main: "active"}, maintenance=(listed,),
                                     monotonic=1100 + longest), listed)

    def test_a_unit_that_is_stopping_still_pauses_until_its_process_exits(self):
        # systemd stops an archive at four hours and gives it 15 minutes to end. It used to count as
        # no run in that time, so the timers it had stopped took the overlong pause's place.
        main = {"usnm-boinc-priority-controller@main.timer": "inactive"}
        unit = "usnm-boinc-held-archive@main.service"
        longest = C.MAINTENANCE_PAUSE_MAX_S
        for state in ("stop-sigterm", "stop-sigkill", "final-sigterm"):
            for seconds, pausing in ((600, unit), (longest + 1, None)):
                with self.subTest(state=state, seconds=seconds):
                    self.assertEqual(self.paused({unit: (state, 1000 * 10**6, 0)}, main,
                                                 monotonic=1000 + seconds), pausing)
            with self.subTest(state=state, exited=True):  # only its other processes are left
                ended = {unit: (state, 1000 * 10**6, (1000 + longest) * 10**6)}
                self.assertEqual(self.paused(ended, main, monotonic=1060 + longest), unit)

    def test_an_unfinished_pause_a_run_recorded_has_the_same_limit(self):
        timers = {"usnm-boinc-priority-controller@main.timer": "active"}
        unit, run, longest = "usnm-boinc-held-archive@main.service", "a" * 32, C.MAINTENANCE_PAUSE_MAX_S
        for seconds, pausing in ((longest, unit), (longest + 1, None)):
            with self.subTest(seconds=seconds), tempfile.TemporaryDirectory() as folder, \
                    patch.object(C, "ARCHIVE_PAUSES_DIR", Path(folder)):
                (Path(folder) / run).write_text(f"{NOW - 30000} {NOW - 29000}\n{NOW - seconds}\n")
                # The run itself is older than the limit: only its open pause is measured.
                self.assertEqual(self.paused({unit: ("start", 1000 * 10**6, 0, run)}, timers,
                                             monotonic=32000), pausing)

    def test_maintenance_marker_pauses_while_fresh(self):
        with tempfile.TemporaryDirectory() as folder:
            marker = Path(folder) / "maintenance"
            marker.write_text("")
            os.utime(marker, (NOW - 60, NOW - 60))
            active = {"usnm-boinc-priority-controller@main.timer": "active"}
            self.assertEqual(self.paused({}, active, marker), C.PAUSED_MARKER)
            os.utime(marker, (NOW - C.MAINTENANCE_MARKER_S - 60,) * 2)
            self.assertIsNone(self.paused({}, active, marker))

    def test_no_recent_tick_prints_a_fixed_reason(self):
        with patch.object(C, "controller", side_effect=C.NoRecentTick()), \
                patch.object(C, "reported_tick_age", return_value=1234), \
                tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(C.main(["controller", "--output", str(Path(folder) / "c.json")]), 1)
        self.assertEqual(err.getvalue().strip(), "feed-source controller: no_recent_controller_tick age=1234")

    def test_a_failed_push_still_prints_the_collection_reason_then_its_own_line(self):
        with patch.object(C, "controller", side_effect=C.NoRecentTick()), \
                patch.object(C, "reported_tick_age", return_value=1234), \
                patch.object(C.urllib.request, "build_opener", side_effect=OSError("secret")), \
                tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()) as err:
            argv = ["controller", "--output", str(Path(folder) / "c.json"), "--push-url", "http://127.0.0.1:1/x"]
            self.assertEqual(C.main(argv), 1)
        lines = err.getvalue().strip().splitlines()
        self.assertEqual(lines[0], "feed-source controller: no_recent_controller_tick age=1234")
        self.assertEqual(lines[-1], "feed-source controller: push_unavailable")
        self.assertNotIn("secret", err.getvalue())

    def test_binding_mismatch_names_both_ids_on_stderr_and_keeps_the_code(self):
        docs = CollectionTests.documents(self)
        with patch.object(C, "own_clients", return_value={"client_0": ("/client-0", 11)}), \
                patch.object(C, "read_source", side_effect=lambda path: deepcopy(docs.get(path, docs["/server"]))), \
                patch.object(C, "fresh", side_effect=lambda d, *a: {**d, "host_id": 22}), \
                patch.object(C.time, "time", return_value=NOW), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            facts = C.collect({"server": "/server", "controller": "/controller"})
        self.assertEqual(facts["sources"]["client_0"]["reason"], C.BINDING_MISMATCH)
        self.assertIn("expected=11 reported=22", err.getvalue())

    def test_client_failure_is_logged_and_retried_once(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "client.json"
            argv = ["client", "--data-dir", folder, "--output", str(out)]
            with patch.object(C, "client", side_effect=[TimeoutError("secret"), {"ok": 1}]) as call, \
                    patch.object(C.time, "sleep"), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(C.main(argv), 0)
            self.assertEqual(call.call_count, 2)
            self.assertIn("TimeoutError rpc_timeout", err.getvalue())
            self.assertNotIn("secret", err.getvalue())
            with patch.object(C, "client", side_effect=ConnectionResetError("x")) as call, \
                    patch.object(C.time, "sleep"), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(C.main(argv), 1)
            self.assertEqual(call.call_count, 2)
            self.assertIn("feed-source client: source_unavailable", err.getvalue())
