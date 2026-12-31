"""Tests for check_appver.py on a real install.py staging, with a stand-in for crypt_prog that
accepts "good <md5 of the file>" as a signature (so a changed file fails, as with BOINC's)."""
import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ca = load("check_appver", HERE / "check_appver.py")
install = load("boinc_install", ROOT / "boinc/scripts/install.py")

CRYPT_PROG = """#!/usr/bin/env python3
import hashlib, sys
op, f, sig, key = sys.argv[1:5]
open(key).read()
ok = open(sig).read().strip() == "good " + hashlib.md5(open(f, "rb").read()).hexdigest()
sys.exit(0 if ok else 1)
"""


class CheckAppver(unittest.TestCase):
    def test_amd_identity_helper_is_signed_and_cannot_be_omitted(self):
        proj = self.root / "amd-project"
        proj.mkdir()
        (proj / "config.xml").write_text("<boinc/>")
        payload = self.root / "fixture"
        payload.write_bytes(b"native-fixture")
        directory = install.install(
            proj, version="1.0", app="usnm_qwen", plan_class="amd_vulkan_8b",
            kind="native", binary=payload,
            extra_files=[f"{name}={payload}" for name in
                         ("llama-server", "llama.lock", "weights.lock", "usnm-amd-device-map",
                          "libggml.so", "libggml-base.so", "libggml-vulkan.so",
                          "libllama-server-impl.so", "libllama-common.so.0")])
        signatures = self.root / "amd-sigs"
        signatures.mkdir()
        for path in directory.iterdir():
            if path.name != "version.xml":
                (signatures / (path.name + ".sig")).write_text("good " + hashlib.md5(path.read_bytes()).hexdigest())
        ca.check(directory, signatures, self.key, str(self.crypt), kind="native")
        for signature in directory.glob("*.sig"):
            signature.unlink()
        helper = next(p for p in directory.iterdir() if p.name.endswith("_usnm-amd-device-map"))
        helper.write_bytes(b"changed")
        with self.assertRaisesRegex(ca.Refused, "does not verify"):
            ca.check(directory, signatures, self.key, str(self.crypt), kind="native")
        for signature in directory.glob("*.sig"):
            signature.unlink()
        helper.write_bytes(payload.read_bytes())
        original_xml = (directory / "version.xml").read_bytes()
        for logical in ("usnm-amd-device-map", "libggml.so", "libggml-base.so", "libggml-vulkan.so"):
            tree = ca.ET.fromstring(original_xml)
            node = next(n for n in tree.findall("file") if n.findtext("logical_name") == logical)
            physical = directory / node.findtext("physical_name")
            content = physical.read_bytes()
            signature = signatures / (physical.name + ".sig")
            signature_content = signature.read_bytes()
            physical.unlink()
            signature.unlink()
            tree.remove(node)
            (directory / "version.xml").write_bytes(ca.ET.tostring(tree))
            with self.subTest(logical=logical), self.assertRaisesRegex(ca.Refused, "missing required bundle files: " + logical):
                ca.check(directory, signatures, self.key, str(self.crypt), kind="native")
            physical.write_bytes(content)
            signature.write_bytes(signature_content)
            (directory / "version.xml").write_bytes(original_xml)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.crypt = self.root / "crypt_prog"
        self.crypt.write_text(CRYPT_PROG)
        self.crypt.chmod(0o755)
        self.key = self.root / "code_sign_public"
        self.key.write_text("1024\nabc\n.\n")
        proj = self.root / "proj"
        proj.mkdir()
        (proj / "config.xml").write_text("<boinc/>")
        wrapper = self.root / "docker_wrapper"
        wrapper.write_bytes(b"wrapper")
        self.dir = install.install(proj, wrapper, "ghcr.io/x/y@sha256:" + "a" * 64, "1.0", "usnm_gold")
        self.sigs = self.root / "sigs"
        self.sigs.mkdir()
        for p in self.dir.iterdir():
            if p.name != "version.xml":
                self.sign(p.name)

    def tearDown(self):
        self.tmp.cleanup()

    def sign(self, name, text=None):
        digest = hashlib.md5((self.dir / name).read_bytes()).hexdigest()
        (self.sigs / (name + ".sig")).write_text(text or f"good {digest}\n")

    def check(self):
        return ca.check(self.dir, self.sigs, self.key, str(self.crypt))

    def test_a_signed_version_passes(self):
        self.assertEqual(
            self.check(),
            [
                "Dockerfile_usnm_gold_1.0_x86_64-pc-linux-gnu_docker",
                "docker_wrapper_usnm_gold_1.0_x86_64-pc-linux-gnu_docker",
                "job_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.toml",
            ],
        )
        self.assertTrue((self.dir / "job_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.toml.sig").is_file())

    def test_refuses_an_orphan_sig(self):
        (self.sigs / "extra_1.sig").write_text("good x")
        with self.assertRaisesRegex(ca.Refused, "a .sig with no staged file: extra_1.sig"):
            self.check()

    def test_refuses_a_missing_sig(self):
        (self.sigs / "job_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.toml.sig").unlink()
        with self.assertRaisesRegex(ca.Refused, "no .sig for job_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.toml"):
            self.check()

    def test_refuses_a_non_signature(self):
        (self.sigs / "notes.txt").write_text("x")
        with self.assertRaisesRegex(ca.Refused, "not a signature: notes.txt"):
            self.check()

    def test_refuses_a_bad_signature_or_changed_bytes(self):
        (self.dir / "Dockerfile_usnm_gold_1.0_x86_64-pc-linux-gnu_docker").write_text("FROM other\n")
        with self.assertRaisesRegex(ca.Refused, "Dockerfile_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.sig does not verify"):
            self.check()

    def test_refuses_version_xml_naming_a_missing_file(self):
        (self.dir / "job_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.toml").unlink()
        (self.sigs / "job_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.toml.sig").unlink()
        with self.assertRaisesRegex(ca.Refused, "version.xml names files that are not staged: job_usnm_gold_1.0_x86_64-pc-linux-gnu_docker.toml"):
            self.check()

    def test_refuses_without_a_public_key(self):
        self.key.unlink()
        with self.assertRaisesRegex(ca.Refused, "no code-signing public key"):
            self.check()

    def test_native_version_with_extra_files_passes_and_validates_kind(self):
        proj = self.root / "native_proj"
        proj.mkdir()
        (proj / "config.xml").write_text("<boinc/>")
        binary = self.root / "usnm-qwen"
        binary.write_bytes(b"native-qwen")
        llama = self.root / "llama-server"
        llama.write_bytes(b"llama-server")
        llama_lock = self.root / "llama.lock"
        llama_lock.write_text("tag = 'b5000'\n")
        weights_lock = self.root / "weights.lock"
        weights_lock.write_text("model = 'qwen3-vl'\n")
        native_dir = install.install(
            proj,
            version="1.0",
            app="usnm_qwen",
            plan_class="apple_gpu_8b",
            platform="arm64-apple-darwin",
            kind="native",
            binary=binary,
            extra_files=[
                f"llama-server={llama}",
                f"llama.lock={llama_lock}",
                f"weights.lock={weights_lock}",
                f"libllama-server-impl.dylib={llama}",
                f"libllama-common.0.dylib={llama}",
            ],
        )
        native_sigs = self.root / "native_sigs"
        native_sigs.mkdir()
        for p in native_dir.iterdir():
            if p.name != "version.xml":
                digest = hashlib.md5(p.read_bytes()).hexdigest()
                (native_sigs / (p.name + ".sig")).write_text(f"good {digest}\n")
        with self.assertRaisesRegex(ca.Refused, "missing <is_wrapper/>"):
            ca.check(native_dir, native_sigs, self.key, str(self.crypt), kind="container")
        with self.assertRaisesRegex(ca.Refused, "must not contain <is_wrapper/>"):
            ca.check(self.dir, self.sigs, self.key, str(self.crypt), kind="native")
        self.assertEqual(
            ca.check(native_dir, native_sigs, self.key, str(self.crypt), kind="native"),
            [
                "usnm_qwen_1.0_arm64-apple-darwin_apple_gpu_8b",
                "usnm_qwen_1.0_arm64-apple-darwin_apple_gpu_8b_libllama-common.0.dylib",
                "usnm_qwen_1.0_arm64-apple-darwin_apple_gpu_8b_libllama-server-impl.dylib",
                "usnm_qwen_1.0_arm64-apple-darwin_apple_gpu_8b_llama-server",
                "usnm_qwen_1.0_arm64-apple-darwin_apple_gpu_8b_llama.lock",
                "usnm_qwen_1.0_arm64-apple-darwin_apple_gpu_8b_weights.lock",
            ],
        )

    def test_refuses_native_qwen_missing_required_bundle_files_or_windows_non_exe_wrapper(self):
        # Remove llama-server from a staged native usnm_qwen version directory and verify check_appver refuses it
        proj = self.root / "bad_qwen_proj"
        proj.mkdir()
        (proj / "config.xml").write_text("<boinc/>")
        binary = self.root / "usnm-qwen"
        binary.write_bytes(b"native-qwen")
        llama = self.root / "llama-server"
        llama.write_bytes(b"llama-server")
        llama_lock = self.root / "llama.lock"
        llama_lock.write_text("tag = 'b5000'\n")
        weights_lock = self.root / "weights.lock"
        weights_lock.write_text("model = 'qwen3-vl'\n")
        native_dir = install.install(
            proj,
            version="1.0",
            app="usnm_qwen",
            plan_class="apple_gpu_8b",
            platform="arm64-apple-darwin",
            kind="native",
            binary=binary,
            extra_files=[
                f"llama-server={llama}",
                f"llama.lock={llama_lock}",
                f"weights.lock={weights_lock}",
                f"libllama-server-impl.dylib={llama}",
                f"libllama-common.0.dylib={llama}",
            ],
        )
        # Strip llama-server from disk and version.xml
        srv_file = native_dir / "usnm_qwen_1.0_arm64-apple-darwin_apple_gpu_8b_llama-server"
        srv_file.unlink()
        spec = ca.ET.parse(native_dir / "version.xml").getroot()
        for f in list(spec.findall("file")):
            if f.findtext("logical_name") == "llama-server":
                spec.remove(f)
        ca.ET.ElementTree(spec).write(native_dir / "version.xml", encoding="unicode")
        sigs = self.root / "bad_qwen_sigs"
        sigs.mkdir()
        for p in native_dir.iterdir():
            if p.name != "version.xml":
                digest = hashlib.md5(p.read_bytes()).hexdigest()
                (sigs / (p.name + ".sig")).write_text(f"good {digest}\n")
        with self.assertRaisesRegex(ca.Refused, "missing required bundle files: llama-server"):
            ca.check(native_dir, sigs, self.key, str(self.crypt), kind="native")

        # Restore llama-server in version.xml and disk, then strip <api_version> to verify check_appver refuses it
        srv_file.write_bytes(b"llama-server")
        digest = hashlib.md5(srv_file.read_bytes()).hexdigest()
        (sigs / (srv_file.name + ".sig")).write_text(f"good {digest}\n")
        item = ca.ET.SubElement(spec, "file")
        ca.ET.SubElement(item, "physical_name").text = srv_file.name
        ca.ET.SubElement(item, "logical_name").text = "llama-server"
        ca.ET.SubElement(item, "copy_file")
        api_el = spec.find("api_version")
        if api_el is not None:
            spec.remove(api_el)
        ca.ET.ElementTree(spec).write(native_dir / "version.xml", encoding="unicode")
        with self.assertRaisesRegex(ca.Refused, "must specify <api_version> >= 6.0.0"):
            ca.check(native_dir, sigs, self.key, str(self.crypt), kind="native")

    def test_six_gb_native_publication_refuses_missing_vulkan_backend(self):
        for plan_class in ("nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b"):
            with self.subTest(plan_class=plan_class):
                project = self.root / plan_class
                project.mkdir()
                (project / "config.xml").write_text("<boinc/>")
                binary = self.root / "native"
                binary.write_bytes(b"native fixture")
                extras = ["llama-server", "llama.lock", "weights.lock",
                          "libggml.so", "libggml-base.so", "libggml-vulkan.so",
                          "libllama-server-impl.so", "libllama-common.so.0"]
                directory = install.install(
                    project, version="1.0", app="usnm_qwen", plan_class=plan_class,
                    kind="native", binary=binary, extra_files=[f"{name}={binary}" for name in extras])
                spec = ca.ET.parse(directory / "version.xml").getroot()
                backend = next(f for f in spec.findall("file") if f.findtext("logical_name") == "libggml-vulkan.so")
                (directory / backend.findtext("physical_name")).unlink()
                spec.remove(backend)
                ca.ET.ElementTree(spec).write(directory / "version.xml", encoding="unicode")
                sigs = self.root / f"{plan_class}-sigs"
                sigs.mkdir()
                for path in directory.iterdir():
                    if path.name != "version.xml":
                        (sigs / (path.name + ".sig")).write_text(f"good {hashlib.md5(path.read_bytes()).hexdigest()}\n")
                with self.assertRaisesRegex(ca.Refused, "missing required bundle files: libggml-vulkan.so"):
                    ca.check(directory, sigs, self.key, str(self.crypt), kind="native")

    def test_cuda_publication_refuses_a_missing_cuda_runtime(self):
        # #2314: a CUDA bundle needs the CUDA backend and the CUDA runtime it links.
        linux = ["llama-server", "llama.lock", "weights.lock", "libggml.so", "libggml-base.so",
                 "libggml-cuda.so", "libcudart.so.12", "libcublas.so.12", "libcublasLt.so.12",
                 "libllama-server-impl.so", "libllama-common.so.0"]
        windows = ["llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.lock", "weights.lock",
                   "ggml-cuda.dll", "ggml-base.dll", "ggml.dll", "llama.dll", "mtmd.dll", "ggml-cpu-x64.dll",
                   "libomp.dll", "cudart64_12.dll", "cublas64_12.dll", "cublasLt64_12.dll", "msvcp140.dll",
                   "vcruntime140.dll", "vcruntime140_1.dll"]
        for missing, platform, extras in (
                ("libggml-cuda.so", "x86_64-pc-linux-gnu", linux), ("libcublasLt.so.12", "x86_64-pc-linux-gnu", linux),
                ("ggml-cuda.dll", "windows_x86_64", windows), ("cublasLt64_12.dll", "windows_x86_64", windows)):
            with self.subTest(missing=missing):
                project = self.root / f"cuda-{missing}"
                project.mkdir()
                (project / "config.xml").write_text("<boinc/>")
                binary = self.root / "native"
                binary.write_bytes(b"native fixture")
                directory = install.install(
                    project, version="1.0", app="usnm_qwen", plan_class="nvidia_cuda_8b", platform=platform,
                    kind="native", binary=binary, extra_files=[f"{name}={binary}" for name in extras])
                spec = ca.ET.parse(directory / "version.xml").getroot()
                entry = next(f for f in spec.findall("file") if f.findtext("logical_name") == missing)
                (directory / entry.findtext("physical_name")).unlink()
                spec.remove(entry)
                ca.ET.ElementTree(spec).write(directory / "version.xml", encoding="unicode")
                sigs = self.root / f"cuda-{missing}-sigs"
                sigs.mkdir()
                self.sign_all(directory, sigs)
                with self.assertRaisesRegex(ca.Refused, f"missing required bundle files: {missing}"):
                    ca.check(directory, sigs, self.key, str(self.crypt), kind="native")

    def stage_native_ocr(self, app, platform="x86_64-pc-linux-gnu", manifest_platform=None, **changes):
        """A native OCR build staged by install.py: (version dir, sigs dir)."""
        build = self.root / f"ocr-build-{platform}"
        build.mkdir(exist_ok=True)
        files = {"usnm_ocr": b"worker", "usnm_tesseract": b"engine", "tessdata_eng.traineddata": b"model"}
        for name, data in files.items():
            (build / name).write_bytes(data)
        manifest = {"engine_version": "5.5.0", "platform": manifest_platform or platform, "v": 1, "files": {
            name: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()} for name, data in files.items()}}
        (build / "usnm_native_build.json").write_text(ca.json.dumps({**manifest, **changes}))
        project = self.root / f"{app}-{platform}-project"
        project.mkdir()
        (project / "config.xml").write_text("<boinc/>")
        directory = install.install(project, version="1.0", app=app, kind="native", platform=platform,
                                    binary=build / "usnm_ocr", bundle_dir=build)
        sigs = self.root / f"{app}-{platform}-sigs"
        sigs.mkdir()
        return directory, sigs

    def sign_all(self, directory, sigs):
        for path in directory.iterdir():
            if path.name != "version.xml":
                (sigs / (path.name + ".sig")).write_text(f"good {hashlib.md5(path.read_bytes()).hexdigest()}\n")

    def test_native_ocr_version_passes_with_linked_models(self):
        for app in ("usnm_ocr_native", "usnm_gold_native"):
            directory, sigs = self.stage_native_ocr(app)
            self.sign_all(directory, sigs)
            argv = ["--kind", "native", "--app", app, "--platform", "x86_64-pc-linux-gnu", "--version-dir",
                    str(directory), "--sigs", str(sigs), "--public-key", str(self.key), "--crypt-prog", str(self.crypt)]
            with self.subTest(app=app):
                self.assertEqual(ca.main(argv), 0)
                spec = ca.ET.parse(directory / "version.xml").getroot()
                self.assertEqual(ca._infer_app_and_platform(Path("staged"), spec), (app, "x86_64-pc-linux-gnu"))

    def test_native_ocr_version_passes_on_macos_and_windows_for_its_own_platform(self):
        for platform in ("arm64-apple-darwin", "x86_64-apple-darwin", "windows_x86_64"):
            directory, sigs = self.stage_native_ocr("usnm_ocr_native", platform=platform)
            self.sign_all(directory, sigs)
            with self.subTest(platform=platform):
                self.assertEqual(directory.name, platform)
                ca.check(directory, sigs, self.key, str(self.crypt), kind="native",
                         app="usnm_ocr_native", platform=platform)
                spec = ca.ET.parse(directory / "version.xml").getroot()
                self.assertEqual(ca._infer_app_and_platform(Path("staged"), spec), ("usnm_ocr_native", platform))

    def test_native_ocr_refuses_a_manifest_for_another_platform(self):
        # A Linux build staged as a macOS version, and a platform with no native build.
        directory, sigs = self.stage_native_ocr("usnm_gold_native", platform="arm64-apple-darwin",
                                                manifest_platform="x86_64-pc-linux-gnu")
        self.sign_all(directory, sigs)
        with self.assertRaisesRegex(ca.Refused, "is not a build manifest for arm64-apple-darwin"):
            ca.check(directory, sigs, self.key, str(self.crypt), kind="native",
                     app="usnm_gold_native", platform="arm64-apple-darwin")
        with self.assertRaisesRegex(ValueError, "not supported on aarch64-unknown-linux-gnu"):
            self.stage_native_ocr("usnm_ocr_native", platform="aarch64-unknown-linux-gnu")

    def test_native_ocr_refuses_a_manifest_that_names_a_field_twice(self):
        # The worker's decoder refuses a field named twice, so this does too, even when the
        # manifest is named for its digest.
        directory, sigs = self.stage_native_ocr("usnm_ocr_native")
        version = directory / "version.xml"
        spec = ca.ET.parse(version).getroot()
        old = next(f.findtext("physical_name") for f in spec.findall("file")
                   if f.findtext("logical_name") == "usnm_native_build.json")
        duplicated = (directory / old).read_text().replace('"v": 1', '"v": 0, "v": 1', 1).encode()
        self.assertIn(b'"v": 0, "v": 1', duplicated)
        (directory / old).unlink()
        new = f"usnm_native_build_{hashlib.sha256(duplicated).hexdigest()}.json"
        (directory / new).write_bytes(duplicated)
        version.write_text(version.read_text().replace(old, new))
        self.sign_all(directory, sigs)
        with self.assertRaisesRegex(ca.Refused, "usnm_native_build.json is not a build manifest"):
            ca.check(directory, sigs, self.key, str(self.crypt), kind="native",
                     app="usnm_ocr_native", platform="x86_64-pc-linux-gnu")

    def test_native_ocr_refuses_files_that_are_not_the_build(self):
        directory, sigs = self.stage_native_ocr("usnm_gold_native")
        spec = ca.ET.parse(directory / "version.xml").getroot()
        physical = {f.findtext("logical_name"): f.findtext("physical_name") for f in spec.findall("file")}
        model = directory / physical["tessdata_eng.traineddata"]
        manifest = directory / physical["usnm_native_build.json"]
        check = lambda: ca.check(directory, sigs, self.key, str(self.crypt), kind="native",
                                 app="usnm_gold_native", platform="x86_64-pc-linux-gnu")

        model.write_bytes(b"other")
        self.sign_all(directory, sigs)
        with self.assertRaisesRegex(ca.Refused, "tessdata_eng.traineddata differs from the build manifest"):
            check()
        model.write_bytes(b"model")
        manifest.write_text(manifest.read_text() + "\n")
        self.sign_all(directory, sigs)
        with self.assertRaisesRegex(ca.Refused, "usnm_native_build.json is not named for its digest"):
            check()
        manifest.write_text(manifest.read_text()[:-1])
        self.sign_all(directory, sigs)
        item = next(f for f in spec.findall("file") if f.findtext("logical_name") == "tessdata_eng.traineddata")
        ca.ET.SubElement(item, "copy_file")
        ca.ET.ElementTree(spec).write(directory / "version.xml", encoding="unicode")
        with self.assertRaisesRegex(ca.Refused, "extra files must not have <copy_file/>"):
            check()
        item.remove(item.find("copy_file"))
        # A file with no physical_name, its staged file and signature gone.
        entry = next(f for f in spec.findall("file") if f.findtext("logical_name") == "usnm_native_build.json")
        entry.remove(entry.find("physical_name"))
        ca.ET.ElementTree(spec).write(directory / "version.xml", encoding="unicode")
        (sigs / (manifest.name + ".sig")).unlink()
        manifest.unlink()
        with self.assertRaisesRegex(ca.Refused, "a file with no staged physical_name"):
            check()

    def test_native_ocr_refuses_a_manifest_the_worker_would_not_read(self):
        # The worker reads v as a u32 and refuses unknown fields.
        base = self.root
        for n, changes in enumerate(({"v": True}, {"v": 1.0}, {"extra": 1})):
            with self.subTest(changes=changes):
                self.root = base / f"case-{n}"
                self.root.mkdir()
                directory, sigs = self.stage_native_ocr("usnm_ocr_native", **changes)
                self.sign_all(directory, sigs)
                with self.assertRaisesRegex(ca.Refused, "is not a build manifest for x86_64-pc-linux-gnu"):
                    ca.check(directory, sigs, self.key, str(self.crypt), kind="native",
                             app="usnm_ocr_native", platform="x86_64-pc-linux-gnu")
        self.root = base


if __name__ == "__main__":
    unittest.main()
