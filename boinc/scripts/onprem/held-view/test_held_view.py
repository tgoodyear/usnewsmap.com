"""python3 -m unittest -v boinc/scripts/onprem/held-view/test_held_view.py"""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hv = load("held_view", HERE / "held_view.py")
SHA = "a" * 64


def part(ids):
    return json.dumps({"schema_version": 1, "pages": {doc: [SHA] for doc in ids}},
                      sort_keys=True, separators=(",", ":")) + "\n"


class HeldView(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        self.source, self.view, self.locks = root / "source", root / "view", root / "run"
        self.source.mkdir()
        self.locks.mkdir()
        self.clock = 1_800_000_000

    def put(self, name, ids, age=None):
        """Write a source part; each call is one second newer than the last unless `age` is given."""
        path = self.source / name
        path.write_text(part(ids))
        self.clock += 1
        when = self.clock if age is None else age
        os.utime(path, (when, when))
        return path

    def run_view(self, wait=0.0):
        return hv.run(self.source, self.view, self.locks, wait)

    def status(self):
        """The script's exit status for one run, its JSON line kept off the test output."""
        with contextlib.redirect_stdout(io.StringIO()):
            return hv.main(["--source", str(self.source), "--view", str(self.view),
                            "--lock-dir", str(self.locks), "--plan-wait-secs", "0"])

    def pages(self, stem):
        return json.loads((self.view / f"{stem}.json").read_text())["pages"]

    def hold(self, name, mode=fcntl.LOCK_EX):
        handle = open(self.locks / name, "w")
        self.addCleanup(handle.close)
        fcntl.flock(handle, mode | fcntl.LOCK_NB)
        return handle

    def test_one_file_per_plan_holds_the_union_of_its_parts(self):
        self.put("main.0000.json", ["a", "b"])
        self.put("main.0001.json", ["c"])
        self.put("other.0000.json", ["z"])
        result = self.run_view()
        self.assertEqual(result["published"], ["main", "other"])
        self.assertEqual(result["refused"], {})
        self.assertEqual(sorted(self.pages("main")), ["a", "b", "c"])
        self.assertEqual(sorted(path.name for path in self.view.iterdir()), ["main.json", "other.json"])
        body = json.loads((self.view / "main.json").read_text())
        self.assertEqual(set(body), {"schema_version", "pages"})  # the reader denies unknown fields

    def test_an_unchanged_list_is_not_written_again(self):
        self.put("main.0000.json", ["a"])
        self.run_view()
        before = (self.view / "main.json").stat().st_ino
        result = self.run_view()
        self.assertEqual((result["published"], result["unchanged"]), ([], ["main"]))
        self.assertEqual((self.view / "main.json").stat().st_ino, before)

    def test_a_new_part_beside_an_old_one_is_refused_and_the_last_view_stays(self):
        self.put("main.0000.json", ["a", "c"])
        self.put("main.0001.json", ["d", "e"])
        self.run_view()
        # A write of the list [a, b, c, d, e] that stopped after its first part: c went to the
        # second part, which is still the old one.
        self.put("main.0000.json", ["a", "b"])
        result = self.run_view()
        self.assertIn("older than the part before it", result["refused"]["main"])
        self.assertEqual(sorted(self.pages("main")), ["a", "c", "d", "e"])
        with contextlib.redirect_stdout(io.StringIO()):
            status = hv.main(["--source", str(self.source), "--view", str(self.view),
                              "--lock-dir", str(self.locks), "--plan-wait-secs", "0"])
        self.assertEqual(status, 1)

    def test_parts_out_of_id_order_are_refused(self):
        self.put("main.0000.json", ["a", "m"])
        self.put("main.0001.json", ["m", "z"])
        self.assertIn("does not sort after", self.run_view()["refused"]["main"])
        self.assertFalse((self.view / "main.json").exists())

    def test_a_missing_part_number_is_refused(self):
        self.put("main.0000.json", ["a"])
        self.put("main.0002.json", ["c"])
        self.assertEqual(self.run_view()["refused"], {"main": "part 0001 is missing"})

    def test_an_invalid_part_is_refused_and_other_plans_still_publish(self):
        self.put("main.0000.json", ["a"])
        (self.source / "bad.0000.json").write_text('{"schema_version": 1, "pages": {"a": ["nope"]}}')
        (self.source / "worse.0000.json").write_text('{"schema_version": 1, "pages": {}, "more": 1}')
        result = self.run_view()
        self.assertEqual(result["published"], ["main"])
        self.assertEqual(sorted(result["refused"]), ["bad", "worse"])

    def test_a_plan_whose_list_went_is_removed_from_the_view(self):
        self.put("main.0000.json", ["a"])
        gone = self.put("gone.0000.json", ["b"])
        self.run_view()
        gone.unlink()
        result = self.run_view()
        self.assertEqual(result["removed"], ["gone"])
        self.assertEqual([path.name for path in self.view.iterdir()], ["main.json"])

    def test_part_files_of_the_earlier_copy_are_counted_and_never_removed(self):
        # A seed run may have listed them before the plan's one file existed (the reader skips
        # a listed name that has gone), so only an operator removes them, with the seeder stopped.
        self.view.mkdir()
        (self.view / "main.0000.json").write_text(part(["old"]))
        (self.view / "gone.0000.json").write_text(part(["old"]))
        self.put("main.0000.json", ["a"])
        for _ in range(2):
            result = self.run_view()
            self.assertEqual(result["legacy"], 2)
            self.assertEqual(sorted(path.name for path in self.view.iterdir()),
                             ["gone.0000.json", "main.0000.json", "main.json"])
        self.assertEqual((self.view / "main.0000.json").read_text(), part(["old"]))
        self.assertEqual(self.status(), 1)
        (self.view / "main.0000.json").unlink()
        (self.view / "gone.0000.json").unlink()
        self.assertEqual(self.status(), 0)

    def test_a_plan_whose_lock_is_held_is_skipped_and_keeps_its_view(self):
        self.put("main.0000.json", ["a"])
        self.put("other.0000.json", ["z"])
        self.run_view()
        self.put("main.0000.json", ["a", "b"])
        self.put("other.0000.json", ["y", "z"])
        self.hold(hv.PLAN_LOCK.format(plan="main"))
        result = self.run_view()
        self.assertEqual((result["busy"], result["published"], result["refused"]), (["main"], ["other"], {}))
        self.assertEqual(sorted(self.pages("main")), ["a"])
        self.assertEqual(sorted(self.pages("other")), ["y", "z"])

    def test_an_unscoped_step_or_a_waiting_one_makes_every_plan_busy(self):
        self.put("main.0000.json", ["a"])
        for name in (hv.HANDOFF_LOCK, hv.GATE):
            with self.subTest(lock=name):
                handle = self.hold(name)
                self.assertEqual(self.run_view()["busy"], ["main"])
                handle.close()
        self.assertEqual(self.run_view()["published"], ["main"])

    def test_another_plans_scoped_step_does_not_block(self):
        self.put("main.0000.json", ["a"])
        self.hold(hv.HANDOFF_LOCK, fcntl.LOCK_SH)
        self.hold(hv.PLAN_LOCK.format(plan="other"))
        self.assertEqual(self.run_view()["published"], ["main"])

    def test_the_locks_and_holder_notes_are_gone_after_a_run(self):
        self.put("main.0000.json", ["a"])
        self.put("bad.0000.json", ["a"])
        (self.source / "bad.0000.json").write_text("{")
        self.run_view()
        for name in (hv.GATE, hv.HANDOFF_LOCK, hv.PLAN_LOCK.format(plan="main"), hv.PLAN_LOCK.format(plan="bad")):
            self.hold(name).close()
        self.assertEqual([path.name for path in self.locks.iterdir() if "holder" in path.name], [])

    def test_the_read_is_under_the_writers_locks_with_holder_notes(self):
        self.put("main.0000.json", ["a"])
        seen = {}
        real = hv.snapshot

        def watched(source, stem):
            for name, mode in ((hv.HANDOFF_LOCK, fcntl.LOCK_EX), (hv.PLAN_LOCK.format(plan="main"), fcntl.LOCK_SH)):
                with open(self.locks / name, "w") as handle:
                    try:
                        fcntl.flock(handle, mode | fcntl.LOCK_NB)
                        seen[name] = "free"
                    except BlockingIOError:
                        seen[name] = "held"
            with open(self.locks / hv.GATE, "w") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the gate is already free again
            seen["notes"] = sorted(path.name for path in self.locks.iterdir() if "holder" in path.name)
            seen["step"] = json.loads((self.locks / (hv.PLAN_LOCK.format(plan="main") + ".holder")).read_text())["step"]
            return real(source, stem)

        hv.snapshot = watched
        self.addCleanup(setattr, hv, "snapshot", real)
        self.run_view()
        plan_lock = hv.PLAN_LOCK.format(plan="main")
        self.assertEqual((seen[hv.HANDOFF_LOCK], seen[plan_lock]), ("held", "held"))
        self.assertEqual(seen["notes"], [f"{hv.HANDOFF_LOCK}.holder.{os.getpid()}", f"{plan_lock}.holder"])
        self.assertEqual(seen["step"], hv.STEP)

    def test_a_plan_that_starts_with_a_hyphen_uses_its_own_lock_name(self):
        self.put("p_-q.0000.json", ["a"])
        self.hold(hv.PLAN_LOCK.format(plan="-q"))
        self.assertEqual(self.run_view()["busy"], ["-q"])

    def test_a_plan_skipped_before_its_first_file_is_missing_and_fails_the_run(self):
        # Its legacy part files are all the view holds of it: the operator must not remove them yet.
        self.put("main.0000.json", ["a"])
        self.put("native-feed-9.0000.json", ["n"])
        held = self.hold("usnm-boinc-handoff.plan-native-feed-9.lock")
        result = self.run_view()
        self.assertEqual((result["busy"], result["missing"]), (["native-feed-9"], ["native-feed-9"]))
        self.assertEqual(self.status(), 1)
        held.close()
        self.assertEqual(self.run_view()["missing"], [])
        self.assertEqual(self.status(), 0)
        # Busy again with its file in place: skipped, not missing, and the run passes.
        self.hold("usnm-boinc-handoff.plan-native-feed-9.lock")
        result = self.run_view()
        self.assertEqual((result["busy"], result["missing"]), (["native-feed-9"], []))
        self.assertEqual(self.status(), 0)

    def test_a_link_planted_at_a_view_name_is_replaced_and_never_written_through(self):
        self.view.mkdir()
        for name in (".main.tmp", "main.json"):
            victim = self.source.parent / f"victim-{name}"
            victim.write_text("keep")
            os.chmod(victim, 0o600)
            (self.view / name).symlink_to(victim)
        self.put("main.0000.json", ["a"])
        self.assertEqual(self.run_view()["published"], ["main"])
        for name in (".main.tmp", "main.json"):
            victim = self.source.parent / f"victim-{name}"
            self.assertEqual((victim.read_text(), victim.stat().st_mode & 0o777), ("keep", 0o600))
        self.assertFalse((self.view / "main.json").is_symlink())
        self.assertFalse((self.view / ".main.tmp").exists())
        self.assertEqual(((self.view / "main.json").stat().st_mode & 0o777, sorted(self.pages("main"))),
                         (0o644, ["a"]))

    def test_a_name_this_does_not_know_is_counted_and_fails_the_run(self):
        self.put("main.0000.json", ["a"])
        (self.source / "notes.json").write_text("{}")
        (self.source / ".main.tmp").write_text("{}")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = hv.main(["--source", str(self.source), "--view", str(self.view), "--lock-dir", str(self.locks)])
        self.assertEqual((status, json.loads(out.getvalue())["unknown"]), (1, 1))
        self.assertEqual(sorted(self.pages("main")), ["a"])

    def test_the_names_and_rules_match_the_writers(self):
        lock = load("handoff_lock", SCRIPTS / "handoff_lock.py")
        write = load("handoff_write", SCRIPTS / "handoff_write.py")
        self.assertEqual((hv.HANDOFF_LOCK, hv.GATE, hv.HOLDER_SUFFIX), (lock.HANDOFF_LOCK, lock.GATE, lock.HOLDER_SUFFIX))
        self.assertEqual((hv.PLAN.pattern, hv.SEGMENT.pattern, hv.DIGEST.pattern, hv.MAX_BYTES),
                         (write.PLAN.pattern, write.SEGMENT.pattern, write.DIGEST.pattern, write.MAX_BYTES))
        for plan in ("main", "-q", "9"):
            self.assertEqual(hv.stem_of(plan), write.stem(plan))
            self.assertEqual(hv.plan_of(hv.stem_of(plan)), plan)
        runner = (SCRIPTS / "onprem-step.sh").read_text()
        self.assertIn("usnm-boinc-handoff.plan-", runner)
        # A view file passes the writer's own check of a part.
        self.put("main.0000.json", ["a"])
        self.run_view()
        write.validate_part((self.view / "main.json").read_text())


if __name__ == "__main__":
    unittest.main()
