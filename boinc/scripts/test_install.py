"""Installation tests: no server, wrapper execution, or registry is required."""
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

spec = importlib.util.spec_from_file_location("boinc_install", Path(__file__).with_name("install.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
IMAGE = "registry.example.org/usnm/boinc@sha256:" + "a" * 64


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "config.xml").write_text("<boinc/>")
        self.wrapper = self.root / "docker_wrapper"
        self.wrapper.write_bytes(b"not-executed")

    def tearDown(self):
        self.tmp.cleanup()

    def test_app_files_templates_and_refusal_to_overwrite(self):
        target = module.install(self.project, self.wrapper, IMAGE, "1.0")
        self.assertEqual((target / "Dockerfile_usnm_ocr_1.0_x86_64-pc-linux-gnu_docker").read_text(), f"FROM {IMAGE}\n")
        tree = ET.parse(target / "version.xml")
        self.assertEqual(tree.find("file/main_program").tag, "main_program")
        self.assertTrue((self.project / "templates/usnm_ocr_out").is_file())
        with self.assertRaises(FileExistsError):
            module.install(self.project, self.wrapper, IMAGE, "1.0")

    def test_unpinned_and_injected_images_never_create_app(self):
        for image in ["image:latest", IMAGE + "\nRUN evil", "sha256:" + "a" * 64]:
            with self.assertRaises(ValueError):
                module.install(self.project, self.wrapper, image, "1.0")
        self.assertFalse((self.project / "apps").exists())

    def test_assessment_app_gets_its_templates(self):
        target = module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_assess")
        self.assertEqual(target.parts[-3], "usnm_assess")
        for name in ["usnm_assess_in", "usnm_assess_crash_in", "usnm_assess_out"]:
            self.assertTrue((self.project / "templates" / name).is_file())
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "other")

    def test_gold_app_gets_its_output_template(self):
        target = module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_gold")
        self.assertEqual(target.parts[-3], "usnm_gold")
        self.assertTrue((self.project / "templates" / "usnm_gold_out").is_file())

    def test_iris_is_a_separate_intel_application(self):
        target = module.install(
            self.project, self.wrapper, IMAGE, "1.0", "usnm_iris", "docker_intel_opencl_4b",
        )
        self.assertEqual(target.parts[-3], "usnm_iris")
        job = next(target.glob("job_*.toml")).read_text()
        self.assertIn("--device=/dev/dri/renderD128", job)
        self.assertIn("--network=none", job)
        self.assertIn("--memory=9g --memory-swap=9g", job)
        self.assertNotIn("use_gpu = true", job)
        for name in ("usnm_iris_in", "usnm_iris_out", "usnm_iris_bundle_in", "usnm_iris_bundle_out"):
            self.assertTrue((self.project / "templates" / name).is_file())
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_iris", "docker_nvidia_cuda")

    def test_japanese_app_has_separate_inputs_and_four_gib_cpu_budget(self):
        target = module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_ndlocr")
        self.assertEqual(target.parts[-3], "usnm_ndlocr")
        job = next(target.glob("job_*.toml")).read_text()
        self.assertIn("--memory=4g --memory-swap=4g", job)
        self.assertIn("--network=none", job)
        for name in ("usnm_ndlocr_in", "usnm_ndlocr_out"):
            self.assertTrue((self.project / "templates" / name).is_file())
        self.assertIn("ndlocr.json", (self.project / "templates/usnm_ndlocr_in").read_text())
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_ndlocr", "docker_nvidia_cuda")

    def test_surya_versions_per_plan_class(self):
        cpu = module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_surya", "docker_mt")
        gpu = module.install(self.project, self.wrapper, IMAGE, "1.1", "usnm_surya", "docker_nvidia_cuda")
        intel = module.install(self.project, self.wrapper, IMAGE, "1.2", "usnm_surya", "docker_intel_vulkan")
        self.assertEqual(cpu.name, "x86_64-pc-linux-gnu__docker_mt")
        self.assertEqual(gpu.name, "x86_64-pc-linux-gnu__docker_nvidia_cuda")
        self.assertEqual(intel.name, "x86_64-pc-linux-gnu__docker_intel_vulkan")
        self.assertIn("use_gpu = true", (gpu / "job_usnm_surya_1.1_x86_64-pc-linux-gnu_docker_nvidia_cuda.toml").read_text())
        intel_job = (intel / "job_usnm_surya_1.2_x86_64-pc-linux-gnu_docker_intel_vulkan.toml").read_text()
        self.assertIn("use_gpu = false", intel_job)
        self.assertIn("--device=/dev/dri", intel_job)
        self.assertNotIn("use_gpu", (cpu / "job_usnm_surya_1.0_x86_64-pc-linux-gnu_docker_mt.toml").read_text())
        for name in ["usnm_surya_in", "usnm_surya_out"]:
            self.assertTrue((self.project / "templates" / name).is_file())
        # Each app only has the plan classes it was made for.
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_surya", "docker")
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_surya", "intel_vulkan_8b")
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_ocr", "docker_nvidia_cuda")

    def test_quality_and_qwen_apps(self):
        quality = module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_quality", "docker")
        self.assertEqual(quality.name, "x86_64-pc-linux-gnu__docker")
        self.assertNotIn("use_gpu", (quality / "job_usnm_quality_1.0_x86_64-pc-linux-gnu_docker.toml").read_text())
        for name in [
            "usnm_quality_in",
            "usnm_quality_qe_in",
            "usnm_quality_out",
            "usnm_quality_qetext_in",
            "usnm_quality_qetext_noqe_in",
            "usnm_quality_qetext_out",
        ]:
            self.assertTrue((self.project / "templates" / name).is_file())
        self.assertIn(
            "<file_info><number>4</number><sticky/><no_delete/></file_info>",
            (self.project / "templates" / "usnm_quality_qe_in").read_text(),
        )
        self.assertIn("<sticky/>", (self.project / "templates" / "usnm_quality_in").read_text())
        self.assertIn(
            "<file_info><number>3</number><sticky/><no_delete/></file_info>",
            (self.project / "templates" / "usnm_quality_in").read_text(),
        )
        cpu = module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_qwen", "docker_mt_2b")
        gpu = module.install(self.project, self.wrapper, IMAGE, "1.1", "usnm_qwen", "docker_nvidia_cuda_8b")
        self.assertIn("use_gpu = true", (gpu / "job_usnm_qwen_1.1_x86_64-pc-linux-gnu_docker_nvidia_cuda_8b.toml").read_text())
        self.assertNotIn("use_gpu", (cpu / "job_usnm_qwen_1.0_x86_64-pc-linux-gnu_docker_mt_2b.toml").read_text())
        self.assertIn("# usnm_disk_cold_bytes=34359738368", (cpu / "job_usnm_qwen_1.0_x86_64-pc-linux-gnu_docker_mt_2b.toml").read_text())
        self.assertIn("# usnm_disk_cold_bytes=51539607552", (gpu / "job_usnm_qwen_1.1_x86_64-pc-linux-gnu_docker_nvidia_cuda_8b.toml").read_text())
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_qwen", "docker_nvidia_cuda")
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_qwen", "docker_mt")
        for name in ["usnm_qwen_in", "usnm_qwen_2b_in", "usnm_qwen_8b_in", "usnm_qwen_out"]:
            self.assertTrue((self.project / "templates" / name).is_file())
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_quality", "docker_mt")
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_qwen", "docker")

    def test_training_is_a_separate_gpu_only_app(self):
        target = module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_qwen_train", "docker_nvidia_train")
        self.assertIn("use_gpu = true", next(target.glob("job_*.toml")).read_text())
        for name in ("usnm_qwen_train_in", "usnm_qwen_train_out"):
            self.assertTrue((self.project / "templates" / name).is_file())
        for plan in ("docker", "docker_mt", "docker_nvidia_cuda"):
            with self.assertRaises(ValueError):
                module.install(self.project, self.wrapper, IMAGE, "2.0", "usnm_qwen_train", plan)

    def test_platforms_coexist_at_one_version_without_shared_download_collisions(self):
        staged_downloads = {}
        for platform in module.PLATFORMS:
            wrapper = self.root / f"wrapper_{platform}"
            wrapper.write_bytes(f"wrapper-payload-{platform}".encode())
            target = module.install(self.project, wrapper, IMAGE, "1.0", platform=platform)
            self.assertEqual(target.name, f"{platform}__docker")
            spec = ET.parse(target / "version.xml").getroot()
            mains = [f.findtext("physical_name") for f in spec.findall("file") if f.find("main_program") is not None]
            self.assertEqual(len(mains), 1)
            if platform == "windows_x86_64":
                self.assertTrue(mains[0].endswith(".exe"))
            else:
                self.assertFalse(mains[0].endswith(".exe"))
            logicals = {f.findtext("logical_name"): f.findtext("physical_name") for f in spec.findall("file") if f.find("logical_name") is not None}
            self.assertEqual(set(logicals), {"Dockerfile", "job.toml"})
            for f in spec.findall("file"):
                phys = f.findtext("physical_name")
                payload = (target / phys).read_bytes()
                if phys in staged_downloads:
                    self.assertEqual(staged_downloads[phys], payload)
                staged_downloads[phys] = payload
            with self.assertRaises(FileExistsError):
                module.install(self.project, wrapper, IMAGE, "1.0", platform=platform)
            if platform != "x86_64-pc-linux-gnu":
                with self.assertRaisesRegex(ValueError, "verified platform-specific --wrapper"):
                    module.install(self.project, module.DEFAULT_SERVER_WRAPPER, IMAGE, "2.0", platform=platform)
                with self.assertRaisesRegex(ValueError, "verified platform-specific --wrapper"):
                    module.install(self.project, None, IMAGE, "2.0", platform=platform)
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "1.0", "usnm_surya", "docker_mt", platform="arm64-apple-darwin")

    def test_line_versions_install_beside_docker_on_every_container_platform(self):
        # docker_lines (#1621) admits the docker hosts, so it takes the same wrappers and job.toml.
        for app in ("usnm_ocr", "usnm_gold"):
            for platform in ("x86_64-pc-linux-gnu", "arm64-apple-darwin", "x86_64-apple-darwin"):
                wrapper = self.root / f"wrapper_{platform}"
                wrapper.write_bytes(f"wrapper-payload-{platform}".encode())
                plain = module.install(self.project, wrapper, IMAGE, "1.8", app, platform=platform)
                lines = module.install(self.project, wrapper, IMAGE, "1.8", app, "docker_lines", platform=platform)
                self.assertEqual(lines.name, f"{platform}__docker_lines")
                self.assertEqual(plain.parent, lines.parent)
                suffix = f"{app}_1.8_{platform}"
                self.assertEqual((lines / f"job_{suffix}_docker_lines.toml").read_bytes(),
                                 (plain / f"job_{suffix}_docker.toml").read_bytes())
        with self.assertRaises(ValueError):
            module.install(self.project, self.wrapper, IMAGE, "1.9", "usnm_quality", "docker_lines")

    def test_invalid_platform_does_not_create_files(self):
        with self.assertRaisesRegex(ValueError, "platform"):
            module.install(self.project, self.wrapper, IMAGE, "1.0", platform="../../other")
        self.assertFalse((self.project / "apps").exists())

    def test_native_quality_and_qwen_stage_expected_layout_and_sign_when_key_given(self):
        bin_unix = self.project / "usnm-quality-bin"
        bin_unix.write_bytes(b"\x7fELFnative")
        bin_win = self.project / "usnm-quality.exe"
        bin_win.write_bytes(b"MZnative")
        llama_srv = self.project / "llama-server"
        llama_srv.write_bytes(b"\x7fELFllama")
        llama_srv.chmod(0o644)
        llama_srv_win = self.project / "llama-server.exe"
        llama_srv_win.write_bytes(b"MZllama")
        llama_srv_win.chmod(0o644)
        llama_lock = self.project / "llama.lock"
        llama_lock.write_text("tag = 'b5000'\n")
        weights_lock = self.project / "weights.lock"
        weights_lock.write_text("model = 'qwen3-vl'\n")
        sign_key = self.project / "code_sign_private"
        sign_key.write_text("private-key\n")
        fake_crypt = self.project / "fake_crypt_prog"
        fake_crypt.write_text('#!/bin/sh\nprintf "sig:%s\\n" "$2"\n')
        fake_crypt.chmod(0o755)

        for platform, binary, ext in (
            ("x86_64-pc-linux-gnu", bin_unix, ""),
            ("aarch64-unknown-linux-gnu", bin_unix, ""),
            ("arm64-apple-darwin", bin_unix, ""),
            ("x86_64-apple-darwin", bin_unix, ""),
            ("windows_x86_64", bin_win, ".exe"),
        ):
            target = module.install(
                self.project,
                version="1.0",
                app="usnm_quality",
                plan_class="",
                platform=platform,
                kind="native",
                binary=binary,
                sign_key=sign_key,
                crypt_prog=fake_crypt,
            )
            self.assertEqual(target, self.project / f"apps/usnm_quality/1.0/{platform}")
            phys = f"usnm_quality_1.0_{platform}{ext}"
            self.assertTrue((target / phys).is_file())
            self.assertEqual((target / phys).stat().st_mode & 0o777, 0o755)
            self.assertTrue((target / f"{phys}.sig").is_file())
            xml_text = (target / "version.xml").read_text()
            self.assertIn("<api_version>8.3.0</api_version>", xml_text)
            self.assertIn(f"<physical_name>{phys}</physical_name>", xml_text)
            self.assertIn("<main_program />", xml_text)
            self.assertIn("<copy_file />", xml_text)
            self.assertNotIn("is_wrapper", xml_text)
            self.assertNotIn("dont_throttle", xml_text)
            self.assertEqual(
                sorted(p.name for p in target.iterdir()),
                sorted([phys, f"{phys}.sig", "version.xml"]),
            )

        # Native usnm_qwen without llama-server[.exe], llama.lock, and weights.lock fails before creating target dir
        for bad_extras in (
            None,
            [f"llama.lock={llama_lock}", f"weights.lock={weights_lock}"],
            [f"llama-server={llama_srv}", f"llama.lock={llama_lock}"],
        ):
            with self.assertRaisesRegex(ValueError, "requires --extra-file"):
                module.install(
                    self.project,
                    version="1.0",
                    app="usnm_qwen",
                    plan_class="apple_gpu_8b",
                    platform="arm64-apple-darwin",
                    kind="native",
                    binary=bin_unix,
                    extra_files=bad_extras,
                )
        self.assertFalse((self.project / "apps/usnm_qwen").exists())

        with patch.object(module.json, "loads", return_value={"native_bundle_bound_bytes": 1}):
            with self.assertRaisesRegex(ValueError, "2 GiB disk envelope"):
                module.install(self.project, version="1.0", app="usnm_qwen", plan_class="mt",
                               kind="native", binary=bin_unix)
        self.assertFalse((self.project / "apps/usnm_qwen").exists())

        for plan_class, platform, gpu, expected_model_template in (
            ("mt", "x86_64-pc-linux-gnu", False, "usnm_qwen_2b_in"),
            ("apple_gpu_8b", "arm64-apple-darwin", True, "usnm_qwen_8b_in"),
            ("nvidia_cuda_8b", "x86_64-pc-linux-gnu", True, "usnm_qwen_8b_in"),
            ("nvidia_cuda_2b", "windows_x86_64", True, "usnm_qwen_2b_in"),
            ("intel_vulkan_8b", "x86_64-pc-linux-gnu", True, "usnm_qwen_8b_in"),
            ("intel_vulkan_8b", "windows_x86_64", True, "usnm_qwen_8b_in"),
            ("nvidia_vulkan_8b", "x86_64-pc-linux-gnu", True, "usnm_qwen_8b_in"),
            ("nvidia_vulkan_8b", "windows_x86_64", True, "usnm_qwen_8b_in"),
            ("nvidia_vulkan_6gb_8b", "x86_64-pc-linux-gnu", True, "usnm_qwen_8b_in"),
            ("nvidia_vulkan_6gb_8b", "windows_x86_64", True, "usnm_qwen_8b_in"),
            ("nvidia_vulkan_2b", "x86_64-pc-linux-gnu", True, "usnm_qwen_2b_in"),
            ("amd_vulkan_8b", "x86_64-pc-linux-gnu", True, "usnm_qwen_8b_in"),
            ("amd_vulkan_8b", "windows_x86_64", True, "usnm_qwen_8b_in"),
            # Xiaomi-OCR-0 (#1776): the classes each Qwen class above mirrors, with its own template.
            ("mt_x08", "x86_64-pc-linux-gnu", False, "usnm_qwen_x08_in"),
            ("mt_x08", "windows_x86_64", False, "usnm_qwen_x08_in"),
            ("mt_x08", "arm64-apple-darwin", False, "usnm_qwen_x08_in"),
            ("apple_gpu_x08", "arm64-apple-darwin", True, "usnm_qwen_x08_in"),
            ("nvidia_vulkan_x08", "x86_64-pc-linux-gnu", True, "usnm_qwen_x08_in"),
            ("nvidia_vulkan_x08", "windows_x86_64", True, "usnm_qwen_x08_in"),
            ("intel_vulkan_x08", "x86_64-pc-linux-gnu", True, "usnm_qwen_x08_in"),
            ("intel_vulkan_x08", "windows_x86_64", True, "usnm_qwen_x08_in"),
            ("amd_vulkan_x08", "x86_64-pc-linux-gnu", True, "usnm_qwen_x08_in"),
            ("amd_vulkan_x08", "windows_x86_64", True, "usnm_qwen_x08_in"),
        ):
            bin_for_plat = bin_win if platform == "windows_x86_64" else bin_unix
            ext = ".exe" if platform == "windows_x86_64" else ""
            srv_logical = f"llama-server{ext}"
            srv_src = llama_srv_win if platform == "windows_x86_64" else llama_srv
            extras = [
                f"{srv_logical}={srv_src}",
                f"llama.lock={llama_lock}",
                f"weights.lock={weights_lock}",
            ]
            server_libraries = {
                "windows_x86_64": ("llama-server-impl.dll", "llama-common.dll"),
                "arm64-apple-darwin": ("libllama-server-impl.dylib", "libllama-common.0.dylib"),
            }.get(platform, ("libllama-server-impl.so", "libllama-common.so.0"))
            extras.extend(f"{name}={srv_src}" for name in server_libraries)
            for missing in server_libraries:
                with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, missing):
                    module.install(self.project, version="2.0", app="usnm_qwen", plan_class=plan_class,
                                   platform=platform, kind="native", binary=bin_for_plat,
                                   extra_files=[e for e in extras if not e.startswith(missing + "=")])
            if plan_class in ("amd_vulkan_8b", "amd_vulkan_x08"):
                with self.assertRaisesRegex(ValueError, "requires --extra-file.*usnm-amd-device-map"):
                    module.install(self.project, version="2.0", app="usnm_qwen", plan_class=plan_class,
                                   platform=platform, kind="native", binary=bin_for_plat, extra_files=extras)
                extras.append(f"usnm-amd-device-map{ext}={srv_src}")
            if plan_class in ("amd_vulkan_8b", "amd_vulkan_x08", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b"):
                if platform != "windows_x86_64":
                    libraries = ("libggml.so", "libggml-base.so", "libggml-vulkan.so")
                    extras.extend(f"{name}={srv_src}" for name in libraries)
                    for missing in libraries:
                        with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, missing):
                            module.install(self.project, version="2.0", app="usnm_qwen", plan_class=plan_class,
                                           platform=platform, kind="native", binary=bin_for_plat,
                                           extra_files=[e for e in extras if not e.startswith(missing + "=")])
            if plan_class in ("nvidia_cuda_8b", "nvidia_cuda_2b") and platform.endswith("-linux-gnu"):
                # The CUDA backend and its runtime (#2314).
                libraries = ("libggml.so", "libggml-base.so", "libggml-cuda.so",
                             "libcudart.so.12", "libcublas.so.12", "libcublasLt.so.12")
                extras.extend(f"{name}={srv_src}" for name in libraries)
                for missing in libraries:
                    with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, missing):
                        module.install(self.project, version="2.0", app="usnm_qwen", plan_class=plan_class,
                                       platform=platform, kind="native", binary=bin_for_plat,
                                       extra_files=[e for e in extras if not e.startswith(missing + "=")])
            runtime = ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll")
            llama_dlls = ("ggml-base.dll", "ggml.dll", "llama.dll", "mtmd.dll",
                          "ggml-cpu-x64.dll", "libomp.dll")
            backend = (
                ("ggml-vulkan.dll",) if plan_class in ("intel_vulkan_8b", "nvidia_vulkan_8b", "nvidia_vulkan_6gb_8b",
                                                        "amd_vulkan_8b", "intel_vulkan_x08", "nvidia_vulkan_x08",
                                                        "amd_vulkan_x08")
                else ("ggml-cuda.dll", "cudart64_12.dll", "cublas64_12.dll", "cublasLt64_12.dll")
            )
            # CPU-only classes take only the Microsoft runtime on Windows.
            if plan_class in ("mt", "mt_x08"):
                backend, llama_dlls = (), ()
            dll_names = runtime + llama_dlls + backend if platform == "windows_x86_64" else ()
            extras.extend(f"{name}={llama_srv_win}" for name in dll_names)
            for missing in dll_names:
                with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "requires --extra-file"):
                    module.install(
                        self.project, version="2.0", app="usnm_qwen", plan_class=plan_class,
                        platform=platform, kind="native", binary=bin_for_plat,
                        extra_files=[item for item in extras if not item.startswith(f"{missing}=")],
                    )
                self.assertFalse((self.project / "apps/usnm_qwen/2.0").exists())
            target = module.install(
                self.project,
                version="1.0",
                app="usnm_qwen",
                plan_class=plan_class,
                platform=platform,
                kind="native",
                binary=bin_for_plat,
                extra_files=extras,
                sign_key=sign_key,
                crypt_prog=fake_crypt,
            )
            self.assertEqual(target, self.project / f"apps/usnm_qwen/1.0/{platform}__{plan_class}")
            suffix = f"usnm_qwen_1.0_{platform}_{plan_class}"
            main_phys = f"{suffix}{ext}"
            self.assertTrue((target / main_phys).is_file())
            self.assertTrue((target / f"{main_phys}.sig").is_file())
            self.assertTrue((target / f"{suffix}_{srv_logical}").is_file())
            self.assertEqual((target / f"{suffix}_{srv_logical}").stat().st_mode & 0o777, 0o755)
            self.assertTrue((target / f"{suffix}_{srv_logical}.sig").is_file())
            self.assertTrue((target / f"{suffix}_llama.lock").is_file())
            self.assertTrue((target / f"{suffix}_llama.lock.sig").is_file())
            self.assertTrue((target / f"{suffix}_weights.lock").is_file())
            self.assertTrue((target / f"{suffix}_weights.lock.sig").is_file())
            self.assertTrue((self.project / "templates" / expected_model_template).is_file())
            xml_text = (target / "version.xml").read_text()
            self.assertIn("<main_program />", xml_text)
            self.assertIn(f"<logical_name>{srv_logical}</logical_name>", xml_text)
            self.assertIn("<logical_name>llama.lock</logical_name>", xml_text)
            self.assertIn("<logical_name>weights.lock</logical_name>", xml_text)
            self.assertNotIn("is_wrapper", xml_text)
            for name in dll_names:
                self.assertTrue((target / f"{suffix}_{name}.sig").is_file())
                self.assertIn(f"<logical_name>{name}</logical_name>", xml_text)
            if gpu:
                self.assertIn("<dont_throttle />", xml_text)
            else:
                self.assertNotIn("dont_throttle", xml_text)

        for bad_kwargs in (
            dict(wrapper=self.wrapper, image=IMAGE, version="1.0", kind="container", binary=bin_unix),
            dict(wrapper=self.wrapper, image=IMAGE, version="1.0", kind="native", binary=bin_unix),
            dict(version="1.0", kind="native"),
            dict(version="1.0", app="usnm_quality", plan_class="mt", kind="native", binary=bin_unix),
            dict(version="1.0", app="usnm_qwen", plan_class="", kind="native", binary=bin_unix),
            dict(
                version="1.0",
                app="usnm_qwen",
                plan_class="apple_gpu_8b",
                platform="x86_64-pc-linux-gnu",
                kind="native",
                binary=bin_unix,
            ),
            dict(
                version="1.0",
                app="usnm_qwen",
                plan_class="nvidia_cuda_8b",
                platform="arm64-apple-darwin",
                kind="native",
                binary=bin_unix,
            ),
            dict(
                version="1.0",
                app="usnm_qwen",
                plan_class="intel_vulkan_8b",
                platform="aarch64-unknown-linux-gnu",
                kind="native",
                binary=bin_unix,
            ),
        ):
            with self.subTest(**bad_kwargs), self.assertRaises(ValueError):
                module.install(self.project, **bad_kwargs)

    def native_ocr_build(self):
        build = self.root / "build"
        build.mkdir()
        worker = build / "usnm_ocr"
        worker.write_bytes(b"worker")
        (build / "usnm_tesseract").write_bytes(b"engine")
        (build / "usnm_tesseract").chmod(0o755)
        (build / "tessdata_eng.traineddata").write_bytes(b"model")
        entry = lambda data: {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        manifest = json.dumps({"files": {
            "tessdata_eng.traineddata": entry(b"model"),
            "usnm_ocr": entry(b"worker"),
            "usnm_tesseract": entry(b"engine"),
        }})
        (build / "usnm_native_build.json").write_text(manifest)
        return worker, build, hashlib.sha256(manifest.encode()).hexdigest()

    def test_native_ocr_stages_content_named_files_without_copies(self):
        worker, build, digest = self.native_ocr_build()
        target = module.install(self.project, None, None, "1.0", app="usnm_gold_native", kind="native",
                                binary=worker, bundle_dir=build)
        self.assertEqual(target.name, "x86_64-pc-linux-gnu")
        manifest = f"usnm_native_build_{digest}.json"
        self.assertTrue((target / manifest).is_file())
        model = f"usnm_native_{hashlib.sha256(b'model').hexdigest()[:16]}_tessdata_eng.traineddata"
        self.assertTrue((target / model).is_file())
        version = ET.parse(target / "version.xml").getroot()
        files = {f.findtext("logical_name"): f for f in version.findall("file")}
        self.assertEqual(files["usnm_native_build.json"].findtext("physical_name"), manifest)
        self.assertIsNone(files["tessdata_eng.traineddata"].find("copy_file"))
        self.assertEqual(sorted(p.name for p in (self.project / "templates").iterdir()), ["usnm_gold_out"])

    def test_native_ocr_stages_on_macos_and_windows_and_not_on_linux_arm64(self):
        worker, build, digest = self.native_ocr_build()
        for platform in ("arm64-apple-darwin", "x86_64-apple-darwin", "windows_x86_64"):
            with self.subTest(platform=platform):
                target = module.install(self.project, None, None, "1.0", app="usnm_ocr_native", kind="native",
                                        platform=platform, binary=worker, bundle_dir=build)
                self.assertEqual(target.name, platform)
                ext = ".exe" if platform == "windows_x86_64" else ""
                self.assertTrue((target / f"usnm_ocr_native_1.0_{platform}{ext}").is_file())
                self.assertTrue((target / f"usnm_native_build_{digest}.json").is_file())
        for platform in ("aarch64-unknown-linux-gnu",):
            with self.subTest(platform=platform), self.assertRaisesRegex(ValueError, "not supported on"):
                module.install(self.project, None, None, "1.1", app="usnm_gold_native", kind="native",
                               platform=platform, binary=worker, bundle_dir=build)

    def test_native_ocr_refuses_files_the_manifest_does_not_list(self):
        worker, build, _ = self.native_ocr_build()
        (build / "usnm_tesseract").write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "differs from the build manifest"):
            module.install(self.project, None, None, "1.0", app="usnm_ocr_native", kind="native",
                           binary=worker, bundle_dir=build)
        worker.write_bytes(b"other")
        with self.assertRaisesRegex(ValueError, "manifest's usnm_ocr"):
            module.install(self.project, None, None, "1.1", app="usnm_ocr_native", kind="native",
                           binary=worker, bundle_dir=build)

    def test_amd_native_rejects_unsupported_platforms_and_other_apps(self):
        for platform in module.PLATFORMS:
            if platform in ("x86_64-pc-linux-gnu", "windows_x86_64"):
                continue
            with self.subTest(platform=platform), self.assertRaisesRegex(ValueError, "not supported on"):
                module.install(self.project, version="1.0", app="usnm_qwen", plan_class="amd_vulkan_8b",
                               platform=platform, kind="native", binary=self.wrapper)
        for app in ("usnm_surya", "usnm_quality"):
            with self.subTest(app=app), self.assertRaisesRegex(ValueError, "no native version"):
                module.install(self.project, version="1.0", app=app, plan_class="amd_vulkan_8b",
                               kind="native", binary=self.wrapper)
        self.assertFalse((self.project / "apps").exists())

    def test_app_release_script_accepts_native_and_new_platforms(self):
        import subprocess
        release = Path(__file__).resolve().parents[2] / "boinc/scripts/boinc-app-release.sh"
        binary = self.project / "usnm-quality"
        binary.write_bytes(b"native-bin")
        for args, expected_err in (
            (
                [
                    "--env", "prod", "--app", "usnm_quality", "--version", "1.0",
                    "--kind", "native", "--binary", str(binary), "--platform", "windows_x86_64",
                    "--signing-host", "bad host",
                ],
                "--signing-host must be a host name",
            ),
            (
                [
                    "--env", "prod", "--app", "usnm_qwen", "--version", "1.0",
                    "--kind", "native", "--binary", str(binary), "--plan-class", "apple_gpu_8b",
                    "--platform", "arm64-apple-darwin", "--signing-host", "bad host",
                ],
                "--signing-host must be a host name",
            ),
            (
                [
                    "--env", "prod", "--app", "usnm_qwen", "--version", "1.0",
                    "--kind", "native", "--binary", str(binary), "--plan-class", "apple_gpu_8b",
                    "--platform", "x86_64-pc-linux-gnu", "--signing-host", "signhost",
                ],
                "native --plan-class apple_gpu_8b is not supported on x86_64-pc-linux-gnu",
            ),
            (
                [
                    "--env", "prod", "--app", "usnm_qwen", "--version", "1.0",
                    "--kind", "native", "--binary", str(binary), "--plan-class", "apple_gpu_8b",
                    "--platform", "arm64-apple-darwin", "--signing-host", "signhost",
                ],
                "native usnm_qwen on arm64-apple-darwin requires --extra-file llama-server=PATH",
            ),
            (
                [
                    "--env", "prod", "--app", "usnm_ocr", "--version", "1.0",
                    "--kind", "container", "--platform", "windows_x86_64",
                    "--signing-host", "signhost",
                ],
                "Windows requires --wrapper, --wrapper-sha256 and --wrapper-source-pin from the reviewed build artifact",
            ),
            (
                [
                    "--env", "prod", "--app", "usnm_ocr", "--version", "1.8", "--plan-class", "docker_lines",
                    "--platform", "arm64-apple-darwin", "--signing-host", "signhost",
                ],
                "Mac requires --wrapper, --wrapper-sha256 and --wrapper-source-pin from the reviewed build artifact",
            ),
            (
                [
                    "--env", "prod", "--app", "usnm_quality", "--version", "1.8", "--plan-class", "docker_lines",
                    "--signing-host", "signhost",
                ],
                "unsupported --app and --plan-class",
            ),
            (
                [
                    "--env", "prod", "--app", "usnm_quality", "--version", "1.0",
                    "--kind", "container", "--binary", str(binary), "--signing-host", "signhost",
                ],
                "--binary, --extra-file and --build-dir are only valid with --kind native",
            ),
        ):
            res = subprocess.run(["bash", str(release), *args], capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(expected_err, res.stderr)

    def test_app_release_script_takes_a_checked_native_ocr_build(self):
        import subprocess
        release = Path(__file__).resolve().parents[2] / "boinc/scripts/boinc-app-release.sh"
        worker, build, _ = self.native_ocr_build()
        empty = self.root / "empty"
        empty.mkdir()
        hidden = self.root / "hidden"
        (hidden / ".cache").mkdir(parents=True)
        (hidden / "usnm_ocr").write_bytes(b"worker")
        base = ["--env", "prod", "--version", "1.0", "--signing-host", "signhost"]
        for args, expected_err in (
            (["--app", "usnm_quality", "--kind", "native", "--build-dir", str(build)],
             "--build-dir is only for usnm_ocr_native and usnm_gold_native"),
            (["--app", "usnm_gold_native", "--build-dir", str(build)],
             "--binary, --extra-file and --build-dir are only valid with --kind native"),
            (["--app", "usnm_gold_native", "--kind", "native", "--build-dir", str(build), "--binary", str(worker)],
             "--build-dir replaces --binary and --extra-file"),
            (["--app", "usnm_ocr_native", "--kind", "native", "--build-dir", str(build), "--plan-class", "mt"],
             "--app and --plan-class for --kind native must be"),
            (["--app", "usnm_gold_native", "--kind", "native", "--build-dir", str(build), "--platform", "aarch64-unknown-linux-gnu"],
             "native usnm_gold_native is built only for x86_64-pc-linux-gnu"),
            # Windows is accepted; the fixture's manifest isn't a Windows build.
            (["--app", "usnm_gold_native", "--kind", "native", "--build-dir", str(build), "--platform", "windows_x86_64"],
             "is not a build manifest for windows_x86_64"),
            # The fixture's engine and models aren't the container worker's.
            (["--app", "usnm_ocr_native", "--kind", "native", "--build-dir", str(build)],
             "the native OCR build isn't the container worker's engine and models"),
            (["--app", "usnm_gold_native", "--kind", "native", "--binary", str(worker),
              "--extra-file", f"usnm_tesseract={build / 'usnm_tesseract'}"],
             "a native OCR build requires --extra-file usnm_native_build.json=PATH"),
            (["--app", "usnm_gold_native", "--kind", "native", "--build-dir", str(build.parent)],
             "--build-dir must hold only regular files: "),
            (["--app", "usnm_gold_native", "--kind", "native", "--build-dir", str(empty)],
             "--build-dir is empty: it must hold usnm_ocr, usnm_native_build.json"),
            (["--app", "usnm_gold_native", "--kind", "native", "--build-dir", str(hidden)],
             "--build-dir must hold only regular files: .cache"),
        ):
            with self.subTest(args=args):
                res = subprocess.run(["bash", str(release), *base, *args], capture_output=True, text=True)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn(expected_err, res.stderr)


if __name__ == "__main__":
    unittest.main()
