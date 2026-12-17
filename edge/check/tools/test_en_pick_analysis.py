import importlib.util
import os

_spec = importlib.util.spec_from_file_location("en_pick_analysis", os.path.join(os.path.dirname(os.path.abspath(__file__)), "en_pick_analysis.py"))
epa = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(epa)


def row(i, truth, outcome, a_is="loc", b_is="tesseract"):
    return {"id": i, "set": "g", "page": "p" + i, "settled": 1, "outcome": outcome, "a": "x", "b": "y", "a_is": a_is, "b_is": b_is, "truth": truth}


def test_corrections_change_drop_and_leave_export_alone():
    cal = [row("1", "loc", "a"), row("2", "loc", "b"), row("3", "neither", "a"), row("4", "loc", "a")]
    fixes = [{"id": "2", "action": "change", "truth": "tesseract", "truth_word": "w"},
             {"id": "3", "action": "drop", "reason": "badcrop"}, {"id": "9", "action": "drop"}]
    out, used = epa.corrected(cal, fixes)
    assert used == {"changed": 1, "dropped": 1, "not_in_calibration_rows": 1}
    assert [r["id"] for r in out] == ["1", "2", "4"]
    assert out[1]["truth"] == "tesseract" and cal[1]["truth"] == "loc"
    assert epa.calibration(cal, 50, "1")["verdict_matches_truth"] == 0.5
    assert epa.calibration(out, 50, "1")["verdict_matches_truth"] == 1.0
