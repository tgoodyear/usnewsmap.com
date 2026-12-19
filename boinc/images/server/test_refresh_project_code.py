import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("refresh_code", Path(__file__).with_name("refresh-project-code.py"))
code = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(code)


class RefreshProjectCode(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.project, self.source, self.templates = [self.root / n for n in ("project", "image", "templates")]
        self.templates.mkdir()
        for rel in ("bin/create_work", "cgi-bin/cgi", "py/Boinc/db_base.py", "html/inc/boinc_db.inc"):
            dest = self.project / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("old " + rel)
            os.chmod(dest, 0o755)
            src = self.source / ("tools/create_work" if rel == "bin/create_work" else "sched/cgi" if rel == "cgi-bin/cgi" else rel)
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text("new " + rel)
        (self.project / "config.xml").write_text("private unchanged config")
        (self.project / "upload").mkdir()
        (self.project / "upload/result").write_text("ongoing work")
        (self.project / "bin/boinc_path_config.py").write_text("project local path")
        self.backup = self.root / "backup"

    def test_copy_migrate_rollback_preserves_state_and_modes(self):
        result = code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual(result["replaced"], 4)
        self.assertEqual((self.project / "bin/create_work").read_text(), "new bin/create_work")
        self.assertEqual((self.project / "bin/create_work").stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.project / "upload/result").read_text(), "ongoing work")
        code.rollback(self.project, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")
        self.assertEqual((self.project / "config.xml").read_text(), "private unchanged config")
        self.assertEqual((self.project / "bin/boinc_path_config.py").read_text(), "project local path")
        manifest = (self.backup / "manifest.json").read_text()
        self.assertNotIn("private unchanged", manifest)
        self.assertNotIn("upload/result", manifest)

    def test_unknown_file_fails_before_any_backup_or_write(self):
        (self.project / "bin/unknown").write_text("unknown")
        with self.assertRaises(ValueError):
            code.apply(self.project, self.source, self.templates, self.backup)
        self.assertFalse(self.backup.exists())

    RETIRED = ("usnm_assess_check", "usnm_assess_compare", "usnm_iris_check", "usnm_qwen_train_check",
               "usnm_surya_check", "usnm_surya_compare")

    def retired_links(self):
        # As an older image left them: links into the image's own directory, where the new
        # image has no such file.
        for name in self.RETIRED:
            (self.project / "bin" / name).symlink_to(self.templates / name)
        (self.templates / "usnm_ocr_check").write_text("live")
        (self.project / "bin/usnm_ocr_check").symlink_to(self.templates / "usnm_ocr_check")

    def test_the_six_retired_links_are_the_named_list(self):
        self.assertEqual(code.RETIRED_LINKS, frozenset(self.RETIRED))

    def test_apply_removes_the_retired_links_and_rollback_restores_them(self):
        self.retired_links()
        result = code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual(result["removed_retired_links"], sorted("bin/" + name for name in self.RETIRED))
        self.assertEqual(result["replaced"], 4)
        for name in self.RETIRED:
            self.assertFalse(os.path.lexists(self.project / "bin" / name), name)
        self.assertTrue((self.project / "bin/usnm_ocr_check").is_symlink())
        # The project is clean for the next refresh, which finds no such link.
        again = code.apply(self.project, self.source, self.templates, self.root / "backup2")
        self.assertEqual((again["removed_retired_links"], again["replaced"]), ([], 0))
        for _ in range(2):
            rolled = code.rollback(self.project, self.backup)
            self.assertEqual((rolled["restored"], rolled["restored_links"]), (4, 6))
            for name in self.RETIRED:
                self.assertEqual(os.readlink(self.project / "bin" / name), str(self.templates / name))
            self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")

    def test_a_retired_name_is_refused_unless_it_is_a_link_into_the_image_directory(self):
        name = self.RETIRED[0]
        elsewhere = self.root / "elsewhere"
        elsewhere.write_text("x")
        cases = {
            "a regular file": lambda p: p.write_text("file"),
            "a link out of the image directory": lambda p: p.symlink_to(elsewhere),
            "a link that leaves the image directory by ..": lambda p: p.symlink_to(self.templates / ".." / "elsewhere"),
        }
        for label, make in cases.items():
            with self.subTest(label):
                path = self.project / "bin" / name
                make(path)
                with self.assertRaises(ValueError):
                    code.apply(self.project, self.source, self.templates, self.backup)
                self.assertFalse(self.backup.exists())
                self.assertTrue(os.path.lexists(path))
                path.unlink()

    def test_an_unknown_link_and_a_retired_name_outside_bin_are_still_refused(self):
        for rel in ("bin/usnm_other_check", "py/usnm_assess_check", "bin/other"):
            with self.subTest(rel):
                path = self.project / rel
                path.symlink_to(self.templates / path.name)
                with self.assertRaisesRegex(ValueError, "unrecognized runtime link"):
                    code.apply(self.project, self.source, self.templates, self.backup)
                self.assertFalse(self.backup.exists())
                path.unlink()

    def test_a_failure_after_a_link_was_removed_puts_it_back(self):
        self.retired_links()
        unlink, calls = os.unlink, []

        def fail_on_third(path, *args, **kwargs):
            calls.append(path)
            if len(calls) == 3:
                raise OSError("busy")
            return unlink(path, *args, **kwargs)

        with patch.object(code.os, "unlink", fail_on_third), self.assertRaises(OSError):
            code.apply(self.project, self.source, self.templates, self.backup)
        for name in self.RETIRED:
            self.assertEqual(os.readlink(self.project / "bin" / name), str(self.templates / name))
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")

    def test_rollback_leaves_something_new_at_a_retired_name_and_reports_it(self):
        self.retired_links()
        code.apply(self.project, self.source, self.templates, self.backup)
        (self.project / "bin" / self.RETIRED[0]).write_text("new")
        with self.assertRaisesRegex(ValueError, "rollback conflict: bin/usnm_assess_check"):
            code.rollback(self.project, self.backup)
        self.assertEqual((self.project / "bin" / self.RETIRED[0]).read_text(), "new")
        self.assertTrue((self.project / "bin" / self.RETIRED[1]).is_symlink())

    def test_rollback_sets_the_owner_again_on_a_link_an_earlier_rollback_left_half_done(self):
        other = 12345 if os.getuid() == 0 else next((g for g in os.getgroups() if g != os.getgid()), None)
        if other is None:
            self.skipTest("no second group to give a link")
        self.retired_links()
        for name in self.RETIRED:
            os.chown(self.project / "bin" / name, -1, other, follow_symlinks=False)
        code.apply(self.project, self.source, self.templates, self.backup)
        with patch.object(code.os, "chown", side_effect=OSError("denied")):
            with self.assertRaisesRegex(ValueError, "rollback link restore failed: bin/usnm_assess_check"):
                code.rollback(self.project, self.backup)
        # The links are there now, with the group of whoever ran the rollback.
        self.assertEqual((self.project / "bin" / self.RETIRED[0]).lstat().st_gid, os.getgid())
        self.assertEqual(code.rollback(self.project, self.backup)["restored_links"], 6)
        for name in self.RETIRED:
            self.assertEqual((self.project / "bin" / name).lstat().st_gid, other)
        # The owner change is on the link, never on what it points at.
        self.assertEqual((self.templates / "usnm_ocr_check").stat().st_gid, os.getgid())

    def test_a_file_that_takes_a_link_name_after_the_check_is_never_deleted_or_changed(self):
        self.retired_links()
        name = self.RETIRED[2]
        path = self.project / "bin" / name
        rows = code.inventory(self.project.resolve(), self.source.resolve(), self.templates.resolve())

        def inventory_then_replace(*args):
            path.unlink()
            path.write_text("another writer")
            return rows

        with patch.object(code, "inventory", inventory_then_replace):
            with self.assertRaisesRegex(ValueError, "changed after inventory"):
                code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual(path.read_text(), "another writer")
        self.assertEqual([p.name for p in (self.project / "bin").iterdir() if p.name.endswith(code.STAGE)], [])
        # The links removed before it are back, and the files too.
        self.assertTrue((self.project / "bin" / self.RETIRED[0]).is_symlink())
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")
        # Rollback: the file is found through its own descriptor, reported, and keeps its mode.
        path.unlink()
        path.symlink_to(self.templates / name)
        code.apply(self.project, self.source, self.templates, self.root / "backup3")
        path.write_text("another writer")
        os.chmod(path, 0o640)
        with patch.object(code.os, "chown") as chown:
            with self.assertRaisesRegex(ValueError, f"rollback conflict: bin/{name}"):
                code.rollback(self.project, self.root / "backup3")
        chown.assert_not_called()
        self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), ("another writer", 0o640))

    def stage_names(self):
        return sorted(p.name for p in (self.project / "bin").iterdir() if p.name.endswith(code.STAGE))

    def test_a_removal_that_fails_after_its_first_step_leaves_no_stage_entry_after_rollback(self):
        self.retired_links()
        unlink = os.unlink

        def fail_once(path, *args, **kwargs):
            if path == self.RETIRED[2] + code.STAGE and not failed:
                failed.append(path)
                raise OSError("busy")
            return unlink(path, *args, **kwargs)

        failed = []
        with patch.object(code.os, "unlink", fail_once), self.assertRaises(OSError):
            code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual((failed, self.stage_names()), ([self.RETIRED[2] + code.STAGE], []))
        for name in self.RETIRED:
            self.assertEqual(os.readlink(self.project / "bin" / name), str(self.templates / name))
        again = code.apply(self.project, self.source, self.templates, self.root / "backup2")
        self.assertEqual((len(again["removed_retired_links"]), again["removed_stage_leftovers"]), (6, []))

    def test_a_stage_entry_that_rollback_cannot_remove_is_reported_and_the_next_apply_recovers(self):
        self.retired_links()
        unlink = os.unlink
        stage = self.RETIRED[2] + code.STAGE

        def never_the_stage(path, *args, **kwargs):
            if path == stage:
                raise OSError("busy")
            return unlink(path, *args, **kwargs)

        with patch.object(code.os, "unlink", never_the_stage):
            with self.assertRaisesRegex(ValueError, f"rollback incomplete, bin/{stage} remains"):
                code.apply(self.project, self.source, self.templates, self.backup)
            # An explicit rollback says the same and does not report success.
            with self.assertRaisesRegex(ValueError, f"rollback incomplete, bin/{stage} remains"):
                code.rollback(self.project, self.backup)
        self.assertEqual(self.stage_names(), [stage])
        self.assertTrue((self.project / "bin" / self.RETIRED[2]).is_symlink())
        # The rollback clears it once the cause is gone.
        self.assertEqual(code.rollback(self.project, self.backup)["restored_links"], 6)
        self.assertEqual(self.stage_names(), [])
        # Without that rollback, the next apply takes the leftover away itself.
        (self.project / "bin" / stage).symlink_to(self.templates / self.RETIRED[2])
        result = code.apply(self.project, self.source, self.templates, self.root / "backup2")
        self.assertEqual(result["removed_stage_leftovers"], ["bin/" + stage])
        self.assertEqual(len(result["removed_retired_links"]), 6)
        self.assertEqual([p.name for p in (self.project / "bin").iterdir() if p.is_symlink()], ["usnm_ocr_check"])
        # Its rollback makes the six links again and not the leftover.
        self.assertEqual(code.rollback(self.project, self.root / "backup2")["restored_links"], 6)
        self.assertEqual(self.stage_names(), [])

    def test_a_stage_name_is_refused_unless_it_is_a_leftover_retired_link(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.write_text("x")
        cases = {
            "a regular file": (self.RETIRED[0] + code.STAGE, lambda p: p.write_text("another writer")),
            "a link out of the image directory": (self.RETIRED[0] + code.STAGE, lambda p: p.symlink_to(elsewhere)),
            "a name that is not retired": ("usnm_other_check" + code.STAGE, lambda p: p.symlink_to(self.templates / "x")),
        }
        for label, (name, make) in cases.items():
            with self.subTest(label):
                path = self.project / "bin" / name
                make(path)
                with self.assertRaises(ValueError):
                    code.apply(self.project, self.source, self.templates, self.backup)
                self.assertFalse(self.backup.exists())
                self.assertTrue(os.path.lexists(path))
                path.unlink()

    def test_a_bin_swapped_for_a_link_is_never_followed_to_remove_or_make_links(self):
        outside = self.root / "outside"
        outside.mkdir()
        self.retired_links()
        rows = code.inventory(self.project.resolve(), self.source.resolve(), self.templates.resolve())

        def swap():
            (self.project / "bin").rename(self.root / "bin-aside")
            (self.project / "bin").symlink_to(outside)

        # Apply: the swap comes after the inventory, and the outside directory has links of
        # the same names and targets.
        for name in self.RETIRED:
            (outside / name).symlink_to(self.templates.resolve() / name)

        def inventory_then_swap(*args):
            swap()
            return rows

        only_links = [row for row in rows if row.get("kind") == "retired-link"]
        with patch.object(code, "inventory", inventory_then_swap), patch.object(code, "changed", lambda rows: []):
            with self.assertRaises(OSError):
                code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual(len(only_links), 6)
        self.assertEqual(sorted(p.name for p in outside.iterdir()), sorted(self.RETIRED))
        # Rollback: the links are gone from the outside directory and must not be made there.
        for name in self.RETIRED:
            (outside / name).unlink()
        with patch.object(code, "changed", lambda rows: []):
            with self.assertRaisesRegex(ValueError, "rollback link restore failed"):
                code.rollback(self.project, self.backup)
        self.assertEqual(list(outside.iterdir()), [])

    def test_rollback_after_an_apply_that_wrote_no_manifest_changes_nothing(self):
        (self.project / "bin/usnm_unknown").symlink_to(self.templates / "usnm_unknown")
        with self.assertRaises(ValueError):
            code.apply(self.project, self.source, self.templates, self.backup)
        before = sorted((str(p), p.read_text()) for p in self.project.rglob("*") if p.is_file())
        for backup in (self.backup, self.root / "partial"):
            # No backup directory at all, then one whose copy step failed before the manifest.
            if backup.name == "partial":
                (backup / "files/bin").mkdir(parents=True)
                (backup / "files/bin/create_work").write_text("old bin/create_work")
            result = code.rollback(self.project, backup)
            self.assertEqual((result["restored"], result["restored_links"]), (0, 0))
            self.assertIn("nothing was changed, nothing to roll back", result["note"])
        self.assertEqual(before, sorted((str(p), p.read_text()) for p in self.project.rglob("*") if p.is_file()))

    def test_runtime_symlink_escape_rejected(self):
        (self.project / "py/escape").symlink_to(self.source)
        with self.assertRaises(ValueError):
            code.apply(self.project, self.source, self.templates, self.backup)

    def test_partial_failure_restores_already_replaced_files(self):
        original = code.replace
        calls = 0
        def fail_once(source, target, mode, *owner):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("fixture SMB busy file")
            return original(source, target, mode, *owner)
        with patch.object(code, "replace", side_effect=fail_once):
            with self.assertRaises(OSError):
                code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")

    def test_rollback_refuses_new_concurrent_code_change(self):
        code.apply(self.project, self.source, self.templates, self.backup)
        (self.project / "bin/create_work").write_text("concurrent deployment")
        with self.assertRaises(ValueError):
            code.rollback(self.project, self.backup)

    def test_rollback_refuses_corrupted_backup(self):
        code.apply(self.project, self.source, self.templates, self.backup)
        (self.backup / "files/bin/create_work").write_text("bad")
        with self.assertRaises(ValueError):
            code.rollback(self.project, self.backup)

    def test_rollback_refuses_manifest_path_escape(self):
        code.apply(self.project, self.source, self.templates, self.backup)
        p = self.backup / "manifest.json"
        m = json.loads(p.read_text())
        m["files"][0]["path"] = "../outside"
        p.write_text(json.dumps(m))
        with self.assertRaises(ValueError):
            code.rollback(self.project, self.backup)

    def test_validator_link_with_parent_traversal_rejected(self):
        outside = self.root / "outside"
        outside.write_text("not a validator")
        (self.project / "bin/usnm_escape").symlink_to(str(self.templates) + "/../outside")
        with self.assertRaises(ValueError):
            code.apply(self.project, self.source, self.templates, self.backup)

    def test_persistent_busy_target_does_not_prevent_restoring_written_files(self):
        original = code.replace
        def busy(source, target, mode, *owner):
            if str(target).endswith("cgi-bin/cgi"):
                raise OSError("fixture persistent SMB busy target")
            return original(source, target, mode, *owner)
        with patch.object(code, "replace", side_effect=busy):
            with self.assertRaises(OSError):
                code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")
        self.assertEqual((self.project / "cgi-bin/cgi").read_text(), "old cgi-bin/cgi")

    def test_later_unwritten_drift_does_not_block_recovery(self):
        original = code.replace
        def drift_later(source, target, mode, *owner):
            result = original(source, target, mode, *owner)
            if str(target).endswith("bin/create_work") and str(source).startswith(str(self.source)):
                (self.project / "cgi-bin/cgi").write_text("concurrent owner code")
            return result
        with patch.object(code, "replace", side_effect=drift_later):
            with self.assertRaises(ValueError):
                code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")
        self.assertEqual((self.project / "cgi-bin/cgi").read_text(), "concurrent owner code")

    def test_rollback_recovers_nonconflicting_files_before_reporting_drift(self):
        code.apply(self.project, self.source, self.templates, self.backup)
        (self.project / "cgi-bin/cgi").write_text("concurrent owner code")
        with self.assertRaisesRegex(ValueError, "rollback conflict"):
            code.rollback(self.project, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")
        self.assertEqual((self.project / "cgi-bin/cgi").read_text(), "concurrent owner code")

    def test_missing_target_does_not_block_other_recovery(self):
        code.apply(self.project, self.source, self.templates, self.backup)
        (self.project / "cgi-bin/cgi").unlink()
        with self.assertRaisesRegex(ValueError, "validation read failed"):
            code.rollback(self.project, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")
        self.assertFalse((self.project / "cgi-bin/cgi").exists())

    def test_missing_backup_does_not_block_other_recovery(self):
        code.apply(self.project, self.source, self.templates, self.backup)
        (self.backup / "files/cgi-bin/cgi").unlink()
        with self.assertRaisesRegex(ValueError, "validation read failed"):
            code.rollback(self.project, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")

    def test_replacement_rechecks_drift_after_staging(self):
        target = self.project / "bin/create_work"
        expected = code.digest(target)
        original = code.os.fchmod
        def change_after_stage(path, mode):
            original(path, mode)
            target.write_text("concurrent edit after validation")
        with patch.object(code.os, "fchmod", side_effect=change_after_stage):
            with self.assertRaisesRegex(ValueError, "target drift"):
                code.replace(self.source / "tools/create_work", target, 0o755, expected=expected)
        self.assertEqual(target.read_text(), "concurrent edit after validation")
        self.assertFalse(target.with_name(target.name + ".usnm-tls-stage").exists())

    def test_drift_during_earlier_restoration_is_preserved_and_reported(self):
        code.apply(self.project, self.source, self.templates, self.backup)
        original = code.replace
        def edit_pending(source, target, mode, *owner):
            result = original(source, target, mode, *owner)
            if str(target).endswith("py/Boinc/db_base.py"):
                (self.project / "bin/create_work").write_text("edit during rollback")
            return result
        with patch.object(code, "replace", side_effect=edit_pending):
            with self.assertRaisesRegex(ValueError, "rollback replacement failed"):
                code.rollback(self.project, self.backup)
        self.assertEqual((self.project / "bin/create_work").read_text(), "edit during rollback")
        self.assertEqual((self.project / "cgi-bin/cgi").read_text(), "old cgi-bin/cgi")

    def test_parent_link_drift_never_writes_external_cgi(self):
        original = code.replace
        outside = self.root / "external-cgi"
        outside.mkdir()
        external = outside / "cgi"
        external.write_text("old cgi-bin/cgi")
        def swap_parent(source, target, mode, *owner):
            result = original(source, target, mode, *owner)
            if str(target).endswith("bin/create_work") and str(source).startswith(str(self.source)):
                (self.project / "cgi-bin").rename(self.project / "cgi-bin-original")
                (self.project / "cgi-bin").symlink_to(outside)
            return result
        with patch.object(code, "replace", side_effect=swap_parent):
            with self.assertRaises(OSError):
                code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual(external.read_text(), "old cgi-bin/cgi")
        self.assertEqual((self.project / "bin/create_work").read_text(), "old bin/create_work")

    def test_setgid_mode_is_restored_after_ownership(self):
        target = self.project / "bin/create_work"
        os.chmod(target, 0o2755)
        code.apply(self.project, self.source, self.templates, self.backup)
        self.assertEqual(target.stat().st_mode & 0o7777, 0o2755)
        code.rollback(self.project, self.backup)
        self.assertEqual(target.stat().st_mode & 0o7777, 0o2755)
