import concurrent.futures
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("push-boinc-scan.sh")
STAGE_SCANS = Path(__file__).with_name("stage_scans.py")
# The JP2s the quality feed's truncation check and its Rust port are tested on (#1457).
JP2_VECTORS = {v["name"]: v for v in json.loads(
    (Path(__file__).parents[2] / "fixtures" / "jp2-truncation-vectors.json").read_text())}


class PushKeepPage(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        # az: no blob exists yet, uploads succeed; every call is logged.
        az = bin_dir / "az"
        az.write_text('#!/usr/bin/env bash\necho "$*" >> "$STUB_LOG"\n'
                      '[ "$3" = show ] && exit 1\nexit 0\n')
        az.chmod(0o755)
        self.log = self.tmp / "az.log"
        self.root = self.tmp / "scans"
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_LOG": str(self.log)}

    def scan(self, page, ext, cache_set="keep", data=b"scan", fetched=None):
        """A cached scan holding `data`, its sidecar recording `fetched` (the same by default),
        as the fetcher writes it: a JP2's with the bag's md5."""
        path = self.root / cache_set / f"{page}.{ext}"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        fetched = data if fetched is None else fetched
        side = {"bytes": len(fetched), "sha256": hashlib.sha256(fetched).hexdigest(), "format": "jpeg",
                "loc_url": f"https://tile.example/{page}", "iiif_base": f"https://tile.example/iiif/{page}"}
        if ext == "jp2":
            side.update(format="jp2", md5=hashlib.md5(fetched, usedforsecurity=False).hexdigest())
        Path(f"{path}.json").write_text(json.dumps(side))

    def run_push(self, *pages, extra=()):
        argv = [str(SCRIPT), "--account", "usnmex", "--scans-root", str(self.root)]
        for page in pages:
            argv += ["--keep-page", page]
        return subprocess.run(argv + list(extra), env=self.env, capture_output=True, text=True)

    def test_finds_the_format_and_reports_what_it_pushed(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jpg")
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            r.stdout.splitlines(),
            ["pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "pushed keep/nbu_gage/sn1/1890-05-03/1/8.jpg"],
        )
        uploads = [line for line in self.log.read_text().splitlines() if "upload" in line]
        self.assertEqual(len(uploads), 4)  # each scan and its sidecar

    def test_a_missing_page_is_named_and_the_others_still_go_up(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/9")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(
            r.stdout.splitlines(),
            ["pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "missing nbu_gage/sn1/1890-05-03/1/9"],
        )
        self.assertEqual(len([l for l in self.log.read_text().splitlines() if "upload" in l]), 2)

    def assert_stopped(self, r, why):
        """The run failed, and named no page that the caller could give back."""
        self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
        self.assertIn(why, r.stderr)
        self.assertFalse(self.log.exists(), "something was uploaded")

    def test_a_store_without_any_scan_is_not_a_missing_page(self):
        # #1698: a mount that is gone leaves an empty directory, or none.
        page = "nbu_gage/sn1/1890-05-03/1/7"
        self.assert_stopped(self.run_push(page), "holds no scans")
        (self.root / "keep").mkdir(parents=True)
        (self.root / "buffer").mkdir()
        self.assert_stopped(self.run_push(page), "holds no scans")
        # Nor does a folder without a scan in it count as one.
        (self.root / f"keep/{page}").parent.mkdir(parents=True)
        self.assert_stopped(self.run_push(page), "holds no scans")
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jp2")
        r = self.run_push(page)
        self.assertEqual((r.returncode, r.stdout), (3, f"missing {page}\n"), r.stderr)

    def test_a_batch_whose_link_leads_nowhere_is_not_missing(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        cold = self.tmp / "cold/buffer/dlc_cold"
        (self.root / "buffer").mkdir()
        (self.root / "buffer/dlc_cold").symlink_to(cold)
        pages = "nbu_gage/sn1/1890-05-03/1/7", "dlc_cold/sn1/1890-05-03/1/7"
        self.assert_stopped(self.run_push(*pages), "leads nowhere")
        cold.mkdir(parents=True)
        self.assertEqual(self.run_push(*pages).returncode, 3)

    def test_many_missing_pages_stop_the_run(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/100", "jp2")
        pages = [f"nbu_gage/sn1/1890-05-03/1/{n}" for n in range(100, 122)]
        r = self.run_push(*pages[:-1])
        self.assertEqual((r.returncode, r.stdout.count("missing ")), (3, 20), r.stderr)
        self.log.unlink()
        self.assert_stopped(self.run_push(*pages), "21 of 22 scans are missing")
        # The scans are really lost: an operator says so.
        self.env["USNM_PUSH_MAX_MISSING"] = "21"
        r = self.run_push(*pages)
        self.assertEqual((r.returncode, r.stdout.count("missing ")), (3, 21), r.stderr)
        self.env["USNM_PUSH_MAX_MISSING"] = "all"
        self.assertEqual(self.run_push(*pages).returncode, 1)

    def test_a_scan_without_its_sidecar_is_missing(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        (self.root / "keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json").unlink()
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(r.stdout.splitlines(), ["missing nbu_gage/sn1/1890-05-03/1/7"])

    def test_a_buffer_scan_goes_up_under_its_keep_name(self):
        # #1055: the fetcher files a queued OCR request's scan in its buffer set.
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", cache_set="buffer")
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2"])
        uploads = [line for line in self.log.read_text().splitlines() if " upload " in line]
        self.assertEqual(len(uploads), 2)
        self.assertIn(f"--name scans/keep/nbu_gage/sn1/1890-05-03/1/7.jp2 --file {self.root}/buffer/", uploads[0])
        self.assertIn("--name scans/keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json ", uploads[1])

    def test_keep_wins_over_buffer(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jpg", cache_set="buffer")
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.stdout.splitlines(), ["pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2"])
        self.assertIn(f"--file {self.root}/keep/", self.log.read_text())
        self.assertNotIn("/buffer/", self.log.read_text())

    def test_to_onprem_sends_a_tar_to_the_step_command_and_nothing_to_azure(self):
        # #1116: the scans go to the BOINC host over the controller's step command.
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", cache_set="buffer", data=b"buffer scan")
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jpg", data=b"keep scan")
        step = self.tmp / "step"
        got = self.tmp / "got.tar"
        args = self.tmp / "args"
        step.write_text(f'#!/usr/bin/env bash\necho "$*" > {args}\ncat > {got}\necho received >&2\n')
        step.chmod(0o755)
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8", "nbu_gage/sn1/1890-05-03/1/9",
                          extra=["--to-onprem", "--onprem-env", "prod", "--onprem-step-arg", str(step),
                                 "--onprem-step-arg", "--", "--manifest", str(self.tmp / "m.parquet")])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "pushed keep/nbu_gage/sn1/1890-05-03/1/8.jpg",
            "missing nbu_gage/sn1/1890-05-03/1/9"])
        self.assertEqual(args.read_text().split(),
                         ["--", "--env", "prod", "--target", "scans", "--step", "receive", "--wait-mins", "30"])
        with tarfile.open(got) as tar:
            files = {m.name: tar.extractfile(m).read() for m in tar if m.isreg()}
        self.assertEqual(set(files), {
            "keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json",
            "keep/nbu_gage/sn1/1890-05-03/1/8.jpg", "keep/nbu_gage/sn1/1890-05-03/1/8.jpg.json"})
        self.assertEqual(files["keep/nbu_gage/sn1/1890-05-03/1/7.jp2"], b"buffer scan")
        self.assertFalse(self.log.exists() and self.log.read_text().strip(), "nothing went to Azure")

    def test_to_onprem_fails_when_the_host_refuses(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        step = self.tmp / "step"
        step.write_text("#!/usr/bin/env bash\ncat > /dev/null\nexit 1\n")
        step.chmod(0o755)
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7", extra=["--to-onprem", "--onprem-step-arg", str(step)])
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("pushed", r.stdout)

    def stage_push(self, *pages, extra=()):
        stage = self.tmp / "stage"
        stage.mkdir(exist_ok=True)
        return stage, self.run_push(*pages, extra=["--to-onprem", "--onprem-stage", str(stage), *extra])

    def in_place(self, *pages, roots=None):
        extra = ["--skip-truncated"]
        extra += [arg for root in roots or [self.root] for arg in ("--in-place", str(root))]
        stage, r = self.stage_push(*pages, extra=extra)
        files = sorted(str(f.relative_to(stage)) for f in stage.rglob("*.jp*") if f.is_file())
        return files, r

    def test_in_place_leaves_the_scans_where_they_are(self):
        # #2653: the same lines and the same status, with nothing in the staging tree.
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", cache_set="buffer", data=b"buffer scan")
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jpg", data=b"keep scan")
        self.scan("nbu_gage/sn1/1890-05-03/1/10", "jp2", data=bytes.fromhex(JP2_VECTORS["cut short: no EOC"]["hex"]))
        pages = [f"nbu_gage/sn1/1890-05-03/1/{n}" for n in (7, 8, 9, 10)]
        before = {f: (f.read_bytes(), f.stat().st_ino) for f in self.root.rglob("*") if f.is_file()}
        files, r = self.in_place(*pages)
        self.assertEqual(files, [])
        self.assertIn("2 scans are read in place", r.stderr)
        _, staged = self.stage_push(*pages, extra=["--skip-truncated"])
        self.assertEqual((r.returncode, r.stdout), (staged.returncode, staged.stdout))
        self.assertEqual(r.returncode, 3)
        self.assertIn("pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2", r.stdout)
        self.assertIn("missing nbu_gage/sn1/1890-05-03/1/9", r.stdout)
        self.assertIn("truncated nbu_gage/sn1/1890-05-03/1/10", r.stdout)
        self.assertEqual(before, {f: (f.read_bytes(), f.stat().st_ino)
                                  for f in self.root.rglob("*") if f.is_file()})

    def test_in_place_stages_what_the_boinc_host_cannot_read_there(self):
        # A batch the cold mover moved is a link into the other root: read in place only when that
        # root is named too. A Penn State page is always staged.
        cold = self.tmp / "cold"
        self.scan("dlc_cold/sn1/1890-05-03/1/7", "jp2", cache_set="buffer")
        self.scan("dlc_here/sn1/1890-05-03/1/7", "jp2", cache_set="buffer")
        self.scan("psu_ada/sn1/1890-05-03/1/7", "jp2")
        (cold / "buffer").mkdir(parents=True)
        (self.root / "buffer/dlc_cold").rename(cold / "buffer/dlc_cold")
        (self.root / "buffer/dlc_cold").symlink_to(cold / "buffer/dlc_cold")
        pages = [f"{batch}/sn1/1890-05-03/1/7" for batch in ("dlc_cold", "dlc_here", "psu_ada")]

        def names(batch):
            return [f"keep/{batch}/sn1/1890-05-03/1/7.jp2{end}" for end in ("", ".json")]
        files, r = self.in_place(*pages, roots=[self.root, cold])
        self.assertEqual((r.returncode, files), (0, names("psu_ada")), r.stderr)
        self.assertEqual(r.stdout.splitlines(), [f"pushed {names(b)[0]}" for b in ("dlc_cold", "dlc_here", "psu_ada")])
        # What a missing directory holds is not known, so every page is staged.
        files, r = self.in_place(*pages, roots=[self.root, self.tmp / "gone"])
        self.assertEqual((r.returncode, files), (0, sorted(sum(map(names, ("dlc_cold", "dlc_here", "psu_ada")), []))))
        self.assertIn("is not there", r.stderr)
        # A link elsewhere, and a page whose link leads to another page, are staged as well.
        other = self.root / "keep/dlc_link"
        other.symlink_to(cold / "buffer/dlc_cold")
        files, r = self.in_place("dlc_link/sn1/1890-05-03/1/7", roots=[self.root, cold])
        self.assertIn(names("dlc_link")[0], files, r.stderr)

    def test_in_place_stages_a_page_with_a_staged_copy_or_a_second_original(self):
        page = "dlc_a/sn1/1890-05-03/1/7"
        name = f"keep/{page}.jp2"
        self.scan(page, "jp2", data=b"new scan")
        stage = self.tmp / "stage"
        # The export reads a staged copy first, so an older one is replaced.
        (stage / name).parent.mkdir(parents=True)
        (stage / name).write_bytes(b"old scan")
        (stage / f"{name}.json").write_text("{}")
        _, r = self.in_place(page)
        self.assertEqual((r.returncode, (stage / name).read_bytes()), (0, b"new scan"), r.stderr)
        self.assertEqual((stage / f"{name}.json").read_bytes(), (self.root / f"{name}.json").read_bytes())
        shutil.rmtree(stage / "keep")
        self.assertEqual(self.in_place(page)[0], [])
        cold = self.tmp / "cold"
        (cold / "buffer" / page).parent.mkdir(parents=True)
        (cold / f"buffer/{page}.jp2").write_bytes(b"other scan")
        files, r = self.in_place(page, roots=[self.root, cold])
        self.assertEqual((files, (stage / name).read_bytes()), ([name, name + ".json"], b"new scan"), r.stderr)

    def test_in_place_looks_for_a_staged_copy_without_following_links(self):
        page = "dlc_a/sn1/1890-05-03/1/7"
        self.scan(page, "jp2")
        outside, stage = self.tmp / "outside", self.tmp / "stage"
        there = outside / "sn1/1890-05-03/1/7.jp2.json"
        there.parent.mkdir(parents=True)
        there.write_bytes(b"not staged")
        (stage / "keep").mkdir(parents=True)
        (stage / "keep/dlc_a").symlink_to(outside)
        _, r = self.in_place(page)
        self.assertEqual((r.returncode, there.read_bytes()), (0, b"not staged"), r.stderr)
        self.assertEqual([p.name for p in there.parent.iterdir()], ["7.jp2.json"])
        # Looking makes no directory either.
        (stage / "keep/dlc_a").unlink()
        _, r = self.in_place(page)
        self.assertEqual((r.returncode, list((stage / "keep").iterdir())), (0, []), r.stderr)

    def test_in_place_stages_a_page_that_another_run_was_staging(self):
        # The other run holds the lock and has not named its older copy yet when this push looks.
        page = "dlc_a/sn1/1890-05-03/1/7"
        self.scan(page, "jp2", data=b"new scan")
        self.scan("dlc_a/sn1/1890-05-03/1/8", "jp2")
        stage = self.tmp / "stage"
        stage.mkdir()
        staged = stage / f"keep/{page}.jp2"
        with open(stage / ".stage-scans.lock", "w") as held, \
                concurrent.futures.ThreadPoolExecutor(1) as pool:
            fcntl.lockf(held, fcntl.LOCK_EX)
            push = pool.submit(self.in_place, page, "dlc_a/sn1/1890-05-03/1/8")
            time.sleep(1.5)
            self.assertFalse(push.done(), "the push went on while the stage was locked")
            staged.parent.mkdir(parents=True)
            staged.write_bytes(b"old scan")
            Path(f"{staged}.json").write_text("{}")
            fcntl.lockf(held, fcntl.LOCK_UN)
            files, r = push.result(timeout=60)
        self.assertEqual((r.returncode, files), (0, [f"keep/{page}.jp2", f"keep/{page}.jp2.json"]), r.stderr)
        self.assertEqual(staged.read_bytes(), b"new scan")
        self.assertEqual(Path(f"{staged}.json").read_bytes(), (self.root / f"keep/{page}.jp2.json").read_bytes())

    def test_in_place_stages_a_page_whose_second_sidecar_differs(self):
        # The same scan under two names, each with a sidecar of its own: the export refuses the two.
        page = "dlc_a/sn1/1890-05-03/1/7"
        name = f"keep/{page}.jp2"
        self.scan(page, "jp2", data=b"scan")
        cold = self.tmp / "cold"
        second = cold / f"buffer/{page}.jp2"
        second.parent.mkdir(parents=True)
        os.link(self.root / name, second)
        Path(f"{second}.json").write_text('{"other": 1}')
        files, r = self.in_place(page, roots=[self.root, cold])
        self.assertEqual((r.returncode, files), (0, [name, name + ".json"]), r.stderr)

    def test_in_place_keeps_the_size_limits_of_staging(self):
        page = "dlc_a/sn1/1890-05-03/1/7"
        name = f"keep/{page}.jp2"
        for over, size in ((name, (64 << 20) + 1), (name + ".json", (64 << 10) + 1)):
            with self.subTest(over=over):
                self.scan(page, "jp2", data=b"scan")
                shutil.rmtree(self.tmp / "stage", ignore_errors=True)
                os.truncate(self.root / over, size)
                files, r = self.in_place(page)
                self.assertNotEqual(r.returncode, 0)
                self.assertNotIn("pushed", r.stdout)
                self.assertNotIn(over, files)

    def test_in_place_still_prunes_when_nothing_is_staged(self):
        page = "dlc_a/sn1/1890-05-03/1/7"
        self.scan(page, "jp2")
        stage = self.tmp / "stage"
        old = stage / "keep/dlc_old/sn1/1890-05-03/1/1.jp2"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"old")
        long_ago = time.time() - 30 * 86400
        os.utime(old, (long_ago, long_ago))
        files, r = self.in_place(page)
        self.assertEqual((r.returncode, files), (0, []), r.stderr)
        self.assertIn("pruned 1", r.stderr)
        # A recent prune is enough.
        _, r = self.in_place(page)
        self.assertNotIn("pruned", r.stderr)

    def test_in_place_needs_a_stage_and_absolute_directories(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        page = "nbu_gage/sn1/1890-05-03/1/7"
        for root in ("scans", "/", "/a/../b", "/a b"):
            with self.subTest(root=root):
                files, r = self.in_place(page, roots=[root])
                self.assertEqual((r.returncode, r.stdout, files), (1, "", []))
        r = self.run_push(page, extra=["--to-onprem", "--onprem-step-arg", "true", "--in-place", str(self.root)])
        self.assertIn("--in-place goes with --onprem-stage", r.stderr)

    def test_onprem_stage_copies_the_scans_here_and_sends_nothing(self):
        # The staging tree is a directory on this machine: no tar, no step command, no Azure.
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", cache_set="buffer", data=b"buffer scan")
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jpg", data=b"keep scan")
        old = time.time() - 30 * 86400
        os.utime(self.root / "keep/nbu_gage/sn1/1890-05-03/1/8.jpg", (old, old))
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8",
                                   "nbu_gage/sn1/1890-05-03/1/9")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "pushed keep/nbu_gage/sn1/1890-05-03/1/8.jpg",
            "missing nbu_gage/sn1/1890-05-03/1/9"])
        self.assertIn("staged 4 files", r.stderr)
        files = {str(f.relative_to(stage)): f.read_bytes() for f in stage.rglob("*")
                 if f.is_file() and not f.name.startswith(".")}
        self.assertEqual(set(files), {
            "keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json",
            "keep/nbu_gage/sn1/1890-05-03/1/8.jpg", "keep/nbu_gage/sn1/1890-05-03/1/8.jpg.json"})
        self.assertEqual(files["keep/nbu_gage/sn1/1890-05-03/1/7.jp2"], b"buffer scan")
        self.assertEqual(files["keep/nbu_gage/sn1/1890-05-03/1/8.jpg"], b"keep scan")
        self.assertEqual(json.loads(files["keep/nbu_gage/sn1/1890-05-03/1/8.jpg.json"])["bytes"], 9)
        # A staged file is as old as its staging, whatever the scan's age: the prune goes by it.
        staged = stage / "keep/nbu_gage/sn1/1890-05-03/1/8.jpg"
        self.assertGreater(staged.stat().st_mtime, time.time() - 600)
        self.assertEqual(staged.stat().st_mode & 0o777, 0o644)
        self.assertEqual([f.name for f in stage.rglob("*.tmp-*")], [])
        self.assertFalse(self.log.exists() and self.log.read_text().strip(), "nothing went to Azure")

    def test_onprem_stage_stages_a_page_again_over_its_old_copy(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", data=b"scan")
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 0, r.stderr)
        staged = stage / "keep/nbu_gage/sn1/1890-05-03/1/7.jp2"
        old = time.time() - 3 * 86400
        os.utime(staged, (old, old))
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(staged.read_bytes(), b"scan")
        self.assertGreater(staged.stat().st_mtime, time.time() - 600)

    def test_onprem_stage_prunes_old_staged_files_when_no_prune_is_recent(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        stage = self.tmp / "stage"
        stale = stage / "keep/nbu_gage/sn1/1880-01-01/1/1.jp2"
        fresh = stage / "loc-alto/sn1/1880/01/01/ed-1/seq-1/ocr.xml"
        for f, age in ((stale, 5), (fresh, 3)):
            f.parent.mkdir(parents=True)
            f.write_bytes(b"x")
            os.utime(f, (time.time() - age * 86400,) * 2)
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pruned 1", r.stderr)
        self.assertFalse(stale.exists())
        self.assertFalse(stale.parent.parent.exists(), "the emptied directories go too")
        self.assertTrue(fresh.exists())
        self.assertTrue((stage / "keep/nbu_gage/sn1/1890-05-03/1/7.jp2").exists())
        # Within 6 hours the walk is not repeated.
        os.utime(stage / ".stage-scans.pruned", (time.time() - 5 * 3600,) * 2)
        os.utime(fresh, (time.time() - 5 * 86400,) * 2)
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pruned 0", r.stderr)
        self.assertTrue(fresh.exists())
        # Past them, with no other prune since, a push does it.
        os.utime(stage / ".stage-scans.pruned", (time.time() - 7 * 3600,) * 2)
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pruned 1", r.stderr)
        self.assertFalse(fresh.exists())

    def prune_only(self, stage, *extra):
        return subprocess.run([sys.executable, str(STAGE_SCANS), "--stage", str(stage), "--prune-only", *extra],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def test_prune_only_deletes_old_files_and_empty_directories(self):
        stage = self.tmp / "stage"
        old = [stage / "keep/nbu_a/sn1/1880-01-01/1/1.jp2", stage / "keep/nbu_b/sn1/1880-01-01/1/1.jp2",
               stage / "keep/loose.jp2", stage / "manifests/old.txt"]
        kept = [stage / "keep/nbu_b/sn1/1880-01-01/1/2.jp2", stage / "scan-confirmed/x"]
        outside = self.tmp / "outside.jp2"
        for f in (*old, *kept, outside):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
            os.utime(f, (time.time() - (3 if f == kept[0] else 5) * 86400,) * 2)
        (stage / "keep/linked").symlink_to(self.tmp / "elsewhere")
        (self.tmp / "elsewhere").mkdir()
        os.link(outside, self.tmp / "elsewhere/old.jp2")
        r = self.prune_only(stage)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pruned 4", r.stderr)
        self.assertEqual([f for f in old if f.exists()], [])
        self.assertTrue(all(f.exists() for f in kept))
        self.assertFalse((stage / "keep/nbu_a").exists())
        self.assertTrue((stage / "keep").is_dir())
        self.assertTrue((self.tmp / "elsewhere/old.jp2").exists(), "a symbolic link is not followed")
        self.assertLess(time.time() - (stage / ".stage-scans.pruned").stat().st_mtime, 600)

    @unittest.skipIf(os.geteuid() == 0, "root reads and deletes in any directory")
    def test_prune_only_goes_on_past_a_failure_and_reports_it(self):
        stage = self.tmp / "stage"
        old = [stage / f"keep/nbu_{b}/1.jp2" for b in ("a/sn1", "b/sn0", "b/sn1", "b/sn2", "c/sn1")]
        for f in old:
            f.parent.mkdir(parents=True)
            f.write_bytes(b"x")
            os.utime(f, (time.time() - 5 * 86400,) * 2)
        old[2].parent.chmod(0o555)  # its file cannot be deleted
        self.addCleanup(old[2].parent.chmod, 0o755)
        r = self.prune_only(stage)
        self.assertEqual(r.returncode, 1)
        # The count holds the files deleted before the failure and after it, in the same batch too.
        self.assertIn("pruned 4", r.stderr)
        self.assertIn("warning: the prune failed at 1 places", r.stderr)
        self.assertEqual([f.exists() for f in old], [False, False, True, False, False])
        self.assertFalse((stage / ".stage-scans.pruned").exists())

    def test_prune_only_takes_the_lock_for_one_line_box_page_at_a_time(self):
        stage = self.tmp / "stage"
        for page in range(3):
            f = stage / f"line-boxes/ghn/p{page}/boxes.jsonl"
            f.parent.mkdir(parents=True)
            f.write_bytes(b"x")
            os.utime(f, (time.time() - (5 if page else 3) * 86400,) * 2)
        spec = importlib.util.spec_from_file_location("stage_scans", STAGE_SCANS)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        seen = []

        @contextlib.contextmanager
        def locked():
            before = {p.name for p in (stage / "line-boxes/ghn").iterdir()}
            yield
            seen.append(len(before - {p.name for p in (stage / "line-boxes/ghn").iterdir()}))

        self.assertEqual(module.Stage(str(stage)).prune(time.time(), locked), (2, True))
        self.assertEqual(sorted(seen), [0, 0, 1, 1])
        self.assertTrue((stage / "line-boxes/ghn/p0/boxes.jsonl").exists())

    def test_prune_only_waits_for_the_lock(self):
        stage = self.tmp / "stage"
        old = stage / "keep/nbu_a/sn1/1880-01-01/1/1.jp2"
        old.parent.mkdir(parents=True)
        old.write_bytes(b"x")
        os.utime(old, (time.time() - 5 * 86400,) * 2)
        with open(stage / ".stage-scans.lock", "w") as held:
            fcntl.lockf(held, fcntl.LOCK_EX)
            run = subprocess.Popen([sys.executable, str(STAGE_SCANS), "--stage", str(stage), "--prune-only"],
                                   stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            with self.assertRaises(subprocess.TimeoutExpired):
                run.wait(1)
            self.assertTrue(old.exists())
            fcntl.lockf(held, fcntl.LOCK_UN)
            self.assertIn("pruned 1", run.communicate(timeout=60)[1])
        self.assertEqual(run.returncode, 0)
        self.assertFalse(old.exists())

    def test_prune_only_and_no_prune_exclude_each_other(self):
        (self.tmp / "stage").mkdir()
        r = self.prune_only(self.tmp / "stage", "--no-prune")
        self.assertEqual(r.returncode, 1)
        self.assertIn("exclude each other", r.stderr)

    def test_onprem_stage_fails_when_a_scan_cannot_be_staged(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jp2")
        stage = self.tmp / "stage"
        (stage / "keep/nbu_gage/sn1").mkdir(parents=True)
        (stage / "keep/nbu_gage/sn1/1890-05-03").write_text("a file where a directory goes")
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertIn("were not staged", r.stderr)

    def test_onprem_stage_keeps_a_cut_short_jp2_out(self):
        cut = JP2_VECTORS["cut short: no EOC"]
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", data=bytes.fromhex(cut["hex"]))
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jp2", data=bytes.fromhex(JP2_VECTORS["complete: one tile"]["hex"]))
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8",
                                   extra=["--skip-truncated"])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertFalse((stage / "keep/nbu_gage/sn1/1890-05-03/1/7.jp2").exists())
        self.assertTrue((stage / "keep/nbu_gage/sn1/1890-05-03/1/8.jp2").exists())

    def test_onprem_stage_follows_no_symbolic_link_in_the_stage(self):
        # The BOINC host can write the stage too: a link it puts there must not send a file
        # this run writes, or a prune's delete, anywhere else.
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", data=b"scan")
        self.scan("nbu_gage/sn2/1890-05-03/1/7", "jp2", data=b"scan")
        stage = self.tmp / "stage"
        outside = self.tmp / "outside"
        victim = outside / "victim"
        old = outside / "kept/old.jp2"
        old.parent.mkdir(parents=True)
        for f in (victim, old):
            f.write_bytes(b"not a scan")
            os.utime(f, (time.time() - 9 * 86400,) * 2)
        # A link where the scan goes is replaced by the scan, and what it pointed at is left.
        named = stage / "keep/nbu_gage/sn1/1890-05-03/1/7.jp2"
        named.parent.mkdir(parents=True)
        named.symlink_to(victim)
        # A link to a directory among the staged ones is not walked by the prune.
        (stage / "keep/linked").symlink_to(outside / "kept")
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(named.is_symlink())
        self.assertEqual(named.read_bytes(), b"scan")
        self.assertEqual(victim.read_bytes(), b"not a scan")
        self.assertTrue(old.exists())
        # A link where a directory goes: the scan is refused, and nothing is written through it.
        (stage / "keep/nbu_gage/sn2").symlink_to(outside)
        stage, r = self.stage_push("nbu_gage/sn2/1890-05-03/1/7")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("were not staged", r.stderr)
        self.assertEqual(sorted(f.name for f in outside.iterdir()), ["kept", "victim"])
        # A link where the lock goes: the run stops before it writes anything.
        (stage / ".stage-scans.lock").unlink()
        (stage / ".stage-scans.lock").symlink_to(victim)
        named.unlink()
        stage, r = self.stage_push("nbu_gage/sn1/1890-05-03/1/7")
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(named.exists())
        self.assertEqual(victim.read_bytes(), b"not a scan")

    def test_onprem_stage_waits_for_the_lock_the_receive_step_holds(self):
        # The receive step on the BOINC host holds a POSIX lock on this file while it writes and
        # prunes the same tree over NFS (boinc/scripts/onprem-step.sh).
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        stage = self.tmp / "stage"
        stage.mkdir()
        with open(stage / ".stage-scans.lock", "w") as held, \
                concurrent.futures.ThreadPoolExecutor(1) as pool:
            fcntl.lockf(held, fcntl.LOCK_EX)
            push = pool.submit(self.stage_push, "nbu_gage/sn1/1890-05-03/1/7")
            time.sleep(1.5)
            self.assertFalse(push.done(), "the push went on while the stage was locked")
            self.assertFalse((stage / "keep").exists())
            fcntl.lockf(held, fcntl.LOCK_UN)
            stage, r = push.result(timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((stage / "keep/nbu_gage/sn1/1890-05-03/1/7.jp2").exists())

    def test_onprem_stage_argument_checks(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2")
        page = "nbu_gage/sn1/1890-05-03/1/7"
        for extra, said in (
            (["--onprem-stage", str(self.tmp)], "goes with --to-onprem"),
            (["--to-onprem", "--onprem-stage", "stage"], "absolute directory"),
            (["--to-onprem", "--onprem-stage", str(self.tmp / "none")], "not a directory here"),
            (["--to-onprem", "--onprem-stage", str(self.tmp), "--onprem-step-arg", "ssh"], "no --onprem-step-arg"),
        ):
            r = self.run_push(page, extra=extra)
            self.assertEqual(r.returncode, 1, extra)
            self.assertIn(said, r.stderr)
        r = self.run_push(page, extra=["--to-onprem", "--onprem-stage", str(self.tmp / "none"), "--what-if"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"would stage 1 scans in {self.tmp / 'none'}", r.stdout)

    def test_skip_truncated_names_a_jp2_cut_short_at_loc_and_pushes_the_rest(self):
        complete = JP2_VECTORS["encoded 16x16 tiles: complete"]
        cut = JP2_VECTORS["encoded 16x16 tiles: jp2c box to end of file, last 9 bytes cut"]
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", data=bytes.fromhex(complete["hex"]))
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jp2", cache_set="buffer", data=bytes.fromhex(cut["hex"]))
        self.scan("nbu_gage/sn1/1890-05-03/1/9", "jpg", data=b"not a JP2, not checked")
        pages = ["nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8", "nbu_gage/sn1/1890-05-03/1/9",
                 "nbu_gage/sn1/1890-05-03/1/10"]
        r = self.run_push(*pages, extra=["--skip-truncated"])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "pushed keep/nbu_gage/sn1/1890-05-03/1/9.jpg",
            "missing nbu_gage/sn1/1890-05-03/1/10",
            f"truncated nbu_gage/sn1/1890-05-03/1/8 {cut['reason']}"])
        uploads = [line for line in self.log.read_text().splitlines() if " upload " in line]
        self.assertEqual(len(uploads), 4)
        self.assertNotIn("/8.jp2", "".join(uploads))
        # Without the flag the cut-short scan goes up as before.
        self.log.unlink()
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/8")
        self.assertEqual((r.returncode, r.stdout.splitlines()), (0, ["pushed keep/nbu_gage/sn1/1890-05-03/1/8.jp2"]))

    def test_skip_truncated_keeps_a_cut_short_jp2_out_of_the_onprem_tar(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", data=bytes.fromhex(JP2_VECTORS["complete: one tile"]["hex"]))
        cut = JP2_VECTORS["cut short: no EOC"]
        self.scan("nbu_gage/sn1/1890-05-03/1/8", "jp2", data=bytes.fromhex(cut["hex"]))
        step, got = self.tmp / "step", self.tmp / "got.tar"
        step.write_text(f"#!/usr/bin/env bash\ncat > {got}\n")
        step.chmod(0o755)
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8",
                          extra=["--skip-truncated", "--to-onprem", "--onprem-step-arg", str(step)])
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(r.stdout.splitlines(), [
            "pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2", f"truncated nbu_gage/sn1/1890-05-03/1/8 {cut['reason']}"])
        with tarfile.open(got) as tar:
            self.assertEqual({m.name for m in tar if m.isreg()},
                             {"keep/nbu_gage/sn1/1890-05-03/1/7.jp2", "keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json"})

    def test_skip_truncated_judges_only_a_jp2_that_is_what_its_sidecar_records(self):
        # A copy cut short here, of a complete file LoC holds, is no verdict on LoC's: it goes
        # up as before, and export's check against the sidecar stops it.
        complete = bytes.fromhex(JP2_VECTORS["complete: one tile"]["hex"])
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", data=complete[:-9], fetched=complete)
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7", extra=["--skip-truncated"])
        self.assertEqual((r.returncode, r.stdout.splitlines()), (0, ["pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2"]))
        self.assertIn(f"keep/nbu_gage/sn1/1890-05-03/1/7.jp2 doesn't match its sidecar (it is {len(complete) - 9} "
                      f"bytes; its sidecar says {len(complete)}); not checked", r.stderr)

    def test_skip_truncated_with_nothing_cut_short_pushes_everything(self):
        self.scan("nbu_gage/sn1/1890-05-03/1/7", "jp2", data=bytes.fromhex(JP2_VECTORS["complete: one tile"]["hex"]))
        r = self.run_push("nbu_gage/sn1/1890-05-03/1/7", extra=["--skip-truncated"])
        self.assertEqual((r.returncode, r.stdout.splitlines()), (0, ["pushed keep/nbu_gage/sn1/1890-05-03/1/7.jp2"]))

    def journaled(self, page, **other):
        """--journaled-scan for the job made from the scan that `page` has now."""
        side = {**json.loads(next(self.root.glob(f"*/{page}.*.json")).read_text()), **other}
        fields = [side["loc_url"], side["iiif_base"], side["sha256"], side["bytes"], side.get("md5") or ""]
        digest = hashlib.sha256("".join(f"{field}\n" for field in fields).encode()).hexdigest()
        return ["--journaled-scan", f"{page}={digest}"]

    def test_a_scan_that_is_not_the_jobs_replaces_no_staged_copy(self):
        # #1698: the page's job was made from the scan that is staged.
        page, other = "nbu_gage/sn1/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1/8"
        for n in (page, other):
            self.scan(n, "jp2")
        job = self.journaled(page)
        pushed = [f"pushed keep/{page}.jp2", f"pushed keep/{other}.jp2"]
        for _ in range(2):  # the same scan is staged again
            stage, r = self.stage_push(page, other, extra=job)
            self.assertEqual((r.returncode, r.stdout.splitlines()), (0, pushed), r.stderr)
        staged = stage / f"keep/{page}.jp2"
        before = staged.stat()
        self.scan(page, "jp2", data=b"another")
        sidecar = self.root / f"keep/{page}.jp2.json"
        cases = {"another scan": sidecar.read_text()}
        self.scan(page, "jp2", data=b"another", fetched=b"scan")
        cases["another file beside the job's sidecar"] = sidecar.read_text()
        for name, side in cases.items():
            with self.subTest(name):
                sidecar.write_text(side)
                stage, r = self.stage_push(page, other, extra=job)
                self.assertEqual((r.returncode, r.stdout.splitlines()), (3, [pushed[1], f"changed {page}"]), r.stderr)
        self.scan(page, "jp2")
        good = json.loads(sidecar.read_text())
        for name, side in (("another address", json.dumps({**good, "loc_url": "https://tile.example/other"})),
                           ("a sidecar that can't be read", "{")):
            with self.subTest(name):
                sidecar.write_text(side)
                stage, r = self.stage_push(page, other, extra=job)
                self.assertEqual((r.returncode, r.stdout.splitlines()), (3, [pushed[1], f"changed {page}"]), r.stderr)
        self.assertEqual(staged.read_bytes(), b"scan")
        self.assertEqual((staged.stat().st_ino, staged.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        # Nothing is uploaded either, and a page alone is no sign of a store that is gone.
        r = self.run_push(page, extra=job)
        self.assertEqual((r.returncode, r.stdout), (3, f"changed {page}\n"), r.stderr)
        self.assertFalse(self.log.exists())

    def test_the_jobs_scan_is_taken_from_wherever_the_store_has_it(self):
        # Another scan is at the preferred name, and the job's is at one of the others.
        page = "dlc_a/sn1/1890-05-03/1/7"
        for cache_set, ext in (("keep", "jpg"), ("buffer", "jp2"), ("buffer", "jpg")):
            with self.subTest(cache_set=cache_set, ext=ext):
                shutil.rmtree(self.root, ignore_errors=True)
                shutil.rmtree(self.tmp / "stage", ignore_errors=True)
                self.scan(page, ext, cache_set=cache_set, data=b"the job's")
                job = self.journaled(page)
                self.scan(page, "jp2", data=b"another")
                if ext == "jp2":
                    self.scan(page, "jpg", data=b"a third")
                name = f"keep/{page}.{ext}"
                side = (self.root / cache_set / f"{page}.{ext}.json").read_bytes()
                # A keep/ name that the export could take for another original is staged.
                for extra in ([], ["--in-place", str(self.root)]):
                    stage, r = self.stage_push(page, extra=[*job, *extra])
                    self.assertEqual((r.returncode, r.stdout), (0, f"pushed {name}\n"), r.stderr)
                self.assertEqual((stage / name).read_bytes(), b"the job's")
                self.assertEqual((stage / f"{name}.json").read_bytes(), side)
                self.assertEqual(self.sent(page, extra=job), (0, f"pushed {name}\n", {
                    name: b"the job's", f"{name}.json": side}))
                # Without the job's scan anywhere the page is held.
                (self.root / cache_set / f"{page}.{ext}").unlink()
                _, r = self.stage_push(page, extra=job)
                self.assertEqual((r.returncode, r.stdout), (3, f"changed {page}\n"), r.stderr)
                self.assertEqual((stage / name).read_bytes(), b"the job's")

    def sent(self, *pages, extra=()):
        """Status, stdout and the files of a push over the step command."""
        step, got = self.tmp / "step", self.tmp / "got.tar"
        step.write_text(f"#!/usr/bin/env bash\ncat > {got}\n")
        step.chmod(0o755)
        got.unlink(missing_ok=True)
        r = self.run_push(*pages, extra=["--to-onprem", "--onprem-step-arg", str(step), *extra])
        files = {}
        if got.exists():
            with tarfile.open(got) as tar:
                files = {m.name: tar.extractfile(m).read() for m in tar if m.isreg()}
        return r.returncode, r.stdout, files

    def test_a_scan_replaced_while_the_push_waits_to_stage_replaces_no_staged_copy(self):
        page, other = "dlc_a/sn1/1890-05-03/1/7", "dlc_a/sn1/1890-05-03/1/8"
        for in_place in ([], ["--in-place", str(self.root)]):
            with self.subTest(in_place=in_place):
                for n in (page, other):
                    self.scan(n, "jp2")
                job = self.journaled(page)
                stage, r = self.stage_push(page, other, extra=job)
                self.assertEqual(r.returncode, 0, r.stderr)
                staged = [stage / f"keep/{page}.jp2", stage / f"keep/{page}.jp2.json"]
                before = [(f.read_bytes(), f.stat().st_ino) for f in staged]
                with open(stage / ".stage-scans.lock", "w") as held, \
                        concurrent.futures.ThreadPoolExecutor(1) as pool:
                    fcntl.lockf(held, fcntl.LOCK_EX)
                    push = pool.submit(self.stage_push, page, other, extra=[*job, *in_place])
                    time.sleep(1.5)
                    self.assertFalse(push.done(), "the push went on while the stage was locked")
                    self.scan(page, "jp2", data=b"another")
                    fcntl.lockf(held, fcntl.LOCK_UN)
                    _, r = push.result(timeout=60)
                self.assertEqual((r.returncode, r.stdout.splitlines()),
                                 (3, [f"pushed keep/{other}.jp2", f"changed {page}"]), r.stderr)
                self.assertEqual([(f.read_bytes(), f.stat().st_ino) for f in staged], before)
                self.assertEqual([f.name for f in stage.rglob("*.tmp-*")], [])

    def test_a_scan_replaced_while_it_is_sent_is_sent_as_it_was_checked(self):
        # tar and az here replace the scan in the cache before they read anything.
        page = "dlc_a/sn1/1890-05-03/1/7"
        name = f"keep/{page}.jp2"
        self.scan(page, "jp2")
        job = self.journaled(page)
        side = (self.root / f"{name}.json").read_bytes()
        spare = self.tmp / "spare"
        swap = f'cp {spare}/7.jp2 {self.root / name}; cp {spare}/7.jp2.json {self.root / name}.json\n'
        self.scan(page, "jp2", data=b"new!")
        shutil.copytree((self.root / name).parent, spare)
        blobs = self.tmp / "blobs"
        blobs.mkdir()
        for tool, script in (
                ("tar", f'{swap}exec {shutil.which("tar")} "$@"\n'),
                ("az", f'{swap}[ "$3" = show ] && exit 1\n'
                       f'while [ $# -gt 0 ]; do [ "$1" = --file ] && cp "$2" {blobs}/; shift; done\n')):
            (self.tmp / "bin" / tool).write_text(f"#!/usr/bin/env bash\n{script}")
            (self.tmp / "bin" / tool).chmod(0o755)
        temp = self.tmp / "tmpdir"
        temp.mkdir()
        self.env["TMPDIR"] = str(temp)
        self.scan(page, "jp2")
        self.assertEqual(self.sent(page, extra=job),
                         (0, f"pushed {name}\n", {name: b"scan", f"{name}.json": side}))
        self.assertEqual((self.root / name).read_bytes(), b"new!")
        self.scan(page, "jp2")
        r = self.run_push(page, extra=job)
        self.assertEqual((r.returncode, r.stdout), (0, f"pushed {name}\n"), r.stderr)
        self.assertEqual({f.name: f.read_bytes() for f in blobs.iterdir()}, {"7.jp2": b"scan", "7.jp2.json": side})
        self.assertEqual(list(temp.iterdir()), [], "the checked copies are deleted")

    def test_a_file_over_the_limits_is_not_the_jobs_and_is_not_read(self):
        page = "dlc_a/sn1/1890-05-03/1/7"
        name = f"keep/{page}.jp2"
        self.scan(page, "jp2")
        job = self.journaled(page)
        side = (self.root / f"{name}.json").read_text()
        for over in (name, f"{name}.json"):
            with self.subTest(over=over):
                self.scan(page, "jp2")
                # Blanks after the JSON, so that only its size is wrong; a scan of 4 TiB with no data in it.
                if over == name:
                    os.truncate(self.root / name, 1 << 42)
                else:
                    (self.root / over).write_text(side + " " * (64 << 10))
                _, r = self.stage_push(page, extra=job)
                self.assertEqual((r.returncode, r.stdout), (3, f"changed {page}\n"), r.stderr)

    def test_a_scan_that_grows_while_it_is_checked_is_read_to_the_limit_only(self):
        spec = importlib.util.spec_from_file_location("stage_scans", STAGE_SCANS)
        stage_scans = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(stage_scans)
        page = "dlc_a/sn1/1890-05-03/1/7"
        self.scan(page, "jp2")
        digest = self.journaled(page)[1].partition("=")[2]
        path = self.root / f"keep/{page}.jp2"

        class Growing:
            """An open scan that has another block whenever it is read."""
            given = 0

            def __init__(self, file):
                self.fileno = file.fileno

            def read(self, size):
                self.given += size
                return bytes(size)
        with open(path, "rb") as scan, open(f"{path}.json", "rb") as side:
            self.assertTrue(stage_scans.is_journaled(scan, side, digest))
            side.seek(0)
            growing = Growing(scan)
            self.assertFalse(stage_scans.is_journaled(growing, side, digest))
        self.assertEqual(growing.given, (64 << 20) + (1 << 20))

    def test_a_journaled_scan_is_one_of_the_pages(self):
        page = "nbu_gage/sn1/1890-05-03/1/7"
        self.scan(page, "jp2")
        for value, why in ((f"{page}=abc", "is <page>=<sha256>"), (f"{page}9={'a' * 64}", "is not a --keep-page page")):
            self.assert_stopped(self.run_push(page, extra=["--journaled-scan", value]), why)

    def test_refuses_a_path_that_is_not_a_page(self):
        for bad in ("../x/y/1890-05-03/1/7", "nbu_gage/sn1/1890-05-03/1", "NBU/sn1/1890-05-03/1/7"):
            self.assertEqual(self.run_push(bad).returncode, 1, bad)


if __name__ == "__main__":
    unittest.main()
