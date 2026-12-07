"""Tests for the pinned apt bases of the native Tesseract build and the usnm_iris, usnm_qwen and
usnm_surya images (#1683).

scripts/ci/apt-base.sh reads boinc/apps/<app>/base.lock; the Containerfiles install from the
Debian or Ubuntu snapshot only in their apt-* stages, which the bases are built from.
"""

import os
import re
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/apt-base.sh"
BASE_WORKFLOW = ROOT / ".github/workflows/tesseract-base.yml"
IMAGE = "ghcr.io/tgoodyear/usnm-tesseract-base"
DIGEST = {name: "sha256:" + name * 64 for name in "abcd"}
KEYS = {"native": ["NATIVE_BASE"], "iris": ["IRIS_TOOLS_BASE", "IRIS_BASE"],
        "qwen": ["QWEN_BASE"], "surya": ["SURYA_CUDA_BASE", "SURYA_VULKAN_BASE"]}
# The apps on llama.cpp's Ubuntu images; the others are on Debian.
UBUNTU = ("qwen", "surya")
INSTALL = ROOT / "boinc/apps/apt-ubuntu-snapshot.sh"


def containerfile(app):
    return ROOT / f"boinc/apps/{app}/Containerfile"


def stages(text):
    """Each stage's name (or its index) -> (FROM line, body), in order."""
    out = {}
    for index, part in enumerate(re.split(r"(?m)^(?=FROM )", text)[1:]):
        head, _, body = part.partition("\n")
        name = head.split(" AS ", 1)[1].strip() if " AS " in head else str(index)
        out[name] = (head, body)
    return out


class Script(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.dir)], check=False)

    def run_script(self, lock_text, *args, env=None):
        lock = self.dir / "base.lock"
        lock.write_text(lock_text)
        return subprocess.run(
            ["bash", str(SCRIPT), "--lock", str(lock), *args],
            capture_output=True, text=True, env=env, check=False,
        )

    @staticmethod
    def lock(app, *values):
        return "# comment\n" + "".join(f"{key}={value}\n" for key, value in zip(KEYS[app], values))

    def fake_tool(self, name, snapshot, recipe, distro="debian"):
        tool = self.dir / "bin" / name
        tool.parent.mkdir(exist_ok=True)
        tool.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> "{self.dir}/calls"\n'
            'case "$1" in pull) exit 0 ;; image) ;; *) exit 2 ;; esac\n'
            f'case "$*" in *{distro}-snapshot*) echo "{snapshot}" ;; *apt-recipe*) echo "{recipe}" ;; *) exit 2 ;; esac\n'
        )
        tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
        return {**os.environ, "PATH": f"{tool.parent}:{os.environ['PATH']}"}

    def test_the_repository_locks_parse(self):
        for app in KEYS:
            with self.subTest(app=app):
                done = subprocess.run(["bash", str(SCRIPT), "--app", app], capture_output=True, text=True, check=False)
                self.assertEqual(done.returncode, 0, done.stderr)
                lines = done.stdout.splitlines()
                self.assertIn(len(lines), (0, len(KEYS[app])))
                for line, key in zip(lines, KEYS[app]):
                    self.assertRegex(line, rf"^{key}={re.escape(IMAGE)}@sha256:[0-9a-f]{{64}}$")

    def test_a_lock_with_every_value_empty_prints_nothing(self):
        for app, keys in KEYS.items():
            with self.subTest(app=app):
                done = self.run_script(self.lock(app, *[""] * len(keys)), "--app", app)
                self.assertEqual((done.returncode, done.stdout), (0, ""), done.stderr)

    def test_a_pinned_app_prints_its_build_arguments(self):
        done = self.run_script(self.lock("native", f"{IMAGE}@{DIGEST['a']}"), "--app", "native")
        self.assertEqual((done.returncode, done.stdout), (0, f"NATIVE_BASE={IMAGE}@{DIGEST['a']}\n"), done.stderr)
        done = self.run_script(self.lock("iris", f"{IMAGE}@{DIGEST['a']}", f"{IMAGE}@{DIGEST['b']}"), "--app", "iris")
        self.assertEqual(done.stdout, f"IRIS_TOOLS_BASE={IMAGE}@{DIGEST['a']}\nIRIS_BASE={IMAGE}@{DIGEST['b']}\n", done.stderr)

    def test_a_malformed_lock_fails(self):
        good = f"{IMAGE}@{DIGEST['a']}"
        for why, app, text in [
            ("a tag, not a digest", "native", self.lock("native", f"{IMAGE}:latest")),
            ("another image", "native", self.lock("native", f"ghcr.io/someone/else@{DIGEST['a']}")),
            ("a short digest", "native", self.lock("native", f"{IMAGE}@sha256:abc")),
            ("one base of two", "iris", self.lock("iris", good, "")),
            ("one base of two", "surya", self.lock("surya", "", good)),
            ("another app's key", "qwen", self.lock("qwen", "") + "SURYA_CUDA_BASE=\n"),
            ("a missing key", "iris", "IRIS_BASE=\n"),
            ("a repeated key", "native", self.lock("native", "") + "NATIVE_BASE=\n"),
            ("another app's key", "native", self.lock("native", "") + "IRIS_BASE=\n"),
            ("no equals sign", "native", "NATIVE_BASE\n"),
        ]:
            with self.subTest(why=why):
                done = self.run_script(text, "--app", app)
                self.assertEqual(done.returncode, 1, done.stdout)
                self.assertIn("apt-base.sh:", done.stderr)

    def test_flags_are_named_and_checked(self):
        for args in [[], ["--app", "worker"], ["--app", "native", "--check-label", "buildah"], ["native"],
                     ["--print-recipe"], ["--app", "native", "--print-recipe", "--check-label", "docker"],
                     ["--app", "native", "--only", "IRIS_BASE"], ["--app", "native", "--only"],
                     ["--app", "native", "--print-recipe", "--only", "NATIVE_BASE"]]:
            with self.subTest(args=args):
                self.assertEqual(self.run_script(self.lock("native", ""), *args).returncode, 1)

    def test_the_labels_must_be_the_containerfiles_snapshot_and_recipe(self):
        for app in KEYS:
            snapshot = re.search(r"^ARG SNAPSHOT=(\S+)$", containerfile(app).read_text(), re.M).group(1)
            recipe = subprocess.run(["bash", str(SCRIPT), "--app", app, "--print-recipe"],
                                    capture_output=True, text=True, check=True).stdout.strip()
            self.assertRegex(recipe, r"^[0-9a-f]{64}$")
            text = self.lock(app, *[f"{IMAGE}@{DIGEST[d]}" for d in "abcd"[: len(KEYS[app])]])
            distro = "ubuntu" if app in UBUNTU else "debian"
            for tool in ("docker", "podman"):
                with self.subTest(app=app, tool=tool, labels="match"):
                    done = self.run_script(text, "--app", app, "--check-label", tool,
                                           env=self.fake_tool(tool, snapshot, recipe, distro))
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(len(done.stdout.splitlines()), len(KEYS[app]))
                    calls = (self.dir / "calls").read_text()
                    for digest in "abcd"[: len(KEYS[app])]:
                        self.assertIn(f"pull --quiet --platform linux/amd64 {IMAGE}@{DIGEST[digest]}", calls)
                for why, labels, message in [
                    ("snapshot", ("20250101T000000Z", recipe), "not the Containerfile's SNAPSHOT"),
                    ("recipe", (snapshot, "0" * 64), "other apt stages"),
                    ("none", ("", ""), "not the Containerfile's SNAPSHOT"),
                ]:
                    with self.subTest(app=app, tool=tool, differs=why):
                        done = self.run_script(text, "--app", app, "--check-label", tool,
                                               env=self.fake_tool(tool, *labels, distro))
                        self.assertEqual(done.returncode, 1, done.stdout)
                        self.assertIn(message, done.stderr)
                        self.assertEqual(done.stdout, "")

    def test_only_names_one_base_of_a_whole_lock(self):
        # A usnm_surya build uses one of its two bases: the other isn't pulled, but the lock is
        # still read whole.
        snapshot = re.search(r"^ARG SNAPSHOT=(\S+)$", containerfile("surya").read_text(), re.M).group(1)
        recipe = subprocess.run(["bash", str(SCRIPT), "--app", "surya", "--print-recipe"],
                                capture_output=True, text=True, check=True).stdout.strip()
        text = self.lock("surya", f"{IMAGE}@{DIGEST['a']}", f"{IMAGE}@{DIGEST['b']}")
        done = self.run_script(text, "--app", "surya", "--only", "SURYA_VULKAN_BASE", "--check-label", "docker",
                               env=self.fake_tool("docker", snapshot, recipe, "ubuntu"))
        self.assertEqual((done.returncode, done.stdout), (0, f"SURYA_VULKAN_BASE={IMAGE}@{DIGEST['b']}\n"), done.stderr)
        calls = (self.dir / "calls").read_text()
        self.assertIn(DIGEST["b"], calls)
        self.assertNotIn(DIGEST["a"], calls)
        done = self.run_script(self.lock("surya", "", ""), "--app", "surya", "--only", "SURYA_CUDA_BASE")
        self.assertEqual((done.returncode, done.stdout), (0, ""), done.stderr)
        done = self.run_script(self.lock("surya", "", f"{IMAGE}@{DIGEST['b']}"), "--app", "surya", "--only", "SURYA_VULKAN_BASE")
        self.assertEqual(done.returncode, 1, done.stdout)

    def test_the_ubuntu_recipes_cover_the_install_script_and_the_llama_digests(self):
        def recipe(app, change=None):
            root = self.dir / "tree"
            subprocess.run(["rm", "-rf", str(root)], check=True)
            (root / "scripts/ci").mkdir(parents=True)
            (root / f"boinc/apps/{app}").mkdir(parents=True)
            (root / "scripts/ci/apt-base.sh").write_text(SCRIPT.read_text())
            files = {"Containerfile": containerfile(app).read_text(), "../apt-ubuntu-snapshot.sh": INSTALL.read_text()}
            if app == "surya":
                files["engine.lock"] = (ROOT / "boinc/apps/surya/engine.lock").read_text()
            if change:
                name, old, new = change
                self.assertIn(old, files[name])
                files[name] = files[name].replace(old, new, 1)
            for name, body in files.items():
                (root / f"boinc/apps/{app}" / name).resolve().write_text(body)
            return subprocess.run(["bash", str(root / "scripts/ci/apt-base.sh"), "--app", app, "--print-recipe"],
                                  capture_output=True, text=True, check=False).stdout

        same = recipe("qwen")
        self.assertRegex(same, r"^[0-9a-f]{64}\n$")
        self.assertEqual(recipe("qwen", ("Containerfile", "# procps for the diagnostics", "# procps")), same)
        self.assertEqual(recipe("qwen", ("Containerfile", "COPY . .", "COPY  . .")), same)
        self.assertNotEqual(recipe("qwen", ("Containerfile", '--packages "procps"', '--packages "procps curl"')), same)
        self.assertNotEqual(recipe("qwen", ("Containerfile", "ARG LLAMA_DIGEST=sha256:", "ARG LLAMA_DIGEST=sha256:0")), same)
        self.assertNotEqual(recipe("qwen", ("../apt-ubuntu-snapshot.sh", "main universe", "main")), same)
        same = recipe("surya")
        self.assertRegex(same, r"^[0-9a-f]{64}\n$")
        self.assertNotEqual(recipe("surya", ("Containerfile", "libgl1 libglib2.0-0", "libgl1")), same)
        self.assertNotEqual(recipe("surya", ("../apt-ubuntu-snapshot.sh", "main universe", "main")), same)
        lock = (ROOT / "boinc/apps/surya/engine.lock").read_text()
        for key in ("LLAMA_DIGEST", "LLAMA_VULKAN_DIGEST"):
            value = re.search(rf"^{key}=sha256:([0-9a-f]{{64}})$", lock, re.M).group(1)
            other = ("1" if value[0] == "0" else "0") + value[1:]
            self.assertNotEqual(recipe("surya", ("engine.lock", f"{key}=sha256:{value}", f"{key}=sha256:{other}")), same)
        # Another pin of the lock isn't part of the apt stages.
        other = next(line for line in lock.splitlines() if re.match(r"[A-Z_]+=", line) and not line.startswith("LLAMA_"))
        self.assertEqual(recipe("surya", ("engine.lock", other, other + "x")), same)

    def test_the_recipe_covers_the_apt_stages_and_iris_runtime_lock_only(self):
        def recipe(app, body, runtime=None):
            root = self.dir / "tree"
            (root / "scripts/ci").mkdir(parents=True, exist_ok=True)
            (root / f"boinc/apps/{app}").mkdir(parents=True, exist_ok=True)
            (root / "scripts/ci/apt-base.sh").write_text(SCRIPT.read_text())
            (root / f"boinc/apps/{app}/Containerfile").write_text(body)
            (root / f"boinc/apps/{app}/runtime.lock").write_text(runtime or (ROOT / "boinc/apps/iris/runtime.lock").read_text())
            return subprocess.run(["bash", str(root / "scripts/ci/apt-base.sh"), "--app", app, "--print-recipe"],
                                  capture_output=True, text=True, check=True).stdout

        native = containerfile("native").read_text()
        same = recipe("native", native)
        self.assertEqual(recipe("native", native.replace("COPY stubs.c", "COPY  stubs.c")), same)
        self.assertEqual(recipe("native", native.replace("# The apt base (#1683).", "# The base.")), same)
        self.assertNotEqual(recipe("native", native.replace("libtiff-dev", "libtiff-dev libtiff-tools")), same)
        iris = containerfile("iris").read_text()
        same = recipe("iris", iris)
        self.assertEqual(recipe("iris", iris.replace("model.lock boinc", "model.lock  boinc")), same)
        self.assertNotEqual(recipe("iris", iris.replace("python3 python3-venv", "python3 python3-venv python3-pip")), same)
        self.assertNotEqual(recipe("iris", iris, (ROOT / "boinc/apps/iris/runtime.lock").read_text() + "x\n"), same)


class Containerfiles(unittest.TestCase):
    def test_only_the_apt_stages_install_from_the_snapshot(self):
        for app in KEYS:
            for name, (head, body) in stages(containerfile(app).read_text()).items():
                with self.subTest(app=app, stage=name):
                    if name.startswith("apt-"):
                        continue
                    self.assertNotIn("apt-get", body)
                    self.assertNotRegex(body, r"> /etc/apt/sources")
                    self.assertNotIn("Acquire::Check-Valid-Until", body)
                    self.assertNotIn("apt-ubuntu-snapshot.sh", body)

    def test_the_ubuntu_apt_stages_install_only_through_the_snapshot_script(self):
        for app in UBUNTU:
            for name, (head, body) in stages(containerfile(app).read_text()).items():
                if not name.startswith("apt-"):
                    continue
                with self.subTest(app=app, stage=name):
                    self.assertNotIn("apt-get", body)
                    self.assertIn('RUN /usr/local/sbin/apt-ubuntu-snapshot.sh --snapshot "$SNAPSHOT" --packages "', body)
        script = INSTALL.read_text()
        self.assertIn("https://snapshot.ubuntu.com/ubuntu/$snapshot ", script)
        # Only the snapshot's sources are read, so the live archive isn't contacted.
        self.assertIn('-o Dir::Etc::sourcelist="$list" -o Dir::Etc::sourceparts=-', script)
        self.assertTrue(os.access(INSTALL, os.X_OK))

    def test_the_bases_default_to_the_apt_stages(self):
        native = containerfile("native").read_text()
        self.assertIn("ARG NATIVE_BASE=apt-native\n", native)
        self.assertEqual([h for h, _ in stages(native).values() if "${NATIVE_BASE}" in h], ["FROM ${NATIVE_BASE}"])
        iris = containerfile("iris").read_text()
        self.assertIn("ARG IRIS_TOOLS_BASE=apt-iris-tools\n", iris)
        self.assertIn("ARG IRIS_BASE=apt-iris\n", iris)
        uses = {name: head for name, (head, _) in stages(iris).items() if "_BASE}" in head}
        self.assertEqual(list(uses.values()), ["FROM ${IRIS_TOOLS_BASE} AS fetch", "FROM ${IRIS_BASE}"])
        self.assertEqual(list(uses)[0], "fetch")
        self.assertEqual(list(uses)[1], list(stages(iris))[-1])
        qwen = containerfile("qwen").read_text()
        self.assertIn("ARG QWEN_BASE=apt-qwen\n", qwen)
        self.assertEqual([n for n, (h, _) in stages(qwen).items() if "_BASE}" in h], [list(stages(qwen))[-1]])
        self.assertEqual(stages(qwen)[list(stages(qwen))[-1]][0], "FROM ${QWEN_BASE}")
        surya = containerfile("surya").read_text()
        self.assertIn("ARG SURYA_CUDA_BASE=apt-surya-cuda\n", surya)
        self.assertIn("ARG SURYA_VULKAN_BASE=apt-surya-vulkan\n", surya)
        uses = [head for head, _ in stages(surya).values() if "_BASE}" in head]
        self.assertEqual(uses, ["FROM ${SURYA_CUDA_BASE} AS base-cuda", "FROM ${SURYA_VULKAN_BASE} AS base-vulkan"])
        self.assertEqual(stages(surya)[list(stages(surya))[-1]][0], "FROM base-${LLAMA_VARIANT}")
        for text, names in [(native, ["apt-native"]), (iris, ["apt-sources", "apt-iris-tools", "apt-iris-debs", "apt-iris"]),
                            (qwen, ["apt-qwen"]), (surya, ["apt-surya-cuda", "apt-surya-vulkan"])]:
            for name in names:
                self.assertIn(name, stages(text))

    def test_the_bases_record_and_check_the_snapshot(self):
        for app, published in [("native", ["apt-native"]), ("iris", ["apt-sources"])]:
            built = stages(containerfile(app).read_text())
            for name in published:
                self.assertIn("LABEL org.usnewsmap.debian-snapshot=${SNAPSHOT}", built[name][1])
            checked = [name for name, (head, body) in built.items() if "_BASE}" in head and "grep -qxF" in body]
            last = list(built)[-1]
            self.assertEqual(checked, [last] if app == "native" else ["fetch", last], checked)
        for app, published in [("qwen", ["apt-qwen"]), ("surya", ["apt-surya-cuda", "apt-surya-vulkan"])]:
            built = stages(containerfile(app).read_text())
            for name in published:
                self.assertIn("LABEL org.usnewsmap.ubuntu-snapshot=${SNAPSHOT}", built[name][1])
            last = list(built)[-1]
            self.assertIn('grep -qF "https://snapshot.ubuntu.com/ubuntu/${SNAPSHOT} " /etc/apt/usnm-snapshot.list', built[last][1])

    def test_iris_downloads_each_deb_once_and_the_licence_in_the_fetch_stage(self):
        built = stages(containerfile("iris").read_text())
        self.assertIn("*.deb) dest=", built["apt-iris-debs"][1])
        self.assertIn("LICENSE) continue", built["apt-iris-debs"][1])
        self.assertIn("*.deb) continue", built["fetch"][1])
        self.assertIn("LICENSE) dest=/out/LICENSE", built["fetch"][1])


class Workflows(unittest.TestCase):
    text = BASE_WORKFLOW.read_text()

    def test_the_app_bases_are_built_by_the_matrix_the_locks_name(self):
        include = re.findall(
            r"- \{app: (\w+), name: ([\w-]+), target: (apt-[\w-]+), context: ([\w./]+), distro: (\w+)\}", self.text)
        self.assertEqual(sorted(include), [
            ("iris", "iris", "apt-iris", ".", "debian"),
            ("iris", "iris-tools", "apt-iris-tools", ".", "debian"),
            ("native", "native", "apt-native", "boinc/apps/native", "debian"),
            ("qwen", "qwen", "apt-qwen", ".", "ubuntu"),
            ("surya", "surya-cuda", "apt-surya-cuda", ".", "ubuntu"),
            ("surya", "surya-vulkan", "apt-surya-vulkan", ".", "ubuntu"),
        ])
        for app, name, target, _, distro in include:
            self.assertEqual(distro, "ubuntu" if app in UBUNTU else "debian")
            self.assertIn(f" AS {target}\n", containerfile(app).read_text())
            key = name.upper().replace("-", "_") + "_BASE"
            self.assertIn(key, (ROOT / f"boinc/apps/{app}/base.lock").read_text())

    def test_the_lock_job_waits_for_the_app_bases(self):
        self.assertIn("needs: [publish, publish-apps]", self.text)
        for app in KEYS:
            self.assertIn(f"boinc/apps/{app}/base.lock", self.text)

    def test_the_consuming_workflows_pass_the_pinned_bases(self):
        for workflow, app in [("boinc-ocr-native.yml", "native"), ("boinc-iris.yml", "iris")]:
            text = (ROOT / ".github/workflows" / workflow).read_text()
            with self.subTest(workflow=workflow):
                if workflow == "boinc-ocr-native.yml":
                    selector = re.search(r"(?m)^boinc_ocr_native='(.*)'$", (ROOT / "scripts/ci/changes.sh").read_text())[1]
                    self.assertIn(r"scripts/ci/apt-base\.sh", selector)
                self.assertIn(f"scripts/ci/apt-base.sh --app {app} --check-label docker", text)
                self.assertIn('"${bases[@]}" -f boinc/apps/', text)
                if workflow == "boinc-iris.yml":
                    self.assertRegex(text, r"(?m)^\s+- \"?scripts/ci/apt-base\.sh\"?$")
        changes = (ROOT / "scripts/ci/changes.sh").read_text()
        for app, only in [("qwen", ""), ("surya", ' --only "$key"')]:
            action = (ROOT / f".github/actions/boinc-{app}-build/action.yml").read_text()
            with self.subTest(app=app):
                self.assertIn(f"scripts/ci/apt-base.sh --app {app}{only} --check-label docker", action)
                self.assertIn("--build-arg \"$line\"", action)
        # ci.yml calls the Qwen workflow when changes.sh says so (#1585), so a change to an apt
        # input must be in the pattern that sets the output. The retired Surya image has no
        # pattern: boinc-surya.yml runs only on a manual dispatch.
        selector = re.search(r"(?m)^boinc_qwen='(.*)'$", changes)[1]
        for path in (r"scripts/ci/apt-base\.sh", r"boinc/apps/apt-ubuntu-snapshot\.sh"):
            self.assertIn(path, selector)
        self.assertNotRegex(changes, r"(?m)^boinc_surya")


if __name__ == "__main__":
    unittest.main()
