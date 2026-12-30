"""Tests for scripts/onprem/ingest-env.sh (#2532): python3 -m unittest -v
scripts/onprem/test_ingest_env.py. Needs bash and python3. Nothing here reaches Azure:
the settings are read from a directory of the test's own (USNM_SETTINGS_HOME, USNM_ENV_DIR),
and az is a stub that fails, so a setting the script looked up in the stack would stop it."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPT = os.path.join(HERE, "ingest-env.sh")
ENV = "dev"
QUEUE = ("postgres://queue.example/usnm_queue?user=ingest_producer"
         "&sslcert=/etc/usnm/queue/client.crt&sslkey=/etc/usnm/queue/client.key"
         "&sslrootcert=/etc/usnm/queue/ca.pem")
LOCAL = ("--queue", QUEUE, "--ocr-out", "/srv/lake/ocr-out", "--quarantine", "/srv/lake/ocr-quarantine")
STACK = (
    'AZURE_SUBSCRIPTION_ID="sub-1"\n'
    'SETTINGS_STORE_ENDPOINT=""\n'
    'STORAGE_ACCOUNT="lakeexample"\n'
    'COSMOS_ENDPOINT="https://cosmosexample.documents.azure.com/"\n'
    'APPLICATIONINSIGHTS_CONNECTION_STRING=""\n'
)
EXCHANGE = (
    'OCR_QUEUE_ENDPOINT="https://exchangeexample.queue.core.windows.net/"\n'
    'OCR_BLOB_ENDPOINT="https://exchangeexample.blob.core.windows.net/"\n'
)


class IngestEnv(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        with open(os.path.join(bin_dir, "az"), "w") as f:
            f.write("#!/bin/sh\necho 'az was called' >&2\nexit 1\n")
        os.chmod(os.path.join(bin_dir, "az"), 0o755)
        self.settings = os.path.join(self.tmp, "settings", ENV)
        os.makedirs(self.settings)
        env_dir = os.path.join(self.tmp, "env")
        os.mkdir(env_dir)
        shutil.copy(os.path.join(ROOT, "infra", "env", "schema.json"), env_dir)
        with open(os.path.join(env_dir, ENV + ".json"), "w") as f:
            # The canonical format env_settings.py checks: sorted keys, two-space indents.
            f.write(json.dumps({"USNM_OCR_BULK_VISIBLE_TARGET": "50000",
                                "USNM_OCR_BULK_WINDOW": "1000", "USNM_OCR_SEED_PLAN": "plan-1"},
                               indent=2, sort_keys=True) + "\n")
        self.env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"], "HOME": self.tmp,
                    "TMPDIR": self.tmp, "USNM_SETTINGS_HOME": os.path.dirname(self.settings),
                    "USNM_ENV_DIR": env_dir,
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self.stack(STACK + EXCHANGE)

    def stack(self, text):
        with open(os.path.join(self.settings, ".env"), "w") as f:
            f.write(text)

    def run_script(self, *args):
        return subprocess.run(["bash", SCRIPT, "--env", ENV, "--curated", "/srv/lake/curated", *args],
                              env=self.env, capture_output=True, text=True, check=False)

    def written(self, *args):
        r = self.run_script(*args)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = [line for line in r.stdout.splitlines() if not line.startswith("#")]
        return dict(line.split("=", 1) for line in lines)

    def refused(self, *args):
        r = self.run_script(*args)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertEqual(r.stdout, "")
        return r.stderr

    def test_azure_form_names_the_exchange_account(self):
        got = self.written()
        self.assertEqual(got["USNM_OCR_QUEUE_URL"], "https://exchangeexample.queue.core.windows.net/")
        self.assertEqual(got["USNM_OCR_OUT_URL"], "https://exchangeexample.blob.core.windows.net/ocr-out")
        self.assertEqual(got["USNM_OCR_QUARANTINE_URL"],
                         "https://exchangeexample.blob.core.windows.net/ocr-quarantine")
        self.assertEqual(got["USNM_REFERENCE_URL"], "https://lakeexample.blob.core.windows.net/reference")
        self.assertEqual(got["USNM_CURATED_URL"], "/srv/lake/curated")
        self.assertEqual(got["USNM_OCR_SEED_PLAN"], "plan-1")
        self.assertNotIn("USNM_OCR_HANDOFF_URL", got)

    def test_azure_form_without_an_exchange_account_has_no_pickup_settings(self):
        self.stack(STACK)
        got = self.written()
        self.assertFalse([k for k in got if k.startswith("USNM_OCR_")], got)

    def test_local_form_names_the_queue_and_directories(self):
        got = self.written(*LOCAL, "--handoff", "/srv/lake/ocr-out/held")
        self.assertEqual(got["USNM_OCR_QUEUE_URL"], QUEUE)
        self.assertEqual(got["USNM_OCR_OUT_URL"], "/srv/lake/ocr-out")
        self.assertEqual(got["USNM_OCR_QUARANTINE_URL"], "/srv/lake/ocr-quarantine")
        self.assertEqual(got["USNM_OCR_HANDOFF_URL"], "/srv/lake/ocr-out/held")
        # The rest is as in the Azure form.
        self.assertEqual(got["USNM_REFERENCE_URL"], "https://lakeexample.blob.core.windows.net/reference")
        self.assertEqual(got["USNM_OCR_REQUESTS_URL"], "https://lakeexample.blob.core.windows.net/ocr-requests")
        self.assertEqual(got["USNM_OCR_SEED_PLAN"], "plan-1")
        self.assertEqual(got["USNM_OCR_BULK_WINDOW"], "1000")
        self.assertEqual(got["USNM_OCR_BULK_VISIBLE_TARGET"], "50000")

    def test_local_form_reads_no_exchange_output(self):
        self.stack(STACK)
        got = self.written(*LOCAL)
        self.assertEqual(got["USNM_OCR_QUEUE_URL"], QUEUE)
        self.assertEqual(got["USNM_OCR_OUT_URL"], "/srv/lake/ocr-out")
        self.assertEqual(got["USNM_OCR_SEED_PLAN"], "plan-1")
        for value in got.values():
            self.assertNotIn("exchangeexample", value)

    def test_the_page_table_is_written_only_when_asked_for(self):
        self.assertNotIn("USNM_PAGE_TABLE_WRITE", self.written(*LOCAL))
        self.assertEqual(self.written(*LOCAL, "--page-table")["USNM_PAGE_TABLE_WRITE"], "1")
        self.assertIn("--page-table", self.refused("--page-table"))

    def test_reference_directory_in_either_form(self):
        self.assertEqual(self.written("--reference", "/srv/lake/reference")["USNM_REFERENCE_URL"],
                         "/srv/lake/reference")
        self.assertEqual(self.written(*LOCAL, "--reference", "/srv/lake/reference")["USNM_REFERENCE_URL"],
                         "/srv/lake/reference")
        self.assertIn("--reference", self.refused("--reference", "lake/reference"))

    def test_local_flags_go_together(self):
        for args in (LOCAL[:2], LOCAL[2:4], LOCAL[4:], LOCAL[:4], LOCAL[2:]):
            self.assertIn("go together", self.refused(*args), args)

    def test_an_empty_value_is_not_a_flag_left_out(self):
        # Otherwise an unset shell variable would write the Azure form without a word.
        for args in (("--queue", ""), ("--queue", "", "--ocr-out", "", "--quarantine", ""),
                     (*LOCAL[:4], "--quarantine", ""), (*LOCAL[:2], "--ocr-out", "", *LOCAL[4:]),
                     ("--reference", ""), ("--handoff", "")):
            self.assertIn("an empty value", self.refused(*args), args)

    def test_local_directories_are_absolute_and_distinct(self):
        self.assertIn("--ocr-out", self.refused("--queue", QUEUE, "--ocr-out", "ocr-out", "--quarantine", "/q"))
        self.assertIn("--quarantine", self.refused("--queue", QUEUE, "--ocr-out", "/o", "--quarantine", "q"))
        # Other spellings of one directory.
        for out, quarantine in (("/o", "/o"), ("/o", "/o/"), ("/o/", "/o"), ("/srv//o", "/srv/o"),
                                ("//srv/o//", "/srv/o"), ("/", "//")):
            self.assertIn("two directories", self.refused(
                "--queue", QUEUE, "--ocr-out", out, "--quarantine", quarantine), (out, quarantine))
        for flag, other in (("--ocr-out", "--quarantine"), ("--quarantine", "--ocr-out")):
            for path in ("/srv/./o", "/srv/../o", "/srv/o/..", "/srv/o/."):
                self.assertIn(flag + ": no . or ..", self.refused("--queue", QUEUE, flag, path, other, "/q"), path)
        # A name that only starts like the other is a different directory, and the file
        # carries the plain spelling.
        got = self.written("--queue", QUEUE, "--ocr-out", "/srv//ocr-out/", "--quarantine", "/srv/ocr-out-quarantine/")
        self.assertEqual(got["USNM_OCR_OUT_URL"], "/srv/ocr-out")
        self.assertEqual(got["USNM_OCR_QUARANTINE_URL"], "/srv/ocr-out-quarantine")
        # A store URL is not a directory.
        self.assertIn("--ocr-out", self.refused(
            "--queue", QUEUE, "--ocr-out", "https://exchangeexample.blob.core.windows.net/ocr-out",
            "--quarantine", "/q"))

    def test_queue_url_with_a_password_is_refused_and_not_echoed(self):
        query = QUEUE.split("?", 1)[1]
        for url in (
            "postgres://ingest_producer:hunter2secret@queue.example/usnm_queue?" + query,
            "postgresql://:hunter2secret@queue.example/usnm_queue?" + query,
            QUEUE + "&password=hunter2secret",
            QUEUE.replace("?user=", "?password=hunter2secret&user="),
            QUEUE + "&PASSWORD=hunter2secret",
            QUEUE + "&sslpassword=hunter2secret",
            QUEUE + "&passfile=/root/.pgpass",
        ):
            err = self.refused("--queue", url, *LOCAL[2:])
            self.assertIn("--queue", err, url)
            self.assertNotIn("hunter2secret", err, url)

    def test_queue_url_port_is_in_range(self):
        for port in ("0", "65536", "99999", "000000", "123456789012345678901234567890"):
            self.assertIn("the port is 1 to 65535", self.refused(
                "--queue", QUEUE.replace("queue.example/", "queue.example:" + port + "/"),
                "--ocr-out", "/o", "--quarantine", "/q"), port)
        for port in ("1", "5432", "65535"):
            url = QUEUE.replace("queue.example/", "queue.example:" + port + "/")
            got = self.written("--queue", url, "--ocr-out", "/o", "--quarantine", "/q")
            self.assertEqual(got["USNM_OCR_QUEUE_URL"], url)

    def test_queue_url_is_the_certificate_form(self):
        for url in (
            "https://exchangeexample.queue.core.windows.net/",
            "/srv/queue",
            "postgres://ingest_producer@queue.example/usnm_queue?" + QUEUE.split("?", 1)[1],
            "postgres://queue.example/usnm_queue",
            "postgres://queue.example/usnm_queue?user=ingest_producer",
            QUEUE.replace("&sslkey=/etc/usnm/queue/client.key", ""),
            QUEUE.replace("&sslrootcert=/etc/usnm/queue/ca.pem", ""),
            QUEUE.replace("sslcert=/etc", "sslcert=etc"),
            QUEUE + " x",
            QUEUE + "'",
            # What usnm_store::pgmq's parser refuses: a weaker TLS mode, a parameter it
            # doesn't know, a parameter given twice, one with no value.
            QUEUE + "&sslmode=disable",
            QUEUE + "&sslmode=require",
            QUEUE + "&connect_timeout=10",
            QUEUE + "&user=other",
            QUEUE + "&sslkey=/etc/usnm/queue/other.key",
            QUEUE + "&sslmode=verify-full&sslmode=verify-full",
            QUEUE + "&sslmode",
            QUEUE + "&sslmode=",
            QUEUE + "&",
        ):
            self.assertIn("--queue", self.refused("--queue", url, *LOCAL[2:]), url)
        for url in (QUEUE.replace("queue.example/", "queue.example:5432/"), QUEUE + "&sslmode=verify-full",
                    QUEUE.replace("postgres://", "postgresql://")):
            self.assertEqual(self.written("--queue", url, *LOCAL[2:])["USNM_OCR_QUEUE_URL"], url)


if __name__ == "__main__":
    unittest.main()
