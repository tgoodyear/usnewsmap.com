"""Reject altered, wrong-architecture and wrong-source Linux wrapper build artifacts before signing."""
import hashlib
import importlib.util
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("linux_wrapper", Path(__file__).with_name("check-linux-wrapper.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
BASE = 0x400000


def elf64_header(e_machine: int, e_type: int = 2) -> bytes:
    return elf64(e_machine, None, e_type)


def elf64(e_machine: int, versions: list[str] | None, e_type: int = 2) -> bytes:
    """An ELF64 with one PT_LOAD and, unless versions is None (a static one), the dynamic section of
    an executable needing those symbol versions of libc.so.6. Mapped at BASE, not at 0, so an
    address used as a file offset is caught."""
    phnum = 1 if versions is None else 2
    dynamic_at = 64 + 56 * phnum
    body = b""
    if versions is not None:
        strings = b"\0libc.so.6\0"
        aux = b""
        for i, name in enumerate(versions):
            step = 16 if i + 1 < len(versions) else 0
            aux += struct.pack("<IHHII", 0, 0, i + 2, len(strings), step)
            strings += name.encode() + b"\0"
        need_at = dynamic_at + 16 * 4
        need = struct.pack("<HHIII", 1, len(versions), 1, 16, 0) + aux
        dynamic = struct.pack(
            "<8Q",
            *(module.DT_STRTAB, BASE + need_at + len(need), module.DT_VERNEED, BASE + need_at),
            *(module.DT_VERNEEDNUM, 1, module.DT_NULL, 0),
        )
        body = dynamic + need + strings
    size = dynamic_at + len(body)
    header = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    header += struct.pack("<HHIQQQIHHHHHH", e_type, e_machine, 1, 0, 64, 0, 0, 64, 56, phnum, 0, 0, 0)
    header += struct.pack("<IIQQQQQQ", module.PT_LOAD, 5, 0, BASE, BASE, size, size, 4096)
    if versions is not None:
        header += struct.pack("<IIQQQQQQ", module.PT_DYNAMIC, 6, dynamic_at, BASE + dynamic_at, 0, 64, 64, 8)
    return header + body


class CheckLinuxWrapper(unittest.TestCase):
    def test_architecture_checksum_and_source_are_all_required(self):
        self.assertEqual(module.EM_AARCH64, 0xB7)
        self.assertEqual(module.EM_AARCH64, 183)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wrapper = root / "docker_wrapper_aarch64-unknown-linux-gnu"
            wrapper.write_bytes(elf64_header(module.CPU["aarch64-unknown-linux-gnu"]) + b"".join(module.PATCH_MARKS.values()))
            digest = hashlib.sha256(wrapper.read_bytes()).hexdigest()
            pin = root / "BOINC_COMMIT"
            repo = Path(__file__).resolve().parents[2]
            pin.write_text(
                next(
                    line.split("=", 1)[1]
                    for line in (repo / "boinc/images/base/Containerfile").read_text().splitlines()
                    if line.startswith("ARG BOINC_COMMIT=")
                )
            )
            module.check(wrapper, "aarch64-unknown-linux-gnu", digest, pin)
            self.assertEqual(set(module.PATCH_MARKS), {"patch-wrapper-temporary-exit.py", "patch-wrapper-suspend.py",
                                                       "patch-wrapper-cpu-limit.py", "patch-wrapper-start-retry.py",
                                                       "patch-wrapper-usage.py"})
            stock = root / "stock"
            for patch, mark in module.PATCH_MARKS.items():
                stock.write_bytes(wrapper.read_bytes().replace(mark, b""))
                with self.subTest(patch), self.assertRaisesRegex(ValueError, f"without boinc/scripts/{patch}"):
                    module.check(stock, "aarch64-unknown-linux-gnu", hashlib.sha256(stock.read_bytes()).hexdigest(), pin)
            with self.assertRaisesRegex(ValueError, "architecture"):
                module.check(wrapper, "x86_64-pc-linux-gnu", digest, pin)
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                module.check(wrapper, "aarch64-unknown-linux-gnu", "0" * 64, pin)
            pin.write_text("0" * 40)
            with self.assertRaisesRegex(ValueError, "source pin"):
                module.check(wrapper, "aarch64-unknown-linux-gnu", digest, pin)

    def test_invalid_and_truncated_elf_headers_are_rejected(self):
        valid = elf64_header(module.EM_AARCH64)
        self.assertEqual(module.architectures(valid), {0xB7})
        with self.assertRaisesRegex(ValueError, "truncated"):
            module.architectures(valid[:12])
        with self.assertRaisesRegex(ValueError, "ELF"):
            module.architectures(b"\xcf\xfa\xed\xfe" + b"\x00" * 20)
        # 32-bit ELF (EI_CLASS = 1) must be rejected
        elf32 = b"\x7fELF\x01\x01\x01" + b"\x00" * 9 + struct.pack("<HH", 2, module.EM_AARCH64)
        with self.assertRaisesRegex(ValueError, "64-bit"):
            module.architectures(elf32)

    def test_a_wrapper_needing_a_newer_glibc_than_supported_is_refused(self):
        x86 = module.EM_X86_64
        module.check_glibc(elf64(x86, None))
        module.check_glibc(elf64(x86, ["GLIBC_2.2.5", "GLIBC_2.31", "GCC_4.2.0"]))
        for name in ("GLIBC_2.32", "GLIBC_2.36", "GLIBC_3.0", "GLIBC_ABI_DT_RELR", "GLIBC_PRIVATE"):
            with self.subTest(name), self.assertRaisesRegex(ValueError, f"needs {name}, but must run on glibc 2.31"):
                module.check_glibc(elf64(x86, ["GLIBC_2.2.5", name]))
        with self.assertRaisesRegex(ValueError, "malformed"):
            module.check_glibc(elf64(x86, ["GLIBC_2.2.5"])[:200])

    def test_server_built_needs_no_checksum_but_still_checks_the_binary(self):
        script = Path(__file__).with_name("check-linux-wrapper.py")

        def run(data, *extra):
            with tempfile.TemporaryDirectory() as d:
                wrapper = Path(d, "docker_wrapper")
                wrapper.write_bytes(data)
                command = [sys.executable, script, "--platform", "x86_64-pc-linux-gnu", "--wrapper", wrapper]
                return subprocess.run([*command, *extra], capture_output=True, text=True)

        good = elf64(module.EM_X86_64, None) + b"".join(module.PATCH_MARKS.values())
        self.assertEqual(run(good, "--server-built").returncode, 0)
        self.assertIn("GLIBC_2.36", run(elf64(module.EM_X86_64, ["GLIBC_2.36"]), "--server-built").stderr)
        self.assertIn("architecture", run(elf64(module.EM_AARCH64, None), "--server-built").stderr)
        self.assertIn("patch-wrapper-temporary-exit.py", run(elf64(module.EM_X86_64, None), "--server-built").stderr)
        self.assertIn("are required", run(good).stderr)
        self.assertIn("takes no", run(good, "--server-built", "--sha256", "0" * 64).stderr)


if __name__ == "__main__":
    unittest.main()
