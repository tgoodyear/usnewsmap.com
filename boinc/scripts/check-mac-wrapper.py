#!/usr/bin/env python3
"""Verify a Mac artifact's checksum, upstream source pin, required Mach-O slice and
temporary exit, suspend and CPU limit patches."""
import argparse
import hashlib
from pathlib import Path
import struct

CPU = {"arm64-apple-darwin": 0x0100000C, "x86_64-apple-darwin": 0x01000007}
# Text that only a wrapper built with each of these patches contains. A stock one gets a task that
# asked for a retry aborted or finished without outputs (#2732), and lets a container run on after
# the volunteer has suspended BOINC (#2796). The suspend patch's mark is its newest part: without it,
# a task waits for a dead container after the BOINC service was stopped. Without the CPU limit patch, tasks fail where Podman
# can't limit a container (#2748), and without the start retry patch, where it is too busy to start one.
PATCH_MARKS = {
    "patch-wrapper-temporary-exit.py": b"the app asked for a temporary exit",
    "patch-wrapper-suspend.py": b"removed the dead container; the task goes on from its checkpoint",
    "patch-wrapper-start-retry.py": b"the container can\'t be started now; trying again",
    "patch-wrapper-cpu-limit.py": b"no CPU, memory or process limit is possible here",
}


def architectures(data: bytes) -> dict[int, bytes]:
    """The bytes of each architecture's executable: one, or each slice of a universal file."""
    if len(data) < 8:
        raise ValueError("truncated Mach-O header")
    magic = data[:4]
    if magic in (b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xcf"):
        return {struct.unpack_from("<I" if magic[0] == 0xcf else ">I", data, 4)[0]: data}
    formats = {b"\xca\xfe\xba\xbe": (">", "IIII", 20), b"\xbe\xba\xfe\xca": ("<", "IIII", 20),
               b"\xca\xfe\xba\xbf": (">", "IIQQ", 32), b"\xbf\xba\xfe\xca": ("<", "IIQQ", 32)}
    if magic not in formats:
        raise ValueError("wrapper is not a supported Mach-O executable")
    endian, fields, stride = formats[magic]
    count = struct.unpack_from(endian + "I", data, 4)[0]
    if count > 16 or len(data) < 8 + count * stride:
        raise ValueError("invalid fat Mach-O header")
    slices = {}
    for i in range(count):
        cpu, _, offset, size = struct.unpack_from(endian + fields, data, 8 + i * stride)
        if offset + size > len(data):
            raise ValueError("truncated Mach-O slice")
        slices[cpu] = data[offset:offset + size]
    return slices


def check(wrapper: Path, platform: str, digest: str, source_pin: Path) -> None:
    data = wrapper.read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("wrapper SHA-256 mismatch")
    selected = architectures(data).get(CPU[platform])
    if selected is None:
        raise ValueError("wrapper lacks the selected Mac architecture")
    for patch, mark in PATCH_MARKS.items():
        if mark not in selected:
            raise ValueError(f"wrapper was built without boinc/scripts/{patch}")
    root = Path(__file__).resolve().parents[2]
    pinned = [line.removeprefix("ARG BOINC_COMMIT=") for line in
              (root / "boinc/images/base/Containerfile").read_text().splitlines()
              if line.startswith("ARG BOINC_COMMIT=")]
    if len(pinned) != 1 or source_pin.read_text().strip() != pinned[0]:
        raise ValueError("wrapper BOINC_COMMIT differs from the server source pin")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--wrapper", type=Path, required=True)
    p.add_argument("--platform", choices=sorted(CPU), required=True)
    p.add_argument("--sha256", required=True)
    p.add_argument("--source-pin", type=Path, required=True)
    a = p.parse_args()
    check(a.wrapper, a.platform, a.sha256, a.source_pin)


if __name__ == "__main__":
    main()
