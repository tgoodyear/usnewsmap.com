import contextlib
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import subprocess
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("throughput_collect", Path(__file__).with_name("throughput-collect.py"))
collector = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collector)

# 2026-11-01 12:30 UTC.
NOW = 1793536200
HOUR = 3600
# The last complete hour: 11:00.
THIS_HOUR = NOW // HOUR * HOUR - HOUR
QUALITY = "usnm-quality-ship.service"
QWEN = "usnm-qwen-ship.service"


def window(hours=3):
    return collector.Window(NOW, hours)


def tick(at, plan="p", selected=10, published=2, seconds=30.0, total=None, **extra):
    return json.dumps({"event": "boinc_batch_tick", "at": at, "plan": plan, "selected": selected,
                       "newly_published": published, **({} if total is None else {"published": total}), "high_watermark": 300, "max_global_pending": 2000,
                       "timings": {"tick_seconds": seconds}, **extra})


def collected(at, plan, pages, total=None, previous=None):
    return json.dumps({"event": "boinc_batch_collected", "at": at, "plan": plan, "pages": pages,
                       **({} if total is None else {"published": total}),
                       **({} if previous is None else {"previous": previous})})


def sync_line(message, **fields):
    return json.dumps({"timestamp": "2026-11-01T11:17:34.239078Z", "level": "INFO",
                       "fields": {"message": message, **fields}, "target": "usnm_ocr_local::sync"})


class FailureTests(unittest.TestCase):
    def test_the_journal_gets_the_error_and_not_the_trace(self):
        stderr = "PHP Fatal error:  too slow\nStack trace:\n#0 connect('secret')\n"
        failed = subprocess.CalledProcessError(255, ["podman", "exec"], stderr=stderr)
        self.assertEqual(collector.failure(failed), "podman ended with status 255: PHP Fatal error:  too slow")
        failed = subprocess.CalledProcessError(1, ["podman"])
        self.assertEqual(collector.failure(failed), "podman ended with status 1: no message")

    def test_a_time_out_is_one_line_too(self):
        late = subprocess.TimeoutExpired(["podman", "exec"], 100, stderr=b"warning\nmore\n")
        self.assertEqual(collector.failure(late), "podman ran past 100 s: warning")
        self.assertEqual(collector.failure(subprocess.TimeoutExpired(["podman"], 100)),
                         "podman ran past 100 s: no message")


class BatchTests(unittest.TestCase):
    def test_committed_imports_and_outcomes(self):
        w = window()
        at = THIS_HOUR + 1000
        collector.collect_batch(w, [
            (at, "", sync_line("import written", run="r-0000", imported=40, sources=80, titles=3)),
            (at + 1, "", sync_line("import written", run="r-0001", imported=31, sources=62, titles=2)),
            (at + 2, "", sync_line("part quarantined", part="p1", reason="invalid")),
            (at + 2, "", sync_line("part quarantined", part="p2", reason="invalid")),
            (at + 2, "", sync_line("dead letters written", path="d", dead_letters=3)),
            (at + 2, "", sync_line("ocr sync finished", run="r", imported=71, rejected=2,
                                   dead_letters=3, dead_letters_rejected=1)),
            (at + 3, "", "usnm-ocr-sync.service: Deactivated successfully."),
        ])
        self.assertEqual(w.series["ocr_import_pages"], [0, 0, 71])
        self.assertEqual(w.series["ocr_sync_runs"], [0, 0, 1])
        self.assertEqual(w.series["ocr_import_rejected"], [0, 0, 2])
        self.assertEqual(w.series["ocr_dead_letters"], [0, 0, 3])

    def test_a_run_that_fails_later_keeps_its_outcomes(self):
        w = window()
        collector.collect_batch(w, [
            (THIS_HOUR + 1, "", sync_line("import written", imported=9)),
            (THIS_HOUR + 1, "", sync_line("part quarantined", part="p", reason="invalid")),
            (THIS_HOUR + 1, "", sync_line("dead letters written", path="d", dead_letters=2)),
        ])
        self.assertEqual(w.series["ocr_import_pages"][2], 9)
        self.assertEqual(w.series["ocr_import_rejected"][2], 1)
        self.assertEqual(w.series["ocr_dead_letters"][2], 2)
        self.assertEqual(w.series["ocr_sync_runs"][2], 0)

    def test_queue_depth_is_a_gauge_from_either_seed_outcome(self):
        w = window()
        collector.collect_batch(w, [
            (THIS_HOUR - HOUR + 1, "", sync_line("ocr-bulk is full enough; nothing seeded",
                                                 queue_depth=705, refill_below=500)),
            (THIS_HOUR + 1, "", sync_line("ocr-bulk is full enough; nothing seeded", queue_depth=1005)),
            (THIS_HOUR + 2, "", sync_line("ocr seed finished", queue_depth=400)),
        ])
        self.assertEqual(w.series["ocr_bulk_queue_pages"], [None, 705, 400])

    def test_unrelated_and_malformed_lines_are_ignored(self):
        w = window()
        collector.collect_batch(w, [
            (THIS_HOUR, "", "{not json"), (THIS_HOUR, "", "[]"), (THIS_HOUR, "", '{"fields": 1}'),
            (THIS_HOUR, "", sync_line("user-requested page not queued", imported=5)),
            (THIS_HOUR, "", sync_line("ocr seed finished", queue_depth="many")),
        ])
        self.assertEqual(w.series["ocr_import_pages"], [0, 0, 0])
        self.assertNotIn("ocr_bulk_queue_pages", w.series)

    def test_hours_before_the_journal_stay_unknown(self):
        with patch.object(collector, "journal", return_value=[]), \
                patch.object(collector, "oldest_journal_entry", return_value=THIS_HOUR):
            document = collector.collect(type("Args", (), {"now": NOW, "hours": 3, "source": "batch"})())
        self.assertEqual(document["series"]["ocr_import_pages"], [None, None, 0])


class ControllerTests(unittest.TestCase):
    def test_ticks_phases_and_page_counts(self):
        w = window()
        at = THIS_HOUR - HOUR + 10
        entries = [(at, "", line) for line in (
            "Starting usnm-boinc-priority-controller.service...",
            tick(at, selected=100, published=1),
            tick(at + 300, selected=130, published=25, seconds=70.5),
            json.dumps({"event": "boinc_batch_phase", "at": at, "phase": "submit", "ok": False, "seconds": 12.5}),
            json.dumps({"event": "boinc_batch_failure", "at": at + 600, "error": "bridge failed",
                        "timings": {"tick_seconds": 5.0}}),
        )]
        limits = collector.collect_controller(w, entries)
        series = w.series
        self.assertEqual(series["ticks_ok"][1], 2)
        self.assertEqual(series["ticks_failed"][1], 1)
        self.assertEqual(series["tick_seconds"][1], 105.5)
        self.assertEqual(series["ocr_collect_pages"][1], 26)
        # The first tick only sets the base: its 100 pages aren't this hour's.
        self.assertEqual(series["ocr_claim_pages"][1], 30)
        self.assertEqual(series["phase_seconds.submit"][1], 12.5)
        self.assertEqual(series["phase_failed.submit"][1], 1)
        self.assertEqual(series["ticks_ok"][2], 0)
        self.assertIn("300 runnable", limits["usnm_ocr"])

    def test_a_failed_tick_counts_under_the_kind_of_its_error(self):
        w = window()
        at = THIS_HOUR + 10
        errors = ("bridge/batch-inventory failed; inspect the execution privately before retrying",
                  "bridge/batch-inventory failed; inspect the execution privately before retrying",
                  "terminal BOINC failure: sn123/1900-01-01/ed-1/seq-1 (job a1), sn123/2",
                  "can't read /tank/ocr/scans/x.json",
                  "ssh to 192.0.2.7 failed",
                  "tank/ocr/scans/x failed",
                  None)
        collector.collect_controller(w, [(at, "", json.dumps({
            "event": "boinc_batch_failure", "at": at, "error": e})) for e in errors])
        reasons = {name: values[2] for name, values in w.series.items() if name.startswith("reason.")}
        self.assertEqual(reasons, {"reason.controller.bridge-batch-inventory-failed": 2,
                                   "reason.controller.terminal-boinc-failure": 1,
                                   "reason.controller.other": 4})

    def test_a_kind_of_error_depends_only_on_its_text(self):
        for error in ("a brand new error", "bridge/a b failed", "failed at 192.0.2.7", "x" * 500, None):
            self.assertEqual(collector.reason_series(error), "reason.controller.other")
        self.assertEqual(collector.reason_series("claimed a page already in this plan with a different message"),
                         "reason.controller.claimed-a-page-already-in-this-plan-with-a-dif")
        self.assertTrue(all(len(collector.reason_series(k)) <= 64 for k in collector.KNOWN_FAILURES))

    def test_a_tick_across_two_hours_is_busy_in_both(self):
        w = window()
        ended = THIS_HOUR + 100
        collector.collect_controller(w, [(ended, "", tick(ended - 500, seconds=400.0))])
        self.assertEqual(w.series["tick_busy_seconds"][1], 300)
        self.assertEqual(w.series["tick_busy_seconds"][2], 100)
        self.assertEqual(w.series["tick_seconds"][2], 400)

    def test_the_last_passing_tick_says_how_near_its_limits_it_was(self):
        at = THIS_HOUR + 10
        event = json.loads(tick(at))
        event |= {"global_pending": 1939, "backpressure": True, "cohort": {
            "app": "usnm_ocr", "runnable_pending": 225, "low_watermark": 220}}
        limits = collector.collect_controller(window(), [(at, "", json.dumps(event))])
        self.assertIn("225 runnable", limits["usnm_ocr.now"])
        self.assertIn("1939 pending", limits["ocr_claim.now"])
        self.assertIn("held back", limits["ocr_claim.now"])
        self.assertEqual(limits["ocr_claim"], "300 pending pages; 2000 across all apps")
        limits = collector.collect_controller(window(), [(at, "", tick(at))])
        self.assertNotIn("usnm_ocr.now", limits)
        self.assertNotIn("ocr_claim.now", limits)
        # Under an other-app budget (#1474) the cap counts only part of what is pending.
        event |= {"global_pending": 2300, "global_pending_counted": 1800, "other_app_budget": 1500,
                  "global_hard_cap": 4096}
        limits = collector.collect_controller(window(), [(at, "", json.dumps(event))])
        self.assertEqual(limits["ocr_claim"], "300 pending pages; 2000 across all apps with other apps "
                                              "counted up to 1500, and 4096 counted in full")
        self.assertIn("2300 pending across all apps (1800 counted)", limits["ocr_claim.now"])

    def test_pending_pages_are_the_hours_last_reading_and_unknown_without_one(self):
        w = window()
        entries = [(THIS_HOUR + 10, "", tick(THIS_HOUR + 10, cohort_pending=225)),
                   (THIS_HOUR + 310, "", tick(THIS_HOUR + 310, cohort_pending=190))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_pending_pages"], [None, None, 190])

    def test_a_tick_without_the_field_gives_no_reading(self):
        w = window()
        collector.collect_controller(w, [(THIS_HOUR + 10, "", tick(THIS_HOUR + 10))])
        self.assertNotIn("ocr_pending_pages", w.series)

    def test_a_tick_counts_in_the_hour_it_ended(self):
        w = window()
        began = THIS_HOUR - 300
        collector.collect_controller(w, [(THIS_HOUR + 300, "", tick(began, published=40, seconds=600))])
        self.assertEqual(w.series["ticks_ok"], [0, 0, 1])
        self.assertEqual(w.series["ocr_collect_pages"], [0, 0, 40])
        self.assertEqual(w.series["tick_seconds"], [0, 0, 600])

    def test_a_new_plan_is_not_counted_as_claims(self):
        w = window()
        at = THIS_HOUR + 1
        collector.collect_controller(w, [(at, "", tick(at, plan="a", selected=500)),
                                         (at, "", tick(at + 300, plan="b", selected=20))])
        self.assertEqual(w.series["ocr_claim_pages"][2], 0)

    def test_the_units_are_both_layouts_and_every_instance(self):
        units = collector.CONTROLLER_UNITS
        self.assertIn("usnm-boinc-priority-controller.service", units)
        self.assertIn("usnm-boinc-priority-controller@*.service", units)
        self.assertIn("usnm-boinc-native-feed@*.service", units)
        self.assertIn("usnm-boinc-drain.service", units)
        with patch.object(collector, "run", return_value="") as run:
            list(collector.journal(units, 7))
        command = run.call_args.args[0]
        self.assertEqual([command[i + 1] for i, word in enumerate(command) if word == "--unit"], list(units))

    def test_a_collect_counts_without_a_finished_tick(self):
        w = window()
        at = THIS_HOUR + 100
        entries = [(at + 20, "old", collected(at, "live", 30)),
                   # A tick that fails after collect, and one never logged at all.
                   (at + 40, "old", json.dumps({"event": "boinc_batch_failure", "at": at, "error": "x"})),
                   (at + 400, "old", collected(at + 300, "live", 12))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"], [0, 0, 42])
        self.assertEqual(w.series["ticks_failed"], [0, 0, 1])

    def test_a_finished_tick_adds_only_what_its_collect_did_not_count(self):
        w = window()
        at = THIS_HOUR + 100
        entries = [(at + 20, "u", collected(at, "live", 30, 30)),
                   (at + 60, "u", tick(at, plan="live", published=30, total=30)),
                   # Four pages settled by reconciliation, not by collect.
                   (at + 360, "u", collected(at + 300, "live", 5, 35)),
                   (at + 400, "u", tick(at + 300, plan="live", published=9, total=39)),
                   # A tick with nothing logged before it for its plan: its own count.
                   (at + 700, "u", tick(at + 600, plan="other", published=7))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 30 + 5 + 4 + 7)

    def test_old_layout_only(self):
        w = window()
        at = THIS_HOUR + 10
        unit = "usnm-boinc-priority-controller.service"
        entries = [(at + 5, unit, collected(at, "live", 8, 8)), (at + 9, unit, collected(at, "old", 3, 3)),
                   (at + 10, unit, tick(at, plan="live", published=8, total=8)),
                   (at + 11, unit, tick(at, plan="old", published=3, total=3))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 11)
        self.assertEqual(w.series["ticks_ok"][2], 2)

    def test_new_layout_only(self):
        w = window()
        at = THIS_HOUR + 10
        entries = [(at + 5, "usnm-boinc-priority-controller@main.service", collected(at, "live", 8, 8)),
                   (at + 6, "usnm-boinc-priority-controller@old-1.service", collected(at + 1, "old-1", 3, 3)),
                   (at + 7, "usnm-boinc-native-feed@native-3.service", collected(at + 2, "native-3", 2, 2))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 13)

    def test_both_layouts_at_once_count_a_page_once(self):
        w = window()
        at = THIS_HOUR + 10
        # The migration hour: the same tick in the shared unit's journal and the plan's own,
        # and a line the journal gives twice.
        entries = [(at + 5, "usnm-boinc-priority-controller.service", collected(at, "live", 8, 8)),
                   (at + 6, "usnm-boinc-priority-controller@main.service", collected(at, "live", 8, 8)),
                   (at + 7, "usnm-boinc-priority-controller@main.service", collected(at, "live", 8, 8)),
                   (at + 8, "usnm-boinc-priority-controller@main.service", tick(at, plan="live", published=8, total=8)),
                   (at + 9, "usnm-boinc-priority-controller.service", tick(at, plan="live", published=8, total=8)),
                   (at + 400, "usnm-boinc-priority-controller@main.service", collected(at + 300, "live", 2, 10))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 10)
        self.assertEqual(w.series["ticks_ok"][2], 1)

    def test_a_drain_unit_counts_and_adds_no_queue_reading(self):
        w = window()
        at = THIS_HOUR + 10
        entries = [(at, "usnm-boinc-drain.service", collected(at, "old-1", 6, 6)),
                   (at + 5, "usnm-boinc-drain.service", tick(at, plan="old-1", published=6, total=6, draining=True,
                                                               cohort_pending=999)),
                   (at + 10, "usnm-boinc-priority-controller@main.service",
                    tick(at + 8, plan="live", published=0, cohort_pending=40))]
        limits = collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 6)
        self.assertEqual(w.series["ocr_pending_pages"][2], 40)
        self.assertIn("300 runnable", limits["usnm_ocr"])

    def test_a_native_plans_ticks_set_neither_the_queue_reading_nor_the_limits(self):
        w = window()
        at = THIS_HOUR + 10
        native = json.loads(tick(at + 300, plan="native-1", cohort_pending=4, high_watermark=4, published=3))
        native["native"] = {"hosts": []}
        limits = collector.collect_controller(w, [(at, "", tick(at, plan="live", cohort_pending=225)),
                                                  (at + 300, "", json.dumps(native))])
        self.assertEqual(w.series["ocr_pending_pages"][2], 225)
        self.assertIn("300 runnable", limits["usnm_ocr"])
        self.assertEqual(w.series["ocr_collect_pages"][2], 5)

    def test_pages_a_failed_tick_collected_are_not_counted_again_when_the_next_finishes(self):
        w = window()
        at = THIS_HOUR + 100
        entries = [(at + 20, "u", collected(at, "live", 2, 2)),
                   (at + 40, "u", json.dumps({"event": "boinc_batch_failure", "at": at, "error": "x"})),
                   # The next tick collects nothing; its summary still carries the earlier two.
                   (at + 400, "u", tick(at + 300, plan="live", published=2, total=2)),
                   (at + 700, "u", tick(at + 600, plan="live", published=1, total=3))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 3)

    def test_a_tick_whose_summary_was_lost_does_not_hide_the_next_ones_pages(self):
        w = window()
        at = THIS_HOUR + 100
        # The first tick collected two pages and published them, then failed to release its
        # lease: no summary. The second settled one more page outside collect.
        entries = [(at + 20, "u", collected(at, "live", 2, 2)),
                   (at + 700, "u", tick(at + 600, plan="live", published=1, total=3))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 3)

    def test_a_page_published_by_hand_before_collect_still_counts(self):
        w = window()
        at = THIS_HOUR + 100
        entries = [(at, "u", tick(at - 600, plan="live", published=30, total=30)),
                   # Two held pages published by hand, then a collect of five: 37 in all.
                   (at + 20, "u", collected(at, "live", 5, 37)),
                   (at + 60, "u", tick(at, plan="live", published=7, total=37))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 7 + 30)

    def test_a_lost_summary_then_archiving_does_not_suppress_new_pages(self):
        w = window()
        at = THIS_HOUR + 100
        # A collect of two pages (100 published, from a state of 98) whose tick lost its summary
        # after persisting; 90 pages are archived; five more are published by hand.
        entries = [(at, "u", collected(at - 600, "live", 2, 100, 98)),
                   (at + 60, "u", tick(at, plan="live", published=5, total=15))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 2 + 5)

    def test_archiving_after_a_failed_tick_does_not_count_its_pages_twice(self):
        w = window()
        at = THIS_HOUR + 100
        # A collect of 522 whose tick failed; 400 pages are archived; the next tick collects 99
        # and its summary carries both.
        entries = [(at, "u", collected(at - 600, "live", 522, 72796, 72274)),
                   (at + 10, "u", collected(at, "live", 99, 72495, 71874)),
                   (at + 60, "u", tick(at, plan="live", published=621, total=72495))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 621)

    def test_archiving_after_a_collect_that_logged_nothing_still_counts_its_pages(self):
        w = window()
        at = THIS_HOUR + 100
        # As above, and another failed tick published 50 pages without a collect line.
        entries = [(at, "u", collected(at - 600, "live", 522, 72796, 72274)),
                   (at + 10, "u", collected(at, "live", 99, 72545, 71874)),
                   (at + 60, "u", tick(at, plan="live", published=671, total=72545))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 671)

    def test_a_lost_summary_then_archiving_and_a_collect_counts_both(self):
        w = window()
        at = THIS_HOUR + 100
        # The first tick persisted its two pages and only its summary was lost, so the second
        # collect carries nothing from before.
        entries = [(at, "u", collected(at - 600, "live", 2, 100, 98)),
                   (at + 10, "u", collected(at, "live", 5, 15, 10)),
                   (at + 60, "u", tick(at, plan="live", published=5, total=15))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 2 + 5)

    def test_a_lost_summary_then_a_collect_that_logged_nothing_counts_all_three(self):
        w = window()
        at = THIS_HOUR + 100
        # Two pages saved with their summary lost, three published by a tick that failed before
        # its collect line, then a collect of five.
        entries = [(at, "u", collected(at - 600, "live", 2, 100, 98)),
                   (at + 10, "u", collected(at, "live", 5, 108, 100)),
                   (at + 60, "u", tick(at, plan="live", published=8, total=108))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 2 + 3 + 5)

    def test_a_failed_tick_that_persisted_nothing_is_still_credited_with_previous(self):
        w = window()
        at = THIS_HOUR + 100
        entries = [(at, "u", collected(at - 600, "live", 2, 32, 30)),
                   (at + 60, "u", tick(at, plan="live", published=2, total=32))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"][2], 2)

    def test_a_scheduler_that_logs_no_collects_counts_by_its_own_baseline_after_archiving(self):
        w = window()
        at = THIS_HOUR + 100
        # 100 published, 90 archived, five more: the cumulative count falls but newly_published holds.
        collector.collect_controller(w, [(at, "u", tick(at, plan="live", published=5, total=15))])
        self.assertEqual(w.series["ocr_collect_pages"][2], 5)

    def test_a_plan_that_disappears_keeps_its_pages_and_does_not_break_the_others(self):
        w = window()
        gone, at = "usnm-boinc-priority-controller@retired.service", THIS_HOUR - HOUR + 10
        entries = [(at, gone, collected(at, "retired", 9, 9)),
                   (at + 5, gone, tick(at, plan="retired", published=9, total=9)),
                   (at + 3600, "usnm-boinc-priority-controller@main.service", collected(at + 3600, "live", 4, 4))]
        collector.collect_controller(w, entries)
        self.assertEqual(w.series["ocr_collect_pages"], [0, 9, 4])
        self.assertEqual(w.series["ocr_claim_pages"], [0, 0, 0])

    def test_the_public_series_name_no_plan_host_or_path(self):
        w = window()
        at = THIS_HOUR + 10
        collector.collect_controller(w, [(at, "", collected(at, "secret-plan", 1)),
                                         (at, "", tick(at, plan="secret-plan", cohort_pending=1)),
                                         (at, "", json.dumps({"event": "boinc_batch_failure", "at": at,
                                                               "error": "ssh secret-host failed /tank/x"}))])
        document = json.dumps(w.document("controller", {}))
        for word in ("secret", "tank", "ssh"):
            self.assertNotIn(word, document)

    def test_page_text_like_lines_and_bad_phase_names_are_dropped(self):
        w = window()
        collector.collect_controller(w, [(0, "", "not json {"), (0, "", '{"event":"boinc_batch_phase","at":1}'),
                                         (0, "", json.dumps({"event": "boinc_batch_phase", "at": NOW,
                                                             "phase": "Bad Name; drop", "seconds": 1}))])
        self.assertFalse([name for name in w.series if name.startswith("phase_")])


class ShipTests(unittest.TestCase):
    def entries(self):
        base = THIS_HOUR - HOUR
        return [
            (base + 10, QUALITY, "quality-ship: c00178: 200 pages, server unsent 0"),
            (base + 310, QUALITY, "quality-ship: c00178: received 200 pages (deu,eng); staging"),
            (base + 900, QUALITY, "quality-ship: c00178: staged; submitting"),
            (base + 1000, QUALITY, "quality-ship: c00178: submitted, freed 717729552 bytes for 200 pages on "
                                   "the server, and removed from the outbox"),
            # A Qwen chunk retried: it counts once, and a deferral is counted apart.
            (base + 20, QWEN, "quality-ship: c00081: 24 pages, server unsent native-fresh-pair-gated"),
            (base + 30, QWEN, "quality-ship: c00081: received 24 pages (srp); staging"),
            (base + 40, QWEN, "quality-ship: c00081: staged; submitting"),
            (base + 50, QWEN, "quality-ship: c00081: native publication deferred; READY retained; no acknowledgement"),
            (base + 60, QWEN, "quality-ship: c00081: received 24 pages (srp); staging"),
            (base + 70, QWEN, "quality-ship: c00081: staged; submitting"),
            (base + 75, collector.QUALITY_LOAD_UNIT, "Starting usnm-quality-results.service - results..."),
            (base + 76, collector.QUALITY_LOAD_UNIT, json.dumps(
                {"campaign": "w", "pages": 0, "reader_rows": 0, "selected_unit": "bundle-1"})),
            (base + 85, collector.QUALITY_LOAD_UNIT, json.dumps(
                {"campaign": "w", "pages": 200, "reader_rows": 1, "selected_unit": "bundle-1"})),
            (base + 86, collector.QUALITY_LOAD_UNIT, json.dumps(
                {"campaign": "w", "pages": 200, "reader_rows": 1, "selected_unit": "bundle-1"})),
            (base + 87, collector.QUALITY_LOAD_UNIT, "usnm-quality-results.service: Deactivated successfully."),
            (base + 90, collector.QWEN_LOAD_UNIT, "Summary { pages: 2094, with_readings: 70, pending: 0 }"),
            (base + 91, collector.QWEN_LOAD_UNIT, json.dumps({"loaded_at": 1.0})),
            (base + 1000, collector.QWEN_LOAD_UNIT, "Starting usnm-qwen-results.service - results..."),
            # This run's load fails: its summary doesn't count, and the next run's does.
            (base + 1010, collector.QWEN_LOAD_UNIT, "Summary { pages: 2094, with_readings: 75, pending: 0 }"),
            (base + 1020, collector.QWEN_LOAD_UNIT,
             "usnm-qwen-results.service: Failed with result 'exit-code'."),
            (base + 1800, collector.QWEN_LOAD_UNIT, "Starting usnm-qwen-results.service - results..."),
            (base + 1810, collector.QWEN_LOAD_UNIT, "Summary { pages: 2094, with_readings: 78, pending: 0 }"),
            (base + 1830, collector.QWEN_LOAD_UNIT, json.dumps({"loaded_at": 1.5})),
            (base + 1835, collector.QWEN_LOAD_UNIT, "usnm-qwen-results.service: Deactivated successfully."),
        ]

    def test_chunks_and_loads_are_counted_once_in_their_hour(self):
        w = window()
        collector.collect_ship(w, self.entries())
        at = 1
        s = w.series
        self.assertEqual(s["quality_ship_pages"][at], 200)
        self.assertEqual(s["quality_ship_seconds"][at], 300)
        self.assertEqual(s["quality_stage_pages"][at], 200)
        self.assertEqual(s["quality_submit_pages"][at], 200)
        self.assertEqual(s["qwen_ship_pages"][at], 24)
        self.assertEqual(s["qwen_stage_pages"][at], 24)
        self.assertEqual(s["qwen_submit_pages"][at], 0)
        self.assertEqual(s["qwen_deferred"][at], 1)
        self.assertEqual(s["quality_load_pages"][at], 200)
        self.assertEqual(s["quality_load_seconds"][at], 12)
        self.assertEqual(s["qwen_load_pages"][at], 8)
        self.assertEqual(s["qwen_load_failed"][at], 1)
        self.assertEqual(s["qwen_load_runs"][at], 2)
        self.assertEqual(s["qwen_load_seconds"][at], 55)
        self.assertEqual(s["quality_ship_pages"][0], 0)

    def test_a_chunk_number_used_again_after_it_was_submitted_is_a_new_chunk(self):
        w = window()
        base = THIS_HOUR
        line = "quality-ship: c00001: "
        collector.collect_ship(w, [
            (base + 1, QUALITY, line + "100 pages, server unsent 0"),
            (base + 2, QUALITY, line + "received 100 pages (deu); staging"),
            (base + 3, QUALITY, line + "staged; submitting"),
            (base + 4, QUALITY, line + "submitted, freed 5 bytes for 100 pages on the server"),
            (base + 5, QUALITY, line + "50 pages, server unsent 0"),
            (base + 6, QUALITY, line + "received 50 pages (eng); staging"),
            (base + 7, QUALITY, line + "staged; submitting"),
            (base + 8, QUALITY, line + "submitted, freed 5 bytes for 50 pages on the server"),
        ])
        self.assertEqual(w.series["quality_ship_pages"][2], 150)
        self.assertEqual(w.series["quality_stage_pages"][2], 150)
        self.assertEqual(w.series["quality_submit_pages"][2], 150)

    def test_limits_come_from_the_settings_and_nothing_else_is_read(self):
        with tempfile.TemporaryDirectory() as directory:
            env = Path(directory) / "ship.env"
            env.write_text("CAMPAIGN=wave\nENGINE_IMAGE=sha256:abc\nMAX_UNSENT=300\nMAX_CHUNKS=1\n")
            limits = collector.ship_limits(env, "A=1 QWEN_MAX_READY=1000 B=2")
            self.assertEqual(limits["quality_ship"], "1 chunk a run")
            self.assertEqual(limits["usnm_quality"], "300 unsent results before shipping waits")
            self.assertEqual(limits["usnm_qwen"], "1000 ready replicas before shipping defers")
            self.assertNotIn("wave", json.dumps(limits))
            self.assertEqual(collector.ship_limits(Path(directory) / "missing", ""), {})


class BoincTests(unittest.TestCase):
    def test_outcomes_units_and_seconds(self):
        w = window()
        hour = THIS_HOUR - HOUR
        collector.collect_boinc(w, {
            "apps": {"1": "usnm_ocr", "6": "usnm_qwen"},
            "results": [
                [6, hour, 1, 1, 15, 0], [6, hour, 1, 4, 60, 0], [6, hour, 1, 0, 223, 0],
                [6, hour, 1, 2, 3, 0], [6, hour, 0, 2, 4, 0], [1, hour, 1, 1, 9, 2],
            ],
            "units": [[6, hour, 5, 12130], [1, hour, 9, 900]],
        })
        s = w.series
        self.assertEqual((s["qwen_valid"][1], s["qwen_inconclusive"][1], s["qwen_waiting"][1]), (15, 60, 223))
        self.assertEqual((s["qwen_invalid"][1], s["qwen_error"][1], s["qwen_units"][1]), (3, 4, 5))
        self.assertEqual(s["qwen_elapsed_seconds"][1], 12130)
        self.assertEqual(s["ocr_bundles"][1], 2)
        self.assertNotIn("quality_valid", s)
        self.assertEqual(s["qwen_valid"][0], 0)

    def test_the_query_only_reads_aggregates(self):
        upper = collector.PHP.upper()
        self.assertIn("SET SESSION TRANSACTION READ ONLY", upper)
        self.assertEqual(upper.count("MAX_EXECUTION_TIME(20000)"), 2)
        self.assertEqual(upper.count("LIMIT 20000"), 2)
        for word in ("INSERT ", "UPDATE ", "DELETE ", "DROP ", "XML_DOC", "STDERR_OUT"):
            self.assertNotIn(word, upper)

    def test_trials_are_not_production_ocr(self):
        # Trials of new Tesseract models run in usnm_ocr in batch 7301. The two reads in SQLite.
        results, units = (re.search(r'\$%s = \$read\("(.*?)"\);' % name, collector.PHP, re.S)[1]
                          .replace("$from", "3600").replace("$ids", "1,6") for name in ("results", "units"))
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.create_function("FLOOR", 1, lambda x: int(x // 1))
            db.executescript("""
CREATE TABLE workunit (id INTEGER, canonical_resultid INTEGER);
CREATE TABLE result (id INTEGER, workunitid INTEGER, appid INTEGER, batch INTEGER, name TEXT, server_state INTEGER,
 received_time INTEGER, outcome INTEGER, validate_state INTEGER, elapsed_time REAL);
INSERT INTO workunit VALUES (10, 100), (11, 110), (12, 120);
INSERT INTO result VALUES (100, 10, 1, 1, 'usnm_ocrb_a_0', 5, 7200, 1, 1, 30),
 (110, 11, 1, 0, 'usnm_b_0', 5, 7201, 1, 1, 12), (120, 12, 1, 7301, 'usnm_trial_c_0', 5, 7202, 1, 1, 500),
 (121, 13, 1, 7301, 'usnm_trial_d_0', 5, 7203, 3, 0, 5);
""")
            self.assertEqual([row[:5] for row in db.execute(results)], [(1, 7200, 1, 1, 2)])
            self.assertEqual(db.execute(units).fetchall(), [(1, 7200, 2, 42)])

    def test_step_runs_are_the_lock_split_by_hour(self):
        w = window()
        start = THIS_HOUR - 100
        at = lambda epoch: datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        name = "usnm-boinc-step-20261101T115840Z-quality-stage"
        collector.collect_steps(w, [
            {"Name": "usnm-boinc-mysql", "Status": "start", "Time": at(start)},
            # No died event, as after a restart: not counted, and not up to now.
            {"Name": "usnm-boinc-step-20261101T090000Z-collect", "Status": "start", "Time": at(start - 9000)},
            {"Name": name, "Status": "start", "Time": at(start)},
            {"Name": name, "Status": "died", "Time": at(start + 400)},
            {"Name": "usnm-boinc-step-20261101T120900Z-spool-out", "Status": "start",
             "Time": at(THIS_HOUR + 3540)},
        ])
        self.assertAlmostEqual(w.series["lock_seconds"][1], 100, delta=1)
        self.assertAlmostEqual(w.series["lock_seconds"][2], 360, delta=1)
        self.assertAlmostEqual(w.series["step_seconds.quality-stage"][2], 300, delta=1)
        self.assertEqual(w.series["step_runs.quality-stage"][2], 1)
        self.assertAlmostEqual(w.series["step_seconds.spool-out"][2], 60, delta=1)
        self.assertNotIn("step_seconds.collect", w.series)

    def test_step_series_drop_the_process_id_and_merge_runs(self):
        w = window()
        start = THIS_HOUR + 100
        at = lambda epoch: datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")
        events = []
        for index, (name, pid) in enumerate([("batch-inventory-native-feed-9", 3672364),
                                              ("batch-inventory-native-feed-9", 3672999),
                                              ("claim-queue-feed-13", 1234)]):
            full = f"usnm-boinc-step-20261101T1158{index:02d}Z-{name}-{pid}"
            events += [{"Name": full, "Status": "start", "Time": at(start + index * 100)},
                       {"Name": full, "Status": "died", "Time": at(start + index * 100 + 50)}]
        collector.collect_steps(w, events)
        self.assertEqual(w.series["step_runs.batch-inventory-native-feed-9"][2], 2)
        self.assertAlmostEqual(w.series["step_seconds.batch-inventory-native-feed-9"][2], 100, delta=1)
        self.assertEqual(w.series["step_runs.claim-queue-feed-13"][2], 1)
        self.assertEqual([n for n in w.series if n[-5:].lstrip("-").isdigit() and len(n.rsplit("-", 1)[1]) >= 4], [])

    def test_a_step_name_without_a_process_id_keeps_its_number(self):
        match = collector.STEP_NAME.fullmatch("usnm-boinc-step-20261101T115840Z-native-feed-9")
        self.assertEqual(collector.step_series_name(match), "native-feed-9")

    def test_short_process_ids_are_stripped_and_plan_numbers_kept(self):
        name = lambda n: collector.step_series_name(
            collector.STEP_NAME.fullmatch(f"usnm-boinc-step-20261101T115840Z-{n}"))
        for full, want in [("claim-queue-feed-13-998", "claim-queue-feed-13"),
                           ("collect-native-feed-9-7", "collect-native-feed-9"),
                           ("batch-inventory-native-feed-9-3672364", "batch-inventory-native-feed-9"),
                           ("claim-queue-feed-13", "claim-queue-feed-13"),
                           ("collect-native-feed-9", "collect-native-feed-9"),
                           ("native-feed-9", "native-feed-9"), ("queue-feed-13", "queue-feed-13"),
                           ("spool-out", "spool-out")]:
            self.assertEqual(name(full), want)

    def test_the_cap_keeps_every_fixed_series_and_ranks_only_step_and_phase(self):
        w = window()
        w.declare("ocr_bundles")
        w.declare("lock_seconds")
        w.add("ocr_units", THIS_HOUR, 1000)
        for i in range(collector.MAX_SERIES + 5):
            w.add(f"step_seconds.s{i:03d}", THIS_HOUR, i + 1)
        with patch("sys.stderr"):
            document = w.document("controller", {})
        self.assertEqual(len(document["series"]), collector.MAX_SERIES)
        for fixed in ("ocr_bundles", "lock_seconds", "ocr_units"):
            self.assertIn(fixed, document["series"])
        self.assertNotIn("step_seconds.s000", document["series"])

    def test_the_series_over_the_dashboards_limit_are_the_largest_kept(self):
        w = window()
        for i in range(collector.MAX_SERIES + 5):
            w.add(f"step_seconds.s{i:03d}", THIS_HOUR, i + 1)
        with patch("sys.stderr") as err:
            document = w.document("controller", {})
        self.assertEqual(len(document["series"]), collector.MAX_SERIES)
        self.assertNotIn("step_seconds.s000", document["series"])
        self.assertIn(f"step_seconds.s{collector.MAX_SERIES + 4:03d}", document["series"])
        self.assertIn("5 series dropped", "".join(c.args[0] for c in err.write.call_args_list))

    def test_step_events_come_from_the_journals_podman_fields(self):
        line = lambda **fields: json.dumps({"SYSLOG_IDENTIFIER": "podman", "PODMAN_TYPE": "container", **fields})
        output = "\n".join([
            line(PODMAN_EVENT="start", PODMAN_NAME="usnm-boinc-step-20261111T081449Z-quality-stage",
                 PODMAN_TIME="2026-11-11T08:14:50.123456789Z"),
            line(PODMAN_EVENT="died", PODMAN_NAME="usnm-boinc-step-20261111T081449Z-quality-stage",
                 PODMAN_TIME="2026-11-11T08:26:16.532032173Z"),
            line(PODMAN_EVENT="died"),
            "not json",
        ])
        with patch.object(collector, "run", return_value=output) as run:
            events = collector.step_events(NOW - 3 * HOUR)
        command = run.call_args[0][0]
        self.assertEqual(command[0], "journalctl")
        self.assertIn(f"--since=@{NOW - 3 * HOUR}", command)
        self.assertNotIn("podman", command)
        for match in ("PODMAN_TYPE=container", "PODMAN_EVENT=start", "PODMAN_EVENT=died"):
            self.assertIn(match, command)
        self.assertEqual(events, [
            {"Name": "usnm-boinc-step-20261111T081449Z-quality-stage", "Status": "start",
             "Time": "2026-11-11T08:14:50.123456789Z"},
            {"Name": "usnm-boinc-step-20261111T081449Z-quality-stage", "Status": "died",
             "Time": "2026-11-11T08:26:16.532032173Z"},
        ])


class DocumentTests(unittest.TestCase):
    def test_hours_before_the_source_begins_are_null_not_zero(self):
        w = window()
        w.add("a", THIS_HOUR)
        w.forget_before(lambda name: True, THIS_HOUR - HOUR + 1)
        document = w.document("ship", {})
        self.assertEqual(document["series"]["a"], [None, None, 1])
        self.assertEqual(document["first_hour"], THIS_HOUR - 2 * HOUR)
        self.assertEqual(document["hours"], 3)
        self.assertEqual(document["observed_at"], "2026-11-01T12:30:00Z")

    def test_the_current_hour_is_left_out_until_it_is_whole(self):
        w = window()
        w.add("a", NOW)
        self.assertEqual(w.series["a"], [0, 0, 0])

    def test_step_series_stop_where_the_journal_begins(self):
        w = window()
        w.add("lock_seconds", THIS_HOUR, 5)
        w.add("qwen_valid", THIS_HOUR - 2 * HOUR, 2)
        w.forget_before(lambda name: name == "lock_seconds", THIS_HOUR - HOUR + 1)
        self.assertEqual(w.series["lock_seconds"], [None, None, 5])
        self.assertEqual(w.series["qwen_valid"], [2, 0, 0])

    def test_an_empty_journal_observed_nothing(self):
        w = window()
        w.add("a", THIS_HOUR)
        w.forget_before(lambda name: True, None)
        self.assertEqual(w.series["a"], [None, None, None])

    def test_journal_entries_about_a_unit_are_that_units(self):
        lines = [json.dumps({"__REALTIME_TIMESTAMP": "5000000", "UNIT": "x.service",
                             "_SYSTEMD_UNIT": "init.scope", "MESSAGE": "x.service: Failed with result 'signal'."}),
                 json.dumps({"__REALTIME_TIMESTAMP": "6000000", "_SYSTEMD_UNIT": "y.service", "MESSAGE": "hi"})]
        with patch.object(collector, "run", return_value="\n".join(lines)):
            entries = list(collector.journal(["x.service"], 1))
        self.assertEqual([entry[1] for entry in entries], ["x.service", "y.service"])

    def test_a_long_tick_summary_is_read_whole(self):
        # journalctl's JSON gives null for a field over 4096 bytes unless it is asked for all of it.
        message = json.dumps({"event": "boinc_batch_tick", "at": THIS_HOUR, "plan": "p", "published": 5,
                              "newly_published": 5, "selected": 10, "note": "x" * 5000})

        def journalctl(command, stdin=None):
            whole = "--all" in command or len(message) <= 4096
            return json.dumps({"__REALTIME_TIMESTAMP": str(THIS_HOUR * 1_000_000), "_SYSTEMD_UNIT": "a.service",
                               "MESSAGE": message if whole else None})

        w = window()
        with patch.object(collector, "run", side_effect=journalctl):
            collector.collect_controller(w, collector.journal(["a.service"], THIS_HOUR))
        self.assertEqual(sum(w.series["ticks_ok"]), 1)
        self.assertEqual(sum(w.series["ocr_collect_pages"]), 5)

    def test_an_event_outside_the_window_is_ignored(self):
        w = window()
        w.add("a", THIS_HOUR - 3 * HOUR)
        self.assertEqual(w.series["a"], [0, 0, 0])

    def test_run_keeps_a_clean_environment(self):
        with patch.object(collector.subprocess, "run") as run:
            run.return_value.stdout = ""
            list(collector.journal(["x.service"], 7))
        command = run.call_args.args[0]
        self.assertIn("--since=@7", command)
        self.assertEqual(sorted(run.call_args.kwargs["env"]), ["LC_ALL", "PATH", "TZ"])

    def test_a_failed_push_fails_the_run_but_keeps_the_file(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "tp.json"
            argv = ["x", "--source", "ship", "--out", str(out), "--push-url", "http://dashboard.invalid/"]
            with patch("sys.argv", argv), patch.object(collector, "collect", return_value={"series": {}}), \
                    patch.object(collector.urllib.request, "urlopen", side_effect=OSError("refused")):
                with self.assertRaises(OSError):
                    collector.main()
            self.assertEqual(json.loads(out.read_text()), {"series": {}})


if __name__ == "__main__":
    unittest.main()
