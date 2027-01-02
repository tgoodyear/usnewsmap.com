#!/usr/bin/env python3
"""Give each released usnm_ocr worker one new job of every kind BOINC sends it (#2600).

The pilot test `every_kind_of_job_is_built_for_each_released_worker` writes the jobs with this
commit's exporter, as <set>/<app version>/<kind>/. This runs them in the worker images volunteers
have now (boinc/project/served-ocr-workers.json). A job that a released worker refuses would fail
on every computer it was sent to, so it fails here first. The outputs go through collection's own
checks (--checker). Each worker is also given the jobs it is known to refuse, which shows that a
refusal is seen.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
WORKERS = ROOT / "boinc/project/served-ocr-workers.json"


def call(runtime, *args):
    return subprocess.run([runtime, *map(str, args)], capture_output=True, text=True)


def pull(runtime, image, wait):
    """Why the image could not be pulled, or None. The registry sometimes drops a connection, so a
    failed pull is tried again after `wait` seconds, then after two and four times as long."""
    for pause in (wait, 2 * wait, 4 * wait, None):
        done = call(runtime, "pull", "--quiet", image)
        if done.returncode == 0:
            return None
        why = " ".join(done.stderr.split())
        if pause is not None:
            print(f"cannot pull {image}, trying again in {pause:g} s: {why}", flush=True)
            time.sleep(pause)
    return why


def finished(checker, work):
    """Why the worker's outputs are not those of a finished job, or None."""
    done = call(checker, "--job", work)
    if done.returncode:
        return f"collection would not take its outputs: {done.stderr.strip()[-1000:]}"
    request = work / "request.json"
    if request.exists() and json.loads(request.read_text()).get("lines"):
        return None  # The fixture is read with another language's model.
    texts = [text.strip() for text in json.loads(done.stdout)]
    return None if texts and set(texts) == {"HELLO WORLD"} else f"read {texts}"


def run(runtime, checker, image, job, refusal):
    """Run one job. Why it did not end as expected, or None."""
    with tempfile.TemporaryDirectory(prefix="released-worker-") as tmp:
        work = Path(tmp) / "job"
        shutil.copytree(job, work)
        # The options of boinc/scripts/smoke-worker.py.
        done = call(runtime, "run", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
                    "--cap-add=DAC_OVERRIDE", "--security-opt=no-new-privileges", "--cpus=1",
                    "--memory=1536m", "--memory-swap=1536m", "--pids-limit=64",
                    "--tmpfs=/tmp:rw,size=512m", "-v", f"{work}:/fixture", image,
                    "/usr/local/bin/usnm-boinc", "work", "--dir", "/fixture")
        said = done.stderr.strip()[-1000:]
        if refusal is not None:
            if done.returncode == 0:
                return "accepted, but the list says it refuses this kind"
            return None if refusal in done.stderr else f"failed without {refusal!r}: {said}"
        if done.returncode:
            return f"refused (exit {done.returncode}): {said}"
        return finished(checker, work)


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--runtime", default="docker")
    p.add_argument("--workers", type=Path, default=WORKERS)
    p.add_argument("--jobs", type=Path, required=True, help="the job set the pilot test wrote")
    p.add_argument("--checker", type=Path, required=True,
                   help="usnm-ocr-contract's check_job_outputs example, built from this commit")
    p.add_argument("--pull-wait", type=float, default=10,
                   help="seconds before a failed image pull is tried again")
    a = p.parse_args()
    workers = json.loads(a.workers.read_text())["workers"]
    if not workers:
        sys.exit("::error::the list has no released worker")
    errors = []
    for worker in workers:
        version, image = worker["app_version_num"], worker["image"]
        if not worker["kinds"]:
            errors.append(f"::error::worker {version} is sent no kind of job")
        why = pull(a.runtime, image, a.pull_wait)
        if why is not None:
            errors.append(f"::error::worker {version}: cannot pull {image}: {why}")
            continue
        for kind, refusal in [*dict.fromkeys(worker["kinds"]).items(), *worker["refuses"].items()]:
            job = a.jobs / str(version) / kind
            why = run(a.runtime, a.checker, image, job, refusal) if job.is_dir() else "no job was built"
            print(f"worker {version}, {kind}: {why or ('refused' if refusal else 'finished')}", flush=True)
            if why:
                one_line = " ".join(why.split())
                errors.append(f"::error::worker {version}, {kind}: {one_line}")
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
