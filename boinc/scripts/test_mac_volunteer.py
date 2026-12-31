#!/usr/bin/env python3
"""Unit tests for boinc/scripts/setup_mac_volunteer.py."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

try:
    from setup_mac_volunteer import (
        DEFAULT_PROJECT_URL,
        MAC_PREFS,
        MacSetupError,
        app_config_path,
        app_limits,
        detect_host_resources,
        is_project_attached,
        main,
        merge_app_limits,
        merge_prefs_xml,
        parse_machine_list,
        setup_mac,
        tasks_that_fit,
    )
except ModuleNotFoundError:
    from boinc.scripts.setup_mac_volunteer import (
        DEFAULT_PROJECT_URL,
        MAC_PREFS,
        MacSetupError,
        app_config_path,
        app_limits,
        detect_host_resources,
        is_project_attached,
        main,
        merge_app_limits,
        merge_prefs_xml,
        parse_machine_list,
        setup_mac,
        tasks_that_fit,
    )


class TestMacVolunteerSetup(unittest.TestCase):
    def test_merge_prefs_xml_creates_and_preserves_custom_tags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "global_prefs_override.xml"
            p.write_text(
                "<global_preferences>\n  <custom_tag>42</custom_tag>\n  <max_ncpus_pct>25</max_ncpus_pct>\n</global_preferences>\n",
                encoding="utf-8",
            )
            merged = merge_prefs_xml(p, MAC_PREFS)
            self.assertIn("<custom_tag>42</custom_tag>", merged)
            self.assertIn("<leave_apps_in_memory>1</leave_apps_in_memory>", merged)
            self.assertIn("<max_ncpus_pct>75</max_ncpus_pct>", merged)

    def test_is_project_attached_detects_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "client_state.xml").write_text(
                "<client_state><project><master_url>https://boinc.usnewsmap.com/</master_url></project></client_state>",
                encoding="utf-8",
            )
            self.assertTrue(is_project_attached(d, DEFAULT_PROJECT_URL))
            self.assertTrue(
                is_project_attached(d, "https://boinc.usnewsmap.com")
            )
            self.assertFalse(
                is_project_attached(d, "https://boinc.usnewsmap.com/usnewsmap/")
            )
            self.assertFalse(
                is_project_attached(d, "https://example.invalid/boinc/")
            )

    def test_default_project_url_is_the_master_url(self) -> None:
        # The volunteer guide, client_account.py and the Windows helper all
        # attach to the project root; a different default would never match
        # an attached host and would attach a new one to a URL that 404s.
        self.assertEqual(DEFAULT_PROJECT_URL, "https://boinc.usnewsmap.com/")

    def test_setup_mac_check_only_and_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            fake_boinccmd = d / "boinccmd"
            fake_boinccmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            (d / "gui_rpc_auth.cfg").write_text("secret123\n", encoding="utf-8")

            preview = setup_mac(
                data_dir=d,
                boinccmd_path=fake_boinccmd,
                apply=False,
            )
            self.assertEqual(preview["mode"], "check-only")
            self.assertFalse((d / "global_prefs_override.xml").exists())

            with mock.patch("subprocess.run") as run_mock:
                run_mock.return_value = mock.Mock(returncode=0, stdout="17179869184\n", stderr="")
                applied = setup_mac(
                    data_dir=d,
                    boinccmd_path=fake_boinccmd,
                    account_key="acct_abc",
                    apply=True,
                )
            self.assertEqual(applied["mode"], "apply")
            self.assertTrue((d / "global_prefs_override.xml").is_file())
            self.assertTrue(applied["project_attached"])

    def test_apple_gpu_eligibility_needs_the_workunit_disk_bound(self) -> None:
        # boinc/apps/usnm_qwen_8b_in advertises 18 GiB; 12 GiB is the 2B bound.
        gib = 1024 ** 3
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("platform.machine", return_value="arm64"), \
                mock.patch("subprocess.run") as run_mock, \
                mock.patch("shutil.disk_usage") as usage_mock:
            run_mock.return_value = mock.Mock(returncode=0, stdout=f"{16 * gib}\n", stderr="")
            usage_mock.return_value = mock.Mock(free=12 * gib)
            info = detect_host_resources(Path(tmp))
            self.assertEqual(info["boinc_platform"], "arm64-apple-darwin")
            self.assertEqual(info["eligible_apps"], ["usnm_quality (native CPU)"])
            usage_mock.return_value = mock.Mock(free=18 * gib)
            info = detect_host_resources(Path(tmp))
            self.assertIn("usnm_qwen (native apple_gpu_8b Metal GPU)", info["eligible_apps"])

    def test_setup_mac_rejects_missing_boinc_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            fake_boinccmd = d / "boinccmd"
            fake_boinccmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            with self.assertRaises(MacSetupError):
                setup_mac(
                    data_dir=d / "missing",
                    boinccmd_path=fake_boinccmd,
                    apply=False,
                )


GIB = 1024 ** 3
ATTACHED = (
    "<client_state><project><master_url>https://boinc.usnewsmap.com/</master_url>"
    "</project></client_state>"
)


def machine(gib: int, **fields: object) -> dict[str, object]:
    """A machine as `podman machine list --format json` prints it: memory is bytes in a string."""
    return {"Name": "podman-machine-default", "Default": True, "Running": True,
            "Memory": str(gib * GIB), **fields}


class TestTaskLimits(unittest.TestCase):
    def test_the_rule_matches_the_volunteer_guide(self) -> None:
        fits = {gib: tasks_that_fit(gib * GIB) for gib in (0, 1, 2, 4, 8, 16, 24)}
        self.assertEqual(fits, {0: 0, 1: 0, 2: 0, 4: 2, 8: 4, 16: 10, 24: 15})

    def test_the_limits_together_never_pass_the_vm(self) -> None:
        for tasks in range(2, 40):
            self.assertEqual(sum(app_limits(tasks).values()), tasks)
        # BOINC reads 0 as no limit.
        self.assertEqual(app_limits(0), {"usnm_ocr": 1, "usnm_gold": 1})

    def test_machine_list_after_login_shell_noise(self) -> None:
        listed = json.dumps([machine(8)], indent=4)
        self.assertEqual(parse_machine_list(f"[motd] hello []\n{listed}\n"), [machine(8)])
        self.assertEqual(parse_machine_list("[]\n"), [])
        for bad in ("", "Error: no such command\n", "[1, 2]", listed[:-3]):
            self.assertIsNone(parse_machine_list(bad), bad)

    def test_project_directory_name(self) -> None:
        for url in ("https://boinc.usnewsmap.com/", "https://boinc.usnewsmap.com"):
            self.assertEqual(
                app_config_path(Path("/d"), url),
                Path("/d/projects/boinc.usnewsmap.com/app_config.xml"),
            )
        self.assertEqual(
            app_config_path(Path("/d"), "http://example.invalid:81/a/").parent.name,
            "example.invalid_81_a",
        )


class TestMergeAppLimits(unittest.TestCase):
    LIMITS = {"usnm_ocr": 3, "usnm_gold": 1}

    def merge(self, text: str | None, **kwargs: bool):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "app_config.xml"
            if text is not None:
                path.write_text(text, encoding="utf-8")
            return merge_app_limits(path, self.LIMITS, **kwargs)

    def test_new_file(self) -> None:
        text, report = self.merge(None)
        self.assertEqual(
            text,
            "<app_config>\n"
            "  <app>\n    <name>usnm_ocr</name>\n    <max_concurrent>3</max_concurrent>\n  </app>\n"
            "  <app>\n    <name>usnm_gold</name>\n    <max_concurrent>1</max_concurrent>\n  </app>\n"
            "</app_config>\n",
        )
        self.assertEqual(
            report["apps"]["usnm_ocr"], {"max_concurrent": 3, "change": "was unlimited"}
        )

    def test_keeps_every_other_setting(self) -> None:
        text, report = self.merge(
            "<app_config>\n<!-- one GPU task -->\n"
            "<project_max_concurrent>6</project_max_concurrent>\n"
            "<app><name>usnm_qwen</name><max_concurrent>1</max_concurrent>"
            "<gpu_versions><gpu_usage>0.5</gpu_usage></gpu_versions></app>\n"
            "<app><name>usnm_ocr</name><max_concurrent>9</max_concurrent>"
            "<fraction_done_exact/></app>\n"
            "<report_results_immediately/>\n</app_config>"
        )
        for kept in (
            "<!-- one GPU task -->",
            "<project_max_concurrent>6</project_max_concurrent>",
            "<gpu_usage>0.5</gpu_usage>",
            # The client doesn't know "<tag />".
            "<fraction_done_exact/>",
            "<report_results_immediately/>",
        ):
            self.assertIn(kept, text)
        self.assertNotIn(" />", text)
        self.assertEqual(text.count("<name>usnm_ocr</name>"), 1)
        self.assertNotIn("<max_concurrent>9<", text)
        self.assertEqual(report["apps"]["usnm_ocr"], {"max_concurrent": 3, "change": "was 9"})
        self.assertEqual(report["project_max_concurrent"], "6 (not changed)")

    def test_lower_limit_stays_unless_asked(self) -> None:
        text = (
            "<app_config><app><name>usnm_ocr</name><max_concurrent>2</max_concurrent></app>"
            "<app><name>usnm_gold</name><max_concurrent>1</max_concurrent></app></app_config>"
        )
        merged, report = self.merge(text)
        self.assertIsNone(merged)
        self.assertEqual(report["apps"]["usnm_ocr"]["max_concurrent"], 2)
        self.assertIn("--raise-task-limits", report["note"])
        merged, report = self.merge(text, raise_limits=True)
        self.assertIn("<max_concurrent>3</max_concurrent>", merged)
        self.assertNotIn("note", report)

    def test_no_limit_in_the_file_gets_one(self) -> None:
        for limit in ("<max_concurrent>0</max_concurrent>", "<max_concurrent/>",
                      "<max_concurrent>many</max_concurrent>", ""):
            merged, _ = self.merge(
                f"<app_config><app><name>usnm_ocr</name>{limit}</app></app_config>"
            )
            self.assertEqual(merged.count("<max_concurrent>3</max_concurrent>"), 1, limit)

    def test_every_entry_of_an_app_is_set(self) -> None:
        entry = "<app><name>usnm_ocr</name><max_concurrent>{}</max_concurrent></app>"
        merged, _ = self.merge(f"<app_config>{entry.format(2)}{entry.format(9)}</app_config>")
        self.assertEqual(merged.count("<max_concurrent>3</max_concurrent>"), 2)

    def test_file_we_do_not_understand_is_refused(self) -> None:
        for text in ("<app_config><app>", "", "<cc_config></cc_config>"):
            with self.assertRaises(MacSetupError):
                self.merge(text)


class TestSetupWithVm(unittest.TestCase):
    """setup_mac() with fake Podman, Run_Podman and boinccmd."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.boinccmd = self.dir / "boinccmd"
        self.project = self.dir / "projects" / "boinc.usnewsmap.com"
        self.config = self.project / "app_config.xml"
        self.project.mkdir(parents=True)
        for path in (self.boinccmd, self.dir / "Run_Podman", self.dir / "podman"):
            path.write_text("", encoding="utf-8")
        (self.dir / "client_state.xml").write_text(ATTACHED, encoding="utf-8")
        self.machines = json.dumps([machine(8)])
        self.calls: list[str] = []
        for patch in (
            mock.patch("subprocess.run", side_effect=self.run_command),
            mock.patch("shutil.which", return_value=str(self.dir / "podman")),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_command(self, cmd: list[str], **_: object) -> mock.Mock:
        out = f"{16 * GIB}\n"
        if cmd[0].endswith("Run_Podman"):
            self.assertEqual(cmd[2:], ["machine", "list", "--format", "json"])
            out = self.machines
        elif cmd[0] == str(self.boinccmd):
            self.calls.append(cmd[1])
            if cmd[1] == "--project_attach":
                # The client makes the project's directory anew.
                self.config.unlink(missing_ok=True)
            if cmd[1] == "--read_cc_config":
                self.assertTrue(self.config.is_file())
        return mock.Mock(returncode=0, stdout=out, stderr="")

    def setup(self, **kwargs: object) -> dict[str, object]:
        return setup_mac(data_dir=self.dir, boinccmd_path=self.boinccmd, **kwargs)

    def test_preview_writes_nothing(self) -> None:
        report = self.setup()["container_task_limits"]
        self.assertEqual((report["vm_memory_gib"], report["tasks_that_fit"]), (8, 4))
        self.assertEqual(report["apps"]["usnm_ocr"]["max_concurrent"], 3)
        self.assertFalse(self.config.exists())
        self.assertEqual(self.calls, [])

    def test_apply_writes_then_reloads_and_a_second_run_changes_nothing(self) -> None:
        before = "<app_config><project_max_concurrent>6</project_max_concurrent></app_config>"
        self.config.write_text(before, encoding="utf-8")
        self.setup(apply=True)
        self.assertEqual(
            self.calls, ["--read_global_prefs_override", "--read_cc_config", "--project"]
        )
        self.assertIn("<max_concurrent>3</max_concurrent>", self.config.read_text())
        backup = self.project / "app_config.xml.usnm-backup"
        self.assertEqual(backup.read_text(), before)
        self.calls.clear()
        self.setup(apply=True)
        self.assertEqual(backup.read_text(), before)
        # Reloaded all the same: the first run's reload may have failed.
        self.assertIn("--read_cc_config", self.calls)

    def test_new_attachment_gets_the_limits_after_it(self) -> None:
        (self.dir / "client_state.xml").unlink()
        self.config.write_text("<app_config/>", encoding="utf-8")
        self.setup(apply=True, account_key="acct_abc")
        self.assertEqual(self.calls[-2:], ["--project_attach", "--read_cc_config"])
        self.assertIn("<max_concurrent>3</max_concurrent>", self.config.read_text())
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o644)

    def test_not_attached_without_a_key_writes_no_limits(self) -> None:
        (self.dir / "client_state.xml").unlink()
        report = self.setup(apply=True)["container_task_limits"]
        self.assertIn("not attached", report["note"])
        self.assertFalse(self.config.exists())

    def test_no_vm_is_said_plainly_and_the_rest_goes_on(self) -> None:
        for out, status in (("[]", "no-vm"), ("", "unreadable")):
            self.machines = out
            report = self.setup(apply=True)["container_task_limits"]
            self.assertEqual(report["status"], status)
            self.assertFalse(self.config.exists())
        self.assertTrue((self.dir / "global_prefs_override.xml").is_file())

    def test_the_default_machine_counts(self) -> None:
        self.machines = json.dumps([machine(24, Default=False), machine(4, Running=False)])
        self.assertEqual(self.setup()["container_task_limits"]["tasks_that_fit"], 2)

    def test_small_vm_is_warned_about(self) -> None:
        self.machines = json.dumps([machine(2)])
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--data-dir", str(self.dir), "--boinccmd", str(self.boinccmd)])
        self.assertEqual(code, 0)
        self.assertIn("at least 4 GiB", err.getvalue())
        limits = json.loads(out.getvalue())["container_task_limits"]
        self.assertEqual(limits["apps"]["usnm_ocr"]["max_concurrent"], 1)

    def test_no_permission_stops_before_any_change(self) -> None:
        with mock.patch("os.access", return_value=False):
            self.assertEqual(self.setup()["mode"], "check-only")
            with self.assertRaisesRegex(MacSetupError, "sudo"):
                self.setup(apply=True)
        self.assertFalse((self.dir / "global_prefs_override.xml").exists())
        self.assertEqual(self.calls, [])

    def test_backup_we_may_not_write_stops_before_any_change(self) -> None:
        self.config.write_text("<app_config/>", encoding="utf-8")
        backup = self.project / "app_config.xml.usnm-backup"
        backup.write_text("old", encoding="utf-8")
        with mock.patch("os.access", side_effect=lambda path, _: Path(path) != backup):
            with self.assertRaisesRegex(MacSetupError, "sudo"):
                self.setup(apply=True)
        self.assertEqual(self.config.read_text(), "<app_config/>")
        self.assertFalse((self.dir / "global_prefs_override.xml").exists())
        self.assertEqual(self.calls, [])

    def test_new_files_get_the_owner_of_the_project_directory(self) -> None:
        """BOINC refuses to start when root owns a file in a project directory."""
        real = os.stat(self.project)
        owned = os.stat_result((*real[:4], 501, 502, *real[6:]))
        stat = Path.stat

        def fake_stat(path: Path, **kwargs: object) -> os.stat_result:
            return owned if path == self.project else stat(path, **kwargs)

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch.object(Path, "stat", fake_stat),
            mock.patch("os.chown") as chown,
        ):
            self.setup(apply=True)
            self.assertEqual(chown.call_args_list, [mock.call(self.config, 501, 502)])
            chown.reset_mock()
            # A config that was already there keeps its owner. Its backup is new.
            self.config.write_text("<app_config/>", encoding="utf-8")
            self.setup(apply=True)
        backup = self.project / "app_config.xml.usnm-backup"
        self.assertEqual(chown.call_args_list, [mock.call(backup, 501, 502)])

    def test_new_file_for_another_owner_needs_root_before_any_change(self) -> None:
        with mock.patch("os.geteuid", return_value=os.stat(self.project).st_uid + 1):
            with self.assertRaisesRegex(MacSetupError, "sudo"):
                self.setup(apply=True)
        self.assertFalse(self.config.exists())
        self.assertFalse((self.dir / "global_prefs_override.xml").exists())
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
