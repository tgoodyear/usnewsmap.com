#!/usr/bin/env python3
"""Check that an OCR image works, stops and carries on under the Linux docker_wrapper and a real Podman.

    check_ocr_image.py bundle --out DIR
    check_ocr_image.py run --expect paused|frozen|killed --wrapper W --dockerfile D --job-toml J
                           --reference DIR [--archive IMAGE_TAR] --work EMPTY_DIR

check_wrapper_suspend.py covers the wrapper in many more situations, with a small stand-in for the
worker. This script runs the image that volunteers get: it reads a few drawn pages, is suspended
while Tesseract is at work, and is quit and started again after a page. While it is stopped, none of
the container's processes may use the CPU. The text and layout must then be byte for byte those of
the reference, a run of the same image on the same pages that nothing interrupted.

bundle  writes the inputs, `pages` and `ocr_bundle.json`. They need no scan and no network.
run     --reference is a folder with those inputs and the reference's outputs. --expect is explained
        in check_wrapper_suspend.py. --archive is loaded into Podman first, for an image that no
        registry has yet.

check-ocr-image.sh does all of it for one image or released version. Nothing is fetched from or
reported to the project.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_old_podman import CONTROL, Task, container, podman  # noqa: E402
from check_wrapper_suspend import QUIET_SECS, podman_stand_in  # noqa: E402
from native_test_bundle import bundle_id, job_id  # noqa: E402

# The letters and the drawing of crates/usnm-ocr-worker/src/testimg.rs.
GLYPHS = {
    "D": "####. #...# #...# #...# #...# #...# ####.", "E": "##### #.... #.... ####. #.... #.... #####",
    "H": "#...# #...# #...# ##### #...# #...# #...#", "L": "#.... #.... #.... #.... #.... #.... #####",
    "O": ".###. #...# #...# #...# #...# #...# .###.", "R": "####. #...# #...# ####. #.#.. #..#. #...#",
    "W": "#...# #...# #...# #.#.# #.#.# ##.## #...#", " ": "..... ..... ..... ..... ..... ..... .....",
}
SCALE, MARGIN, PITCH = 6, 40, 10
# Tesseract reads these well in this drawing, unlike ROW, RED and DOOR.
WORDS = ("HELLO", "WORLD", "OLD", "WHEEL", "HOLDER", "WELL", "LOWER", "HERO")
PAGES, LINES, WORDS_IN_LINE = 4, 30, 10
# English, as crates/usnm-ocr-worker/src/engine.rs `models_digest` hashes it.
MODELS_LOCK = Path(__file__).resolve().parents[2] / "ocr/engines/tesseract/models.lock"
MODEL = "tessdata/eng.traineddata"
OUTPUTS = ("texts", "layouts")


def draw(lines):
    """The lines as a binary PGM, black on white."""
    width = max(map(len, lines)) * 6 * SCALE + 2 * MARGIN
    blank = bytes([255]) * width
    rows = [blank] * MARGIN
    for number, line in enumerate(lines):
        glyphs = [GLYPHS[c].split() for c in line]
        for y in range(7):
            ink = "".join(g[y] + "." for g in glyphs)
            row = b"".join(bytes([0 if dot == "#" else 255]) * SCALE for dot in ink)
            rows += [bytes([255]) * MARGIN + row + bytes([255]) * (width - MARGIN - len(row))] * SCALE
        if number + 1 < len(lines):
            rows += [blank] * ((PITCH - 7) * SCALE)
    rows += [blank] * MARGIN
    return f"P5\n{width} {len(rows)}\n255\n".encode() + b"".join(rows)


def page_lines(page):
    """A page of words, different for each page so that a mix-up of pages shows."""
    return [" ".join(WORDS[(page * 5 + line * 3 + word * (2 * page + 1)) % len(WORDS)] for word in range(WORDS_IN_LINE))
            for line in range(LINES)]


def models(lock):
    sums = {f[0]: f[2] for f in map(str.split, lock.splitlines()) if len(f) >= 3 and not f[0].startswith("#")}
    return "sha256:" + hashlib.sha256(f"{MODEL} {sums[MODEL]}\n".encode()).hexdigest()[:12]


def make_bundle(scans, models_digest):
    pages, offset = [], 0
    for number, scan in enumerate(scans, 1):
        job = {
            "v": 1, "id": "",
            "message": {"v": 1, "page": f"sn00000001/1900-01-01/ed-1/seq-{number}", "batch": "image_check",
                        "language": "eng", "reason": "bulk", "queued_at": "2026-12-01T00:00:00Z"},
            "batch_version": 1,
            "scan": {"url": "https://tile.loc.gov/fixture.jp2", "iiif_base": "https://tile.loc.gov/fixture",
                     "sha256": hashlib.sha256(scan).hexdigest(), "bytes": len(scan), "md5": None},
            # The worker doesn't compare the image with its own.
            "engine": {"image": "sha256:" + "0" * 64, "version": "5.5.0", "profile": "eng", "models": models_digest,
                       "psm": 3, "dpi": 300, "timeout_secs": 1200},
        }
        job["id"] = job_id(job)
        pages.append({"job": job, "offset": offset})
        offset += len(scan)
    bundle = {"v": 1, "id": "", "pages": pages}
    bundle["id"] = bundle_id(bundle)
    return bundle


def write_bundle(out):
    scans = [draw(page_lines(n)) for n in range(PAGES)]
    (out / "pages").write_bytes(b"".join(scans))
    (out / "ocr_bundle.json").write_text(json.dumps(make_bundle(scans, models(MODELS_LOCK.read_text()))))


def reference_faults(folder):
    """What is wrong with a finished run's outputs in themselves: a page that failed, or text that isn't what was drawn."""
    results = json.loads((folder / "results.json").read_text())["pages"]
    if len(results) != PAGES:
        return [f"{len(results)} pages of {PAGES}"]
    texts, faults = (folder / "texts").read_bytes(), []
    for number, page in enumerate(results):
        if page["outcome"] != "ok":
            faults.append(f"page {number + 1}: {page.get('error')}")
            continue
        at = page["text"]
        # Only to tell text from garbage: the runs are compared byte for byte. The order doesn't count,
        # as Tesseract may take the page for more than one column.
        read = Counter(texts[at["offset"]:at["offset"] + at["bytes"]].decode().split())
        drawn = Counter(" ".join(page_lines(number)).split())
        right = (read & drawn).total()
        if right < 0.75 * drawn.total():
            faults.append(f"page {number + 1}: only {right} of {drawn.total()} words are read as drawn")
    return faults


def children(root):
    """The state, name and CPU time of a process and all below it, by process id."""
    parents, found = {}, {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            before, _, after = (entry / "stat").read_text().rpartition(")")
        except OSError:
            continue
        stat = after.split()
        parents[int(entry.name)] = int(stat[1])
        found[int(entry.name)] = (stat[0], before.partition("(")[2], int(stat[11]) + int(stat[12]))
    inside = set()
    for pid in parents:
        line, at = [], pid
        while at in parents and at != root:
            line.append(at)
            at = parents[at]
        if at == root:
            inside |= {root, *line}
    return {pid: found[pid] for pid in inside if pid in found}


class Check:
    def __init__(self, a):
        self.expect, self.reference, self.failed = a.expect, a.reference, []
        self.task = Task(SimpleNamespace(work=a.work, wrapper=a.wrapper, dockerfile=a.dockerfile, job_toml=a.job_toml,
                                         pages=a.reference / "pages", bundle=a.reference / "ocr_bundle.json"), a.version)

    def check(self, ok, what):
        print("ok  " if ok else "FAIL", what, flush=True)
        if not ok:
            self.failed.append(what)
        return ok

    def processes(self):
        name = container().split("|")[0]
        pid = podman("inspect", "--format", "{{.State.Pid}}", name) if name else ""
        return children(int(pid)) if pid.isdigit() and pid != "0" else {}

    def reads(self, what):
        """Tesseract is at work: two looks a second apart show it using the CPU."""
        def busy():
            before = self.processes()
            self.task.wait(lambda: False, 1)
            now = self.processes()
            return any(name == "tesseract" and pid in before and cpu > before[pid][2] for pid, (_, name, cpu) in now.items())
        return self.check(self.task.wait(lambda: self.task.exited() or busy(), 600) and not self.task.exited(), what)

    def is_stopped(self, after):
        def stopped():
            if self.expect == "paused":
                return "paused" in container().lower()
            if self.expect == "killed":
                return "Exited" in container() and not self.processes()
            now = self.processes()
            return bool(now) and all(state == "T" for state, _, _ in now.values())
        self.check(self.task.wait(stopped, 30), f"{after}: the container is {self.expect}")
        self.task.wait(lambda: False, 2)
        before = self.processes()
        self.task.wait(lambda: False, QUIET_SECS)
        now = self.processes()
        self.check(now == before and stopped(), f"{after}: no process uses the CPU, of {len(now)}")

    def pages_done(self):
        file = self.task.dir / "ocr_checkpoint.json"
        try:
            return len(json.loads(file.read_text())["pages"])
        except (OSError, ValueError):
            return 0

    def run(self):
        self.task.start()
        if not self.reads("the image reads the first page"):
            return
        self.task.send(CONTROL, "<suspend/>")
        self.is_stopped("suspend")
        self.check(not self.task.exited(), "the wrapper stays")
        self.task.send(CONTROL, "<resume/>")
        done = self.task.wait(lambda: self.task.exited() or self.pages_done(), 1200) and not self.task.exited()
        if not self.check(done, "a page is done after the resume") or not self.reads("it reads the next page"):
            return
        self.task.send(CONTROL, "<quit/>")
        self.check(self.task.wait(self.task.exited, 60), "the wrapper exits when BOINC quits")
        self.task.stop()
        self.is_stopped("quit")
        pages = self.pages_done()
        self.check(0 < pages < PAGES, f"{pages} of {PAGES} pages are done, so there is work left")
        self.task.shared[:] = bytes(len(self.task.shared))
        self.task.start()
        self.check(self.task.wait(self.task.exited, 1800), "the wrapper finishes after the restart")
        finish = self.task.dir / "boinc_finish_called"
        code = finish.read_text().split()[0] if finish.exists() else "none"
        self.check(code == "0", f"the task finishes with {code}")
        self.check(not container(), "the container is gone")
        for name in OUTPUTS:
            file = self.task.dir / name
            self.check(file.exists() and file.read_bytes() == (self.reference / name).read_bytes(),
                       f"{name} is the same as without a stop")
        if self.expect == "killed":
            self.check(f"resumed from checkpoint: {pages} of {PAGES}" in self.log(), "the image goes on from its checkpoint")

    def log(self):
        file = self.task.dir / "stderr.txt"
        return file.read_text(errors="replace") if file.exists() else ""

    def clean_up(self):
        self.task.stop()
        left = container()
        if left:
            podman("rm", "--force", left.split("|")[0])
        print("\n".join(f"     | {line}" for line in self.log().splitlines()), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("bundle").add_argument("--out", type=Path, required=True)
    run = commands.add_parser("run")
    run.add_argument("--expect", choices=("paused", "frozen", "killed"), required=True)
    for name in ("wrapper", "dockerfile", "job-toml", "reference", "work"):
        run.add_argument(f"--{name}", type=Path, required=True)
    run.add_argument("--archive", type=Path)
    a = parser.parse_args()
    if a.command == "bundle":
        write_bundle(a.out)
        return 0
    faults = reference_faults(a.reference)
    if faults:
        sys.exit("the reference run is no good: " + "; ".join(faults))
    if container():
        sys.exit("a container of an earlier check is still here")
    a.work = a.work.resolve()
    if a.archive:
        subprocess.run(["podman", "load", "--quiet", "--input", a.archive], check=True)
    version = podman("--version")
    a.version = version.split()[-1]
    print(version, "uid", os.getuid(), flush=True)
    podman_stand_in(a.work / "bin", hide_process_ids=a.expect == "killed", runtime=None)
    check = Check(a)
    try:
        check.run()
    finally:
        check.clean_up()
    print(f"{len(check.failed)} failed", *check.failed, sep="\n  ", flush=True)
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
