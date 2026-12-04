"""Checks on the fetch service's units: python3 -m unittest -v
scripts/onprem/fetch/test_units.py. The files are read as text and compared
with the command line in main.rs, so a flag or setting renamed in one place
fails here."""

import os
import re
import shlex
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
MAIN = os.path.join(ROOT, "crates", "usnm-ocr-worker", "src", "main.rs")
UNITS = ("usnm-fetch@.service", "usnm-fetch@.timer", "usnm-fetch-alerts@.service", "usnm-fetch-alerts@.timer")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def unit(name):
    values = {}
    for raw in read(os.path.join(HERE, name)).splitlines():
        line = raw.strip()
        if line and not line.startswith(("#", "[")):
            key, _, value = line.partition("=")
            values.setdefault(key, []).append(value)
    return values


def fetch_command():
    """main.rs from the `fetch` subcommands to the next enum: their flags and settings."""
    return read(MAIN).split("enum FetchCommand {", 1)[1].split("\nenum ", 1)[0]


class UnitsTest(unittest.TestCase):
    def test_each_unit_runs_a_fetch_subcommand_for_its_instance_queue(self):
        source = read(MAIN)
        self.assertIn("struct FetchQueue", source)
        self.assertRegex(source.split("struct FetchQueue", 1)[1].split("}", 1)[0], r"\n\s+queue: String")
        for name, sub in (("usnm-fetch@.service", "Run"), ("usnm-fetch-alerts@.service", "Alerts")):
            words = shlex.split(unit(name)["ExecStart"][0])
            self.assertEqual(words, ["/usr/local/bin/usnm-ocr-worker", "fetch", sub.lower(), "--queue", "%i"])
            self.assertRegex(fetch_command(), r"\n    %s \{" % sub)

    def test_every_setting_a_unit_names_is_one_the_command_reads(self):
        known = set(re.findall(r'env = "(USNM_FETCH_[A-Z_]+)"', read(MAIN)))
        for name in ("usnm-fetch@.service", "usnm-fetch-alerts@.service"):
            named = set(re.findall(r"USNM_FETCH_[A-Z_]+", read(os.path.join(HERE, name))))
            self.assertTrue(named, name)
            self.assertEqual(named - known, set(), name)
        # The settings a pass can't start without are the ones the unit lists.
        run = fetch_command().split("\n    Run {", 1)[1].split("\n    },", 1)[0]
        required = {"USNM_FETCH_DB"}
        for args, kind in re.findall(r"#\[arg\((.*?)\)\]\s*\n\s*\w+: ([^,\n]+),", run, re.S):
            env = re.search(r'env = "(USNM_FETCH_[A-Z_]+)"', args)
            if env and "default_value" not in args and not kind.startswith("Option<"):
                required.add(env[1])
        listed = set(re.findall(r"USNM_FETCH_[A-Z_]+", read(os.path.join(HERE, "usnm-fetch@.service"))))
        self.assertEqual(required - listed, set())
        self.assertEqual(
            required,
            {"USNM_FETCH_DB", "USNM_FETCH_EGRESS", "USNM_FETCH_OWNER", "USNM_FETCH_PART_DIR", "USNM_FETCH_OUT",
             "USNM_FETCH_DEST_ROOTS"},
        )

    def test_a_pass_writes_only_where_the_installer_says(self):
        run = unit("usnm-fetch@.service")
        self.assertEqual(run["ProtectSystem"], ["strict"])
        # The directories are the host's: install.sh writes them to a drop-in.
        self.assertNotIn("ReadWritePaths", run)
        self.assertIn("ReadWritePaths=%s", read(os.path.join(HERE, "install.sh")))
        self.assertEqual(run["Restart"], ["no"])
        alerts = unit("usnm-fetch-alerts@.service")
        self.assertEqual(alerts["ProtectSystem"], ["strict"])
        self.assertNotIn("ReadWritePaths", alerts)

    def test_no_queue_name_makes_a_pass_read_another_units_settings(self):
        # A queue named `alerts` must not load the alert check's read-only settings.
        files = unit("usnm-fetch@.service")["EnvironmentFile"]
        self.assertEqual(files, ["/etc/usnm/fetch.env", "-/etc/usnm/fetch-queue-%i.env"])
        fixed = {"/etc/usnm/fetch.env", *unit("usnm-fetch-alerts@.service")["EnvironmentFile"]}
        for path in fixed:
            self.assertFalse(os.path.basename(path).startswith("fetch-queue-"), path)

    def test_a_failure_is_never_skipped_or_hidden(self):
        for name in ("usnm-fetch@.service", "usnm-fetch-alerts@.service"):
            values = unit(name)
            for key in values:
                self.assertFalse(key.startswith(("Condition", "Assert")), key)
            # `fetch alerts` exits 2 when it finds any: that has to fail the unit.
            self.assertNotIn("SuccessExitStatus", values)
            self.assertFalse(values["ExecStart"][0].startswith("-"))
        self.assertIn("std::process::ExitCode::from(2)", read(MAIN))

    def test_the_timers_start_their_own_instance_and_nothing_enables_them(self):
        for name in ("usnm-fetch@.timer", "usnm-fetch-alerts@.timer"):
            values = unit(name)
            self.assertEqual(values["WantedBy"], ["timers.target"])
            self.assertNotIn("Unit", values)  # the default: the service of the same name and instance
            self.assertTrue(values["OnCalendar"])
        script = read(os.path.join(HERE, "install.sh"))
        self.assertNotRegex(script, r"systemctl (enable|start|restart)")

    def test_the_installer_and_the_readme_name_every_unit(self):
        script, readme = read(os.path.join(HERE, "install.sh")), read(os.path.join(HERE, "README.md"))
        for name in UNITS:
            self.assertTrue(os.path.isfile(os.path.join(HERE, name)), name)
            self.assertIn(name, script)
            self.assertIn(name, readme)


if __name__ == "__main__":
    unittest.main()
