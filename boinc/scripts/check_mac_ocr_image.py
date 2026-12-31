#!/usr/bin/env python3
"""Check a published usnm_ocr version for Macs on a Mac: its own wrapper and image, stopped and carried on (#1418).

    check_mac_ocr_image.py --version 1.14 --work EMPTY_DIR

check-mac-ocr-image.sh first gives the Mac what BOINC's installer would: Podman, its Linux VM in
BOINC's folder, and BOINC's own Run_Podman, through which the wrapper reaches Podman. The checks are
those of check_ocr_image.py: the version reads drawn pages, is suspended while Tesseract is at work,
and is quit and started again after a page. The text must be that of a run that nothing stopped.
The files come from the project's public download address, also for a version on hold. Nothing is
reported to the project.
"""
import argparse
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess
import sys
import time
import tomllib
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_old_podman  # noqa: E402
from check_ocr_image import Check, reference_faults, write_bundle  # noqa: E402
from check_old_podman import container, podman  # noqa: E402

DOWNLOAD = "https://boinc.usnewsmap.com/usnmocr_download/"
PODMAN = "/opt/podman/bin/podman"
HOME = "/Library/Application Support/BOINC podman"  # as in BOINC's Run_Podman.cpp
IMAGE = re.compile(r"FROM (ghcr\.io/tgoodyear/usnm-boinc-worker@sha256:[0-9a-f]{64})\n")


class MacCheck(Check):
    """The container's processes are in Podman's VM, so ask there."""
    def stats(self):
        # A process that ends meanwhile is no error.
        return podman("machine", "ssh", "cat /proc/[0-9]*/stat 2>/dev/null; true").splitlines()


def run(*args):
    return subprocess.run([PODMAN, *args], check=True, capture_output=True, text=True).stdout


def fetch(version, target, folder):
    """The version's files as volunteers get them: wrapper, Dockerfile and job.toml."""
    release = f"usnm_ocr_{version}_{target}_docker"
    for name, file in (("docker_wrapper", f"docker_wrapper_{release}"), ("Dockerfile", f"Dockerfile_{release}"),
                       ("job.toml", f"job_{release}.toml")):
        subprocess.run(["curl", "-fsS", "--retry", "4", "--retry-all-errors", "--max-time", "120",
                        "-o", folder / name, DOWNLOAD + file], check=True)
    found = IMAGE.match((folder / "Dockerfile").read_text())
    if not found:
        sys.exit("the version's Dockerfile doesn't start with one of our images")
    return found[1]


def make_reference(image, job_toml, folder):
    """The drawn pages, and the image's own reading of them without the wrapper and without a stop."""
    engine = run("run", "--rm", "--network=none", image, "sh", "-c",
                 'tesseract --version 2>&1; sha256sum "$TESSDATA_PREFIX/eng.traineddata"')
    tesseract = re.search(r"^tesseract v?(\S+)$", engine, re.M)[1]
    model = re.search(r"^([0-9a-f]{64}) .*eng\.traineddata$", engine, re.M)[1]
    write_bundle(folder, tesseract, model)
    options = shlex.split(tomllib.loads(job_toml.read_text())["create_args"])
    started = time.monotonic()
    run("run", "--rm", *options, "-v", f"{folder}:/work", image)
    print(f"reference run of {image}: {time.monotonic() - started:.0f} s", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", required=True)
    parser.add_argument("--work", type=Path, required=True)
    a = parser.parse_args()
    if not re.fullmatch(r"[0-9]+\.[0-9]+", a.version):
        parser.error("--version is a number such as 1.14")
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        os.environ[name] = HOME
    check_old_podman.PODMAN_COMMAND = PODMAN
    files, reference = a.work.resolve() / "files", a.work.resolve() / "reference"
    files.mkdir(parents=True)
    reference.mkdir()
    target = ("arm64" if platform.machine() == "arm64" else "x86_64") + "-apple-darwin"
    image = fetch(a.version, target, files)
    version = run("--version").strip()
    print(f"usnm_ocr {a.version} for {target}, {version}, macOS {platform.mac_ver()[0]}", flush=True)
    run("pull", "--quiet", image)
    make_reference(image, files / "job.toml", reference)
    faults = reference_faults(reference)
    if faults:
        sys.exit("the reference run is no good: " + "; ".join(faults))
    check = MacCheck(SimpleNamespace(expect="paused", reference=reference, work=a.work / "task", version=version.split()[-1],
                                     wrapper=files / "docker_wrapper", dockerfile=files / "Dockerfile", job_toml=files / "job.toml"))
    try:
        check.run()
    finally:
        check.clean_up()
    print(f"{len(check.failed)} failed", *check.failed, sep="\n  ", flush=True)
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
