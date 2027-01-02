"""Tests for the pilot timer step (#1998): the commands are faked, nothing is staged."""
import datetime
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "ocr-feed")]
spec = importlib.util.spec_from_file_location("xiaomi_pilot", HERE / "xiaomi_pilot.py")
xp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(xp)

T0 = datetime.datetime(2026, 11, 20, 12, 0, tzinfo=datetime.timezone.utc)


def hours(h):
    return T0 + datetime.timedelta(hours=h)


class Fake:
    """Records the commands and answers page-collect with `summary`."""

    def __init__(self, summary):
        self.summary = summary
        self.cmds = []

    def __call__(self, cmd):
        self.cmds.append(cmd)
        if "submit" in cmd and "--max-units" in cmd:
            return json.dumps({"submitted": 1, "uncertain": 0})
        return json.dumps(self.summary) if "page-collect" in cmd else ""


class Pilot(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.pilot = d / "pilot"
        self.pilot.mkdir()
        (self.pilot / "pilot.csv").write_text("doc_id\n")
        (self.pilot / "campaign.json").write_text("{}")
        for i in range(4):
            (self.pilot / f"members-{i:03d}.json").write_text("[]")
        (self.pilot / "strata.json").write_text("{}")
        self.state = d / "state.json"
        self.a = xp.parser().parse_args([
            "--state", str(self.state), "--pilot-dir", str(self.pilot), "--root", str(d / "root"),
            "--quality-root", str(d / "q"), "--project", str(d / "p"), "--spool", str(d / "s"),
            "--crop-states", str(d / "c"), "--held", str(d / "held"), "--engine-image", "sha256:a",
            "--engine-llama", "b", "--engine-weights", "c", "--chunk-pages", "500",
            "--max-in-flight", "1000", "--total", "2000"])

    def saved(self):
        return json.loads(self.state.read_text())

    def staged(self, chunk, count, marker=None, pages=4):
        """`count` units of `pages` pages staged for a chunk, each with `marker` from qwen submit."""
        members = self.pilot / f"members-{chunk:03d}.json"
        docs = json.loads(members.read_text())
        for n in range(len(docs), len(docs) + count * pages, pages):
            bundle = [f"c{chunk}-p{i}" for i in range(n, n + pages)]
            docs += bundle
            unit = Path(self.a.root) / "units" / bundle[0]
            unit.mkdir(parents=True)
            job = {"doc_id": bundle[0], "page_mode": {}}
            if pages > 1:
                job["pages"] = [{"doc_id": doc} for doc in bundle]
            (unit / "qwen.json").write_text(json.dumps(job))
            if marker:
                (unit / marker).write_text("x")
        members.write_text(json.dumps(docs))

    def test_the_first_run_stages_and_submits_a_chunk_with_the_page_rule_target(self):
        fake = Fake({"pages": 0})
        rec = xp.step(self.a, T0, fake)
        self.assertEqual(rec["action"], "submitted members-000.json")
        stage, submit = fake.cmds[1], fake.cmds[2]
        self.assertIn("--page-mode", stage)
        self.assertEqual(submit[submit.index("--target") + 1], "native-xiaomi-page")
        self.assertEqual(self.saved()["next_chunk"], 1)

    def test_runs_are_paced_by_the_pages_in_flight(self):
        fake = Fake({"pages": 600, "pages_pending": 600})
        xp.step(self.a, T0, fake)  # 600 + 500 > 1000: wait
        self.assertEqual(len(fake.cmds), 1)
        fake = Fake({"pages": 600, "pages_pending": 400, "held": 200})
        self.assertEqual(xp.step(self.a, hours(1), fake)["action"], "submitted members-000.json")

    def test_all_settled_when_every_chunk_is_staged_and_nothing_waits(self):
        self.a.total = 100000
        self.state.write_text(json.dumps({"started_at": T0.isoformat(), "next_chunk": 4}))
        rec = xp.step(self.a, T0, Fake({"pages": 1800, "pages_pending": 0, "held": 1800}))
        self.assertEqual(rec["stopped"], "all-settled")
        self.assertEqual(self.saved()["stopped"]["reason"], "all-settled")

    def test_too_many_invalid_stops_it_only_once_enough_have_returned(self):
        st = {"started_at": T0.isoformat()}
        # Four-page units: 150 units are 600 pages, and still under the 200-unit threshold.
        few = {"pages": 600, "pages_pending": 0, "units": 150, "pending": 0, "units_invalid": 100}
        self.assertIsNone(xp.decide(few, st, 10000, T0))
        many = {"pages": 900, "pages_pending": 0, "units": 250, "pending": 0, "units_invalid": 51}
        self.assertEqual(xp.decide(many, st, 10000, T0), "invalid-share")
        # Exactly 20% of the returned units is not over it.
        edge = {"pages": 900, "pages_pending": 0, "units": 250, "pending": 0, "units_invalid": 50}
        self.assertIsNone(xp.decide(edge, st, 10000, T0))

    def test_no_return_for_48_hours_stops_it_and_a_return_resets_the_clock(self):
        s = {"pages": 500, "pages_pending": 500}
        state = {"started_at": T0.isoformat(), "last_returned": 0}
        self.assertIsNone(xp.decide(s, state, 10000, hours(47)))
        self.assertEqual(xp.decide(s, state, 10000, hours(49)), "no-return")
        state = {"started_at": T0.isoformat(), "last_return_at": hours(40).isoformat(), "last_returned": 5}
        s = {"pages": 505, "pages_pending": 500}
        self.assertIsNone(xp.decide(s, state, 10000, hours(60)))

    def test_a_stopped_pilot_collects_but_submits_nothing_and_keeps_its_reason(self):
        self.state.write_text(json.dumps({"started_at": T0.isoformat(), "next_chunk": 1,
                                          "stopped": {"reason": "no-return", "at": T0.isoformat()}}))
        fake = Fake({"pages": 10, "pages_pending": 0})
        rec = xp.step(self.a, hours(5), fake)
        self.assertEqual((rec["action"], rec["stopped"]), ("stopped", "no-return"))
        self.assertEqual(len(fake.cmds), 1)
        self.assertEqual(self.saved()["stopped"]["reason"], "no-return")

    def test_the_draw_is_made_once_and_only_with_a_dsn(self):
        # A draw cut short (pilot.csv, no campaign.json) is made again.
        (self.pilot / "campaign.json").unlink()
        with self.assertRaises(SystemExit):
            xp.step(self.a, T0, Fake({"pages": 0}))
        self.a.dsn_file = "/dsn"
        fake = Fake({"pages": 0})
        xp.step(self.a, T0, fake)
        self.assertTrue(fake.cmds[0][1].endswith("pilot_select.py"))
        self.assertEqual(fake.cmds[0][fake.cmds[0].index("--chunk") + 1], "500")

    def test_a_chunk_staged_but_not_submitted_resumes_without_reserving_again(self):
        class Flaky(Fake):
            def __call__(self, cmd):
                if "submit" in cmd and "--max-units" in cmd and not getattr(self, "ok", False):
                    self.cmds.append(cmd)
                    raise SystemExit("submit failed")
                return super().__call__(cmd)

        fake = Flaky({"pages": 0})
        with self.assertRaises(SystemExit):
            xp.step(self.a, T0, fake)
        self.assertEqual(self.saved()["active_chunk"], "members-000.json")
        self.assertEqual(self.saved()["next_chunk"], 0)
        # The staged chunk now counts in flight, and 600 + 500 would not fit: it still resumes.
        fake = Fake({"pages": 600, "pages_pending": 600})
        rec = xp.step(self.a, hours(1), fake)
        self.assertEqual(rec["action"], "submitted members-000.json")
        self.assertNotIn("active_chunk", self.saved())
        self.assertEqual(self.saved()["next_chunk"], 1)

    def test_a_chunk_refused_while_the_classes_are_closed_goes_out_with_before_opening(self):
        class Closed(Fake):
            def __call__(self, cmd):
                if "submit" in cmd and "--before-opening" not in cmd:
                    self.cmds.append(cmd)
                    raise SystemExit("no open plan class")
                return super().__call__(cmd)

        with self.assertRaises(SystemExit):
            xp.step(self.a, T0, Closed({"pages": 0}))
        self.assertFalse(xp.parser().get_default("before_opening"))
        self.a.before_opening = True
        fake = Closed({"pages": 500, "pages_pending": 500})
        self.assertEqual(xp.step(self.a, hours(1), fake)["action"], "submitted members-000.json")
        self.assertEqual([c[2] for c in fake.cmds if "--before-opening" in c], ["submit"])

    def test_a_refused_chunk_is_not_a_stall_and_the_clock_starts_when_it_goes_out(self):
        class Closed(Fake):
            def __call__(self, cmd):
                if "submit" in cmd and "--before-opening" not in cmd:
                    raise SystemExit("no open plan class")
                return super().__call__(cmd)

        staged = {"pages": 500, "pages_pending": 500}
        with self.assertRaises(SystemExit):
            xp.step(self.a, T0, Closed({"pages": 0}))
        self.staged(0, 125)
        with self.assertRaises(SystemExit):  # Still refused after 50 hours: nothing was out.
            xp.step(self.a, hours(50), Closed(staged))
        self.assertNotIn("stopped", self.saved())
        self.a.before_opening = True
        self.assertEqual(xp.step(self.a, hours(60), Closed(staged))["action"], "submitted members-000.json")
        self.a.max_in_flight = 500  # No second chunk, so only the first one's clock runs.
        self.assertIsNone(xp.step(self.a, hours(107), Fake(staged))["stopped"])
        self.assertEqual(xp.step(self.a, hours(109), Fake(staged))["stopped"], "no-return")

    def test_pages_already_out_still_stall_beside_a_refused_chunk(self):
        self.state.write_text(json.dumps({"started_at": T0.isoformat(), "next_chunk": 1,
                                          "active_chunk": "members-001.json"}))
        self.staged(0, 125, "submitted")
        self.staged(1, 125)
        rec = xp.step(self.a, hours(49), Fake({"pages": 1000, "pages_pending": 1000}))
        self.assertEqual(rec["stopped"], "no-return")

    def test_only_the_pages_really_staged_and_not_sent_are_left_out_of_the_stall(self):
        # (what is on disk for the refused chunk, pending pages, the stop reason after 49 hours).
        # 400 older pages are out in each but the last two.
        for name, units, pending, reason in (
                ("the chunk was marked and never staged", [], 400, "no-return"),
                ("staging wrote a part of it", [(25, None, 4)], 500, "no-return"),
                ("a unit of one page", [(3, None, 1)], 403, "no-return"),
                ("a part of it was sent", [(100, None, 4), (25, "submitted", 4)], 500, "no-return"),
                ("a part of it may have been sent", [(100, None, 4), (25, "submitting", 4)], 500, "no-return"),
                ("nothing is out", [(25, None, 4)], 100, None)):
            with self.subTest(name):
                self.setUp()
                self.state.write_text(json.dumps({"started_at": T0.isoformat(), "next_chunk": 1,
                                                  "active_chunk": "members-001.json"}))
                for count, marker, pages in units:
                    self.staged(1, count, marker, pages)
                rec = xp.step(self.a, hours(49), Fake({"pages": pending, "pages_pending": pending}))
                self.assertEqual(rec["stopped"], reason)

    def test_a_return_counts_once_while_every_submit_is_refused(self):
        class Refused(Fake):
            def __call__(self, cmd):
                if "submit" in cmd and "--max-units" in cmd:
                    raise SystemExit("no open plan class")
                return super().__call__(cmd)

        self.state.write_text(json.dumps({"started_at": T0.isoformat(), "next_chunk": 1,
                                          "active_chunk": "members-001.json"}))
        self.staged(1, 1)
        fake = Refused({"pages": 24, "pages_pending": 14})
        for hour in (1, 2, 48):
            with self.assertRaises(SystemExit):
                xp.step(self.a, hours(hour), fake)
            self.assertEqual(self.saved()["last_return_at"], hours(1).isoformat())
        self.assertEqual(xp.step(self.a, hours(50), fake)["stopped"], "no-return")

    def test_the_clock_starts_when_a_failed_submit_sent_a_part(self):
        self.state.write_text(json.dumps({"started_at": T0.isoformat(), "next_chunk": 1,
                                          "active_chunk": "members-001.json"}))
        self.staged(1, 2)
        test = self

        class Partly(Fake):
            def __call__(self, cmd):
                if "submit" in cmd and "--max-units" in cmd:
                    if not getattr(self, "sent", False):
                        self.sent = True
                        test.staged(1, 1, "submitted")
                    raise SystemExit("submit failed")
                return super().__call__(cmd)

        fake = Partly({"pages": 8, "pages_pending": 8})
        for hour in (60, 61, 107):  # Nothing new goes out after the first, so the clock isn't set again.
            with self.assertRaises(SystemExit):
                xp.step(self.a, hours(hour), fake)
            self.assertEqual(self.saved()["last_submitted_at"], hours(60).isoformat())
            fake.summary = {"pages": 12, "pages_pending": 12}
        self.assertEqual(xp.step(self.a, hours(109), fake)["stopped"], "no-return")

    def test_a_submit_that_sends_nothing_new_leaves_the_clock_alone(self):
        # (the submit's summary, what it marked, whether the clock is set).
        for summary, marker, started in (
                ({"submitted": 0, "uncertain": 0}, None, False),
                ({"submitted": 0, "uncertain": 1}, None, False),
                ({"submitted": 0, "uncertain": 1}, "submitting", True),
                ({"submitted": 1, "uncertain": 0}, "submitted", True)):
            with self.subTest(summary=summary, marker=marker):
                self.setUp()
                old = hours(1).isoformat()
                self.state.write_text(json.dumps({"started_at": T0.isoformat(), "next_chunk": 1,
                                                  "active_chunk": "members-001.json",
                                                  "last_submitted_at": old}))
                self.staged(1, 1, "submitted")
                test = self

                class Retry(Fake):
                    def __call__(self, cmd):
                        if "submit" in cmd and "--max-units" in cmd:
                            if marker:
                                test.staged(1, 1, marker)
                            return json.dumps(summary)
                        return super().__call__(cmd)

                xp.step(self.a, hours(20), Retry({"pages": 4, "pages_pending": 4}))
                self.assertEqual(self.saved()["last_submitted_at"], hours(20).isoformat() if started else old)

    def test_a_chunk_with_units_lacking_a_receipt_is_not_advanced_or_replayed(self):
        class Uncertain(Fake):
            def __call__(self, cmd):
                if "submit" in cmd:
                    self.cmds.append(cmd)
                    return json.dumps({"submitted": 3, "uncertain": 2})
                return super().__call__(cmd)

        rec = xp.step(self.a, T0, Uncertain({"pages": 0}))
        self.assertEqual(rec["action"], "unresolved members-000.json")
        st = self.saved()
        self.assertEqual((st["next_chunk"], st["active_chunk"]), (0, "members-000.json"))
        self.assertEqual(st["unresolved"]["uncertain"], 2)
        # The next run collects and reports, and runs neither stage nor submit.
        fake = Fake({"pages": 10, "pages_pending": 10})
        rec = xp.step(self.a, hours(1), fake)
        self.assertEqual(rec["action"], "unresolved members-000.json")
        self.assertEqual(len(fake.cmds), 1)
        # No summary line at all counts as unresolved too.
        self.assertEqual(xp.submit_summary("models staged\n"), {"uncertain": -1})
        self.assertEqual(xp.submit_summary('{"submitted": 1, "uncertain": 0}\n')["uncertain"], 0)

    def test_main_writes_one_log_line_a_run(self):
        log = Path(self.tmp.name) / "log"
        orig = xp.run_cmd
        xp.run_cmd = Fake({"pages": 0})
        xp.step.__defaults__ = (None, xp.run_cmd)
        try:
            xp.main(["--state", str(self.state), "--pilot-dir", str(self.pilot), "--root", "r",
                     "--quality-root", "q", "--project", "p", "--spool", "s", "--crop-states", "c",
                     "--held", "h", "--engine-image", "i", "--engine-llama", "l", "--engine-weights", "w",
                     "--log", str(log)])
        finally:
            xp.run_cmd = orig
            xp.step.__defaults__ = (None, orig)
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["chunk"], 1)


if __name__ == "__main__":
    unittest.main()
