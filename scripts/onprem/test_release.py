"""Tests for scripts/onprem/release.sh's curate, publish, restore, ready and prune steps (#1061,
#1702, #1703): python3 -m unittest -v scripts/onprem/test_release.py. Needs bash, curl and jq.
Nothing here reaches Azure or LoC: usnm-ingest is a stub that records its arguments (for the
curate step, one that also keeps a state file and reads the batch listing from a local file),
and the app the ready step polls is a server on the loopback interface."""

import http.server
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
RELEASE = os.path.join(HERE, "release.sh")
VERSION = "pages-v20261024-1"
OTHER = "pages-v20261023-1"

# A publish also records its run (import-staged-run, #1096): that call's arguments go to
# "$STUB_ARGS.record", so "$STUB_ARGS" keeps the arguments of the copy or the restore.
STUB_INGEST = """#!/bin/sh
out="$STUB_ARGS"
for arg in "$@"; do [ "$arg" != import-staged-run ] || out="$STUB_ARGS.record"; done
for arg in "$@"; do printf '%s\\n' "$arg"; done > "$out"
"""
COSMOS_ENDPOINT = "https://cosmosexample.documents.azure.com/"


class ReleaseScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.run_dir = os.path.join(self.dir, "run")
        self.args_file = os.path.join(self.dir, "ingest-args")
        self.curated = os.path.join(self.dir, "curated")
        os.makedirs(self.curated)
        self.ingest = os.path.join(self.dir, "usnm-ingest")
        with open(self.ingest, "w") as f:
            f.write(STUB_INGEST)
        os.chmod(self.ingest, 0o755)

    def release(self, *args, **env):
        environ = dict(os.environ)
        environ.update(
            USNM_INGEST=self.ingest,
            USNM_LAKE="lakeexample",
            USNM_INDEX_ACCOUNT="accountexample",
            USNM_CURATED=self.curated,
            STUB_ARGS=self.args_file,
            USNM_READY_WAIT_SECS="0",
            NO_PROXY="127.0.0.1,localhost",
            no_proxy="127.0.0.1,localhost",
        )
        environ.update(env)
        return subprocess.run(
            ["bash", RELEASE, "--run-dir", self.run_dir, *args],
            capture_output=True,
            text=True,
            env=environ,
            timeout=60,
        )

    def ingest_args(self):
        with open(self.args_file) as f:
            return f.read().split("\n")[:-1]

    def stage(self):
        reference = os.path.join(self.run_dir, "reference")
        os.makedirs(reference)
        with open(os.path.join(reference, "index-storage-pending.json"), "w") as f:
            json.dump({"index_version": VERSION}, f)


class DbHolds(ReleaseScript):
    """The release step fails closed on the quality database's holds (#1956)."""

    def setUp(self):
        super().setUp()
        self.quickwit = os.path.join(self.dir, "quickwit")
        with open(self.quickwit, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(self.quickwit, 0o755)

    def build(self, step, *args):
        return self.release("--step", step, *args, USNM_QUICKWIT_BIN=self.quickwit)

    def test_a_release_needs_a_count_or_the_opt_out(self):
        p = self.build("release")
        self.assertEqual(p.returncode, 1)
        self.assertIn("--expect-revoked N", p.stderr)
        self.assertFalse(os.path.exists(self.args_file), "usnm-ingest ran")

    def test_the_count_is_passed_to_the_release(self):
        p = self.build("release", "--expect-revoked", "31786")
        self.assertEqual(p.returncode, 0, p.stderr)
        args = self.ingest_args()
        self.assertEqual(args[args.index("--expect-revoked") + 1], "31786")
        self.assertNotIn("--no-db-holds", args)

    def test_the_opt_out_is_passed_and_conflicts_with_a_count(self):
        p = self.build("release", "--no-db-holds")
        self.assertEqual(p.returncode, 0, p.stderr)
        args = self.ingest_args()
        self.assertIn("--no-db-holds", args)
        self.assertNotIn("--expect-revoked", args)
        p = self.build("release", "--no-db-holds", "--expect-revoked", "5")
        self.assertEqual(p.returncode, 1)
        self.assertIn("conflicts with --no-db-holds", p.stderr)

    def test_the_count_is_a_number(self):
        p = self.build("release", "--expect-revoked", "lots")
        self.assertEqual(p.returncode, 1)
        self.assertIn("--expect-revoked: a number", p.stderr)


class WriterCluster(ReleaseScript):
    """With USNM_WRITER_CLUSTER_URL, release and finish write through a running cluster: no
    Quickwit binary is needed or named."""

    def setUp(self):
        super().setUp()
        self.URL = self.node("a", ["a"])

    def node(self, name, members, dead=(), cluster="c", metastore=None, services=None):
        """The URL of a node `name` that lists `members` and `dead` as its cluster's, and has
        `metastore` (default: the run's, with an option Quickwit takes) as its metastore.
        It runs `services` (default: the metastore on the first member by name, else the indexer)."""
        if services is None:
            services = ["metastore", "indexer"] if name == min(members, default=None) else ["indexer"]
        if metastore is None:
            metastore = "file://%s/qw#polling_interval=30s" % self.run_dir

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                nodes = [{"node_id": n} for n in members]
                body = json.dumps(
                    {
                        "cluster_id": cluster,
                        "self_node_id": name,
                        "ready_nodes": nodes[:1],
                        "live_nodes": nodes[1:],
                        "dead_nodes": [{"node_id": n} for n in dead],
                    }
                ).encode()
                if self.path == "/api/v1/config":
                    body = json.dumps(
                        {"node_id": name, "metastore_uri": metastore, "enabled_services": services}
                    ).encode()
                known = self.path in ("/api/v1/cluster", "/api/v1/config")
                self.send_response(200 if known else 404)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:%d" % server.server_port

    def own_writer(self):
        path = os.path.join(self.dir, "quickwit")
        with open(path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(path, 0o755)
        return path

    def record(self, *urls):
        os.makedirs(self.run_dir, exist_ok=True)
        with open(os.path.join(self.run_dir, "writer-cluster"), "w") as f:
            f.write("".join(u + "\n" for u in urls))

    def test_a_release_needs_every_node_of_the_cluster_listed(self):
        members = ["indexer", "metastore"]
        indexer, metastore = (self.node(n, members) for n in members)
        alias = indexer.replace("127.0.0.1", "localhost")
        # The list is what usnm-ingest polls: the cluster URL doesn't add to it, and one node
        # under two names is one node.
        other = self.node("metastore", ["metastore"], cluster="other")
        for nodes, missing in (
            ("", "metastore"),
            ("%s,%s" % (indexer, other), "metastore"),
            (metastore, "indexer"),
            ("%s,%s" % (indexer, alias), "metastore"),
        ):
            p = self.release(
                "--step", "release", "--no-db-holds",
                USNM_WRITER_CLUSTER_URL=indexer, USNM_WRITER_CLUSTER_NODES=nodes,
            )
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn("nodes of the writer cluster: c/%s." % missing, p.stderr)
            self.assertFalse(os.path.exists(self.args_file))
        p = self.release(
            "--step", "release", "--no-db-holds",
            USNM_WRITER_CLUSTER_URL=indexer,
            USNM_WRITER_CLUSTER_NODES=",".join([indexer, metastore, other]),
        )
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("more than one cluster", p.stderr)
        self.assertFalse(os.path.exists(self.args_file))
        p = self.release(
            "--step", "release", "--no-db-holds",
            USNM_WRITER_CLUSTER_URL=indexer, USNM_WRITER_CLUSTER_NODES="%s/, %s" % (indexer, metastore),
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(self.run_dir, "writer-cluster")) as f:
            self.assertEqual(f.read().split(), sorted([indexer, metastore]))

    def test_nodes_separated_by_spaces_reach_the_ingest_with_commas(self):
        a, b = self.node("a", ["a", "b"]), self.node("b", ["a", "b"])
        with open(self.ingest, "a") as f:
            f.write('\nprintf %s "$USNM_WRITER_CLUSTER_NODES" > "$STUB_ARGS.nodes"\n')
        os.makedirs(self.run_dir)
        with open(os.path.join(self.run_dir, "release.log"), "w") as f:
            f.write("{}\n")
        for step in (["release"], ["finish", "--index-version", VERSION]):
            p = self.release(
                "--step", *step, "--no-db-holds",
                USNM_WRITER_CLUSTER_URL=a, USNM_WRITER_CLUSTER_NODES="%s  %s/" % (a, b),
            )
            self.assertEqual(p.returncode, 0, p.stderr)
            with open(self.args_file + ".nodes") as f:
                self.assertEqual(sorted(f.read().split(",")), sorted([a, b]))

    def test_a_member_only_one_node_knows_must_be_listed(self):
        a, b = self.node("a", ["a", "b"]), self.node("b", ["b", "a", "late"])
        p = self.release(
            "--step", "release", "--no-db-holds",
            USNM_WRITER_CLUSTER_URL=a, USNM_WRITER_CLUSTER_NODES="%s,%s" % (a, b),
        )
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("nodes of the writer cluster: c/late.", p.stderr)
        self.assertFalse(os.path.exists(self.args_file))

    def refused(self, message, **env):
        p = self.release("--step", "release", "--no-db-holds", **env)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn(message, p.stderr)
        self.assertFalse(os.path.exists(self.args_file))
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "writer-cluster")))

    def test_nodes_that_never_joined_each_other_are_refused(self):
        # One cluster id, and each node alone in it; or only one of them sees the other.
        for seen_by_b in (["b"], ["b", "a"]):
            a, b = self.node("a", ["a"]), self.node("b", seen_by_b)
            self.refused(
                "doesn't see these listed nodes",
                USNM_WRITER_CLUSTER_URL=a, USNM_WRITER_CLUSTER_NODES="%s,%s" % (a, b),
            )

    def test_a_cluster_on_another_metastore_is_refused(self):
        members = ["a", "b"]
        a = self.node("a", members)
        for metastore in ("file:///data/other-run/qw", "file://%s/qw2" % self.run_dir):
            b = self.node("b", members, metastore=metastore)
            self.refused(
                "node %s has another metastore than file://" % b,
                USNM_WRITER_CLUSTER_URL=a, USNM_WRITER_CLUSTER_NODES="%s,%s" % (a, b),
            )
        b = self.node("b", members)
        self.run_dir += "/"
        p = self.release(
            "--step", "release", "--no-db-holds",
            USNM_WRITER_CLUSTER_URL=a, USNM_WRITER_CLUSTER_NODES="%s,%s" % (a, b),
        )
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_node_that_does_not_say_its_metastore_is_refused(self):
        self.refused("did not say what its metastore is", USNM_WRITER_CLUSTER_URL=self.node("a", ["a"], metastore=7))

    def test_a_cluster_runs_one_metastore(self):
        members = ["a", "b"]
        for of_a, of_b, said in (
            (["metastore"], ["indexer", "metastore"], "not a b"),
            (["searcher"], ["indexer"], "not none"),
        ):
            a, b = self.node("a", members, services=of_a), self.node("b", members, services=of_b)
            self.refused(
                "exactly one node of the writer cluster may run the metastore service, " + said,
                USNM_WRITER_CLUSTER_URL=a, USNM_WRITER_CLUSTER_NODES="%s,%s" % (a, b),
            )
        # One node listed under two addresses is one metastore.
        a = self.node("a", ["a"])
        p = self.release(
            "--step", "release", "--no-db-holds",
            USNM_WRITER_CLUSTER_URL=a,
            USNM_WRITER_CLUSTER_NODES="%s,%s" % (a, a.replace("127.0.0.1", "localhost")),
        )
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_node_that_does_not_say_its_services_is_refused(self):
        self.refused(
            "did not say which services it runs",
            USNM_WRITER_CLUSTER_URL=self.node("a", ["a"], services="metastore"),
        )

    def test_a_refused_url_or_metastore_is_not_printed(self):
        a = self.node("a", ["a"], metastore="postgresql://user:hunter2@db/qw")
        for url in ("http://user:hunter2@" + self.URL.removeprefix("http://"), a):
            p = self.release("--step", "release", "--no-db-holds", USNM_WRITER_CLUSTER_URL=url)
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertNotIn("hunter2", p.stdout + p.stderr)

    def test_a_url_usnm_ingest_would_refuse_is_not_recorded(self):
        bare = self.URL.removeprefix("http://")
        for url in (bare, "http://user@" + bare, self.URL + "/path"):
            self.refused("must be http://host:port", USNM_WRITER_CLUSTER_URL=url)
            self.refused(
                "must be http://host:port",
                USNM_WRITER_CLUSTER_URL=self.URL, USNM_WRITER_CLUSTER_NODES="%s,%s" % (self.URL, url),
            )

    def test_another_cluster_waits_until_the_first_is_stopped(self):
        first = self.node("a", ["a"], cluster="first")
        alias = self.URL.replace("127.0.0.1", "localhost")
        self.record(first, alias)
        with open(os.path.join(self.run_dir, "release.log"), "w") as f:
            f.write("a line\n")
        finish = ["--step", "finish", "--index-version", VERSION, "--no-db-holds"]
        p = self.release(*finish, USNM_WRITER_CLUSTER_URL=self.URL)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("node %s still accepts connections" % first, p.stderr)
        self.assertFalse(os.path.exists(self.args_file))
        # The same node under another name isn't another cluster.
        self.record(alias)
        p = self.release(*finish, USNM_WRITER_CLUSTER_URL=self.URL)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_member_counted_as_dead_must_be_listed(self):
        url = self.node("a", ["a"], dead=["b"])
        p = self.release("--step", "release", "--no-db-holds", USNM_WRITER_CLUSTER_URL=url)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("nodes of the writer cluster: c/b.", p.stderr)
        self.assertFalse(os.path.exists(self.args_file))

    def test_an_unreadable_node_record_is_not_an_empty_one(self):
        self.stage()
        os.mkdir(os.path.join(self.run_dir, "writer-cluster"))
        for step in ("publish", "restore"):
            p = self.release("--step", step, "--dry-run")
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn("can't read", p.stderr)
            self.assertFalse(os.path.exists(self.args_file))

    def test_a_cluster_that_lists_no_nodes_is_refused(self):
        p = self.release("--step", "release", "--no-db-holds", USNM_WRITER_CLUSTER_URL=self.node(None, []))
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn("did not list its cluster's nodes", p.stderr)
        self.assertFalse(os.path.exists(self.args_file))

    def test_a_stopped_node_may_have_an_ipv6_address_or_no_port(self):
        self.stage()
        urls = ["http://127.0.0.1", "https://127.0.0.1"]
        try:
            with socket.create_server(("::1", 0), family=socket.AF_INET6) as s:
                running = "http://[::1]:%d" % s.getsockname()[1]
                self.record(running)
                p = self.release("--step", "restore", "--dry-run")
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertIn("still accepts connections", p.stderr)
            urls.append(running)
        except OSError:
            pass  # no IPv6 on this host
        for url, port in (("http://127.0.0.1", 80), ("https://127.0.0.1", 443)):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    urls.remove(url)  # something else serves here
        self.record(*urls)
        p = self.release("--step", "restore", "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_writer_of_its_own_waits_until_the_cluster_is_stopped(self):
        self.record(self.URL)
        with open(os.path.join(self.run_dir, "release.log"), "w") as f:
            f.write("a line\n")
        for step in (["release"], ["finish", "--index-version", VERSION]):
            p = self.release("--step", *step, "--no-db-holds", USNM_QUICKWIT_BIN=self.own_writer())
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn("still accepts connections", p.stderr)
            self.assertFalse(os.path.exists(self.args_file))

    def test_a_node_that_cannot_be_looked_up_is_not_stopped(self):
        self.stage()
        self.record("http://node.invalid:7280")
        for step in ("publish", "restore"):
            p = self.release("--step", step, "--dry-run")
            self.assertEqual(p.returncode, 1, p.stderr)
            self.assertIn("can't tell whether", p.stderr)
            self.assertFalse(os.path.exists(self.args_file))

    def test_the_default_runs_its_own_writer(self):
        p = self.release("--step", "release", "--no-db-holds", USNM_QUICKWIT_BIN="/nonexistent/quickwit")
        self.assertEqual((p.returncode, "no quickwit at" in p.stderr), (1, True), p.stderr)
        quickwit = os.path.join(self.dir, "quickwit")
        with open(quickwit, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(quickwit, 0o755)
        p = self.release("--step", "release", "--no-db-holds", USNM_QUICKWIT_BIN=quickwit)
        self.assertEqual(p.returncode, 0, p.stderr)
        args = self.ingest_args()
        root = "file://%s/qw" % self.run_dir
        self.assertEqual(
            args[args.index("--quickwit-bin"):],
            ["--quickwit-bin", quickwit, "--quickwit-metastore", root, "--quickwit-index-root", root],
        )
        self.assertNotIn("--writer-cluster-url", args)

    def test_a_release_on_a_cluster_names_no_writer_of_its_own(self):
        p = self.release(
            "--step", "release", "--no-db-holds",
            USNM_WRITER_CLUSTER_URL=self.URL, USNM_QUICKWIT_BIN="/nonexistent/quickwit",
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        args = self.ingest_args()
        self.assertEqual(
            args[args.index("--writer-cluster-url"):],
            ["--writer-cluster-url", self.URL, "--quickwit-index-root", "file://%s/qw" % self.run_dir],
        )
        self.assertNotIn("--quickwit-bin", args)
        self.assertNotIn("--quickwit-metastore", args)
        with open(os.path.join(self.run_dir, "writer-cluster")) as f:
            self.assertEqual(f.read(), self.URL + "\n")

    def test_a_finish_on_a_cluster_needs_no_binary_either(self):
        os.makedirs(self.run_dir)
        with open(os.path.join(self.run_dir, "release.log"), "w") as f:
            f.write("a line\n")
        p = self.release(
            "--step", "finish", "--index-version", VERSION, "--no-db-holds",
            USNM_WRITER_CLUSTER_URL=self.URL, USNM_QUICKWIT_BIN="/nonexistent/quickwit",
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        args = self.ingest_args()
        self.assertIn("release-finish", args)
        self.assertEqual(args[args.index("--writer-cluster-url") + 1], self.URL)
        self.assertNotIn("--quickwit-bin", args)

    def test_publish_and_restore_wait_until_the_cluster_is_stopped(self):
        # Two nodes that accept connections and never answer: the ports alone say they run.
        first, second = (socket.create_server(("127.0.0.1", 0)) for _ in range(2))
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.stage()
        self.record(*("http://127.0.0.1:%d" % s.getsockname()[1] for s in (first, second)))
        # The setting isn't there any more: the run directory has the nodes.
        for running in (first, second):
            for step in ("publish", "restore"):
                p = self.release("--step", step, "--dry-run")
                self.assertEqual(p.returncode, 1, p.stderr)
                self.assertIn("stop the cluster", p.stderr)
                self.assertFalse(os.path.exists(self.args_file))
            running.close()
        for step in ("publish", "restore"):
            p = self.release("--step", step, "--dry-run")
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("publish-staged", self.ingest_args())


class PublishAndRestore(ReleaseScript):
    def test_publish_passes_no_restore(self):
        self.stage()
        # A publish needs the Cosmos endpoint for its record; a dry run records nothing.
        for extra, options in (([], ["--cosmos-endpoint", COSMOS_ENDPOINT]), (["--dry-run"], [])):
            p = self.release("--step", "publish", *extra, *options)
            self.assertEqual(p.returncode, 0, p.stderr)
            args = self.ingest_args()
            self.assertEqual(args[args.index("publish-staged") + 1 :], [
                "--local-index-root", self.run_dir + "/qw",
                "--to-reference", "https://lakeexample.blob.core.windows.net/reference",
                "--to-index", "https://accountexample.blob.core.windows.net/qw-index",
                *extra,
            ])  # fmt: skip
            self.assertNotIn("--restore", args)

    def test_restore_passes_the_flag_to_the_same_copy(self):
        self.stage()
        for extra in ([], ["--dry-run"]):
            p = self.release("--step", "restore", *extra)
            self.assertEqual(p.returncode, 0, p.stderr)
            args = self.ingest_args()
            self.assertEqual(args[args.index("publish-staged") + 1 :], [
                "--local-index-root", self.run_dir + "/qw",
                "--to-reference", "https://lakeexample.blob.core.windows.net/reference",
                "--to-index", "https://accountexample.blob.core.windows.net/qw-index",
                *extra, "--restore",
            ])  # fmt: skip
            self.assertEqual(args[:4], ["--state-file", self.run_dir + "/state.json", "--curated",
                                        self.curated])  # fmt: skip

    def test_curated_must_be_a_local_directory(self):
        """Releases read curated only from a local copy, never the lake (its egress is billed)."""
        self.stage()
        for value, message in [
            ("", "USNM_CURATED isn't set"),
            ("https://lakeexample.blob.core.windows.net/curated", "an absolute directory"),
            ("relative/curated", "an absolute directory"),
            (os.path.join(self.dir, "missing"), "no directory"),
        ]:
            with self.subTest(value=value):
                p = self.release("--step", "restore", "--dry-run", USNM_CURATED=value)
                self.assertEqual(p.returncode, 1)
                self.assertIn(message, p.stderr)
                self.assertFalse(os.path.exists(self.args_file), "usnm-ingest ran")

    def test_restore_needs_the_run_that_built_the_version(self):
        p = self.release("--step", "restore")
        self.assertEqual(p.returncode, 1)
        self.assertIn("index-storage-pending.json: restore from the run directory", p.stderr)
        self.assertFalse(os.path.exists(self.args_file), "usnm-ingest ran")

    def test_the_usage_lists_the_new_steps_and_only_the_header(self):
        p = self.release("--help")
        self.assertEqual(p.returncode, 2)
        for wanted in (
            "--step restore [--dry-run]",
            "--step ready --app-url URL --index-version V",
            "restore  copies the version the lake already serves",
            "ready    waits until the app",
            "--step prune --app-url URL --index-version V [--delete]",
            "prune    removes the index versions older than the rollback",
            "identity: usnm must be in the himds group.",
        ):
            self.assertIn(wanted, p.stderr)
        self.assertNotIn("set -euo pipefail", p.stderr)
        p = self.release("--step", "nothing")
        self.assertEqual(p.returncode, 1)
        self.assertIn("publish, restore, ready or prune", p.stderr)


class App(http.server.BaseHTTPRequestHandler):
    """A stand-in API: /readyz and /v1/meta, as `served` says. With `meta_cut` set, /v1/meta
    advertises more bytes than it sends and closes the connection: a complete JSON body that
    curl still reports as a failed transfer."""

    def do_GET(self):
        served = self.server.served
        served["requests"].append(self.path)
        if self.path == "/readyz":
            failing = served["readyz_failures"] > 0
            served["readyz_failures"] -= 1 if failing else 0
            self.reply(503 if failing else 200, b"not ready" if failing else b"ready")
        elif self.path == "/v1/meta":
            body = json.dumps({"index_version": served["version"], "pages": 1}).encode()
            self.reply(200, body, advertised=len(body) + 100 if served["meta_cut"] else None)
        else:
            self.reply(404, b"")

    def reply(self, status, body, advertised=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body) if advertised is None else advertised))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Ready(ReleaseScript):
    def serve(self, version=VERSION, readyz_failures=0, meta_cut=False):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), App)
        server.served = {
            "version": version,
            "readyz_failures": readyz_failures,
            "meta_cut": meta_cut,
            "requests": [],
        }
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def ready(self, server, *args, **env):
        url = "http://127.0.0.1:%d" % server.server_address[1]
        return self.release("--step", "ready", "--app-url", url, "--index-version", VERSION, *args, **env)

    def test_the_app_serving_the_version_is_ready(self):
        server = self.serve()
        p = self.ready(server)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("serves " + VERSION, p.stdout)
        self.assertEqual(server.served["requests"], ["/readyz", "/v1/meta"])

    def test_it_needs_no_usnm_ingest(self):
        p = self.ready(self.serve(), USNM_INGEST=os.path.join(self.dir, "missing"))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_an_app_that_becomes_ready_is_waited_for(self):
        server = self.serve(readyz_failures=2)
        p = self.ready(server, USNM_READY_TRIES="5")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("try 2 of 5: /readyz doesn't pass", p.stderr)
        self.assertEqual(server.served["requests"].count("/readyz"), 3)

    def test_another_version_fails_after_the_tries(self):
        server = self.serve(version=OTHER)
        p = self.ready(server, USNM_READY_TRIES="3")
        self.assertEqual(p.returncode, 1)
        self.assertIn("after 3 tries", p.stderr)
        self.assertIn("/v1/meta names " + OTHER, p.stderr)
        self.assertEqual(server.served["requests"].count("/v1/meta"), 3)

    def test_a_meta_response_that_fails_to_arrive_in_full_is_not_ready(self):
        server = self.serve(meta_cut=True)
        p = self.ready(server, USNM_READY_TRIES="2")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertNotIn("ready: ", p.stdout)
        self.assertIn("after 2 tries", p.stderr)
        self.assertIn("/v1/meta doesn't answer", p.stderr)
        self.assertEqual(server.served["requests"].count("/v1/meta"), 2)

    def test_an_app_that_never_gets_ready_fails_without_asking_its_version(self):
        server = self.serve(readyz_failures=100)
        p = self.ready(server, USNM_READY_TRIES="2")
        self.assertEqual(p.returncode, 1)
        self.assertIn("/readyz doesn't pass", p.stderr)
        self.assertNotIn("/v1/meta", server.served["requests"])

    def test_an_app_that_does_not_answer_fails(self):
        server = self.serve()
        url = "http://127.0.0.1:%d" % server.server_address[1]
        server.shutdown()
        server.server_close()
        p = self.release("--step", "ready", "--app-url", url, "--index-version", VERSION,
                         USNM_READY_TRIES="2")  # fmt: skip
        self.assertEqual(p.returncode, 1)
        self.assertIn("after 2 tries", p.stderr)

    def test_it_needs_the_url_and_the_version_and_takes_only_web_urls(self):
        p = self.release("--step", "ready", "--index-version", VERSION)
        self.assertEqual((p.returncode, "needs --app-url" in p.stderr), (1, True), p.stderr)
        p = self.release("--step", "ready", "--app-url", "https://app.example")
        self.assertEqual((p.returncode, "needs --index-version" in p.stderr), (1, True), p.stderr)
        for url in ("ftp://app.example", "http://app.example", "https://app.example/path",
                    "https://app.example?x=1", "-o/tmp/x"):  # fmt: skip
            p = self.release("--step", "ready", "--app-url", url, "--index-version", VERSION)
            self.assertEqual(p.returncode, 1, url)
            self.assertIn("--app-url: https://HOST", p.stderr)
        p = self.release("--step", "ready", "--app-url", "https://app.example",
                         "--index-version", VERSION, USNM_READY_TRIES="0")  # fmt: skip
        self.assertIn("USNM_READY_TRIES", p.stderr)


# A stand-in for `usnm-ingest prune`: logs one JSON line, as the real one does, then prints the
# report in $STUB_REPORT; every call's arguments are appended to "$STUB_ARGS", one call per line,
# and $QW_AZURE_STORAGE_ACCOUNT and any writer cluster URL are recorded.
STUB_PRUNE = """#!/bin/sh
printf '%s\\n' "$*" >> "$STUB_ARGS"
printf '%s\\n' "$QW_AZURE_STORAGE_ACCOUNT" >> "$STUB_ARGS.account"
printf '%s\\n' "${USNM_WRITER_CLUSTER_URL-unset}" >> "$STUB_ARGS.cluster"
# Start "Quickwit" as the real one does, through --quickwit-bin.
while [ $# -gt 0 ]; do
  if [ "$1" = --quickwit-bin ]; then "$2" run --config x; break; fi
  shift
done
echo '{"level":"INFO","message":"prune keeps"}'
cat "$STUB_REPORT"
"""
ROLLBACK = "pages-v20261023-1"


def report(serving=VERSION, rollback=ROLLBACK, newer=(), dry_run=True):
    kept = {"serving": serving, "rollback": rollback, "newer": list(newer), "indexes": []}
    return json.dumps(
        {"dry_run": dry_run, "kept": kept, "candidates": [{"index_id": "pages-base-old"}], "deleted": []},
        indent=2,
    )


# A stand-in for Quickwit: asks its App Service identity endpoint for a Blob token, as
# azure_identity does with AZURE_CREDENTIAL_KIND=appservice, and records what it got.
STUB_QUICKWIT = """#!/bin/sh
{
  echo "kind=$AZURE_CREDENTIAL_KIND imds=${IMDS_ENDPOINT:-unset}"
  curl -s -H "X-IDENTITY-HEADER: $IDENTITY_HEADER" -H metadata:true \\
    "$IDENTITY_ENDPOINT?api-version=2019-08-01&resource=https%3A%2F%2Fstorage.azure.com"
  echo
} >> "$STUB_ARGS.quickwit"
"""
ARC_KEY = "arc-challenge-secret"


class FakeArc(http.server.BaseHTTPRequestHandler):
    """The Arc agent's identity endpoint: a challenge naming a key file, then a token for it."""

    key_file = ""

    def do_GET(self):
        if self.headers.get("Authorization") == "Basic " + ARC_KEY:
            body = json.dumps({"access_token": "arc-token", "expires_on": "1900000000",
                               "resource": "https://storage.azure.com", "token_type": "Bearer"})  # fmt: skip
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())
            return
        self.send_response(401)
        self.send_header("WWW-Authenticate", "Basic realm=" + self.key_file)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class Prune(Ready):
    def setUp(self):
        super().setUp()
        with open(self.ingest, "w") as f:
            f.write(STUB_PRUNE)
        self.quickwit = os.path.join(self.dir, "quickwit")
        with open(self.quickwit, "w") as f:
            f.write(STUB_QUICKWIT)
        os.chmod(self.quickwit, 0o755)
        self.tokens = os.path.join(self.dir, "tokens")
        os.makedirs(self.tokens)
        key_file = os.path.join(self.tokens, "challenge.key")
        with open(key_file, "w") as f:
            f.write(ARC_KEY)
        handler = type("Arc", (FakeArc,), {"key_file": key_file})
        arc = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=arc.serve_forever, daemon=True).start()
        self.addCleanup(arc.server_close)
        self.addCleanup(arc.shutdown)
        self.arc_endpoint = "http://127.0.0.1:%d/metadata/identity/oauth2/token" % arc.server_address[1]
        self.report_file = os.path.join(self.dir, "report.json")
        self.write_report(report())

    def write_report(self, text):
        with open(self.report_file, "w") as f:
            f.write(text)

    def prune(self, *args, serves=VERSION, enabled=True, **env):
        server = self.serve(version=serves)
        url = "http://127.0.0.1:%d" % server.server_address[1]
        env.setdefault("USNM_QUICKWIT_BIN", self.quickwit)
        env.setdefault("STUB_REPORT", self.report_file)
        env.setdefault("USNM_ARC_ENDPOINT", self.arc_endpoint)
        env.setdefault("USNM_ARC_TOKEN_DIR", self.tokens)
        if enabled:
            env.setdefault("USNM_RELEASE_PRUNE", "true")
        return self.release("--step", "prune", "--app-url", url, "--index-version", VERSION, *args, **env)

    def calls(self):
        if not os.path.exists(self.args_file):
            return []
        with open(self.args_file) as f:
            return f.read().split("\n")[:-1]

    def test_it_is_off_unless_the_setting_is_true(self):
        for value in (None, "false", "1"):
            env = {} if value is None else {"USNM_RELEASE_PRUNE": value}
            p = self.prune(enabled=False, **env)
            self.assertEqual(p.returncode, 1)
            self.assertIn("--step prune is off", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_a_dry_run_lists_and_deletes_nothing(self):
        p = self.prune()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("prune keeps %s (serving) and %s (rollback)" % (VERSION, ROLLBACK), p.stdout)
        self.assertIn("dry run only", p.stdout)
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--delete", calls[0])
        self.assertIn("--state-file %s/prune-state.json" % self.run_dir, calls[0])
        self.assertIn("--reference https://lakeexample.blob.core.windows.net/reference", calls[0])
        arc = os.path.join(HERE, "quickwit-arc.sh")
        self.assertIn("prune --quickwit-bin %s --quickwit-metastore azure://qw-index" % arc, calls[0])
        with open(self.args_file + ".account") as f:
            self.assertEqual(f.read(), "accountexample\n")
        self.assertTrue(os.path.exists(os.path.join(self.run_dir, "prune-dry-run.log")))

    def test_a_writer_cluster_in_the_environment_is_kept_from_prune(self):
        # usnm-ingest prune refuses a writer cluster; the step runs its own Quickwit.
        p = self.prune("--delete", USNM_WRITER_CLUSTER_URL="http://indexer-1:7280")
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertNotIn("--writer-cluster-url", call)
        with open(self.args_file + ".cluster") as f:
            self.assertEqual(f.read(), "unset\nunset\n")

    def test_quickwit_gets_blob_tokens_from_the_arc_identity(self):
        p = self.prune()
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(self.args_file + ".quickwit") as f:
            lines = f.read().split("\n")
        self.assertEqual(lines[0], "kind=appservice imds=unset")
        token = json.loads(lines[1])
        self.assertEqual(token["access_token"], "arc-token")
        self.assertEqual(token["expires_on"], "1900000000")
        # The shim stops with the step.
        with open(os.path.join(self.run_dir, "arc-token-shim.port")) as f:
            port = int(f.read())
        r = subprocess.run(["curl", "-s", "-o", "/dev/null", "http://127.0.0.1:%d/" % port])
        self.assertNotEqual(r.returncode, 0)

    def test_delete_runs_the_dry_run_first_and_then_deletes(self):
        p = self.prune("--delete")
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--delete", calls[0])
        self.assertTrue(calls[1].endswith(" --delete"), calls[1])

    def test_it_refuses_unless_the_app_serves_the_version(self):
        p = self.prune("--delete", serves=OTHER, USNM_READY_TRIES="1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("isn't ready on " + VERSION, p.stderr)
        self.assertEqual(self.calls(), [])

    def test_it_refuses_when_both_versions_to_keep_are_not_known(self):
        for rollback in (None, ""):
            self.write_report(report(rollback=rollback))
            p = self.prune("--delete")
            self.assertEqual(p.returncode, 1, p.stdout)
            self.assertIn("can't identify both versions to keep", p.stderr)
        self.write_report(report(rollback=VERSION))
        self.assertIn("rollback is the serving version", self.prune("--delete").stderr)
        self.assertEqual(len(self.calls()), 3, "only the dry runs ran")
        self.assertTrue(all("--delete" not in c for c in self.calls()))

    def test_it_refuses_when_the_lake_serves_another_version_or_a_newer_one_exists(self):
        self.write_report(report(serving=OTHER, rollback="pages-v20261022-1"))
        p = self.prune("--delete")
        self.assertEqual(p.returncode, 1)
        self.assertIn("the lake serves %s, not %s" % (OTHER, VERSION), p.stderr)
        self.write_report(report(newer=["pages-v20261025-1"]))
        p = self.prune("--delete")
        self.assertEqual(p.returncode, 1)
        self.assertIn("1 published version(s) are newer", p.stderr)
        self.assertTrue(all("--delete" not in c for c in self.calls()))

    def test_it_refuses_a_report_that_is_not_a_dry_run_or_is_missing(self):
        self.write_report(report(dry_run=False))
        p = self.prune("--delete")
        self.assertEqual(p.returncode, 1)
        self.assertIn("dry_run=false", p.stderr)
        self.write_report("")
        p = self.prune("--delete")
        self.assertIn("no prune report", p.stderr)
        self.write_report('{"x": 1}')
        p = self.prune("--delete")
        self.assertEqual(p.returncode, 1)
        self.assertTrue(all("--delete" not in c for c in self.calls()))

    def test_dry_run_and_delete_conflict(self):
        p = self.prune("--dry-run", "--delete")
        self.assertEqual(p.returncode, 1)
        self.assertIn("--dry-run and --delete conflict", p.stderr)
        self.assertEqual(self.calls(), [])
        p = self.prune("--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(all("--delete" not in c for c in self.calls()))

    def test_it_needs_quickwit_and_the_version(self):
        p = self.prune(USNM_QUICKWIT_BIN=os.path.join(self.dir, "missing"))
        self.assertEqual((p.returncode, "no quickwit at" in p.stderr), (1, True), p.stderr)
        p = self.release("--step", "prune", "--index-version", VERSION, USNM_RELEASE_PRUNE="true")
        self.assertIn("needs --app-url", p.stderr)
        p = self.release("--step", "prune", "--app-url", "https://app.example", USNM_RELEASE_PRUNE="true")
        self.assertIn("needs --index-version", p.stderr)


# The curate step reads the state file usnm-ingest writes, so its stub keeps one: a model of
# seed-state, enqueue and curate (crates/usnm-ingest/src/onprem/seed.rs, source.rs, worker.rs)
# in the layout of usnm-state's FileDocs, a JSON array of [container, key, document, etag].
# enqueue reads its listing from --list, or from STUB_LOC_LISTING where the real one would ask
# LoC, and fails when there is no such file. Like the real one, it keeps a copy of a listing it
# asked LoC for in the raw store when USNM_RAW_URL names one. seed-state writes every --every th
# batch from --offset when given them, fails with STUB_SEED_FAILS, and with STUB_SEED_STOPS_AFTER
# it stops once it has written that many records (a seeding that was killed). curate fails the batches
# STUB_CURATE_FAILS names, leaves the ones STUB_CURATE_LEAVES names queued (the runtime limit),
# exits with STUB_CURATE_EXIT, and with STUB_CURATE_KILLS it kills the script that called it once
# the state is written (a step stopped before it could finish).
STATEFUL_INGEST = r"""#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["STUB_CALLS"], "a") as f:
    f.write(json.dumps(args) + "\n")


def option(name):
    return args[args.index(name) + 1] if name in args else None


path = option("--state-file")
batches = {}
if os.path.exists(path):
    with open(path) as f:
        batches = {d[1]: d[2] for d in json.load(f) if d[0] == "batches"}


def save():
    with open(path, "w") as f:
        json.dump([["batches", k, v, "etag"] for k, v in sorted(batches.items())], f)


if "seed-state" in args:
    if os.environ.get("STUB_SEED_FAILS"):
        sys.exit("Error: seed-state failed")
    version = option("--from-version")
    with open(os.path.join(option("--reference"), version, "batches.json")) as f:
        listed = sorted(json.load(f), key=lambda b: b["batch"])
    if "--every" in args:
        every, offset = int(option("--every")), int(option("--offset"))
        listed = [b for i, b in enumerate(listed) if i >= offset and (i - offset) % every == 0]
    stop = int(os.environ.get("STUB_SEED_STOPS_AFTER", len(listed)))
    for b in listed[:stop]:
        record = {"batch": b["batch"], "version": b["curated"]["version"], "status": "curated",
                  "source_url": "seeded:" + version, "curated": b["curated"]}
        batches.setdefault(b["batch"], record)
    save()
    if stop < len(listed):
        sys.exit("Error: seed-state stopped")
elif "enqueue" in args:
    listing = option("--list") or os.environ.get("STUB_LOC_LISTING", "")
    if not os.path.exists(listing):
        sys.exit("Error: the batch listing can't be fetched")
    with open(listing) as f:
        listed = json.load(f)
    raw = os.environ.get("USNM_RAW_URL")
    if raw and not option("--list"):
        os.makedirs(os.path.join(raw, "listings"), exist_ok=True)
        with open(os.path.join(raw, "listings", "listing.json"), "w") as f:
            json.dump(listed, f)
    for entry in listed:
        name, _, version = entry["name"].rpartition("_ver")
        version = int(version)
        b = batches.get(name)
        if b is None:
            b = batches[name] = {"batch": name, "version": 0, "status": "queued", "curated": None}
        failed = b["status"] == "failed" and (b["curated"] or {}).get("version") != version
        if version > b["version"] or (version == b["version"] and failed):
            b.update(version=version, source_url=entry["url"], status="queued", lccns=entry["lccns"])
    save()
elif "curate" in args:
    fails = os.environ.get("STUB_CURATE_FAILS", "").split(",")
    leaves = os.environ.get("STUB_CURATE_LEAVES", "").split(",")
    for name, b in batches.items():
        if b["status"] != "queued" or name in leaves:
            continue
        if name in fails:
            b["status"] = "failed"
            continue
        b.update(status="curated", curated={"version": b["version"], "lccns": b["lccns"]})
        # A version curated again gets new files beside the earlier ones (a new attempt path).
        os.makedirs(os.path.join(option("--curated"), "pages", name, "v%02d" % b["version"]), exist_ok=True)
    save()
    if os.environ.get("STUB_CURATE_KILLS"):
        os.kill(os.getppid(), 9)
    sys.exit(int(os.environ.get("STUB_CURATE_EXIT", "0")))
"""
LOC = "https://loc.example/data/batches/"


class Curate(ReleaseScript):
    """The curate step: the batches LoC published since the serving version (#1702). The serving
    version has alpha and beta at version 1; LoC's listing adds beta's version 2 and gamma."""

    def setUp(self):
        super().setUp()
        with open(self.ingest, "w") as f:
            f.write(STATEFUL_INGEST)
        self.calls_file = os.path.join(self.dir, "ingest-calls")
        self.state = os.path.join(self.run_dir, "state.json")
        self.report = os.path.join(self.run_dir, "curate-report.tsv")
        self.served = [
            self.batch("batch_dlc_alpha", 1, "sn00000001"),
            self.batch("batch_dlc_beta", 1, "sn00000002"),
        ]
        self.listing = self.write_listing("loc.json", alpha=1, beta=2, gamma=1)

    @staticmethod
    def batch(name, version, lccn):
        return {"batch": name, "curated": {"version": version, "lccns": [lccn]}}

    def write_listing(self, name, titles=None, **versions):
        """A listing with each batch at the version given. titles names a batch's LCCNs when they
        aren't the one it is served with."""
        lccns = {"alpha": ["sn00000001"], "beta": ["sn00000002"], "gamma": ["sn00000001"], **(titles or {})}
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            json.dump([{"name": f"batch_dlc_{batch}_ver{version:02}", "lccns": lccns[batch],
                        "url": f"{LOC}batch_dlc_{batch}_ver{version:02}.tar"}
                       for batch, version in versions.items()], f)  # fmt: skip
        return path

    def mirror(self, run_dir=None, titles=("sn00000001", "sn00000002")):
        """What the mirror step leaves: current.json, the catalog and the serving version's batch list."""
        reference = os.path.join(run_dir or self.run_dir, "reference")
        os.makedirs(os.path.join(reference, VERSION))
        os.makedirs(os.path.join(reference, "catalog"))
        for name, content in [
            ("current.json", {"index_version": VERSION}),
            (VERSION + "/batches.json", self.served),
            ("catalog/titles.json", [{"lccn": lccn} for lccn in titles]),
        ]:
            with open(os.path.join(reference, name), "w") as f:
                json.dump(content, f)

    def curate(self, *args, **env):
        return self.release("--step", "curate", *args, STUB_CALLS=self.calls_file, **env)

    def calls(self):
        """Each usnm-ingest call so far: its subcommand, then all its arguments."""
        if not os.path.exists(self.calls_file):
            return []
        with open(self.calls_file) as f:
            calls = [json.loads(line) for line in f]
        commands = ("seed-state", "enqueue", "curate")
        return [(next(a for a in call if a in commands), call) for call in calls]

    def batches(self, path=None):
        with open(path or self.state) as f:
            return {d[1]: d[2] for d in json.load(f)}

    def test_it_seeds_queues_and_curates_before_seed(self):
        self.mirror()
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        stores = ["--state-file", self.state, "--curated", self.curated,
                  "--reference", self.run_dir + "/reference"]  # fmt: skip
        self.assertEqual([call for _, call in self.calls()], [
            [*stores, "seed-state", "--from-version", VERSION],
            [*stores, "enqueue", "--list", self.listing],
            [*stores, "curate"],
        ])  # fmt: skip
        batches = self.batches()
        versions = {n: (b["version"], b["status"], b["curated"]["version"]) for n, b in batches.items()}
        self.assertEqual(versions, {
            "batch_dlc_alpha": (1, "curated", 1),
            "batch_dlc_beta": (2, "curated", 2),
            "batch_dlc_gamma": (1, "curated", 1),
        })  # fmt: skip
        self.assertEqual(batches["batch_dlc_alpha"]["source_url"], "seeded:" + VERSION)
        written = sorted(os.listdir(os.path.join(self.curated, "pages")))
        self.assertEqual(written, ["batch_dlc_beta", "batch_dlc_gamma"])
        self.assertIn(f"curate: 2 batches published since {VERSION}, 2 curated", p.stdout)
        with open(self.report) as f:
            self.assertEqual(f.read(), "batch_dlc_beta_ver02\tcurated\nbatch_dlc_gamma_ver01\tcurated\n")
        self.assertNotIn("note:", p.stderr)
        # The seed step that follows keeps every record, and the release reads them.
        p = self.release("--step", "seed", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        lake = "https://lakeexample.blob.core.windows.net/reference"
        self.assertEqual(self.calls()[-1][1][-4:], ["--from-version", VERSION, "--reserve-from", lake])
        self.assertEqual(self.batches(), batches)

    def test_no_new_batch_curates_nothing_and_leaves_the_state_seed_alone_writes(self):
        self.mirror()
        p = self.curate("--list", self.write_listing("same.json", alpha=1, beta=1))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([command for command, _ in self.calls()], ["seed-state", "enqueue"])
        self.assertIn(f"curate: 0 batches published since {VERSION}, 0 curated", p.stdout)
        self.assertEqual(os.listdir(self.curated), [])
        self.assertEqual(os.path.getsize(self.report), 0)
        curated_first = self.batches()
        self.run_dir = os.path.join(self.dir, "seed-only")
        self.mirror()
        p = self.release("--step", "seed", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.batches(os.path.join(self.run_dir, "state.json")), curated_first)

    def test_a_dry_run_lists_what_it_would_curate_and_changes_nothing(self):
        self.mirror()
        p = self.curate("--list", self.listing, "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(
            p.stdout,
            f"curate (dry run): 2 batches published since {VERSION} would be curated\n"
            "  batch_dlc_beta_ver02\n  batch_dlc_gamma_ver01\n",
        )
        self.assertEqual([command for command, _ in self.calls()], ["seed-state", "enqueue"])
        scratch = os.path.join(self.run_dir, "curate-dry-run-state.json")
        for _, call in self.calls():
            self.assertEqual(call[:2], ["--state-file", scratch])
        self.assertEqual(os.listdir(self.run_dir), ["reference"])
        self.assertEqual(os.listdir(self.curated), [])
        # After a run that left a batch, the dry run lists what is left.
        self.curate("--list", self.listing, STUB_CURATE_FAILS="batch_dlc_gamma")
        p = self.curate("--list", self.listing, "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("1 batches published", p.stdout)
        self.assertEqual(p.stdout.splitlines()[1:], ["  batch_dlc_gamma_ver01"])
        self.assertEqual(self.batches()["batch_dlc_gamma"]["status"], "failed")

    def test_a_listing_that_cannot_be_read_stops_the_step_with_nothing_curated(self):
        self.mirror()
        # No --list: usnm-ingest asks LoC, which the stub has no copy of.
        p = self.curate()
        self.assertEqual(p.returncode, 1)
        self.assertIn("the batch listing (LoC's own, usnm-ingest's default) could not be read", p.stderr)
        self.assertIn("nothing was curated", p.stderr)
        self.assertEqual([command for command, _ in self.calls()], ["seed-state", "enqueue"])
        self.assertEqual(self.calls()[-1][1][-1], "enqueue")
        self.assertEqual(os.listdir(self.curated), [])
        os.remove(self.calls_file)
        p = self.curate("--list", os.path.join(self.dir, "missing.json"))
        self.assertEqual(p.returncode, 1)
        self.assertIn("--list: no readable file", p.stderr)
        self.assertEqual(self.calls(), [])
        # The same run directory curates once the listing can be read.
        p = self.curate(STUB_LOC_LISTING=self.listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.batches()["batch_dlc_gamma"]["status"], "curated")

    def test_a_batch_left_uncurated_fails_the_step_and_a_rerun_continues(self):
        self.mirror()
        p = self.curate("--list", self.listing, STUB_CURATE_FAILS="batch_dlc_beta")
        self.assertEqual(p.returncode, 1)
        self.assertIn("1 of 2 new batches aren't curated", p.stderr)
        self.assertIn("  batch_dlc_beta_ver02\tfailed\n  batch_dlc_gamma_ver01\tcurated\n", p.stdout)
        # The served version of the batch is still what a release would read.
        self.assertEqual(self.batches()["batch_dlc_beta"]["curated"], self.served[1]["curated"])
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f"curate: 2 batches published since {VERSION}, 2 curated", p.stdout)
        self.assertEqual(self.batches()["batch_dlc_beta"]["curated"]["version"], 2)
        # Nothing is left: a third run curates nothing.
        os.remove(self.calls_file)
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([command for command, _ in self.calls()], ["seed-state", "enqueue"])

    def test_a_curated_batch_whose_title_the_catalog_lacks_is_named(self):
        self.mirror(titles=["sn00000002"])
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("note: curated, but the release leaves these batches out", p.stderr)
        self.assertIn("  batch_dlc_gamma\tsn00000001\n", p.stderr)
        self.assertNotIn("batch_dlc_beta", p.stderr)

    def upgraded(self):
        """A listing where beta's version 2 adds a title the mirrored catalog lacks, and the record
        beta is served from."""
        listing = self.write_listing("upgrade.json", titles={"beta": ["sn00000002", "sn00000009"]},
                                     alpha=1, beta=2, gamma=1)  # fmt: skip
        served = {"batch": "batch_dlc_beta", "version": 1, "status": "curated",
                  "source_url": "seeded:" + VERSION, "curated": self.served[1]["curated"]}  # fmt: skip
        return listing, served

    def report_lines(self):
        with open(self.report) as f:
            return f.read().splitlines()

    def test_a_served_batch_stays_served_when_its_newer_version_names_a_title_the_catalog_lacks(self):
        self.mirror()
        listing, served = self.upgraded()
        p = self.curate("--list", listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        # The record a release reads is the served one again, so the release keeps the batch.
        self.assertEqual(self.batches()["batch_dlc_beta"], served)
        self.assertEqual(self.batches()["batch_dlc_gamma"]["curated"]["version"], 1)
        self.assertIn("2 batches published", p.stdout)
        self.assertIn(", 1 curated, 1 kept on the served version\n", p.stdout)
        kept = "batch_dlc_beta_ver02\tkept-served\tsn00000009"
        self.assertEqual(self.report_lines(), ["batch_dlc_gamma_ver01\tcurated", kept])
        self.assertIn("note: these served batches stay on the curation they are served from", p.stderr)
        self.assertIn("  batch_dlc_beta_ver02\tsn00000009\n", p.stderr)
        self.assertNotIn("the release leaves these batches out", p.stderr)
        # The newer version's files stay in the local copy, beside the served version's.
        self.assertTrue(os.path.isdir(os.path.join(self.curated, "pages", "batch_dlc_beta", "v02")))
        p = self.release("--step", "seed", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"], served)
        self.assertEqual(self.report_lines(), ["batch_dlc_gamma_ver01\tcurated", kept])
        # Once the mirrored catalog has the title, the step curates the newer version and keeps it.
        with open(os.path.join(self.run_dir, "reference", "catalog", "titles.json"), "w") as f:
            json.dump([{"lccn": lccn} for lccn in ("sn00000001", "sn00000002", "sn00000009")], f)
        p = self.curate("--list", listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"]["curated"]["version"], 2)
        self.assertIn("2 curated, 0 kept on the served version", p.stdout)
        curated = ["batch_dlc_beta_ver02\tcurated", "batch_dlc_gamma_ver01\tcurated"]
        self.assertEqual(self.report_lines(), curated)

    def test_a_served_batch_stays_served_when_the_curation_fails_or_is_stopped(self):
        self.mirror()
        listing, served = self.upgraded()
        p = self.curate("--list", listing, STUB_CURATE_FAILS="batch_dlc_gamma", STUB_CURATE_EXIT="3")
        self.assertEqual(p.returncode, 1)
        self.assertIn("usnm-ingest curate stopped with exit 3", p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"], served)
        kept = "batch_dlc_beta_ver02\tkept-served\tsn00000009"
        self.assertEqual(self.report_lines(), ["batch_dlc_gamma_ver01\tfailed", kept])
        # A step killed after the curation leaves the newer version's record. seed puts the served
        # one back, and so does a rerun of the step.
        for step in (["--step", "seed"], ["--step", "curate", "--list", listing]):
            self.run_dir = os.path.join(self.dir, "stopped-before-" + step[1])
            self.state = os.path.join(self.run_dir, "state.json")
            self.report = os.path.join(self.run_dir, "curate-report.tsv")
            self.mirror()
            p = self.curate("--list", listing, STUB_CURATE_KILLS="1")
            self.assertEqual(p.returncode, -9)
            self.assertEqual(self.batches()["batch_dlc_beta"]["curated"]["version"], 2)
            p = self.release(*step, STUB_CALLS=self.calls_file)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(self.batches()["batch_dlc_beta"], served)
            self.assertIn("  batch_dlc_beta_ver02\tsn00000009\n", p.stderr)
            self.assertIn(kept, self.report_lines())

    def interrupted(self):
        """A step killed once beta's version 2, which names a title the catalog lacks, is the
        curation in beta's record. Returns a listing where LoC has since published beta's version
        3, whose titles the catalog has, and the record beta is served from."""
        listing, served = self.upgraded()
        p = self.curate("--list", listing, STUB_CURATE_KILLS="1")
        self.assertEqual(p.returncode, -9)
        self.assertEqual(self.batches()["batch_dlc_beta"]["curated"]["version"], 2)
        return self.write_listing("newer.json", alpha=1, beta=3, gamma=1), served

    def test_a_served_batch_stays_served_when_a_version_after_an_interrupted_one_fails(self):
        self.mirror()
        listing, served = self.interrupted()
        p = self.curate("--list", listing, STUB_CURATE_FAILS="batch_dlc_beta")
        # The failed version 3 is reported and fails the step. The record's curation was version 2,
        # which the release would leave out, so the served one is back whatever the record's status.
        self.assertEqual(p.returncode, 1)
        self.assertIn("1 of 2 new batches aren't curated", p.stderr)
        self.assertIn("2 batches published", p.stdout)
        self.assertIn(", 1 curated, 1 kept on the served version\n", p.stdout)
        self.assertEqual(self.batches()["batch_dlc_beta"], served)
        kept = "batch_dlc_beta_ver02\tkept-served\tsn00000009"
        failed = "batch_dlc_beta_ver03\tfailed"
        self.assertEqual(self.report_lines(), [failed, "batch_dlc_gamma_ver01\tcurated", kept])
        self.assertIn("  batch_dlc_beta_ver02\tsn00000009\n", p.stderr)
        self.assertIn("they aren't curated and a release seeded now leaves them out", p.stderr)
        self.assertIn("  " + failed + "\n", p.stderr)
        # A rerun queues version 3 again, and curated it is the record's curation.
        p = self.curate("--list", listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"]["curated"]["version"], 3)
        curated = ["batch_dlc_beta_ver03\tcurated", "batch_dlc_gamma_ver01\tcurated"]
        self.assertEqual(self.report_lines(), curated)

    def test_a_served_batch_stays_served_when_a_version_after_an_interrupted_one_stays_queued(self):
        self.mirror()
        listing, served = self.interrupted()
        p = self.curate("--list", listing, STUB_CURATE_LEAVES="batch_dlc_beta")
        self.assertEqual(p.returncode, 1)
        self.assertIn("1 of 2 new batches aren't curated", p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"], served)
        kept = "batch_dlc_beta_ver02\tkept-served\tsn00000009"
        queued = "batch_dlc_beta_ver03\tqueued"
        self.assertEqual(self.report_lines(), [queued, "batch_dlc_gamma_ver01\tcurated", kept])
        self.assertIn("  " + queued + "\n", p.stderr)

    def test_seed_and_release_see_a_failed_version_after_an_interrupted_one_when_the_step_stopped(self):
        self.mirror()
        listing, served = self.interrupted()
        # The rerun is killed too, with version 3 failed: no run of the step put the record back.
        p = self.curate("--list", listing, STUB_CURATE_FAILS="batch_dlc_beta", STUB_CURATE_KILLS="1")
        self.assertEqual(p.returncode, -9)
        held = self.batches()["batch_dlc_beta"]
        self.assertEqual((held["version"], held["status"], held["curated"]["version"]), (3, "failed", 2))
        # A dry run names it and changes nothing.
        p = self.curate("--dry-run", "--list", listing)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("would put back the curation they are served from", p.stderr)
        self.assertIn("  batch_dlc_beta_ver02\tsn00000009\n", p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"], held)
        # The release step reads the state file as it is, so it refuses until seed has run.
        quickwit = os.path.join(self.dir, "quickwit")
        with open(quickwit, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(quickwit, 0o755)
        before = self.calls()
        p = self.release("--step", "release", "--no-db-holds", STUB_CALLS=self.calls_file,
                         USNM_QUICKWIT_BIN=quickwit)  # fmt: skip
        self.assertEqual(p.returncode, 1)
        self.assertIn("(batch_dlc_beta_ver02): run --step seed first", p.stderr)
        self.assertEqual(self.calls(), before)
        p = self.release("--step", "seed", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"], served)
        self.assertIn("  batch_dlc_beta_ver03\tfailed\n", p.stderr)
        kept = "batch_dlc_beta_ver02\tkept-served\tsn00000009"
        self.assertEqual(self.report_lines(), ["batch_dlc_beta_ver03\tfailed", kept])
        p = self.release("--step", "release", "--no-db-holds", STUB_CALLS=self.calls_file,
                         USNM_QUICKWIT_BIN=quickwit)  # fmt: skip
        self.assertNotIn("run --step seed first", p.stderr)

    def build(self):
        """The release step, with a quickwit to find."""
        quickwit = os.path.join(self.dir, "quickwit")
        with open(quickwit, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(quickwit, 0o755)
        return self.release("--step", "release", "--no-db-holds", STUB_CALLS=self.calls_file,
                            USNM_QUICKWIT_BIN=quickwit)  # fmt: skip

    def test_release_is_refused_while_the_state_lacks_a_serving_batch(self):
        self.mirror()
        listing, served = self.upgraded()
        # seed-state writes a record at a time. Stopped after the first, it leaves beta out.
        # Stopped before the first, it leaves no state file.
        for after, lacks in (("1", "1 of the 2"), ("0", "2 of the 2")):
            self.run_dir = os.path.join(self.dir, "seeding-stopped-after-" + after)
            self.state = os.path.join(self.run_dir, "state.json")
            self.mirror()
            p = self.curate("--list", listing, STUB_SEED_STOPS_AFTER=after)
            self.assertNotEqual(p.returncode, 0)
            if after == "0":
                os.remove(self.state)
            else:
                self.assertEqual(list(self.batches()), ["batch_dlc_alpha"])
            before = self.calls()
            p = self.build()
            self.assertEqual(p.returncode, 1)
            self.assertIn("has no record for " + lacks + " batches the serving version has", p.stderr)
            self.assertIn("batch_dlc_beta", p.stderr)
            self.assertIn("run --step seed first", p.stderr)
            self.assertEqual(self.calls(), before)
        # Putting a served record back takes the held one out first. When seed-state then fails,
        # the state file has neither.
        self.run_dir = os.path.join(self.dir, "run")
        self.state = os.path.join(self.run_dir, "state.json")
        p = self.curate("--list", listing, STUB_CURATE_KILLS="1")
        self.assertEqual(p.returncode, -9)
        p = self.release("--step", "seed", STUB_CALLS=self.calls_file, STUB_SEED_FAILS="1")
        self.assertEqual(p.returncode, 1)
        self.assertIn("seed-state could not put the served records back", p.stderr)
        self.assertNotIn("batch_dlc_beta", self.batches())
        p = self.build()
        self.assertEqual(p.returncode, 1)
        lacks = "has no record for 1 of the 2 batches the serving version has (batch_dlc_beta)"
        self.assertIn(lacks, p.stderr)
        # seed writes the record the state lacks, and the release starts.
        p = self.release("--step", "seed", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.batches()["batch_dlc_beta"], served)
        self.assertEqual(self.build().returncode, 0)

    def test_a_release_from_a_sample_isn_t_asked_for_every_serving_batch(self):
        self.served += [self.batch("batch_dlc_c%03d" % i, 1, "sn00000001") for i in range(60)]
        self.mirror()
        p = self.release("--step", "seed", "--sample", "1pct", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.batches()), 1)
        p = self.build()
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_dry_run_writes_nothing_to_the_raw_store_and_a_real_run_keeps_the_listing_there(self):
        self.mirror()
        raw = os.path.join(self.dir, "raw")
        os.mkdir(raw)
        # No --list: usnm-ingest asks LoC, and keeps what it fetched in a raw store it is given.
        p = self.curate("--dry-run", STUB_LOC_LISTING=self.listing, USNM_RAW_URL=raw)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("curate (dry run): 2 batches published", p.stdout)
        self.assertEqual(os.listdir(raw), [])
        # A raw store that can't be written doesn't stop a dry run. It stops a real one.
        unwritable = os.path.join(self.listing, "raw")
        p = self.curate("--dry-run", STUB_LOC_LISTING=self.listing, USNM_RAW_URL=unwritable)
        self.assertEqual(p.returncode, 0, p.stderr)
        p = self.curate(STUB_LOC_LISTING=self.listing, USNM_RAW_URL=unwritable)
        self.assertEqual(p.returncode, 1)
        self.assertIn("or its copy could not be written to the raw store, USNM_RAW_URL", p.stderr)
        self.assertNotIn("batch_dlc_gamma", self.batches())
        p = self.curate(STUB_LOC_LISTING=self.listing, USNM_RAW_URL=raw)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(os.listdir(raw), ["listings"])

    def test_it_needs_the_mirror_and_comes_before_seed(self):
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 1)
        self.assertIn("reference/current.json: run --step mirror first", p.stderr)
        self.mirror()
        os.rename(self.run_dir + "/reference/catalog/titles.json", self.dir + "/titles.json")
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 1)
        self.assertIn("reference/catalog/titles.json: run --step mirror first", p.stderr)
        self.assertEqual(self.calls(), [])
        os.rename(self.dir + "/titles.json", self.run_dir + "/reference/catalog/titles.json")
        p = self.release("--step", "seed", "--sample", "1pct", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 0, p.stderr)
        os.remove(self.calls_file)
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 1)
        self.assertIn("curate comes before seed", p.stderr)
        self.assertEqual(self.calls(), [])

    def test_a_sample_is_refused_with_it_and_after_it(self):
        self.mirror()
        p = self.curate("--list", self.listing, "--sample", "1pct")
        self.assertEqual(p.returncode, 1)
        self.assertIn("--sample: not with --step curate", p.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.curate("--list", self.listing).returncode, 0)
        os.remove(self.calls_file)
        p = self.release("--step", "seed", "--sample", "1pct", STUB_CALLS=self.calls_file)
        self.assertEqual(p.returncode, 1)
        self.assertIn("--sample: the curate step ran in", p.stderr)
        self.assertEqual(self.calls(), [])

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_the_local_copy_of_curated_must_be_writable(self):
        self.mirror()
        os.chmod(self.curated, 0o555)
        self.addCleanup(os.chmod, self.curated, 0o755)
        p = self.curate("--list", self.listing)
        self.assertEqual(p.returncode, 1)
        self.assertIn("isn't writable", p.stderr)
        self.assertEqual(self.calls(), [])
        # A dry run writes nothing there, so it needs no write access.
        p = self.curate("--list", self.listing, "--dry-run")
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_the_runtime_limit_is_passed_to_the_curation(self):
        self.mirror()
        p = self.curate("--list", self.listing, USNM_CURATE_MAX_RUNTIME_SECS="soon")
        self.assertEqual(p.returncode, 1)
        self.assertIn("USNM_CURATE_MAX_RUNTIME_SECS: a number of seconds", p.stderr)
        p = self.curate("--list", self.listing, USNM_CURATE_MAX_RUNTIME_SECS="3600")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.calls()[-1][1][-3:], ["curate", "--max-runtime-secs", "3600"])

    def test_the_usage_and_the_step_list_name_it(self):
        p = self.release("--help")
        self.assertIn("--step curate [--list PATH_OR_URL] [--dry-run]", p.stderr)
        self.assertIn("curate   curates the batches LoC published since the serving version", p.stderr)
        self.assertIn("usnm must be in the himds group.", p.stderr)
        self.assertNotIn("set -euo pipefail", p.stderr)
        p = self.release("--step", "nothing")
        self.assertIn("--step: mirror, curate, seed, release,", p.stderr)


if __name__ == "__main__":
    unittest.main()
