import importlib.util
import os
import unittest

_spec = importlib.util.spec_from_file_location("en_pick_analysis", os.path.join(os.path.dirname(os.path.abspath(__file__)), "en_pick_analysis.py"))
epa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(epa)


def row(i, truth, outcome, a_is="loc", b_is="tesseract"):
    return {"id": i, "set": "g", "page": "p" + i, "settled": 1, "outcome": outcome, "a": "x", "b": "y", "a_is": a_is, "b_is": b_is, "truth": truth}


class Corrections(unittest.TestCase):
    def test_change_drop_and_export_left_alone(self):
        cal = [row("1", "loc", "a"), row("2", "loc", "b"), row("3", "neither", "a"), row("4", "loc", "a")]
        fixes = [{"id": "2", "action": "change", "truth": "tesseract", "truth_word": "w"},
                 {"id": "3", "action": "drop", "reason": "badcrop"}, {"id": "9", "action": "drop"}]
        out, used = epa.corrected(cal, fixes)
        self.assertEqual(used, {"changed": 1, "dropped": 1, "not_in_calibration_rows": 1})
        self.assertEqual([r["id"] for r in out], ["1", "2", "4"])
        self.assertEqual((out[1]["truth"], cal[1]["truth"]), ("tesseract", "loc"))
        before = epa.calibration(cal, 50, "1", "tesseract")
        after = epa.calibration(out, 50, "1", "tesseract")
        self.assertEqual(before["verdict_matches_truth"], 0.5)
        self.assertEqual(after["verdict_matches_truth"], 1.0)
        self.assertEqual(after["verdict_matches_truth_by_truth"], {"loc": {"tasks": 2, "verdict_matches_truth": 1.0},
                                                                   "tesseract": {"tasks": 1, "verdict_matches_truth": 1.0}})

    def test_unknown_action_refused(self):
        with self.assertRaises(SystemExit):
            epa.corrected([row("1", "loc", "a")], [{"id": "1", "action": "rewrite"}])


class Reader(unittest.TestCase):
    def test_tesseract_wins_are_counted(self):
        rows = [row("1", None, "b"), row("2", None, "a")]  # one Tesseract win, one LoC win
        self.assertEqual(epa.reader_of(rows), "tesseract")
        s = epa.summary(rows, 50, "1", reader="tesseract")
        self.assertEqual((s["tesseract"], s["loc"], s["tesseract_win_rate"], s["other"]), (1, 1, 0.5, {}))

    def test_xiaomi_keys_unchanged(self):
        rows = [row("1", None, "b", b_is="xiaomi")]
        self.assertEqual(epa.reader_of(rows), "xiaomi")
        self.assertEqual(epa.summary(rows, 50, "1")["xiaomi_win_rate"], 1.0)
        self.assertEqual(epa.reader_of([]), "xiaomi")

    def test_mixed_readers_refused(self):
        with self.assertRaises(SystemExit):
            epa.reader_of([row("1", None, "a"), row("2", None, "a", b_is="xiaomi")])


if __name__ == "__main__":
    unittest.main()
