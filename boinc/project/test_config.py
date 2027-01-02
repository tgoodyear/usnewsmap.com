"""Regression checks for the server's daemon configuration."""

from pathlib import Path
import math
import os
import re
import shlex
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET


class DaemonConfig(unittest.TestCase):
    def test_line_class_admits_the_docker_hosts_for_the_line_batch_only(self):
        root = Path(__file__).parent
        plans = {p.findtext("name"): p for p in ET.parse(root / "plan_class_spec.xml").findall("plan_class")}
        lines, docker = plans["docker_lines"], plans["docker"]
        # Host gates equal docker's, so no host takes one class without the other (#1621): a host
        # left without the pinned version would cache "no version" for the whole app for that
        # request (sched_version.cpp, get_app_version) and skip its docker work too.
        gates = lambda p: sorted((c.tag, (c.text or "").strip()) for c in p
                                 if c.tag not in ("name", "min_batch", "max_batch"))
        self.assertEqual(gates(lines), gates(docker))
        self.assertIsNone(docker.find("min_batch"))
        self.assertEqual((lines.findtext("min_batch"), lines.findtext("max_batch")), ("1621", "1621"))
        # No other class serves that batch, and usnm-boinc puts line jobs in it.
        for name, plan in plans.items():
            if name != "docker_lines" and plan.find("min_batch") is not None:
                self.assertFalse(int(plan.findtext("min_batch")) <= 1621 <= int(plan.findtext("max_batch")), name)
        submit = (root.parents[1] / "crates/usnm-boinc/src/submit.rs").read_text()
        self.assertIn("pub const LINE_BATCH: u32 = 1621;", submit)

    def test_trials_have_a_batch_of_their_own(self):
        # docs/boinc/apps/trial-models.md. usnm-boinc puts every trial in this batch, and each
        # script that counts or sends production's work names the same number.
        root = Path(__file__).resolve().parents[2]
        contract = (root / "crates/usnm-ocr-contract/src/trial.rs").read_text()
        batch = re.search(r"^pub const BATCH: u32 = (\d+);$", contract, re.M)[1]
        for name, text in (
            ("boinc/scripts/patch-server-apple-gpu.py", "wu->batch == {};"),
            ("boinc/scripts/feed_collect.py", "w.batch<>{}"),
            ("boinc/images/server/batch-inventory.py", "TRIAL_BATCH = {}\n"),
            ("boinc/scripts/app-version-hold.php", "const TRIAL_BATCH = {};\n"),
            ("scripts/ocr-node/throughput-collect.py", "AND c.batch <> {}\n"),
            ("scripts/ocr-node/throughput-collect.py", "    AND batch <> {}\n"),
            ("boinc/images/server/patch-status-trials.py", "and batch<>{}'"),
            ("boinc/images/server/app-version-outcomes.py", "AND batch <> {} "),
        ):
            self.assertIn(text.format(batch), (root / name).read_text(), name)
        # No plan class serves a range of batches with this one in it.
        for plan in ET.parse(Path(__file__).parent / "plan_class_spec.xml").findall("plan_class"):
            low, high = plan.findtext("min_batch"), plan.findtext("max_batch")
            if low is not None or high is not None:
                self.assertFalse(int(low or 0) <= int(batch) <= int(high or 2**31), plan.findtext("name"))
        # Nor is it any other kind of work's batch.
        others = [n for path in (root / "crates/usnm-boinc/src").rglob("*.rs")
                  for n in re.findall(r"BATCH: \w+ = (\d+);", path.read_text())]
        self.assertIn("1621", others)
        self.assertNotIn(batch, others)

    def test_intel_pilot_has_distinct_eligibility_and_assigned_dispatch(self):
        root = Path(__file__).parent
        config = ET.parse(root / "config.xml.template")
        self.assertEqual(config.findtext("./config/enable_assignment"), "1")
        self.assertIsNone(config.find("./config/enable_assigned_jobs"))
        plans = ET.parse(root / "plan_class_spec.xml")
        classes = [p for p in plans.findall("plan_class") if p.findtext("name") == "docker_intel_opencl_4b"]
        self.assertEqual(len(classes), 1)
        plan = classes[0]
        self.assertEqual(plan.findtext("gpu_type"), "intel")
        self.assertIsNotNone(plan.find("docker"))
        self.assertIsNotNone(plan.find("opencl"))
        self.assertIsNone(plan.find("cuda"))
        self.assertEqual(plan.findtext("min_batch"), "104")
        self.assertEqual(plan.findtext("max_batch"), "104")
        self.assertEqual(plan.findtext("mem_usage_base_mb"), "9663.676416")
        surya_intel = [p for p in plans.findall("plan_class") if p.findtext("name") == "docker_intel_vulkan"]
        self.assertEqual(len(surya_intel), 1)
        surya_plan = surya_intel[0]
        self.assertEqual(surya_plan.findtext("gpu_type"), "intel")
        self.assertIsNotNone(surya_plan.find("docker"))
        self.assertIsNotNone(surya_plan.find("opencl"))
        self.assertIsNone(surya_plan.find("cuda"))
        self.assertEqual(surya_plan.findtext("min_gpu_ram_mb"), "4096")
        self.assertEqual(surya_plan.findtext("gpu_ram_used_mb"), "4096")
        self.assertEqual(surya_plan.findtext("min_wu_id"), "2")
        self.assertEqual(surya_plan.findtext("max_wu_id"), "1")

    def test_feeder_interleaves_all_apps_with_expanded_shmem(self):
        root = ET.parse(Path(__file__).with_name("config.xml.template"))
        commands = [shlex.split(cmd.text) for cmd in root.findall("./daemons/daemon/cmd")]
        self.assertEqual(
            [cmd for cmd in commands if cmd[0] == "feeder"],
            [["feeder", "-d", "2", "--allapps", "--purge_stale", "5"]],
        )
        self.assertEqual(root.findtext("./config/shmem_work_items"), "4096")

    def test_feeder_query_covers_weighted_cache_and_qwen_backlog_with_headroom(self):
        root = Path(__file__).parent
        config = ET.parse(root / "config.xml.template")
        query_size = int(config.findtext("./config/feeder_query_size", "0"))
        cache_size = int(config.findtext("./config/shmem_work_items"))
        apps = ET.parse(root / "project.xml").findall("app")
        weights = {app.findtext("name"): float(app.findtext("weight")) for app in apps}
        total_weight = sum(weights.values())
        self.assertGreater(total_weight, 0)
        budgets = {}
        for name, weight in weights.items():
            self.assertGreaterEqual(weight, 0)
            # Pinned feeder.cpp: floor(0.5 + enum_limit * weight / app_weight_sum).
            budgets[name] = math.floor(0.5 + query_size * weight / total_weight)
            if weight > 0:
                with self.subTest(app=name):
                    self.assertGreaterEqual(budgets[name], 2 * cache_size)
        # A zero weight gives an app one cache slot and no query budget, so the feeder never
        # caches its work. Only an app whose units are all assigned to a host may have it:
        # the scheduler sends assigned work from the database (BOINC 22bbebe, sched_assign.cpp).
        self.assertEqual(sorted(name for name, weight in weights.items() if weight == 0),
                         ["usnm_gold_native", "usnm_ocr_native"])
        # 30 October: 1788-1798 unsent replicas exceeded the former 666-slot Qwen share.
        qwen_ready_results = 1800
        # The feeder must read past the deepest queue a subset feed may ask for.
        shipment = (root.parent / "scripts/onprem/quality-feed/qwen_shipment.py").read_text()
        unresolved = int(re.search(r"^UNRESOLVED_CEILING = (\d+)$", shipment, re.M)[1])
        self.assertRegex(shipment, r"(?m)^READY_CEILING = 2 \* UNRESOLVED_CEILING$")
        self.assertGreaterEqual(budgets["usnm_qwen"], 4 * 2 * unresolved)

        # Pinned feeder.cpp weighted_interleave(): the app's static cache share is all a host
        # request can see at once. purge_stale rotation shows a larger backlog a share at a time.
        names = list(weights)
        credit = [1e-100 if weights[name] == 0 else 0.0 for name in names]
        slots = dict.fromkeys(names, 0)
        for _ in range(cache_size):
            best = max(range(len(names)), key=lambda i: (credit[i], -i))
            # C divides by zero to infinity: a zero-weight app takes one slot, then no more.
            credit[best] -= 1 / weights[names[best]] if weights[names[best]] else math.inf
            slots[names[best]] += 1
        self.assertGreaterEqual(slots["usnm_qwen"], qwen_ready_results)
        # The ceiling does not fit the share: the 1,800 above is what is always visible. A queue at
        # the ceiling takes this many shares of purge_stale minutes to be shown once, and a GPU class
        # that takes one batch may see its jobs in only one of them. docs/boinc/apps/quality.md
        # (Deeper queues) and app-release.md (Feeder visibility) give these figures; change them together.
        feeder = next(shlex.split(cmd.text) for cmd in config.findall("./daemons/daemon/cmd")
                      if cmd.text.startswith("feeder "))
        purge_minutes = int(feeder[feeder.index("--purge_stale") + 1])
        self.assertAlmostEqual(slots["usnm_qwen"], 2730, delta=10)  # the declared apps interleave to 2726
        self.assertEqual([math.ceil(ready / slots["usnm_qwen"]) * purge_minutes
                          for ready in (qwen_ready_results, 10000, 2 * unresolved)], [5, 20, 40])
        for name, weight in weights.items():
            if weight > 0 and name != "usnm_qwen":
                with self.subTest(app=name):
                    self.assertGreaterEqual(slots[name], 160)

    def test_live_apps_fit_the_feeders_app_table(self):
        # MAX_APPS in the pinned sched_shmem.h: an eleventh live app stops the feeder at start
        # (#1780). register-apps.php deprecates the declared-retired apps xadd inserts live.
        apps = ET.parse(Path(__file__).with_name("project.xml")).findall("app")
        self.assertLessEqual(sum(app.findtext("deprecated") == "0" for app in apps), 10)

    def test_replicas_need_different_hosts_not_different_accounts(self):
        # The project's hosts share one account; a per-account rule starves them on quorum-2 work.
        config = ET.parse(Path(__file__).with_name("config.xml.template")).find("./config")
        self.assertIsNotNone(config.find("one_result_per_host_per_wu"))
        self.assertIsNone(config.find("one_result_per_user_per_wu"))

    def test_matching_runtime_links_are_not_removed_or_replaced(self):
        root = Path(__file__).resolve().parents[2]
        source = (root / "boinc/images/server/lib.sh").read_text()
        links = source.split('  if [ "$(readlink "$PROJ/config.xml"', 1)[1]
        links = 'if [ "$(readlink "$PROJ/config.xml"' + links.split("\n}", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            project = work / "project"
            secrets = work / "secrets"
            project.mkdir()
            secrets.mkdir()
            (secrets / "keys").mkdir()
            (secrets / "keys/upload_public").write_text("public fixture")
            (secrets / "config.xml").write_text("<config/>")
            (project / "keys").symlink_to(secrets / "keys")
            (project / "config.xml").symlink_to(secrets / "config.xml")
            before = [(project / name).lstat().st_ino for name in ("keys", "config.xml")]
            subprocess.run(
                ["sh", "-eu", "-c", links], check=True,
                env={**os.environ, "PROJ": str(project), "SECRETS": str(secrets)},
            )
            self.assertEqual(before, [(project / name).lstat().st_ino for name in ("keys", "config.xml")])
            self.assertEqual((secrets / "keys/upload_public").read_text(), "public fixture")

    def test_retired_apps_get_no_daemons_or_validator_links(self):
        # #1449: the apps retired in "Retiring an app" (docs/boinc/server/server-and-apps.md) leave the
        # status page; every other app keeps one validator and one assimilator.
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            for name in ("path", "secrets", "share/usnmocr/bin"):
                (work / name).mkdir(parents=True)
            (work / "path/usnm-boinc").write_text("#!/bin/sh\n")
            (work / "path/usnm-boinc").chmod(0o755)
            (work / "secrets/db-runtime").write_text("fixture")
            subprocess.run(
                ["bash", "-eu", "-c", '. "$1"; SECRETS=$2 TEMPLATES=$3; chown() { :; }; render_config', "_",
                 str(root / "boinc/images/server/lib.sh"), str(work / "secrets"), str(Path(__file__).parent)],
                check=True,
                env={**os.environ, "PATH": f"{work / 'path'}{os.pathsep}{os.environ['PATH']}",
                     "KEY_VAULT_NAME": "kv", "DB_HOST": "db", "DB_NAME": "usnmocr", "MASTER_HOST": "boinc.example",
                     "PROJECT_DIR": str(work / "share"), "PROJECT_HOST_OVERRIDE": "server"},
            )
            commands = [shlex.split(cmd.text) for cmd in
                        ET.parse(work / "secrets/config.xml").findall("./daemons/daemon/cmd")]
            daemons = sorted((cmd[0], cmd[cmd.index("--app") + 1]) for cmd in commands if "--app" in cmd)
            links = sorted(path.name for path in (work / "share/usnmocr/bin").iterdir())
        live = ("usnm_gold", "usnm_gold_native", "usnm_ndlocr", "usnm_quality", "usnm_qwen")
        self.assertEqual(daemons, sorted([("script_validator", "usnm_ocr"),
                                          ("batch_collect_assimilator", "usnm_ocr"),
                                          ("script_validator", "usnm_ocr_native"),
                                          ("batch_collect_assimilator", "usnm_ocr_native"),
                                          *(("script_validator", app) for app in live),
                                          *(("batch_collect_assimilator", app) for app in live)]))
        self.assertEqual(links, ["usnm_gold_check", "usnm_ndlocr_check", "usnm_ndlocr_compare",
                                 "usnm_ocr_check", "usnm_quality_check", "usnm_quality_compare", "usnm_qwen_check",
                                 "usnm_qwen_compare"])

    def test_qwen_compare_wrapper_names_the_project_under_every_rule(self):
        # A benchmark pair settles only against its staged job, which the validator finds in the project.
        source = (Path(__file__).parents[1] / "images/bridge/usnm_qwen_compare").read_text()
        files = [f"f{i}" for i in range(6)]
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory).resolve()
            for name in ("bin", "qwen", "tmp_host"):
                (project / name).mkdir()
            wrapper, binary = project / "bin/usnm_qwen_compare", project / "bin/usnm-boinc"
            wrapper.write_text(source)
            wrapper.chmod(0o755)

            def run(known, **rules):
                binary.write_text('#!/bin/sh\ncase "$*" in *--help) echo "%s" ;; *) printf "%%s\\n" "$@" ;; esac\n'
                                  % known)
                binary.chmod(0o755)
                for name in ("validator-rule", "bundle-verdict", "page-mode-rule"):
                    path = project / "qwen" / name
                    path.unlink(missing_ok=True)
                    if name.replace("-", "_") in rules:
                        path.write_text(rules[name.replace("-", "_")] + "\n")
                done = subprocess.run([str(wrapper), *files], cwd=project / "tmp_host", check=True,
                                      stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
                return done.stdout.splitlines()

            logs = ["--log", f"{project}/qwen/pairs.jsonl", "--pages", f"{project}/qwen/pages"]
            base = ["qwen", "compare", "--files", *files[:3], "--files2", *files[3:], *logs]
            known = "--bundle-verdict --page-rule --project"
            named = [*base, "--project", str(project)]
            page_v1 = ["--bundle-verdict", "page-v1"]
            crop = ["--rule", "crop-consensus-v2", "--crop-states", f"{project}/qwen/crop-states"]
            self.assertEqual(run(known), named)
            self.assertEqual(run(known, bundle_verdict="page-v1"), [*named, *page_v1])
            self.assertEqual(run(known, validator_rule="strict-v2", bundle_verdict="page-v1"),
                             [*named, *page_v1, "--rule", "strict-v2"])
            self.assertEqual(
                run(known, validator_rule="crop-consensus-v2", bundle_verdict="page-v1",
                    page_mode_rule="page-blocks-v1"),
                [*named, "--page-rule", "page-blocks-v1", *page_v1, *crop])
            # A binary from before these options is called without them.
            self.assertEqual(run("", validator_rule="crop-consensus-v2", bundle_verdict="page-v1",
                                 page_mode_rule="page-blocks-v1"), [*base, *crop])

    def test_db_purge_runs_continuously_with_thirty_day_retention_and_bounded_exports(self):
        root = ET.parse(Path(__file__).with_name("config.xml.template"))
        commands = [
            shlex.split(cmd.text)
            for cmd in root.findall("./daemons/daemon/cmd")
        ]
        purge = [cmd for cmd in commands if cmd[0] == "db_purge"]
        self.assertEqual(purge, [["db_purge", "-d", "2", "--min_age_days", "30",
                                  "--max_wu_per_file", "1000"]])

    def test_revision69_settings_preserve_native_eligibility_and_closed_gpu_admission(self):
        root = Path(__file__).parent
        config = ET.parse(root / "config.xml.template")
        self.assertEqual(config.findtext("./config/next_rpc_delay"), "3600")
        plans = {p.findtext("name"): p for p in ET.parse(root / "plan_class_spec.xml").findall("plan_class")}
        for name in ("mt", "apple_gpu_8b", "nvidia_cuda_2b", "nvidia_cuda_8b",
                     "intel_vulkan_8b"):
            self.assertEqual(plans[name].findtext("min_core_client_version"), "80211")
        for name in ("nvidia_vulkan_8b", "amd_vulkan_8b", "nvidia_vulkan_x08", "amd_vulkan_x08"):
            self.assertEqual(plans[name].findtext("min_core_client_version"), "80204")
        for name in ("nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b"):
            self.assertEqual(plans[name].findtext("min_core_client_version"), "80209")
        for name in ("docker_intel_vulkan", "intel_vulkan_8b", "nvidia_vulkan_8b", "nvidia_vulkan_6gb_8b",
                     "nvidia_vulkan_2b", "amd_vulkan_8b", "nvidia_cuda_8b", "nvidia_cuda_2b"):
            with self.subTest(plan=name):
                self.assertEqual(plans[name].findtext("min_wu_id"), "2")
                self.assertEqual(plans[name].findtext("max_wu_id"), "1")
        amd = plans["amd_vulkan_8b"]
        # max_batch 9: AMD takes capped full-resolution work (#2168) with usnm_qwen 1.22 on Linux and Windows.
        for tag, value in (("gpu_type", "ati"), ("ngpus", "1"), ("min_batch", "8"),
                           ("max_batch", "9"), ("min_gpu_ram_mb", "7000"),
                           ("gpu_ram_used_mb", "6500"), ("avg_ncpus", "2"),
                           # An iGPU's shared RAM passes the RAM floor; peak FLOPS keeps it out.
                           ("min_gpu_peak_flops", "1.5e12")):
            self.assertEqual(amd.findtext(tag), value)
        self.assertIsNotNone(amd.find("opencl"))
        self.assertIsNone(amd.find("cuda"))
        self.assertIsNone(amd.find("docker"))
        # #1234: a 6 GB NVIDIA card (a GTX 1660 SUPER reports about 5750 MB) is admitted only
        # to batch-2 work, which the app reads with the 2B model fully offloaded.
        small = plans["nvidia_vulkan_2b"]
        for tag, value in (("gpu_type", "nvidia"), ("ngpus", "1"), ("min_batch", "2"),
                           ("max_batch", "2"), ("min_gpu_ram_mb", "4500"),
                           ("gpu_ram_used_mb", "4096"), ("avg_ncpus", "2")):
            self.assertEqual(small.findtext(tag), value)
        self.assertIsNotNone(small.find("cuda"))
        self.assertIsNone(small.find("docker"))
        # #1234: partial-offload 8B for 6 GB NVIDIA cards, about 13x slower than full offload,
        # so it stops below the full 8B class's floor and never reaches a card that can run it.
        six = plans["nvidia_vulkan_6gb_8b"]
        full = plans["nvidia_vulkan_8b"]
        for tag, value in (("gpu_type", "nvidia"), ("ngpus", "1"), ("min_batch", "8"),
                           ("max_batch", "8"), ("min_gpu_ram_mb", "5500"),
                           ("max_gpu_ram_mb", "6999"), ("gpu_ram_used_mb", "5500"),
                           ("avg_ncpus", "2")):
            self.assertEqual(six.findtext(tag), value)
        self.assertIsNotNone(six.find("cuda"))
        self.assertIsNone(six.find("docker"))
        self.assertEqual(int(six.findtext("max_gpu_ram_mb")) + 1, int(full.findtext("min_gpu_ram_mb")))
        # Capped full-resolution 8B work is batch 9 (#2168): the full class takes it and the
        # 6 GB class never does, so a 6 GB card only gets half-resolution work.
        self.assertEqual(full.findtext("max_batch"), "9")
        self.assertIsNone(full.find("max_gpu_ram_mb"))
        # Only the 6 GB class carries a cap, which the patched scheduler enforces.
        capped = [name for name, plan in plans.items() if plan.find("max_gpu_ram_mb") is not None]
        self.assertEqual(capped, ["nvidia_vulkan_6gb_8b"])
        patch = (root.parent / "scripts/patch-server-gpu-ram-cap.py").read_text()
        self.assertIn('parse_double("max_gpu_ram_mb", max_gpu_ram_mb)', patch)
        base = (root.parent / "images/base/Containerfile").read_text()
        self.assertIn("patch-server-gpu-ram-cap.py --source /usr/local/boinc/sched/plan_class_spec.cpp", base)

    def test_xiaomi_gpu_classes_are_closed_batch_108_and_mirror_their_qwen_classes(self):
        # #1776: Xiaomi-OCR-0 (0.8B) GPU units are batch 108, served by these four classes only.
        root = Path(__file__).parent
        plans = {p.findtext("name"): p for p in ET.parse(root / "plan_class_spec.xml").findall("plan_class")}
        mirrors = {"apple_gpu_x08": "apple_gpu_8b", "nvidia_vulkan_x08": "nvidia_vulkan_8b",
                   "intel_vulkan_x08": "intel_vulkan_8b", "amd_vulkan_x08": "amd_vulkan_8b"}
        own = ("name", "min_batch", "max_batch", "min_wu_id", "max_wu_id", "min_gpu_ram_mb", "gpu_ram_used_mb")
        gates = lambda p: sorted((c.tag, (c.text or "").strip()) for c in p if c.tag not in own)
        for name, qwen in mirrors.items():
            with self.subTest(plan=name):
                plan = plans[name]
                # Closed until an operator opens one audited workunit.
                self.assertEqual((plan.findtext("min_wu_id"), plan.findtext("max_wu_id")), ("2", "1"))
                self.assertEqual((plan.findtext("min_batch"), plan.findtext("max_batch")), ("108", "108"))
                self.assertIsNone(plan.find("docker"))
                self.assertEqual(gates(plan), gates(plans[qwen]))
                # About 2 GB of GPU memory, which opens 4 GB cards.
                self.assertEqual(plan.findtext("min_gpu_ram_mb"), "2000")
                self.assertEqual(plan.findtext("gpu_ram_used_mb"), "2000")
        self.assertEqual(plans["amd_vulkan_x08"].findtext("min_gpu_peak_flops"), "1.5e12")
        # No other class serves batch 108, and usnm-boinc puts Xiaomi-OCR-0 units in it.
        for name, plan in plans.items():
            if name not in mirrors and plan.find("min_batch") is not None:
                self.assertFalse(int(plan.findtext("min_batch")) <= 108 <= int(plan.findtext("max_batch")), name)
        submit = (root.parents[1] / "crates/usnm-boinc/src/qwen/submit.rs").read_text()
        self.assertIn("pub const XIAOMI_BATCH: i32 = 108;", submit)
        # The refresh keeps a window the cohort helper opened; both know all the classes.
        refresh = (root.parent / "images/server/refresh-plan-policy.py").read_text()
        cohort = (root.parent / "scripts/native-qwen-cohort.php").read_text()
        for name in (*mirrors, "mt_x08"):
            self.assertIn(name, refresh)
            self.assertIn(name, cohort)
        # mt takes batch-2 units only, so the scheduler cannot send it a batch-108 or batch-8 unit it would refuse.
        self.assertEqual((plans["mt"].findtext("min_batch"), plans["mt"].findtext("max_batch")), ("2", "2"))

    def test_the_cuda_class_leaves_out_systems_its_program_cannot_start_on(self):
        # The Linux CUDA program needs glibc 2.38; BOINC matches os_regex against the client's os_version.
        root = Path(__file__).parent
        plans = {p.findtext("name"): p for p in ET.parse(root / "plan_class_spec.xml").findall("plan_class")}
        rule = plans["nvidia_cuda_8b"].findtext("os_regex")
        for version, admitted in (
                ("Linux Mint 21.3 [6.8.0-163-generic|libc 2.35]", False),
                ("Linux Mint 21.3 [6.8.0-163-generic|libc  2.35]", False),
                ("Debian GNU/Linux 12 (bookworm) [6.1.0-38-amd64|libc 2.36]", False),
                ("Fedora Linux 38 [6.14.0|libc 2.37]", False),
                ("Fedora Linux 39 [6.14.0|libc 2.38]", True),
                ("Ubuntu 24.04.2 LTS [6.8.0-50-generic|libc  2.39]", True),
                ("Ubuntu 26.04.1 LTS [7.0.0-14-generic|libc 2.43]", True),
                ("Professional x64 Edition, (10.00.19045.00)", True),
                ("Core x64 Edition, (10.00.26300.00)", True),
                ("Core x64 Edition, (06.03.9600.00)", False)):
            with self.subTest(version=version):
                self.assertEqual(re.search(rule, version) is not None, admitted)
        # Vulkan stays open to the systems left out here.
        self.assertIsNone(plans["nvidia_vulkan_8b"].find("os_regex"))

    def test_the_xiaomi_cpu_class_is_closed_and_alone_in_batch_110(self):
        # #1776: a CPU reading and a GPU reading of one unit are never paired, so the CPU has its own batch.
        root = Path(__file__).parent
        plans = {p.findtext("name"): p for p in ET.parse(root / "plan_class_spec.xml").findall("plan_class")}
        plan = {c.tag: c.text for c in plans["mt_x08"] if c.tag is not ET.Comment}
        self.assertEqual(plan, {
            "name": "mt_x08", "min_wu_id": "2", "max_wu_id": "1", "min_core_client_version": "71600",
            "min_ncpus": "2", "max_threads": "4", "min_batch": "110", "max_batch": "110"})
        for name, other in plans.items():
            if name != "mt_x08" and other.find("min_batch") is not None:
                self.assertFalse(int(other.findtext("min_batch")) <= 110 <= int(other.findtext("max_batch")), name)
        submit = (root.parents[1] / "crates/usnm-boinc/src/qwen/submit.rs").read_text()
        self.assertIn("pub const XIAOMI_CPU_BATCH: i32 = 110;", submit)
        self.assertIn('pub const XIAOMI_CPU_PLAN: &str = "mt_x08";', submit)

    def test_high_throughput_scheduler_dispatch_limits(self):
        root = ET.parse(Path(__file__).with_name("config.xml.template"))
        self.assertEqual(root.findtext("./config/min_sendwork_interval"), "2")
        self.assertEqual(root.findtext("./config/next_rpc_delay"), "3600")
        self.assertEqual(root.findtext("./config/max_wus_in_progress"), "4")
        self.assertEqual(root.findtext("./config/daily_result_quota"), "50000")
        self.assertEqual(root.findtext("./config/max_wus_to_send"), "64")

    def test_gpu_tasks_in_progress_are_capped_per_gpu(self):
        root = ET.parse(Path(__file__).with_name("config.xml.template"))
        self.assertEqual(root.findtext("./config/max_wus_in_progress_gpu"), "6")
        self.assertIsNone(root.find("./config/max_jobs_in_progress"))

    def test_every_config_setting_is_flat_for_bin_start(self):
        # bin/start reads <config> with py/Boinc/boincxml.py, which fails on a setting that holds
        # elements: every daemon then stays down (#1435).
        root = ET.parse(Path(__file__).with_name("config.xml.template"))
        nested = [child.tag for child in root.find("./config") if len(child)]
        self.assertEqual(nested, [])

    def test_no_comment_spells_a_config_tag_the_feed_monitor_counts(self):
        # feed_collect.py reads one_result_per_host_per_wu only when the file holds exactly one
        # <config> start tag and one such setting; a comment that spelled either one made every
        # feed server observation fail with one_result_per_host_missing (2026-11-11).
        text = Path(__file__).with_name("config.xml.template").read_text()
        self.assertEqual(len(re.findall(r"<config[\s>/]", text)), 1)
        self.assertEqual(len(re.findall(r"<one_result_per_host_per_wu[\s>/]", text)), 1)

    def test_project_down_replies_ask_clients_back_in_twenty_minutes(self):
        # #1462: without it, BOINC's default (sched_config.cpp L93 at 22bbebe0) tells every client
        # that asks during a feeder restart to wait an hour.
        root = ET.parse(Path(__file__).with_name("config.xml.template"))
        self.assertEqual(root.findtext("./config/maintenance_delay"), "1200")


class StatsExport(unittest.TestCase):
    """The daily export is public, and new accounts get their default within the hour."""

    ROOT = Path(__file__).parent

    def test_the_consent_default_runs_hourly(self):
        tasks = {t.findtext("cmd"): t for t in ET.parse(self.ROOT / "config.xml.template").findall("./tasks/task")}
        task = tasks["run_in_ops ./usnm_stats_consent.php"]
        self.assertEqual(task.findtext("period"), "1 hour")
        self.assertIsNone(task.find("disabled"))
        self.assertTrue(os.access(self.ROOT / "html/ops/usnm_stats_consent.php", os.X_OK))

    def test_the_stats_alias_comes_before_the_project_alias(self):
        conf = (self.ROOT.parent / "images/server/apache-project.conf.template").read_text()
        aliases = re.findall(r'^Alias (\S+) "(\S+)"$', conf, re.M)
        self.assertIn(("/stats", "@PROJ@/html/stats"), aliases)
        paths = [path for path, _ in aliases]
        self.assertLess(paths.index("/@PROJECT@/stats"), paths.index("/@PROJECT@"))

    def test_only_a_bundle_with_a_recipe_goes_to_the_script(self):
        conf = (self.ROOT.parent / "images/server/apache-project.conf.template").read_text()
        rule = re.search(r'^RewriteRule "([^"]+)" "([^"]+)" \[PT\]$', conf, re.M)
        condition = re.search(r'^RewriteCond "([^"]+)" -f$', conf, re.M)
        self.assertEqual(condition.group(1), "@PROJ@/bundle-scans/$1.json")
        # A full file that is there wins, as after a retry or a restore.
        full = conf.index('\nRewriteCond "@PROJ@/download/$1" !-s\nRewriteCond ')
        self.assertLess(full, condition.start())
        self.assertLess(condition.end(), rule.start())
        name = "3f/" + "a" * 64 + "_pages"
        for path, hit in ((name, True), (name + ".md5", False), (name[:-1], False), ("a/../" + name, False),
                          ("3f/" + "a" * 64 + "_page", False)):
            self.assertEqual(bool(re.search(rule.group(1), "/@PROJECT@_download/" + path)), hit, path)
        script = re.search(r'^ScriptAlias (/@PROJECT@_bundle_pages) "([^"]+)"$', conf, re.M)
        self.assertEqual(rule.group(2), script.group(1) + "/$1")
        # The image has the script where the alias looks, and it runs the bridge image's program.
        image = (self.ROOT.parent / "images/server/Containerfile").read_text()
        self.assertIn(f"COPY boinc/images/server/bundle-pages.sh {script.group(2)}\n", image)
        self.assertTrue(os.access(self.ROOT.parent / "images/server/bundle-pages.sh", os.X_OK))
        # The recipes name server paths: no alias serves their directory.
        self.assertFalse([d for d in re.findall(r'^(?:Script)?Alias \S+ "([^"]+)"$', conf, re.M)
                          if "@PROJ@/bundle-scans".startswith(d)])


class NoScanDeletion(unittest.TestCase):
    """Scans in download/ are never deleted (2026-11-08)."""

    def test_file_deleter_never_removes_input_files(self):
        root = ET.parse(Path(__file__).with_name("config.xml.template"))
        commands = [shlex.split(cmd.text) for cmd in root.findall("./daemons/daemon/cmd")]
        deleters = [cmd for cmd in commands if cmd[0] == "file_deleter"]
        self.assertEqual(deleters, [["file_deleter", "-d", "2", "--preserve_wu_files"]])
        for task in root.findall("./tasks/task"):
            if task.findtext("cmd", "").split()[0] == "antique_file_deleter":
                self.assertEqual(task.findtext("disabled"), "1")

    def test_every_input_template_marks_every_file_no_delete(self):
        templates = sorted((Path(__file__).parents[1] / "apps").glob("*_in"))
        self.assertGreater(len(templates), 10)
        for path in templates:
            infos = ET.parse(path).findall("./file_info")
            self.assertTrue(infos, path.name)
            for info in infos:
                with self.subTest(template=path.name, number=info.findtext("number")):
                    self.assertIsNotNone(info.find("no_delete"))
