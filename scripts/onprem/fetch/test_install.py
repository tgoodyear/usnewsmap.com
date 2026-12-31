"""Fetch service installer tests in a private filesystem with stub account and systemd tools."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

HERE = Path(__file__).parent
UNITS = ("usnm-fetch@.service", "usnm-fetch@.timer", "usnm-fetch-alerts@.service", "usnm-fetch-alerts@.timer")
RELEASE = "ocr-worker-20261204-22c0164"


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="fetch-install-")
        self.addCleanup(self.tmp.cleanup)
        root = self.root = Path(self.tmp.name).resolve()
        self.stage = root / "stage"
        self.stage.mkdir()
        (root / "bin").mkdir()
        for directory in ("etc/systemd/system", "usr/local/bin", "data/in", "data/other"):
            (root / directory).mkdir(parents=True)
        self.dest, self.part = root / "data/in", root / "data/in/.part"
        self.sha = hashlib.sha256(b"binary").hexdigest()
        (self.stage / "usnm-ocr-worker").write_bytes(b"binary")
        for name in UNITS:
            (self.stage / name).write_text((HERE / name).read_text())
        self.calls = root / "calls"
        for name, body in {
            "id": 'if [ "${1:-}" = -u ]; then echo 0; fi',
            "getent": "exit 0",
            "chown": "exit 0",
            "runuser": '[ "${STUB_UNWRITABLE:-}" != "${6:-}" ]',
            # `stat -c %d PATH`: the filesystem a path is on.
            "stat": 'other=${STUB_OTHER_FS:-none}\n'
                    'case "${3:-}" in "$other"|"$other"/*) echo 2 ;; *) echo 1 ;; esac',
            "sha256sum": 'shasum -a 256 "$@" 2> /dev/null || /usr/bin/sha256sum "$@"',
            "install": 'args=(); skip=false\n'
                       'for a in "$@"; do\n'
                       '  if $skip; then skip=false; continue; fi\n'
                       '  case "$a" in -o|-g) skip=true ;; *) args+=("$a") ;; esac\n'
                       'done\n'
                       '/usr/bin/install "${args[@]}"',
            "systemctl": 'echo "$*" >> "$STUB_CALLS"\n'
                         'if [ "$1" = is-active ]; then [ -n "${STUB_ACTIVE:-}" ]; else exit 0; fi',
        }.items():
            path = root / "bin" / name
            path.write_text("#!/usr/bin/env bash\nset -eu\n" + body + "\n")
            path.chmod(0o755)
        script = (HERE / "install.sh").read_text()
        script = re.sub(r"(?<![\w<.])/(?:usr/local|etc|var)/", lambda match: str(root) + match[0], script)
        self.script = root / "install.sh"
        self.script.write_text(script)
        self.env = dict(os.environ, PATH=str(root / "bin") + os.pathsep + os.environ["PATH"],
                        STUB_CALLS=str(self.calls))

    def run_it(self, *args, roots=None, **env):
        roots = roots or [self.dest]
        return subprocess.run(
            ["bash", str(self.script), "--dir", str(self.stage), "--release", RELEASE,
             "--binary-sha256", self.sha, *[a for r in roots for a in ("--dest-root", str(r))],
             "--part-dir", str(self.part), *args],
            env=dict(self.env, **env), capture_output=True, text=True, check=False)

    def installed(self):
        return (self.root / "usr/local/bin/usnm-ocr-worker").exists()

    def test_dry_run_never_installs(self):
        result = self.run_it("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.installed())
        self.assertFalse(self.part.exists())
        self.assertFalse((self.root / "etc/usnm").exists())

    def test_installs_the_release_units_and_paths_and_starts_nothing(self):
        result = self.run_it()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        binary = self.root / "usr/local/bin/usnm-ocr-worker"
        self.assertEqual(binary.read_bytes(), b"binary")
        self.assertIn(f"/usr/local/lib/usnm-ocr-worker/{RELEASE}/", os.readlink(binary))
        for name in UNITS:
            self.assertEqual((self.root / "etc/systemd/system" / name).read_text(), (HERE / name).read_text())
        # One writable path: the part directory is inside it, on the same mount.
        paths = f"{self.dest}"
        dropin = (self.root / "etc/systemd/system/usnm-fetch@.service.d/paths.conf").read_text()
        self.assertIn(f"ReadWritePaths={paths}\n", dropin)
        self.assertIn(f"RequiresMountsFor={paths}\n", dropin)
        self.assertTrue(self.part.is_dir())
        env = (self.root / "etc/usnm/fetch.env").read_text()
        self.assertIn(f"USNM_FETCH_DEST_ROOTS={self.dest}\n", env)
        self.assertIn(f"USNM_FETCH_PART_DIR={self.part}\n", env)
        self.assertIn(f"USNM_FETCH_OUT={self.dest}\n", env)
        # No database location is written: the lines that would hold one are comments.
        for path in ("etc/usnm/fetch.env", "etc/usnm/fetch-alerts.env"):
            for line in (self.root / path).read_text().splitlines():
                self.assertTrue(line.startswith("#") or "postgres" not in line, line)
        self.assertIn("no pass or timer was started", result.stdout)
        calls = self.calls.read_text().splitlines()
        self.assertEqual([c.split()[0] for c in calls], ["is-active", "daemon-reload"])

    def test_a_second_run_with_another_release_keeps_the_settings(self):
        self.assertEqual(self.run_it().returncode, 0)
        envfile = self.root / "etc/usnm/fetch.env"
        envfile.write_text(envfile.read_text() + "USNM_FETCH_OWNER=one\n")
        (self.stage / "usnm-ocr-worker").write_bytes(b"newer")
        result = subprocess.run(
            ["bash", str(self.script), "--dir", str(self.stage), "--release", "ocr-worker-20261205-0123abc",
             "--binary-sha256", hashlib.sha256(b"newer").hexdigest(), "--dest-root", str(self.dest),
             "--part-dir", str(self.part)], env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "usr/local/bin/usnm-ocr-worker").read_bytes(), b"newer")
        self.assertIn("USNM_FETCH_OWNER=one\n", envfile.read_text())
        # The earlier release is still there to roll back to.
        self.assertEqual((self.root / "usr/local/lib/usnm-ocr-worker" / RELEASE / "usnm-ocr-worker").read_bytes(),
                         b"binary")

    def test_refuses_a_layout_a_hard_link_cannot_cross(self):
        # A finished download is hard-linked from the part directory to its name.
        result = self.run_it(roots=[self.dest, self.root / "data/other"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("give --dest-root once", result.stderr)
        self.part = self.root / "data/other/.part"
        result = self.run_it()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("inside the destination root", result.stderr)
        # A link inside the root to a directory outside it, made or still to make.
        (self.root / "data/in/link").symlink_to(self.root / "data/other")
        for part in ("data/in/link", "data/in/link/.part", "data/in/link/a/.part"):
            self.part = self.root / part
            result = self.run_it()
            self.assertNotEqual(result.returncode, 0, part)
            self.assertIn("link", result.stderr)
        self.assertFalse((self.root / "data/other/.part").exists())
        # A mount inside the root, with the part directory made or still to make.
        mount = self.root / "data/in/mount"
        mount.mkdir()
        for part in (mount, mount / ".part"):
            self.part = part
            result = self.run_it(STUB_OTHER_FS=str(mount))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("another filesystem", result.stderr)
        self.assertFalse(self.installed())
        self.assertFalse((self.root / "etc/usnm").exists())

    def test_checksum_mismatch_fails_before_changes(self):
        (self.stage / "usnm-ocr-worker").write_bytes(b"different")
        result = self.run_it()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("digest differs", result.stderr)
        self.assertFalse(self.installed())

    def test_a_running_pass_refuses_the_install(self):
        result = self.run_it(STUB_ACTIVE="yes")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(self.installed())

    def test_settings_for_other_directories_are_kept_and_refuse_the_install(self):
        (self.root / "etc/usnm").mkdir()
        envfile = self.root / "etc/usnm/fetch.env"
        envfile.write_text(f"USNM_FETCH_DEST_ROOTS=/elsewhere\nUSNM_FETCH_PART_DIR={self.part}\n")
        result = self.run_it()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("/elsewhere", envfile.read_text())
        self.assertFalse(self.installed())

    def test_refuses_directories_that_cannot_stand_in_a_unit_file(self):
        spaced = self.root / "data/with space"
        spaced.mkdir()
        for roots in ([spaced], [Path("relative/dir")], [self.root / "data/in/../other"], [self.root / "data/missing"]):
            result = self.run_it(roots=roots)
            self.assertNotEqual(result.returncode, 0, roots)
            self.assertFalse(self.installed())
        link = self.root / "data/link"
        link.symlink_to(self.dest)
        self.assertNotEqual(self.run_it(roots=[link]).returncode, 0)
        self.assertFalse(self.installed())

    def test_refuses_the_directories_that_protect_home_hides(self):
        self.assertIn("\nProtectHome=yes\n", (HERE / "usnm-fetch@.service").read_text())
        for root in ("/home", "/home/someone/scans", "/root", "/root/scans", "/run/user", "/run/user/1000/scans"):
            result = self.run_it("--dry-run", roots=[Path(root)])
            self.assertNotEqual(result.returncode, 0, root)
            self.assertIn("which the service can't see", result.stderr)
        # Only a whole directory name counts, so these get as far as not being there.
        for root in ("/homestead/missing", "/rooted/missing", "/data/home/missing"):
            self.assertIn("is not a directory", self.run_it("--dry-run", roots=[Path(root)]).stderr)

    def test_a_root_the_service_user_cannot_write_stops_before_the_binary_is_linked(self):
        result = self.run_it(STUB_UNWRITABLE=str(self.dest))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cannot write", result.stderr)
        self.assertFalse(self.installed())


if __name__ == "__main__":
    unittest.main()
