"""Reject altered, wrong-platform and wrong-source Mac build artifacts before signing."""
import hashlib
import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("mac_wrapper", Path(__file__).with_name("check-mac-wrapper.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

patch_spec = importlib.util.spec_from_file_location("patch_mac_wrapper", Path(__file__).with_name("patch-mac-wrapper.py"))
patch_module = importlib.util.module_from_spec(patch_spec)
patch_spec.loader.exec_module(patch_module)

SNIPPET = """
int get_container_state(int &state) {
    char cmd[1024];
    int retval;
    vector<string> out;

    snprintf(cmd, sizeof(cmd),
        "ps --all --filter \\"name=^%s$\\" --format \\"{{.Names}}|{{.Status}}\\"",

        container_name
    );
    retval = docker_conn.command(cmd, out, verbose_all());
    return retval;
}
"""


class CheckMacWrapper(unittest.TestCase):
    def test_architecture_checksum_and_source_are_all_required(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wrapper = root / "wrapper"
            wrapper.write_bytes(b"\xcf\xfa\xed\xfe" + struct.pack("<I", module.CPU["arm64-apple-darwin"]) + b"".join(module.PATCH_MARKS.values()))
            digest = hashlib.sha256(wrapper.read_bytes()).hexdigest()
            pin = root / "BOINC_COMMIT"
            repo = Path(__file__).resolve().parents[2]
            pin.write_text(next(l.split("=", 1)[1] for l in
                                (repo / "boinc/images/base/Containerfile").read_text().splitlines()
                                if l.startswith("ARG BOINC_COMMIT=")))
            module.check(wrapper, "arm64-apple-darwin", digest, pin)
            self.assertEqual(set(module.PATCH_MARKS), {"patch-wrapper-temporary-exit.py", "patch-wrapper-suspend.py",
                                                       "patch-wrapper-cpu-limit.py", "patch-wrapper-start-retry.py"})
            stock = root / "stock"
            for patch, mark in module.PATCH_MARKS.items():
                stock.write_bytes(wrapper.read_bytes().replace(mark, b""))
                with self.subTest(patch), self.assertRaisesRegex(ValueError, f"without boinc/scripts/{patch}"):
                    module.check(stock, "arm64-apple-darwin", hashlib.sha256(stock.read_bytes()).hexdigest(), pin)
            with self.assertRaisesRegex(ValueError, "architecture"):
                module.check(wrapper, "x86_64-apple-darwin", digest, pin)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                module.check(wrapper, "arm64-apple-darwin", "0" * 64, pin)
            pin.write_text("0" * 40)
            with self.assertRaisesRegex(ValueError, "source pin"):
                module.check(wrapper, "arm64-apple-darwin", digest, pin)

    def test_universal_and_truncated_headers(self):
        cpu = list(module.CPU.values())
        data = b"\xca\xfe\xba\xbe" + struct.pack(">I", 2)
        data += b"".join(struct.pack(">IIIII", c, 0, 48 + i, 1, 0) for i, c in enumerate(cpu))
        self.assertEqual(module.architectures(data + b"ab"), {cpu[0]: b"a", cpu[1]: b"b"})
        with self.assertRaisesRegex(ValueError, "slice"):
            module.architectures(data + b"a")
        with self.assertRaisesRegex(ValueError, "header"):
            module.architectures(data[:-1])
        wide = b"\xca\xfe\xba\xbf" + struct.pack(">I", 1) + struct.pack(">IIQQII", cpu[0], 0, 40, 1, 0, 0)
        self.assertEqual(module.architectures(wide + b"a"), {cpu[0]: b"a"})

    def test_a_patched_slice_does_not_vouch_for_the_other_architecture(self):
        with tempfile.TemporaryDirectory() as d:
            wrapper = Path(d) / "wrapper"
            marks = b"".join(module.PATCH_MARKS.values())
            size = len(marks)
            data = b"\xca\xfe\xba\xbe" + struct.pack(">I", 2)
            data += struct.pack(">IIIII", module.CPU["arm64-apple-darwin"], 0, 48, size, 0)
            data += struct.pack(">IIIII", module.CPU["x86_64-apple-darwin"], 0, 48 + size, size, 0)
            wrapper.write_bytes(data + marks + b"x" * size)
            with self.assertRaisesRegex(ValueError, "without boinc/scripts/patch-wrapper-temporary-exit.py"):
                module.check(wrapper, "x86_64-apple-darwin", hashlib.sha256(wrapper.read_bytes()).hexdigest(), Path(d))

    def test_patch_mac_wrapper_quotes_format_pipe_and_fails_fast_if_missing(self):
        with tempfile.TemporaryDirectory() as d:
            cpp = Path(d) / "docker_wrapper.cpp"
            cpp.write_text(SNIPPET)
            patch_module.patch_file(cpp)
            patched = cpp.read_text()
            self.assertIn("--format \\\"'{{.Names}}|{{.Status}}'\\\"", patched)
            # Re-patching or patching a file without the target string must fail fast.
            with self.assertRaisesRegex(ValueError, "expected exactly 1"):
                patch_module.patch_file(cpp)
            cpp.write_text("int get_container_state(int &state) { return 0; }\n")
            with self.assertRaisesRegex(ValueError, "expected exactly 1"):
                patch_module.patch_file(cpp)


if __name__ == "__main__":
    unittest.main()
