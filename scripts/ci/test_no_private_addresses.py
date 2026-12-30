"""Tests for the check on private addresses, container and VM numbers, and private host names."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("no-private-addresses.sh")


def scan(files, names=""):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for name, content in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        return subprocess.run([str(SCRIPT), "--repo", str(root)], capture_output=True, text=True,
                              env={**os.environ, "USNM_PRIVATE_NAMES": names})


class PrivateAddresses(unittest.TestCase):
    def test_four_part_package_version_in_pip_freeze_is_not_an_address(self):
        version = ".".join(("10", "4", "0", "35"))
        result = scan({"data/pip-freeze.txt": f"nvidia-curand=={version}\n"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_addresses_and_other_text_are_still_checked(self):
        addresses = [
            ".".join(("10", "4", "0", "35")),
            ".".join(("172", "16", "2", "3")),
            ".".join(("192", "168", "4", "5")),
        ]
        cases = [
            ("data/pip-freeze.txt", f"--index-url=https://{addresses[0]}/simple\n"),
            ("data/pip-freeze.txt", f"package=={addresses[0]} # {addresses[1]}\n"),
            ("data/other.txt", f"package=={addresses[0]}\n"),
            ("data/pip-freeze.txt", f"package=={addresses[0]}\n{addresses[2]}\n"),
        ]
        for path, content in cases:
            with self.subTest(path=path, content=content):
                result = scan({path: content})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Private (RFC 1918) addresses", result.stdout)


class GuestNumbers(unittest.TestCase):
    def test_a_real_looking_number_fails(self):
        n = str(100 + 23)  # built here, so this file passes the check
        for text in (f"on CT {n}'s queue", f"CT{n}", f"VM-{n}.", f"LXC {n}", f"pct exec {n} -- ls", f"qm set {n} --name x",
                     f"pct create {n} x", f'["pct", "exec", "{n}"]', f"CTID={n}", f"SERVER_CT='{n}'", f"--ctid {n}",
                     f"--onprem-ct={n}", f'"--ctid", "{n}"', f'"ct": "{n}"', f"server_ct={n},", f"vmid: {n}"):
            with self.subTest(text=text):
                result = scan({"docs/a.md": text + "\n"})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("docs/a.md:1\n", result.stdout)

    def test_test_numbers_variables_and_other_words_pass(self):
        text = 'CT 912\npct exec 903 -- ls\npct exec "$CTID" -- ls\nVM 2\nact 123\nCT 1234\nabcCT100\n100 VMs\nCT 100a\nCTID=903\n--ctid 9237\ndirect 200\n"ct", 2\n'
        result = scan({"a.txt": text})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class PrivateNames(unittest.TestCase):
    NAMES = "node-a, lab.example\nnode-b"

    def test_a_name_fails_without_being_printed(self):
        for text in ("ssh root@node-a", "https://x.LAB.example:81/", "Node-B's disk", "node-a-mesh"):
            with self.subTest(text=text):
                result = scan({"b.md": f"first\n{text}\n"}, self.NAMES)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("b.md:2\n", result.stdout)
                self.assertNotIn(text, result.stdout + result.stderr)

    def test_a_name_beside_another_match_is_not_printed(self):
        for other in (".".join(("10", "4", "0", "35")), "CT " + str(100 + 23)):
            with self.subTest(other=other):
                result = scan({"b.md": f"node-a is {other}\n"}, self.NAMES)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertEqual(result.stdout.count("b.md:1\n"), 2)
                self.assertNotIn("node-a", result.stdout + result.stderr)

    def test_a_short_name_is_checked(self):
        self.assertEqual(scan({"b.md": "on gw now\n"}, "gw").returncode, 1)
        self.assertEqual(scan({"b.md": "gww\n"}, "gw x").returncode, 0)

    def test_longer_words_and_a_literal_dot_pass(self):
        result = scan({"b.md": "node-ab\nxnode-a\nlabxexample\n"}, self.NAMES)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("or host names", result.stdout)

    def test_without_names_it_says_they_were_not_checked(self):
        for names in ("", " ,\n"):
            result = scan({"b.md": "node-a\n"}, names)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("host names not checked", result.stdout)

    def test_a_malformed_name_stops_the_check_without_being_printed(self):
        result = scan({"b.md": "x\n"}, "node-a no(de")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("no(de", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
