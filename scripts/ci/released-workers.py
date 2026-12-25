#!/usr/bin/env python3
"""Give each released usnm_ocr worker one new job of every kind BOINC sends it (#2600).

The pilot test `every_kind_of_job_is_built_for_each_released_worker` writes the jobs with this
commit's exporter, as <set>/<app version>/<kind>/. This runs them in the worker images volunteers
have now (boinc/project/served-ocr-workers.json). A job that a released worker refuses would fail
on every computer it was sent to, so it fails here first. Each worker is also given the jobs it is
known to refuse, which shows that a refusal is seen.
"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
WORKERS = ROOT / "boinc/project/served-ocr-workers.json"


def call(runtime, *args):
    return subprocess.run([runtime, *map(str, args)], capture_output=True, text=True)


def page_problem(job, result, text, alto):
    """Why collection would reject one page's outputs, or None: the checks of
    `ResultManifest::matches`, and the words on the page job's scan."""
    datetime.fromisoformat(result["completed_at"].replace("Z", "+00:00"))
    sent = {"v": job["v"], "job_id": job["id"], "scan_sha256": job["scan"]["sha256"],
            "engine": job["engine"]}
    other = [name for name, value in sent.items() if result[name] != value]
    if other:
        return f"the result is for another job: {', '.join(other)}"
    for name, data, field in (("text", text, "text_sha256"), ("ALTO", alto, "alto_sha256")):
        if hashlib.sha256(data).hexdigest() != result[field]:
            return f"{name} is not the one in the result"
    text = text.decode()
    if job.get("lines"):
        # The fixture is read with another language's model, so only the shape is checked.
        boxes = len(job["lines"]["lines"])
        if not text.endswith("\n") or "\r" in text or text.count("\n") != boxes:
            return f"line text {text!r} is not one line for each of {boxes} boxes"
    elif text.strip() != "HELLO WORLD":
        return f"read {text!r}"
    return None


def cut(data, part):
    """The bytes of one page in a bundle's `texts` or `layouts`."""
    start, end = part["offset"], part["offset"] + part["bytes"]
    if not 0 <= start <= end <= len(data):
        raise ValueError(f"range {start} to {end} is outside {len(data)} bytes")
    return data[start:end]


def finished(kind, work):
    """Why the worker's outputs are not those of a finished job, or None."""
    if kind != "bundle":
        return page_problem(json.loads((work / "request.json").read_text()),
                            json.loads((work / "result.json").read_text()),
                            (work / "text.txt").read_bytes(), (work / "layout.xml").read_bytes())
    bundle = json.loads((work / "ocr_bundle.json").read_text())
    results = json.loads((work / "results.json").read_text())
    if (results["v"], results["bundle_id"]) != (bundle["v"], bundle["id"]):
        return "the result is for another bundle"
    jobs = [page["job"] for page in bundle["pages"]]
    if [page["job_id"] for page in results["pages"]] != [job["id"] for job in jobs]:
        return f"{len(results['pages'])} of {len(jobs)} pages, or not the pages sent"
    texts, layouts = (work / "texts").read_bytes(), (work / "layouts").read_bytes()
    for number, (job, page) in enumerate(zip(jobs, results["pages"]), 1):
        # A page that fails does not fail the bundle's process.
        if page["outcome"] != "ok":
            return f"page {number} failed: {page.get('error')}"
        why = page_problem(job, page["result"], cut(texts, page["text"]), cut(layouts, page["alto"]))
        if why:
            return f"page {number}: {why}"
    return None


def run(runtime, image, job, refusal):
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
        try:
            return finished(job.name, work)
        except (OSError, ValueError, KeyError, TypeError) as error:
            return f"unreadable outputs: {error!r}"


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--runtime", default="docker")
    p.add_argument("--workers", type=Path, default=WORKERS)
    p.add_argument("--jobs", type=Path, required=True, help="the job set the pilot test wrote")
    a = p.parse_args()
    workers = json.loads(a.workers.read_text())["workers"]
    if not workers:
        sys.exit("::error::the list has no released worker")
    errors = []
    for worker in workers:
        version, image = worker["app_version_num"], worker["image"]
        if not worker["kinds"]:
            errors.append(f"::error::worker {version} is sent no kind of job")
        pulled = call(a.runtime, "pull", "--quiet", image)
        if pulled.returncode:
            errors.append(f"::error::worker {version}: cannot pull {image}: {pulled.stderr.strip()}")
            continue
        for kind, refusal in [*dict.fromkeys(worker["kinds"]).items(), *worker["refuses"].items()]:
            job = a.jobs / str(version) / kind
            why = run(a.runtime, image, job, refusal) if job.is_dir() else "no job was built"
            print(f"worker {version}, {kind}: {why or ('refused' if refusal else 'finished')}", flush=True)
            if why:
                one_line = " ".join(why.split())
                errors.append(f"::error::worker {version}, {kind}: {one_line}")
    if errors:
        sys.exit("\n".join(errors))


if __name__ == "__main__":
    main()
