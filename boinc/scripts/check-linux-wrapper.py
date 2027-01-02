#!/usr/bin/env python3
"""Verify a Linux docker_wrapper's architecture, the glibc it needs, the temporary exit, suspend and
CPU limit patches, plus, for a separately built artifact, its checksum and upstream source pin.

--server-built checks the wrapper the server image was built with: the image digest already pins its
bytes and its source, so there's no separate checksum or pin to compare."""
import argparse
import hashlib
from pathlib import Path
import re
import struct

EM_AARCH64 = 0xB7
EM_X86_64 = 0x3E
CPU = {
    "aarch64-unknown-linux-gnu": EM_AARCH64,
    "x86_64-pc-linux-gnu": EM_X86_64,
}
MACHINE = CPU
# The oldest glibc a volunteer's computer may have: Debian 11 and Ubuntu 20.04.
OLDEST_GLIBC = (2, 31)
# Text that only a wrapper built with each of these patches contains. A stock one gets a task that
# asked for a retry aborted or finished without outputs (#2732), and lets a container run on after
# the volunteer has suspended BOINC (#2796). The suspend patch's mark is its newest part: without it,
# a task waits for a dead container after the BOINC service was stopped. Without the CPU limit patch, tasks fail where Podman
# can't limit a container (#2748), and without the start retry patch, where it is too busy to start one. Without the
# usage patch, the client gets the CPU time and memory of all tasks together as those of each one.
PATCH_MARKS = {
    "patch-wrapper-temporary-exit.py": b"the app asked for a temporary exit",
    "patch-wrapper-suspend.py": b"removed the dead container; the task goes on from its checkpoint",
    "patch-wrapper-start-retry.py": b"the container can\'t be started now; trying again",
    "patch-wrapper-cpu-limit.py": b"no CPU, memory or process limit is possible here",
    "patch-wrapper-usage.py": b"can't see the container's processes; assuming it uses all its CPUs",
}
PT_LOAD, PT_DYNAMIC = 1, 2
DT_NULL, DT_STRTAB, DT_VERNEED, DT_VERNEEDNUM = 0, 5, 0x6FFFFFFE, 0x6FFFFFFF


def machine(data: bytes) -> int:
    if len(data) < 20:
        raise ValueError("truncated ELF header")
    if data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        raise ValueError("wrapper is not a 64-bit little-endian ELF executable")
    e_type, e_machine = struct.unpack_from("<HH", data, 16)
    if e_type not in (0, 2, 3):
        raise ValueError("wrapper is not an ELF executable")
    return e_machine


def architectures(data: bytes) -> set[int]:
    return {machine(data)}


def needed_versions(data: bytes) -> set[str]:
    """The symbol versions the dynamic loader will demand (none for a static executable).

    Read from the program headers, as the loader does, so stripped section headers hide nothing."""
    try:
        phoff = struct.unpack_from("<Q", data, 32)[0]
        phentsize, phnum = struct.unpack_from("<HH", data, 54)
        if phnum == 0:
            raise ValueError("wrapper has no program headers")
        loads, dynamic = [], None
        for i in range(phnum):
            p_type, _, offset, vaddr, _, filesz = struct.unpack_from("<IIQQQQ", data, phoff + i * phentsize)
            if p_type == PT_LOAD:
                loads.append((vaddr, offset, filesz))
            elif p_type == PT_DYNAMIC:
                dynamic = (offset, filesz)
        if dynamic is None:
            return set()

        tags = {}
        for at in range(dynamic[0], dynamic[0] + dynamic[1], 16):
            tag, value = struct.unpack_from("<QQ", data, at)
            if tag == DT_NULL:
                break
            tags[tag] = value
        if DT_VERNEED not in tags:
            return set()

        def file_offset(address: int) -> int:
            for vaddr, offset, filesz in loads:
                if vaddr <= address < vaddr + filesz:
                    return offset + address - vaddr
            raise ValueError("wrapper has a malformed dynamic section")

        strings = file_offset(tags[DT_STRTAB])
        need = file_offset(tags[DT_VERNEED])
        names = set()
        for _ in range(tags[DT_VERNEEDNUM]):
            _, count, _, aux, following = struct.unpack_from("<HHIII", data, need)
            at = need + aux
            for _ in range(count):
                _, _, _, name, step = struct.unpack_from("<IHHII", data, at)
                start = strings + name
                names.add(data[start : data.index(b"\0", start)].decode("ascii"))
                at += step
            need += following
        return names
    except (struct.error, KeyError) as error:
        raise ValueError("wrapper has a malformed dynamic section") from error


def check_glibc(data: bytes) -> None:
    too_new = []
    for name in needed_versions(data):
        if not name.startswith("GLIBC_"):
            continue
        version = re.fullmatch(r"GLIBC_(\d+)\.(\d+)(?:\.\d+)?", name)
        # A name without a number (GLIBC_PRIVATE, GLIBC_ABI_DT_RELR) promises nothing about older hosts.
        if not version or (int(version[1]), int(version[2])) > OLDEST_GLIBC:
            too_new.append(name)
    if too_new:
        oldest = ".".join(map(str, OLDEST_GLIBC))
        raise ValueError(f"wrapper needs {', '.join(sorted(too_new))}, but must run on glibc {oldest}")


def check_binary(data: bytes, platform: str) -> None:
    if CPU[platform] not in architectures(data):
        raise ValueError("wrapper lacks the selected Linux architecture")
    check_glibc(data)
    for patch, mark in PATCH_MARKS.items():
        if mark not in data:
            raise ValueError(f"wrapper was built without boinc/scripts/{patch}")


def check(wrapper: Path, platform: str, digest: str, source_pin: Path) -> None:
    data = wrapper.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("wrapper SHA-256 mismatch")
    check_binary(data, platform)
    root = Path(__file__).resolve().parents[2]
    pinned = [
        line.removeprefix("ARG BOINC_COMMIT=")
        for line in (root / "boinc/images/base/Containerfile").read_text().splitlines()
        if line.startswith("ARG BOINC_COMMIT=")
    ]
    if len(pinned) != 1 or source_pin.read_text().strip() != pinned[0]:
        raise ValueError("wrapper BOINC_COMMIT differs from the server source pin")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--wrapper", type=Path, required=True)
    p.add_argument("--platform", choices=sorted(CPU), default="aarch64-unknown-linux-gnu")
    p.add_argument("--server-built", action="store_true")
    p.add_argument("--sha256")
    p.add_argument("--source-pin", type=Path)
    a = p.parse_args()
    if a.server_built:
        if a.sha256 or a.source_pin:
            p.error("--server-built takes no --sha256 or --source-pin")
        check_binary(a.wrapper.read_bytes(), a.platform)
        return
    if not a.sha256 or not a.source_pin:
        p.error("--sha256 and --source-pin are required without --server-built")
    check(a.wrapper, a.platform, a.sha256, a.source_pin)


if __name__ == "__main__":
    main()
