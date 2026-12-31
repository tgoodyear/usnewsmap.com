#!/usr/bin/env python3
"""Check that the Japanese OCR image works, stops and carries on under the Linux docker_wrapper and a real Podman.

    check_ndlocr_image.py --expect paused|frozen|killed --wrapper W --dockerfile D --job-toml J
                          --reference DIR [--archive IMAGE_TAR] --work EMPTY_DIR

What check_ocr_image.py does for `usnm_ocr`, for `usnm_ndlocr`, whose task is one page and has no
checkpoint. The task is suspended while the engine is at work. It stays so for longer than its page
may take, which must not count (#2796), and must go on afterwards. It is then quit and started again.
While it is stopped, none of the container's processes may use the CPU. The text and the layout, apart
from its time, must be those of the reference, a run of the same image on the same page that nothing
interrupted.

A container that was killed starts its page again, so there the long wait would show nothing and is
left out. The copies of the scan that such runs leave must be gone at the end.

check-ocr-image.sh --app usnm_ndlocr does all of it for one image or released version.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_ocr_image import Check, add_run_options, run_check  # noqa: E402

JOB, TEXT, LAYOUT, RESULT = "ndlocr.json", "text.txt", "layout.xml", "result.json"
MARGIN_SECS = 15  # suspended for this much longer than the page may take
SCRATCH = "ndlocr-*"  # the worker's own folders, SCRATCH_PREFIX in crates/usnm-ocr-adapter/src/ndlocr/mod.rs


def limit(folder):
    """The seconds that a page may take."""
    return json.loads((folder / JOB).read_text())["engine"]["timeout_secs"]


def layout(folder):
    """The layout without the time at which it was made."""
    text, times = re.subn(rb"<processingDateTime>[^<]*</processingDateTime>", b"", (folder / LAYOUT).read_bytes())
    return text if times == 1 else None


def output_faults(folder):
    """What is wrong with a finished run's outputs in themselves."""
    missing = [name for name in (TEXT, LAYOUT, RESULT) if not (folder / name).exists()]
    if missing:
        return [f"no {name}" for name in missing]
    result, faults = json.loads((folder / RESULT).read_text()), []
    for name, key in ((TEXT, "text_sha256"), (LAYOUT, "alto_sha256")):
        if hashlib.sha256((folder / name).read_bytes()).hexdigest() != result[key]:
            faults.append(f"{RESULT} has another checksum for {name}")
    if result["elapsed_ms"] > 1000 * limit(folder):
        faults.append(f"{RESULT} has {result['elapsed_ms']} ms, which the validator refuses")
    if len(re.findall("[぀-ヿ一-鿿]", (folder / TEXT).read_text())) < 100:
        faults.append("hardly any Japanese text")
    if layout(folder) is None:
        faults.append(f"{LAYOUT} doesn't have one time")
    return faults


class NdlocrCheck(Check):
    PROCESS, APP, INPUTS = "python3", "usnm_ndlocr", ("page", JOB)

    def stop_in_page(self, stop, what):
        """Stops the container while the engine is at work. An ended container has no process left to look at."""
        if not self.reads(what):
            return False
        at_work = stop()
        if self.expect == "killed":
            at_work = not (self.task.dir / RESULT).exists()
        return self.check(at_work, "the engine was stopped in the middle of the page") and not self.failed

    def run(self):
        self.task.start()
        if not self.stop_in_page(self.suspend, "the engine reads the page"):
            return
        if self.expect != "killed":
            secs = limit(self.reference) + MARGIN_SECS
            self.check(not self.task.wait(self.task.exited, secs), f"the wrapper stays for {secs} s more")
        self.resume()
        if not self.stop_in_page(self.quit, "the engine goes on after the resume"):
            return
        self.restart()
        self.finishes()
        faults = output_faults(self.task.dir)
        self.check(not faults, "the results are whole" + "".join(f"; {fault}" for fault in faults))
        if not faults:
            same = (self.task.dir / TEXT).read_bytes() == (self.reference / TEXT).read_bytes()
            self.check(same, f"{TEXT} is the same as without a stop")
            self.check(layout(self.task.dir) == layout(self.reference), f"{LAYOUT} is the same as without a stop")
        left = sorted(path.name for path in self.task.dir.glob(SCRATCH) if path.is_dir())
        self.check(not left, f"{len(left)} copies of the scan are left")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_run_options(parser)
    a = parser.parse_args()
    return run_check(a, NdlocrCheck, output_faults(a.reference))


if __name__ == "__main__":
    sys.exit(main())
