#!/usr/bin/env python3
"""Assemble the native usnm_qwen Vulkan release inputs from pinned sources (#1234, #1672).

`build` takes the CI-built usnm_qwen binary and the llama.lock-pinned ubuntu-vulkan-x64 archive,
and writes one directory a maintainer can hash, compare and sign from:

    usnm_qwen_x86_64-pc-linux-gnu   the binary, as built
    extra/<logical>                 llama-server, every lib*.so* (links copied as files),
                                    llama.LICENSE, llama.lock and weights.lock
    release.json                    the on-prem manifest's `release` and `worker` entries
    SHA256SUMS                      every file above

`build-cuda` does the same for nvidia_cuda_8b on x86_64-pc-linux-gnu (#2314) from the llama.lock-pinned
ubuntu-cuda-12.8-x64 archive, with libggml-cuda.so in place of libggml-vulkan.so, plus the CUDA
runtime libraries (libcudart.so.12, libcublas.so.12, libcublasLt.so.12) from the pinned
ubuntu-cuda-12.8-runtime-x64 archive. Its release.json also records that archive as `cuda_runtime`.

`build-macos` does the same for arm64-apple-darwin (Apple GPU, Metal): the llama.lock-pinned
macos-arm64 tarball's llama-server and dylibs (links copied as files), the locks, and the macOS
native CI artifact's usnm_qwen, checked against the artifact's SHA256SUMS. It reproduces the
reviewed 1.20 runtime file for file; check that with `verify --same-runtime-as`.

`build-windows` does the same for windows_x86_64 (#1672): the llama.lock-pinned win-vulkan-x64
zip's llama-server.exe and DLLs, unchanged, plus the Windows native CI artifact's usnm_qwen .exe,
its signed app-local Microsoft runtime DLLs and its build-time llama.lock and weights.lock, each
checked against the artifact's SHA256SUMS (the artifact's llama.lock also pins the zip):

    usnm_qwen_windows_x86_64.exe    the binary, as built
    extra/<logical>                 llama-server.exe, llama-server-impl.dll, llama-common.dll,
                                    every ggml*.dll, llama.dll, mtmd.dll, libomp.dll, the
                                    Microsoft runtime DLLs and the locks

`build-windows-cuda` does the same for nvidia_cuda_8b on windows_x86_64 (#2314) from the pinned
win-cuda-12.4-x64 zip, with ggml-cuda.dll in place of ggml-vulkan.dll, plus the CUDA runtime
(cudart64_12.dll, cublas64_12.dll, cublasLt64_12.dll) from the pinned win-cuda-12.4-runtime-x64
zip, which its release.json also records as `cuda_runtime`.

`build-cpu` does the same for mt_x08 (#1776), the CPU class, on x86_64-pc-linux-gnu, windows_x86_64,
arm64-apple-darwin and x86_64-apple-darwin, from --platform's native CI artifact, whose locks it
carries. Linux and both Macs take the llama.lock-pinned CPU tarball of their platform (Apple's
arm64 build always links Metal; the app turns it off). Windows takes the pinned win-vulkan-x64 zip
without ggml-vulkan.dll: every other file in it is the one in upstream's win-cpu-x64 zip. There is
no aarch64-unknown-linux-gnu bundle: the pinned arm64 build needs glibc 2.38 and GCC 13's libstdc++,
which most ARM Linux distributions in use don't have.

For amd_vulkan_8b (docs/boinc/apps/amd-gpu.md), `build` also takes the Linux native CI artifact
(--artifact) and adds its usnm-amd-device-map, and `build-windows` adds the Windows artifact's
usnm-amd-device-map.exe and replaces only ggml-vulkan.dll with the identity-patched one from the
amd-vulkan-runtime workflow's artifact (--amd-runtime), adding its AMD_RUNTIME_BUILD.json receipt.
Each is checked against its artifact's SHA256SUMS and GIT_COMMIT (the native ones must be
--source-commit), and the receipt against the DLL, the pinned llama.cpp source and this
checkout's patch_amd_vulkan_identity.py.

The same inputs give the same bytes. `verify` rehashes a directory; with --same-runtime-as it also
checks that the llama.cpp runtime (every extra file but the two locks) is byte for byte that of an
already-reviewed release manifest; for amd_vulkan_8b the files built from this repository (the
helper, and on Windows the patched DLL and its receipt) are left out of that comparison and
checked against each other instead. `args` verifies, then prints the --binary/--binary-sha256/
--extra-file arguments for boinc/scripts/boinc-app-release.sh, one per line, with absolute paths.
Nothing here signs, uploads or publishes.
"""
import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[2]
LOCK = ROOT / "boinc/apps/qwen/llama.lock"
WEIGHTS = ROOT / "boinc/apps/qwen/weights.lock"
DISK_POLICY = ROOT / "boinc/apps/qwen/disk-policy.json"
LIBGOMP_LOCK = ROOT / "boinc/apps/qwen/libgomp.lock"
VARIANTS = ROOT / "boinc/scripts/qwen_variants.toml"


def _bundled(command):
    """The plan classes whose qwen_variants.toml rows this script's `command` assembles (#2314)."""
    with VARIANTS.open("rb") as stream:
        rows = tomllib.load(stream)["variant"]
    return tuple(dict.fromkeys(row["plan_class"] for row in rows if row["bundler"] == command))


ASSET = "ubuntu-vulkan-x64"
PLATFORM = "x86_64-pc-linux-gnu"
# The llama.cpp source commit of each pinned tag (docs/boinc/apps/intel-gpu.md); a new pin is reviewed here.
LLAMA_SOURCE = {"b8799": "e1a9a6dcbefccb4b864d9385ce8494f2a7f2ffcd",
                "b12084": "f9448cddc48c129a4abc7ff9c2a84c2b4c101c61"}
PLAN_CLASSES = _bundled("build")
# amd_vulkan_8b (docs/boinc/apps/amd-gpu.md): the pinned runtime plus the native CI artifact's PCI
# identity helper; on Windows, ggml-vulkan.dll is the identity-patched build and its receipt is signed too.
# nvidia_cuda_8b on Linux (#2314): the pinned CUDA build and the CUDA runtime upstream publishes beside it.
CUDA_ASSET = "ubuntu-cuda-12.8-x64"
CUDA_RUNTIME_ASSET = "ubuntu-cuda-12.8-runtime-x64"
CUDA_PLAN_CLASSES = _bundled("build-cuda")
CUDA_RUNTIME = {"libcudart.so.12", "libcublas.so.12", "libcublasLt.so.12"}
AMD_PLAN_CLASS = "amd_vulkan_8b"
AMD_HELPER = "usnm-amd-device-map"
WIN_AMD_HELPER = "usnm-amd-device-map.exe"
AMD_RECEIPT = "AMD_RUNTIME_BUILD.json"
AMD_DLL = "ggml-vulkan.dll"
AMD_PATCH = ROOT / "boinc/scripts/patch_amd_vulkan_identity.py"
BINARY = f"usnm_qwen_{PLATFORM}"
# windows_x86_64 (#1672). NVIDIA (full and 6 GB partial-offload 8B) and Intel take the pinned
# runtime unchanged; AMD's replaces only ggml-vulkan.dll and adds its PCI identity helper.
WIN_ASSET = "win-vulkan-x64"
WIN_PLATFORM = "windows_x86_64"
WIN_PLAN_CLASSES = _bundled("build-windows")
# nvidia_cuda_8b on Windows (#2314): the pinned CUDA build and the CUDA runtime upstream publishes beside it.
WIN_CUDA_ASSET = "win-cuda-12.4-x64"
WIN_CUDA_RUNTIME_ASSET = "win-cuda-12.4-runtime-x64"
WIN_CUDA_PLAN_CLASSES = _bundled("build-windows-cuda")
WIN_CUDA_RUNTIME = {"cudart64_12.dll", "cublas64_12.dll", "cublasLt64_12.dll"}
WIN_BINARY = f"usnm_qwen_{WIN_PLATFORM}.exe"
# From b12084, llama-server.exe is a launcher for llama-server-impl.dll and llama-common.dll, and the
# OpenMP runtime is libomp.dll (b8799's libomp140.x86_64.dll).
WIN_RUNTIME = re.compile(r"llama-server\.exe|llama-server-impl\.dll|llama-common\.dll|ggml[A-Za-z0-9_-]*\.dll"
                         r"|llama\.dll|mtmd\.dll|libomp\.dll")
# The Microsoft runtime the Windows native CI job bundles and Authenticode-checks (VC_REDIST_SOURCE.json).
WIN_CRT = re.compile(r"(concrt140|msvcp140(_[a-z0-9_]+)?|vccorlib140|vcruntime140(_[a-z0-9_]+)?)\.dll")
# What install.py requires of a Windows Vulkan bundle.
WIN_REQUIRED = {"llama-server.exe", "llama-server-impl.dll", "llama-common.dll", "llama.lock", "weights.lock",
                "ggml-vulkan.dll", "ggml-base.dll", "ggml.dll",
                "llama.dll", "mtmd.dll", "ggml-cpu-x64.dll", "libomp.dll", "msvcp140.dll",
                "vcruntime140.dll", "vcruntime140_1.dll"}
# The CUDA bundle swaps the Vulkan backend for the CUDA one and adds the CUDA runtime it links.
WIN_CUDA_REQUIRED = (WIN_REQUIRED - {"ggml-vulkan.dll"}) | {"ggml-cuda.dll"} | WIN_CUDA_RUNTIME
# arm64-apple-darwin (Apple GPU, Metal): the runtime of the reviewed usnm_qwen 1.20 apple_gpu_8b
# release, by name; the tarball's other files (other tools, versioned dylib aliases) stay out.
MAC_ASSET = "macos-arm64"
MAC_PLATFORM = "arm64-apple-darwin"
MAC_PLAN_CLASSES = _bundled("build-macos")
MAC_BINARY = f"usnm_qwen_{MAC_PLATFORM}"
MAC_RUNTIME = {"llama-server", "libggml-base.0.dylib", "libggml-blas.0.dylib", "libggml-cpu.0.dylib",
               "libggml-metal.0.dylib", "libggml-rpc.0.dylib", "libggml.0.dylib", "libllama-common.0.dylib",
               "libllama-server-impl.dylib", "libllama.0.dylib", "libmtmd.0.dylib"}
MAC_REQUIRED = MAC_RUNTIME | {"llama.lock", "weights.lock"}
# mt_x08 (#1776) runs on the CPU on four platforms. x86_64-apple-darwin's build has no Metal.
CPU_PLAN_CLASSES = _bundled("build-cpu")
MAC_X64_PLATFORM = "x86_64-apple-darwin"
MAC_X64_RUNTIME = MAC_RUNTIME - {"libggml-metal.0.dylib"}
LIBRARY = re.compile(r"lib[A-Za-z0-9_-]+\.so(\.[0-9]+)*")
# What install.py requires of a Linux Vulkan bundle, and what llama-server links.
REQUIRED = {"llama-server", "llama.LICENSE", "llama.lock", "weights.lock", "libggml.so", "libggml-base.so",
            "libggml-vulkan.so", "libllama.so", "libmtmd.so", "libllama-server-impl.so", "libllama-common.so.0",
            "libgomp.so.1", "libgomp.LICENSE"}
# The CUDA bundle swaps the Vulkan backend for the CUDA one and adds the CUDA runtime it links.
CUDA_REQUIRED = (REQUIRED - {"libggml-vulkan.so"}) | {"libggml-cuda.so"} | CUDA_RUNTIME

# platform: (llama.lock asset, archive suffix, binary, required extra files).
CPU_LAYOUTS = {
    PLATFORM: ("ubuntu-x64", ".tar.gz", BINARY, (REQUIRED - {"libggml-vulkan.so"}) | {"libggml-cpu-x64.so"}),
    WIN_PLATFORM: (WIN_ASSET, ".zip", WIN_BINARY, WIN_REQUIRED - {"ggml-vulkan.dll"}),
    MAC_PLATFORM: (MAC_ASSET, ".tar.gz", MAC_BINARY, MAC_REQUIRED),
    MAC_X64_PLATFORM: ("macos-x64", ".tar.gz", f"usnm_qwen_{MAC_X64_PLATFORM}",
                       MAC_X64_RUNTIME | {"llama.lock", "weights.lock"}),
}


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def logical_name(name):
    if name == "LICENSE":
        return "llama.LICENSE"
    if name == "llama-server" or LIBRARY.fullmatch(name):
        return name
    return None


def libgomp_from_deb(deb, lock_path=LIBGOMP_LOCK):
    """The pinned libgomp.so.1 and its notice from the libgomp.lock-pinned Ubuntu package.

    llama.cpp's CPU backends link libgomp.so.1, which isn't part of a base system, so the bundle
    carries it: the slot is on LD_LIBRARY_PATH, where the CPU backend's loader finds it. Both the
    package and the library inside it must match the lock."""
    lock = json.loads(Path(lock_path).read_text())
    if sha256(deb) != lock["sha256"]:
        raise ValueError(f"{deb} is not the libgomp.lock-pinned {lock['package']} {lock['version']}")
    data = Path(deb).read_bytes()
    if not data.startswith(b"!<arch>\n"):
        raise ValueError(f"{deb} is not a Debian package")
    offset, payload = 8, None
    while offset + 60 <= len(data):
        header = data[offset:offset + 60]
        name = header[:16].decode().strip().rstrip("/")
        size = int(header[48:58].decode().strip())
        if name == "data.tar.zst":
            payload = data[offset + 60:offset + 60 + size]
            break
        offset += 60 + size + (size & 1)
    if payload is None:
        raise ValueError(f"{deb} has no data.tar.zst")
    if shutil.which("zstd") is None:
        raise ValueError("zstd is needed to read the libgomp package")
    tar = subprocess.run(["zstd", "-dcq"], input=payload, capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as packed:
        member = packed.getmember(lock["member"])
        if not member.isfile():
            raise ValueError(f"{lock['member']} is not a regular file in {deb}")
        library = packed.extractfile(member).read()
    if hashlib.sha256(library).hexdigest() != lock["member_sha256"]:
        raise ValueError(f"{lock['member']} in {deb} differs from libgomp.lock")
    notice = (f"libgomp.so.1 is {lock['package']} {lock['version']}, the GNU OpenMP runtime (libgomp), "
              f"unmodified.\n{lock['copyright']}\nLicence: {lock['license']}.\n"
              f"Corresponding source: {lock['source']}\nPackage: {lock['url']}\n")
    # The package itself carries no copyright file (its doc directory links to gcc-12-base), so
    # the GPLv3 and the GCC Runtime Library Exception come from GCC's own release, pinned here.
    for name, entry in sorted(lock["notice_files"].items()):
        text = ROOT / entry["path"]
        if sha256(text) != entry["sha256"]:
            raise ValueError(f"{entry['path']} differs from libgomp.lock")
        notice += f"\n===== {name} ({entry['source']}) =====\n\n" + text.read_text()
    return library, notice, lock


def runtime_members(packed, prefix, logical_of=None, required=None):
    """{logical name: regular-file member} for the archive's runtime, links resolved inside it.
    `logical_of` maps a member name to the bundle's name or None (default: the Linux runtime), and
    `required` is what must be found (default: the Linux bundle's archive part)."""
    logical_of = logical_of or logical_name
    members = {}
    for member in packed.getmembers():
        path = PurePosixPath(member.name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unexpected archive member {member.name!r}")
        if member.isdir():
            continue
        if not member.name.startswith(prefix):
            raise ValueError(f"unexpected archive member {member.name!r}")
        name = member.name[len(prefix):]
        if not name:
            continue
        if "/" in name:
            raise ValueError(f"nested archive member {member.name!r}")
        if name in members:
            raise ValueError(f"duplicate archive member {member.name!r}")
        members[name] = member
    chosen = {}
    for name, member in members.items():
        logical = logical_of(name)
        if logical is None:
            continue
        for _ in range(8):
            if member.isfile():
                break
            if not (member.issym() or member.islnk()):
                raise ValueError(f"{name} is not a file or link")
            target = member.linkname
            if member.islnk():
                if not target.startswith(prefix):
                    raise ValueError(f"{name} links outside the release")
                target = target[len(prefix):]
            if "/" in target or target not in members:
                raise ValueError(f"{name} links outside the release")
            member = members[target]
        else:
            raise ValueError(f"{name} has too many links")
        chosen[logical] = member
    # The locks and libgomp come from outside the llama.cpp archive.
    if required is None:
        required = REQUIRED - {"llama.lock", "weights.lock", "libgomp.so.1", "libgomp.LICENSE"}
    missing = sorted(required - set(chosen))
    if missing:
        raise ValueError("archive lacks " + ", ".join(missing))
    return chosen


def write_sums(out, names):
    lines = "".join(f"{sha256(out / name)}  {name}\n" for name in sorted(names))
    (out / "SHA256SUMS").write_text(lines, newline="\n")


def checked_artifact(artifact, source_commit, names):
    """The artifact directory, once its GIT_COMMIT is `source_commit` (any commit if None) and each of
    `names` matches its SHA256SUMS."""
    artifact = Path(artifact)
    commit = (artifact / "GIT_COMMIT").read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or source_commit not in (None, commit):
        raise ValueError(f"the GIT_COMMIT of {artifact} is not --source-commit")
    sums = read_sums(artifact / "SHA256SUMS")
    for name in names:
        if not (artifact / name).is_file() or sums.get(name) != sha256(artifact / name):
            raise ValueError(f"{name} is missing from {artifact} or does not match its SHA256SUMS")
    return artifact


def build(archive, binary, source_commit, out, plan_class, libgomp_deb, lock_path=None, libgomp_lock=LIBGOMP_LOCK,
          artifact=None):
    """The Linux bundle. With `artifact` (amd_vulkan_8b), the locks are the artifact's, the ones its
    usnm_qwen was built against and checks at run time, each verified against its SHA256SUMS, as in
    build_macos; otherwise the checkout's. `lock_path` overrides llama.lock (tests)."""
    if plan_class not in PLAN_CLASSES:
        raise ValueError(f"not a Linux Vulkan usnm_qwen plan class: {plan_class}")
    return _build_linux(archive, binary, source_commit, out, plan_class, libgomp_deb, lock_path, libgomp_lock,
                        artifact)


def build_cuda(archive, cuda_runtime, binary, source_commit, out, plan_class, libgomp_deb, lock_path=None,
               libgomp_lock=LIBGOMP_LOCK):
    """The Linux CUDA bundle (#2314): `build`'s, from the pinned CUDA archive, plus the CUDA runtime
    libraries from the pinned runtime archive. The locks are the checkout's, so --binary must be built
    from this commit, as for `build`."""
    if plan_class not in CUDA_PLAN_CLASSES:
        raise ValueError(f"not a Linux CUDA usnm_qwen plan class built here: {plan_class}")
    return _build_linux(archive, binary, source_commit, out, plan_class, libgomp_deb, lock_path, libgomp_lock,
                        cuda_runtime=cuda_runtime)


def _build_linux(archive, binary, source_commit, out, plan_class, libgomp_deb, lock_path, libgomp_lock,
                 artifact=None, cuda_runtime=None):
    cuda = cuda_runtime is not None
    asset_key = CUDA_ASSET if cuda else ASSET
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("--source-commit must be the 40-hex commit the binary was built from")
    if (artifact is not None) != (plan_class == AMD_PLAN_CLASS):
        raise ValueError("--artifact (the Linux native CI artifact) is required for amd_vulkan_8b, and only for it")
    if artifact is not None:
        artifact = checked_artifact(artifact, source_commit, [BINARY, AMD_HELPER, "llama.lock", "weights.lock"])
        if sha256(binary) != sha256(artifact / BINARY):
            raise ValueError(f"--binary is not the artifact's {BINARY}")
    if lock_path is None:
        lock_path = artifact / "llama.lock" if artifact is not None else LOCK
    weights = artifact / "weights.lock" if artifact is not None else WEIGHTS
    lock = json.loads(Path(lock_path).read_text())
    asset = lock["assets"][asset_key]
    if lock["tag"] not in LLAMA_SOURCE or asset["file"] != f"llama-{lock['tag']}-bin-{asset_key}.tar.gz":
        raise ValueError("llama.lock pins a runtime this script has not reviewed")
    if Path(archive).name != asset["file"] or sha256(archive) != asset["sha256"]:
        raise ValueError(f"{archive} is not the llama.lock-pinned {asset['file']}")
    if cuda:
        cuda_asset = lock["assets"][CUDA_RUNTIME_ASSET]
        if cuda_asset["file"] != f"cudart-llama-{lock['tag']}-bin-{CUDA_ASSET}.tar.gz":
            raise ValueError("llama.lock pins a CUDA runtime this script has not reviewed")
        if Path(cuda_runtime).name != cuda_asset["file"] or sha256(cuda_runtime) != cuda_asset["sha256"]:
            raise ValueError(f"{cuda_runtime} is not the llama.lock-pinned {cuda_asset['file']}")
    library, notice, _ = libgomp_from_deb(libgomp_deb, libgomp_lock)
    out = Path(out)
    out.mkdir()
    extra = out / "extra"
    extra.mkdir()
    (extra / "libgomp.so.1").write_bytes(library)
    (extra / "libgomp.so.1").chmod(0o644)
    (extra / "libgomp.LICENSE").write_text(notice)
    archive_required = None
    if cuda:
        archive_required = CUDA_REQUIRED - CUDA_RUNTIME - {"llama.lock", "weights.lock", "libgomp.so.1",
                                                           "libgomp.LICENSE"}
    with tarfile.open(archive, "r:gz") as packed:
        for logical, member in sorted(runtime_members(packed, f"llama-{lock['tag']}/",
                                                      required=archive_required).items()):
            with packed.extractfile(member) as source, open(extra / logical, "wb") as target:
                shutil.copyfileobj(source, target)
            (extra / logical).chmod(0o755 if logical == "llama-server" else 0o644)
    if cuda:
        with tarfile.open(cuda_runtime, "r:gz") as packed:
            members = runtime_members(packed, f"cudart-llama-{lock['tag']}-bin-{CUDA_ASSET}/",
                                      lambda name: name if name in CUDA_RUNTIME else None, CUDA_RUNTIME)
            for logical, member in sorted(members.items()):
                if (extra / logical).exists():
                    raise ValueError(f"{logical} is in both CUDA archives")
                with packed.extractfile(member) as source, open(extra / logical, "wb") as target:
                    shutil.copyfileobj(source, target)
                (extra / logical).chmod(0o644)
    shutil.copyfile(lock_path, extra / "llama.lock")
    shutil.copyfile(weights, extra / "weights.lock")
    if artifact is not None:
        shutil.copyfile(artifact / AMD_HELPER, extra / AMD_HELPER)
        (extra / AMD_HELPER).chmod(0o755)
    shutil.copyfile(binary, out / BINARY)
    (out / BINARY).chmod(0o755)
    names = sorted(p.name for p in extra.iterdir())
    bound = json.loads(DISK_POLICY.read_text())["native_bundle_bound_bytes"]
    if sum(p.stat().st_size for p in [out / BINARY, *extra.iterdir()]) > bound:
        raise ValueError("bundle exceeds the reviewed native Qwen disk envelope")
    llama = LLAMA_SOURCE[lock["tag"]]
    release = {
        "release": {"app": "usnm_qwen", "kind": "native", "platform": PLATFORM, "plan_class": plan_class},
        "worker": {
            "sha256": sha256(out / BINARY),
            "source_commit": source_commit,
            "extra_files": {name: {"sha256": sha256(extra / name),
                                   # libgomp is pinned by libgomp.lock in this repository.
                                   "source_commit": source_commit if name.endswith(".lock") or name.startswith("libgomp.")
                                   or name == AMD_HELPER else llama}
                            for name in names},
        },
        "runtime": {"repository": lock["repository"], "tag": lock["tag"], "file": asset["file"],
                    "sha256": asset["sha256"], "source_commit": llama},
    }
    if cuda:
        release["cuda_runtime"] = {"repository": lock["repository"], "tag": lock["tag"],
                                   "file": cuda_asset["file"], "sha256": cuda_asset["sha256"]}
    (out / "release.json").write_text(json.dumps(release, indent=2, sort_keys=True) + "\n")
    write_sums(out, [BINARY, "release.json", *(f"extra/{name}" for name in names)])
    return release


def build_cpu(archive, artifact, source_commit, out, plan_class, platform, libgomp_deb=None, lock_path=None,
              libgomp_lock=LIBGOMP_LOCK):
    """The CPU bundle of one platform, from its pinned llama.cpp archive and its native CI artifact.

    The locks are the artifact's, as in build_macos; `lock_path` overrides llama.lock (tests)."""
    if plan_class not in CPU_PLAN_CLASSES:
        raise ValueError(f"not a CPU usnm_qwen plan class built here: {plan_class}")
    if platform not in CPU_LAYOUTS:
        raise ValueError(f"no CPU usnm_qwen bundle for {platform}")
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("--source-commit must be the 40-hex commit the binary was built from")
    if (libgomp_deb is not None) != (platform == PLATFORM):
        raise ValueError(f"--libgomp-deb is required for {PLATFORM}, and only for it")
    asset_key, suffix, binary, required = CPU_LAYOUTS[platform]
    artifact = Path(artifact)
    crt = sorted(p.name for p in artifact.iterdir() if WIN_CRT.fullmatch(p.name)) if platform == WIN_PLATFORM else []
    checked_artifact(artifact, source_commit, [binary, *crt, "llama.lock", "weights.lock"])
    lock_path = artifact / "llama.lock" if lock_path is None else Path(lock_path)
    lock = json.loads(lock_path.read_text())
    asset = lock["assets"][asset_key]
    if lock["tag"] not in LLAMA_SOURCE or asset["file"] != f"llama-{lock['tag']}-bin-{asset_key}{suffix}":
        raise ValueError("llama.lock pins a runtime this script has not reviewed")
    if Path(archive).name != asset["file"] or sha256(archive) != asset["sha256"]:
        raise ValueError(f"{archive} is not the llama.lock-pinned {asset['file']}")
    gomp = libgomp_from_deb(libgomp_deb, libgomp_lock) if libgomp_deb is not None else None
    out = Path(out)
    out.mkdir()
    extra = out / "extra"
    extra.mkdir()
    if platform == WIN_PLATFORM:
        with zipfile.ZipFile(archive) as packed:
            names = [info.filename for info in packed.infolist()]
            if len(names) != len(set(names)):
                raise ValueError("duplicate archive member")
            for name in names:
                # A full match has no path separator, so nothing is written outside extra/.
                if WIN_RUNTIME.fullmatch(name) and name != "ggml-vulkan.dll":
                    (extra / name).write_bytes(packed.read(name))
        for name in crt:
            shutil.copyfile(artifact / name, extra / name)
    else:
        own = {"llama.lock", "weights.lock", "libgomp.so.1", "libgomp.LICENSE"}
        logical_of = logical_name if platform == PLATFORM else lambda name: name if name in required else None
        with tarfile.open(archive, "r:gz") as packed:
            members = runtime_members(packed, f"llama-{lock['tag']}/", logical_of, required - own)
            for logical, member in sorted(members.items()):
                with packed.extractfile(member) as source, open(extra / logical, "wb") as target:
                    shutil.copyfileobj(source, target)
                (extra / logical).chmod(0o755 if logical == "llama-server" else 0o644)
    if gomp is not None:
        (extra / "libgomp.so.1").write_bytes(gomp[0])
        (extra / "libgomp.so.1").chmod(0o644)
        (extra / "libgomp.LICENSE").write_text(gomp[1])
    shutil.copyfile(lock_path, extra / "llama.lock")
    shutil.copyfile(artifact / "weights.lock", extra / "weights.lock")
    shutil.copyfile(artifact / binary, out / binary)
    (out / binary).chmod(0o755)
    names = sorted(p.name for p in extra.iterdir())
    missing = sorted(required - set(names))
    if missing:
        raise ValueError("bundle lacks " + ", ".join(missing))
    bound = json.loads(DISK_POLICY.read_text())["native_bundle_bound_bytes"]
    if sum(p.stat().st_size for p in [out / binary, *extra.iterdir()]) > bound:
        raise ValueError("bundle exceeds the reviewed native Qwen disk envelope")
    llama = LLAMA_SOURCE[lock["tag"]]
    release = {
        "release": {"app": "usnm_qwen", "kind": "native", "platform": platform, "plan_class": plan_class},
        "worker": {
            "sha256": sha256(out / binary),
            "source_commit": source_commit,
            "extra_files": {name: {"sha256": sha256(extra / name),
                                   "source_commit": source_commit if name.endswith(".lock") or name in crt
                                   or name.startswith("libgomp.") else llama}
                            for name in names},
        },
        "runtime": {"repository": lock["repository"], "tag": lock["tag"], "file": asset["file"],
                    "sha256": asset["sha256"], "source_commit": llama},
    }
    (out / "release.json").write_text(json.dumps(release, indent=2, sort_keys=True) + "\n", newline="\n")
    write_sums(out, [binary, "release.json", *(f"extra/{name}" for name in names)])
    return release


def read_sums(path):
    sums = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        digest, name = line.split(maxsplit=1)
        sums[name.lstrip("*")] = digest.lower()
    return sums


def amd_runtime_files(amd_runtime, llama, patch=AMD_PATCH):
    """(commit, DLL, receipt): the identity-patched ggml-vulkan.dll and its receipt from the
    amd-vulkan-runtime artifact. It needn't be the app's commit: the receipt binds the DLL to the
    pinned llama.cpp source and to this checkout's patch, and the artifact's commit is its provenance."""
    amd_runtime = checked_artifact(amd_runtime, None, [AMD_DLL])
    receipt = json.loads((amd_runtime / AMD_RECEIPT).read_text(encoding="utf-8-sig"))
    expected = {"schema_version": 1, "source_commit": llama, "runtime_sha256": sha256(amd_runtime / AMD_DLL),
                "patch_sha256": sha256(patch)}
    for key, value in expected.items():
        if receipt.get(key) != value:
            raise ValueError(f"{AMD_RECEIPT} {key} is {receipt.get(key)!r}, not {value!r}")
    return (amd_runtime / "GIT_COMMIT").read_text().strip(), amd_runtime / AMD_DLL, amd_runtime / AMD_RECEIPT


def extract_dlls(archive, extra, wanted):
    """Write the archive's top-level files whose names `wanted` accepts into `extra`."""
    with zipfile.ZipFile(archive) as packed:
        for info in packed.infolist():
            name = info.filename
            if name.startswith("/") or "\\" in name or ".." in PurePosixPath(name).parts:
                raise ValueError(f"unexpected archive member {name!r}")
            if info.is_dir() or not wanted(name):
                continue
            if (extra / name).exists():
                raise ValueError(f"duplicate archive member {name!r}")
            with packed.open(info) as source, open(extra / name, "wb") as target:
                shutil.copyfileobj(source, target)


def build_windows(archive, artifact, source_commit, out, plan_class, lock_path=None, amd_runtime=None,
                  amd_patch=AMD_PATCH):
    """The windows_x86_64 bundle from the pinned zip and the Windows native CI artifact directory.

    The locks are the artifact's, the ones its usnm_qwen was built against and checks at run time,
    each verified against the artifact's SHA256SUMS, as in build_macos; `lock_path` overrides
    llama.lock (tests)."""
    if plan_class not in WIN_PLAN_CLASSES:
        raise ValueError(f"not a Windows Vulkan usnm_qwen plan class built here: {plan_class}")
    return _build_windows(archive, artifact, source_commit, out, plan_class, lock_path, amd_runtime, amd_patch)


def build_windows_cuda(archive, cuda_runtime, artifact, source_commit, out, plan_class, lock_path=None):
    """The Windows CUDA bundle (#2314): `build_windows`'s, from the pinned CUDA zip, plus the CUDA
    runtime DLLs from the pinned runtime zip."""
    if plan_class not in WIN_CUDA_PLAN_CLASSES:
        raise ValueError(f"not a Windows CUDA usnm_qwen plan class built here: {plan_class}")
    return _build_windows(archive, artifact, source_commit, out, plan_class, lock_path, cuda_runtime=cuda_runtime)


def _build_windows(archive, artifact, source_commit, out, plan_class, lock_path, amd_runtime=None,
                   amd_patch=AMD_PATCH, cuda_runtime=None):
    cuda = cuda_runtime is not None
    asset_key = WIN_CUDA_ASSET if cuda else WIN_ASSET
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("--source-commit must be the 40-hex commit the binary was built from")
    amd = plan_class == AMD_PLAN_CLASS
    if (amd_runtime is not None) != amd:
        raise ValueError("--amd-runtime (the amd-vulkan-runtime artifact) is required for amd_vulkan_8b, and only for it")
    artifact = Path(artifact)
    if (artifact / "GIT_COMMIT").read_text().strip() != source_commit:
        raise ValueError("the artifact's GIT_COMMIT is not --source-commit")
    sums = read_sums(artifact / "SHA256SUMS")
    crt = sorted(p.name for p in artifact.iterdir() if WIN_CRT.fullmatch(p.name))
    for name in [WIN_BINARY, *crt, "llama.lock", "weights.lock", *([WIN_AMD_HELPER] if amd else [])]:
        if not (artifact / name).is_file() or sums.get(name) != sha256(artifact / name):
            raise ValueError(f"{name} does not match the artifact's SHA256SUMS")
    lock_path = artifact / "llama.lock" if lock_path is None else Path(lock_path)
    lock = json.loads(lock_path.read_text())
    asset = lock["assets"][asset_key]
    if lock["tag"] not in LLAMA_SOURCE or asset["file"] != f"llama-{lock['tag']}-bin-{asset_key}.zip":
        raise ValueError("llama.lock pins a runtime this script has not reviewed")
    if Path(archive).name != asset["file"] or sha256(archive) != asset["sha256"]:
        raise ValueError(f"{archive} is not the llama.lock-pinned {asset['file']}")
    if cuda:
        # Unlike the Linux one, upstream's Windows CUDA runtime archive has no tag in its name.
        cuda_asset = lock["assets"][WIN_CUDA_RUNTIME_ASSET]
        if cuda_asset["file"] != f"cudart-llama-bin-{WIN_CUDA_ASSET}.zip":
            raise ValueError("llama.lock pins a CUDA runtime this script has not reviewed")
        if Path(cuda_runtime).name != cuda_asset["file"] or sha256(cuda_runtime) != cuda_asset["sha256"]:
            raise ValueError(f"{cuda_runtime} is not the llama.lock-pinned {cuda_asset['file']}")
    llama = LLAMA_SOURCE[lock["tag"]]
    runtime_commit, *patched = amd_runtime_files(amd_runtime, llama, amd_patch) if amd else (None,)
    out = Path(out)
    out.mkdir()
    extra = out / "extra"
    extra.mkdir()
    extract_dlls(archive, extra, WIN_RUNTIME.fullmatch)
    if cuda:
        extract_dlls(cuda_runtime, extra, WIN_CUDA_RUNTIME.__contains__)
    for name in crt:
        shutil.copyfile(artifact / name, extra / name)
    if amd:
        if not (extra / AMD_DLL).is_file():
            raise ValueError(f"bundle lacks {AMD_DLL}")
        # Only ggml-vulkan.dll is replaced; the rest of the pinned runtime stays as released.
        for path in [*patched, artifact / WIN_AMD_HELPER]:
            shutil.copyfile(path, extra / path.name)
    shutil.copyfile(lock_path, extra / "llama.lock")
    shutil.copyfile(artifact / "weights.lock", extra / "weights.lock")
    shutil.copyfile(artifact / WIN_BINARY, out / WIN_BINARY)
    names = sorted(p.name for p in extra.iterdir())
    missing = sorted((WIN_CUDA_REQUIRED if cuda else WIN_REQUIRED) - set(names))
    if missing:
        raise ValueError("bundle lacks " + ", ".join(missing))
    bound = json.loads(DISK_POLICY.read_text())["native_bundle_bound_bytes"]
    if sum(p.stat().st_size for p in [out / WIN_BINARY, *extra.iterdir()]) > bound:
        raise ValueError("bundle exceeds the reviewed native Qwen disk envelope")
    own = set(crt) | ({WIN_AMD_HELPER} if amd else set())
    release = {
        "release": {"app": "usnm_qwen", "kind": "native", "platform": WIN_PLATFORM, "plan_class": plan_class},
        "worker": {
            "sha256": sha256(out / WIN_BINARY),
            "source_commit": source_commit,
            # The locks, the Microsoft runtime and AMD's helper come with the app's own commit; AMD's
            # patched DLL and receipt with the commit whose builder made them; the rest is llama.cpp's.
            "extra_files": {name: {"sha256": sha256(extra / name),
                                   "source_commit": runtime_commit if amd and name in (AMD_DLL, AMD_RECEIPT)
                                   else source_commit if name.endswith(".lock") or name in own else llama}
                            for name in names},
        },
        "runtime": {"repository": lock["repository"], "tag": lock["tag"], "file": asset["file"],
                    "sha256": asset["sha256"], "source_commit": llama},
    }
    if cuda:
        release["cuda_runtime"] = {"repository": lock["repository"], "tag": lock["tag"],
                                   "file": cuda_asset["file"], "sha256": cuda_asset["sha256"]}
    (out / "release.json").write_text(json.dumps(release, indent=2, sort_keys=True) + "\n")
    write_sums(out, [WIN_BINARY, "release.json", *(f"extra/{name}" for name in names)])
    return release


def build_macos(archive, artifact, source_commit, out, plan_class, lock_path=None):
    """The arm64-apple-darwin bundle from the pinned tarball and the macOS native CI artifact.

    The locks are the artifact's, the ones its usnm_qwen was built against and checks at run time,
    each verified against the artifact's SHA256SUMS; `lock_path` overrides llama.lock (tests)."""
    if plan_class not in MAC_PLAN_CLASSES:
        raise ValueError(f"not an Apple GPU usnm_qwen plan class: {plan_class}")
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("--source-commit must be the 40-hex commit the binary was built from")
    artifact = Path(artifact)
    if (artifact / "GIT_COMMIT").read_text().strip() != source_commit:
        raise ValueError("the artifact's GIT_COMMIT is not --source-commit")
    sums = read_sums(artifact / "SHA256SUMS")
    for name in (MAC_BINARY, "llama.lock", "weights.lock"):
        if not (artifact / name).is_file() or sums.get(name) != sha256(artifact / name):
            raise ValueError(f"{name} is missing from the artifact or does not match its SHA256SUMS")
    lock_path = artifact / "llama.lock" if lock_path is None else Path(lock_path)
    lock = json.loads(lock_path.read_text())
    asset = lock["assets"][MAC_ASSET]
    if lock["tag"] not in LLAMA_SOURCE or asset["file"] != f"llama-{lock['tag']}-bin-{MAC_ASSET}.tar.gz":
        raise ValueError("llama.lock pins a runtime this script has not reviewed")
    if Path(archive).name != asset["file"] or sha256(archive) != asset["sha256"]:
        raise ValueError(f"{archive} is not the llama.lock-pinned {asset['file']}")
    out = Path(out)
    out.mkdir()
    extra = out / "extra"
    extra.mkdir()
    with tarfile.open(archive, "r:gz") as packed:
        members = runtime_members(packed, f"llama-{lock['tag']}/",
                                  lambda name: name if name in MAC_RUNTIME else None, MAC_RUNTIME)
        for logical, member in sorted(members.items()):
            with packed.extractfile(member) as source, open(extra / logical, "wb") as target:
                shutil.copyfileobj(source, target)
            (extra / logical).chmod(0o755 if logical == "llama-server" else 0o644)
    shutil.copyfile(lock_path, extra / "llama.lock")
    shutil.copyfile(artifact / "weights.lock", extra / "weights.lock")
    shutil.copyfile(artifact / MAC_BINARY, out / MAC_BINARY)
    (out / MAC_BINARY).chmod(0o755)
    names = sorted(p.name for p in extra.iterdir())
    if set(names) != MAC_REQUIRED:
        raise ValueError("bundle files differ from the reviewed Apple runtime")
    bound = json.loads(DISK_POLICY.read_text())["native_bundle_bound_bytes"]
    if sum(p.stat().st_size for p in [out / MAC_BINARY, *extra.iterdir()]) > bound:
        raise ValueError("bundle exceeds the reviewed native Qwen disk envelope")
    llama = LLAMA_SOURCE[lock["tag"]]
    release = {
        "release": {"app": "usnm_qwen", "kind": "native", "platform": MAC_PLATFORM, "plan_class": plan_class},
        "worker": {
            "sha256": sha256(out / MAC_BINARY),
            "source_commit": source_commit,
            "extra_files": {name: {"sha256": sha256(extra / name),
                                   "source_commit": source_commit if name.endswith(".lock") else llama}
                            for name in names},
        },
        "runtime": {"repository": lock["repository"], "tag": lock["tag"], "file": asset["file"],
                    "sha256": asset["sha256"], "source_commit": llama},
    }
    (out / "release.json").write_text(json.dumps(release, indent=2, sort_keys=True) + "\n")
    write_sums(out, [MAC_BINARY, "release.json", *(f"extra/{name}" for name in names)])
    return release


def layout(release):
    """(binary name, required extras) of a release.json's platform and plan class."""
    amd = release["release"].get("plan_class") == AMD_PLAN_CLASS
    # The plan class decides the layout; CUDA runtime metadata must agree with it, so a
    # Vulkan bundle labelled CUDA (or the reverse) fails instead of passing the other's check.
    cuda = release["release"].get("plan_class") in {
        PLATFORM: CUDA_PLAN_CLASSES, WIN_PLATFORM: WIN_CUDA_PLAN_CLASSES}.get(release["release"]["platform"], ())
    if cuda != ("cuda_runtime" in release):
        raise ValueError("release.json's plan class and CUDA runtime do not agree")
    if release["release"].get("plan_class") in CPU_PLAN_CLASSES:
        if release["release"]["platform"] not in CPU_LAYOUTS:
            raise ValueError("release.json names a platform with no CPU bundle")
        return CPU_LAYOUTS[release["release"]["platform"]][2:]
    if release["release"]["platform"] == WIN_PLATFORM:
        if cuda:
            return WIN_BINARY, WIN_CUDA_REQUIRED
        return WIN_BINARY, WIN_REQUIRED | ({WIN_AMD_HELPER, AMD_RECEIPT} if amd else set())
    if release["release"]["platform"] == MAC_PLATFORM:
        return MAC_BINARY, MAC_REQUIRED
    if cuda:
        return BINARY, CUDA_REQUIRED
    return BINARY, REQUIRED | ({AMD_HELPER} if amd else set())


def amd_own(extra_files):
    """AMD's files built from this repository rather than taken from the pinned archive."""
    own = {AMD_HELPER, WIN_AMD_HELPER, AMD_RECEIPT} & set(extra_files)
    # The DLL counts as AMD's own only where it is listed, so a manifest missing it fails the comparison.
    return own | ({AMD_DLL} if AMD_RECEIPT in extra_files and AMD_DLL in extra_files else set())


def runtime_hashes(extra_files):
    skip = amd_own(extra_files)
    return {name: entry["sha256"] for name, entry in extra_files.items()
            if not name.endswith(".lock") and name not in skip}


def verify(bundle, same_runtime_as=None):
    bundle = Path(bundle).resolve()
    listed = {}
    for line in (bundle / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split("  ", 1)
        listed[name] = digest
    present = {p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file()} - {"SHA256SUMS"}
    if set(listed) != present:
        raise ValueError("SHA256SUMS does not list exactly the bundle's files")
    for name, digest in listed.items():
        if (bundle / name).is_symlink() or sha256(bundle / name) != digest:
            raise ValueError(f"{name} does not match SHA256SUMS")
    release = json.loads((bundle / "release.json").read_text())
    worker = release["worker"]
    extras = worker["extra_files"]
    binary, required = layout(release)
    if (listed.get(binary) != worker["sha256"] or set(extras) != {n[len("extra/"):] for n in listed if n.startswith("extra/")}
            or any(listed["extra/" + n] != e["sha256"] for n, e in extras.items()) or not required <= set(extras)):
        raise ValueError("release.json does not match the bundle")
    if AMD_RECEIPT in extras:
        receipt = json.loads((bundle / "extra" / AMD_RECEIPT).read_text(encoding="utf-8-sig"))
        if receipt.get("runtime_sha256") != extras.get(AMD_DLL, {}).get("sha256"):
            raise ValueError(f"{AMD_DLL} is not the one {AMD_RECEIPT} records")
    if same_runtime_as is not None:
        reviewed = json.loads(Path(same_runtime_as).read_text())["worker"]["extra_files"]
        if amd_own(reviewed) != amd_own(extras) or runtime_hashes(reviewed) != runtime_hashes(extras):
            raise ValueError(f"the runtime differs from {same_runtime_as}")
    return bundle, release


def release_args(bundle):
    bundle, release = verify(bundle)
    lines = ["--binary", str(bundle / layout(release)[0]), "--binary-sha256", release["worker"]["sha256"]]
    for name in sorted(release["worker"]["extra_files"]):
        lines += ["--extra-file", f"{name}={bundle / 'extra' / name}"]
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("build")
    make.add_argument("--archive", type=Path, required=True)
    make.add_argument("--binary", type=Path, required=True)
    make.add_argument("--source-commit", required=True)
    make.add_argument("--plan-class", required=True, choices=PLAN_CLASSES)
    make.add_argument("--out", type=Path, required=True)
    make.add_argument("--libgomp-deb", type=Path, required=True,
                      help="the libgomp.lock-pinned libgomp1 package (boinc/apps/qwen/libgomp.lock url)")
    make.add_argument("--artifact", type=Path,
                      help="amd_vulkan_8b only: the unpacked boinc-native-x86_64-pc-linux-gnu CI artifact of "
                           "--source-commit, whose usnm_qwen --binary must be and whose usnm-amd-device-map is bundled")
    cud = commands.add_parser("build-cuda")
    cud.add_argument("--archive", type=Path, required=True, help="the llama.lock-pinned ubuntu-cuda-12.8-x64 tarball")
    cud.add_argument("--cuda-runtime", type=Path, required=True,
                     help="the llama.lock-pinned ubuntu-cuda-12.8-runtime-x64 (cudart) tarball")
    cud.add_argument("--binary", type=Path, required=True)
    cud.add_argument("--source-commit", required=True)
    cud.add_argument("--plan-class", required=True, choices=CUDA_PLAN_CLASSES)
    cud.add_argument("--out", type=Path, required=True)
    cud.add_argument("--libgomp-deb", type=Path, required=True,
                     help="the libgomp.lock-pinned libgomp1 package (boinc/apps/qwen/libgomp.lock url)")
    win = commands.add_parser("build-windows")
    win.add_argument("--archive", type=Path, required=True, help="the llama.lock-pinned win-vulkan-x64 zip")
    win.add_argument("--artifact", type=Path, required=True,
                     help="the unpacked boinc-native-windows_x86_64 CI artifact of --source-commit")
    win.add_argument("--source-commit", required=True)
    win.add_argument("--plan-class", required=True, choices=WIN_PLAN_CLASSES)
    win.add_argument("--out", type=Path, required=True)
    win.add_argument("--amd-runtime", type=Path,
                     help="amd_vulkan_8b only: the unpacked amd-vulkan-runtime-windows_x86_64 artifact")
    wcu = commands.add_parser("build-windows-cuda")
    wcu.add_argument("--archive", type=Path, required=True, help="the llama.lock-pinned win-cuda-12.4-x64 zip")
    wcu.add_argument("--cuda-runtime", type=Path, required=True,
                     help="the llama.lock-pinned win-cuda-12.4-runtime-x64 (cudart) zip")
    wcu.add_argument("--artifact", type=Path, required=True,
                     help="the unpacked boinc-native-windows_x86_64 CI artifact of --source-commit")
    wcu.add_argument("--source-commit", required=True)
    wcu.add_argument("--plan-class", required=True, choices=WIN_CUDA_PLAN_CLASSES)
    wcu.add_argument("--out", type=Path, required=True)
    mac = commands.add_parser("build-macos")
    mac.add_argument("--archive", type=Path, required=True, help="the llama.lock-pinned macos-arm64 tarball")
    mac.add_argument("--artifact", type=Path, required=True,
                     help="the unpacked boinc-native-arm64-apple-darwin CI artifact of --source-commit")
    mac.add_argument("--source-commit", required=True)
    mac.add_argument("--plan-class", required=True, choices=MAC_PLAN_CLASSES)
    mac.add_argument("--out", type=Path, required=True)
    cpu = commands.add_parser("build-cpu")
    cpu.add_argument("--platform", required=True, choices=sorted(CPU_LAYOUTS))
    cpu.add_argument("--archive", type=Path, required=True,
                     help="the llama.lock-pinned archive: " + ", ".join(f"{v[0]} for {k}" for k, v in CPU_LAYOUTS.items()))
    cpu.add_argument("--artifact", type=Path, required=True,
                     help="the unpacked boinc-native-<platform> CI artifact of --source-commit")
    cpu.add_argument("--source-commit", required=True)
    cpu.add_argument("--plan-class", required=True, choices=CPU_PLAN_CLASSES)
    cpu.add_argument("--out", type=Path, required=True)
    cpu.add_argument("--libgomp-deb", type=Path,
                     help=f"{PLATFORM} only: the libgomp.lock-pinned libgomp1 package")
    check = commands.add_parser("verify")
    check.add_argument("--bundle", type=Path, required=True)
    check.add_argument("--same-runtime-as", type=Path)
    args_ = commands.add_parser("args")
    args_.add_argument("--bundle", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            release = build(args.archive, args.binary, args.source_commit, args.out, args.plan_class,
                            args.libgomp_deb, artifact=args.artifact)
            print(f"{release['worker']['sha256']}  {args.out / BINARY}")
            print(f"{len(release['worker']['extra_files'])} extra files; see {args.out / 'SHA256SUMS'}")
        elif args.command == "build-cuda":
            release = build_cuda(args.archive, args.cuda_runtime, args.binary, args.source_commit, args.out,
                                 args.plan_class, args.libgomp_deb)
            print(f"{release['worker']['sha256']}  {args.out / BINARY}")
            print(f"{len(release['worker']['extra_files'])} extra files; see {args.out / 'SHA256SUMS'}")
        elif args.command == "build-windows":
            release = build_windows(args.archive, args.artifact, args.source_commit, args.out, args.plan_class,
                                    amd_runtime=args.amd_runtime)
            print(f"{release['worker']['sha256']}  {args.out / WIN_BINARY}")
            print(f"{len(release['worker']['extra_files'])} extra files; see {args.out / 'SHA256SUMS'}")
        elif args.command == "build-windows-cuda":
            release = build_windows_cuda(args.archive, args.cuda_runtime, args.artifact, args.source_commit,
                                         args.out, args.plan_class)
            print(f"{release['worker']['sha256']}  {args.out / WIN_BINARY}")
            print(f"{len(release['worker']['extra_files'])} extra files; see {args.out / 'SHA256SUMS'}")
        elif args.command == "build-macos":
            release = build_macos(args.archive, args.artifact, args.source_commit, args.out, args.plan_class)
            print(f"{release['worker']['sha256']}  {args.out / MAC_BINARY}")
            print(f"{len(release['worker']['extra_files'])} extra files; see {args.out / 'SHA256SUMS'}")
        elif args.command == "build-cpu":
            release = build_cpu(args.archive, args.artifact, args.source_commit, args.out, args.plan_class,
                                args.platform, args.libgomp_deb)
            print(f"{release['worker']['sha256']}  {args.out / CPU_LAYOUTS[args.platform][2]}")
            print(f"{len(release['worker']['extra_files'])} extra files; see {args.out / 'SHA256SUMS'}")
        elif args.command == "verify":
            verify(args.bundle, args.same_runtime_as)
            print(f"{args.bundle}: verified" + (f"; runtime identical to {args.same_runtime_as}"
                                                if args.same_runtime_as else ""))
        else:
            print("\n".join(release_args(args.bundle)))
    except (OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
