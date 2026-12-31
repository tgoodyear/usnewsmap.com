#!/usr/bin/env python3
"""Single-script macOS volunteer onboarding and preflight for USNewsMap BOINC.

Supports native Apple Silicon (`arm64-apple-darwin`: `usnm_quality` CPU +
`usnm_qwen` `apple_gpu_8b` Metal GPU) and Intel Mac (`x86_64-apple-darwin`:
`usnm_quality` CPU) without requiring Docker or Podman.

On a Mac with Podman it also limits how many container tasks run at once, by
the memory of the Linux VM that BOINC runs them in (#2732).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

# The master URL, the same one every other client helper and the volunteer
# guide use. The project's web pages live under /usnmocr/, but a client
# attaches to the root.
DEFAULT_PROJECT_URL = "https://boinc.usnewsmap.com/"
DEFAULT_DATA_DIR = Path("/Library/Application Support/BOINC Data")
APP_RESOURCES = Path("/Applications/BOINCManager.app/Contents/Resources")

MAC_PREFS = {
    "run_on_batteries": "0",
    "run_if_user_active": "1",
    "run_gpu_if_user_active": "1",
    "idle_time_to_run": "3",
    "leave_apps_in_memory": "1",
    "max_ncpus_pct": "75",
    "cpu_usage_limit": "100",
    "ram_max_used_busy_pct": "75",
    "ram_max_used_idle_pct": "85",
    "work_buf_min_days": "0.1",
    "work_buf_additional_days": "0.25",
}

MIN_RAM_QWEN_BYTES = 6 * (1024 ** 3)
# The apple_gpu_8b workunits advertise 18 GiB (boinc/apps/usnm_qwen_8b_in);
# a Mac with less is refused that work by the scheduler, so don't call it
# eligible here.
MIN_FREE_DISK_QWEN_BYTES = 18 * (1024 ** 3)
MIN_FREE_DISK_QUALITY_BYTES = 2 * (1024 ** 3)


# The container apps. Each task may use 1.5 GiB (boinc/apps/job.toml), and about
# 1 GiB of the VM is overhead: the rule in docs/boinc/volunteer/README.md. BOINC
# has no limit for a group of apps, so the VM's tasks are divided between them:
# one for usnm_gold, which has little work, and the rest for usnm_ocr.
GIB = 1024 ** 3
GOLD_APP = "usnm_gold"
OCR_APP = "usnm_ocr"
# Where the BOINC client looks after the PATH (client/hostinfo_unix.cpp).
PODMAN_PATHS = (
    Path("/opt/podman/bin/podman"),
    Path("/opt/homebrew/bin/podman"),
    Path("/usr/local/bin/podman"),
)
RAISE_MEMORY_DOC = "docs/boinc/volunteer/README.md#raise-the-vms-memory"
BACKUP_NAME = "app_config.xml.usnm-backup"


class MacSetupError(RuntimeError):
    pass


def merge_prefs_xml(path: Path, edits: dict[str, str]) -> str:
    if path.exists():
        root = ET.parse(path).getroot()
        if root.tag != "global_preferences":
            raise MacSetupError(f"Unexpected XML root '{root.tag}' in {path}")
    else:
        root = ET.Element("global_preferences")
    for key, value in edits.items():
        existing = root.findall(key)
        if len(existing) > 1:
            raise MacSetupError(f"Duplicate <{key}> elements in {path}")
        elem = existing[0] if existing else ET.SubElement(root, key)
        elem.text = value
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode") + "\n"


def detect_host_resources(data_dir: Path) -> dict[str, object]:
    arch = platform.machine()
    ram_bytes = 0
    try:
        out = subprocess.run(
            ["sysctl", "-n", "hw.memsize"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        ).stdout.strip()
        ram_bytes = int(out)
    except Exception:
        ram_bytes = 0

    check_dir = data_dir if data_dir.exists() else Path("/")
    free_disk_bytes = shutil.disk_usage(check_dir).free

    boinc_platform = (
        "arm64-apple-darwin" if arch == "arm64" else "x86_64-apple-darwin"
    )
    eligible_apps = ["usnm_quality (native CPU)"]
    if (
        arch == "arm64"
        and ram_bytes >= MIN_RAM_QWEN_BYTES
        and free_disk_bytes >= MIN_FREE_DISK_QWEN_BYTES
    ):
        eligible_apps.append("usnm_qwen (native apple_gpu_8b Metal GPU)")

    return {
        "arch": arch,
        "boinc_platform": boinc_platform,
        "ram_bytes": ram_bytes,
        "ram_gib": round(ram_bytes / (1024 ** 3), 2),
        "free_disk_bytes": free_disk_bytes,
        "free_disk_gib": round(free_disk_bytes / (1024 ** 3), 2),
        "eligible_apps": eligible_apps,
    }


def find_boinccmd(custom_boinccmd: Path | None = None) -> Path:
    if custom_boinccmd is not None:
        if custom_boinccmd.is_file():
            return custom_boinccmd
        raise MacSetupError(f"Specified --boinccmd not found: {custom_boinccmd}")
    bundled = APP_RESOURCES / "boinccmd"
    if bundled.is_file():
        return bundled
    which = shutil.which("boinccmd")
    if which:
        return Path(which)
    raise MacSetupError(
        "BOINC CLI (boinccmd) not found. Install BOINC Manager from "
        "https://boinc.berkeley.edu/download.php or `brew install --cask boinc`."
    )


def read_gui_rpc_password(data_dir: Path) -> str | None:
    pw_file = data_dir / "gui_rpc_auth.cfg"
    if not pw_file.is_file():
        return None
    return pw_file.read_text(encoding="utf-8", errors="replace").strip() or None


def is_project_attached(data_dir: Path, project_url: str) -> bool:
    state = data_dir / "client_state.xml"
    if not state.is_file():
        return False
    norm = project_url.rstrip("/")
    try:
        root = ET.parse(state).getroot()
        for proj in root.findall("project"):
            master = (proj.findtext("master_url") or "").strip().rstrip("/")
            if master == norm:
                return True
    except Exception:
        return False
    return False


def run_boinccmd(
    boinccmd: Path, data_dir: Path, args: list[str]
) -> subprocess.CompletedProcess[str]:
    cmd = [str(boinccmd)]
    passwd = read_gui_rpc_password(data_dir)
    if passwd:
        cmd.extend(["--passwd", passwd])
    cmd.extend(args)
    res = subprocess.run(
        cmd,
        cwd=str(data_dir) if data_dir.is_dir() else None,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise MacSetupError(f"boinccmd {' '.join(args[:2])} failed: {detail}")
    return res


def tasks_that_fit(vm_bytes: int) -> int:
    """(VM GiB - 1) / 1.5, rounded down."""
    return max(0, (vm_bytes - GIB) * 2 // (3 * GIB))


def app_limits(tasks: int) -> dict[str, int]:
    """Limits that add up to `tasks`. The least is one each: BOINC reads 0 as no limit."""
    return {OCR_APP: max(1, tasks - 1), GOLD_APP: 1}


def find_podman() -> Path | None:
    which = shutil.which("podman")
    if which:
        return Path(which)
    return next((path for path in PODMAN_PATHS if path.is_file()), None)


def parse_machine_list(out: str) -> list[dict[str, object]] | None:
    """Podman's `machine list` JSON, after anything the login shell printed. None: unreadable."""
    decoder = json.JSONDecoder()
    for start in (m.start() for m in re.finditer(r"\[", out)):
        try:
            machines, end = decoder.raw_decode(out, start)
        except ValueError:
            continue
        if not out[end:].strip() and all(
            isinstance(m, dict) and "Memory" in m for m in machines
        ):
            return machines
    return None


def read_boinc_vm(data_dir: Path) -> dict[str, object]:
    """The memory of the Podman VM that BOINC owns, or why there is none to read."""
    podman = find_podman()
    if podman is None:
        return {
            "status": "no-podman",
            "message": "Podman is not installed, so this Mac runs only the native apps "
            "and needs no container task limit.",
        }
    helper = data_dir / "Run_Podman"
    if not helper.is_file():
        return {
            "status": "no-run-podman",
            "message": f"{helper} not found. The container apps need BOINC 8.2.11 or later.",
        }
    unreadable = {
        "status": "unreadable",
        "message": "Could not read BOINC's Podman VM. No task limit was worked out.",
    }
    try:
        # Run_Podman gives its arguments to a second shell and always exits with 0.
        out = subprocess.run(
            [str(helper), shlex.quote(str(podman)), "machine", "list", "--format", "json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
        ).stdout
        machines = parse_machine_list(out)
        if machines is None:
            return unreadable
        if not machines:
            return {
                "status": "no-vm",
                "message": "BOINC has no Podman VM yet, so there is no memory to size the "
                "task limit by. Open BOINC Manager with Podman installed, which creates "
                "the VM, or create it as docs/boinc/volunteer/README.md describes. Then "
                "run this script again.",
            }
        # Podman uses the default machine when no name is given, as BOINC does.
        vm = min(machines, key=lambda m: (not m.get("Default"), not m.get("Running")))
        memory = int(str(vm["Memory"]))
    except (OSError, subprocess.SubprocessError, ValueError):
        return unreadable
    tasks = tasks_that_fit(memory)
    report: dict[str, object] = {
        "status": "ok",
        "vm_name": vm.get("Name"),
        "vm_memory_gib": round(memory / GIB, 2),
        "tasks_that_fit": tasks,
    }
    if tasks < 2:
        report["warning"] = (
            f"BOINC's Podman VM has {report['vm_memory_gib']} GiB, too little for one task of "
            f"each container app at once. BOINC can't limit an app to less than one task, so "
            f"tasks can still be killed for memory. Give the VM at least 4 GiB: "
            f"{RAISE_MEMORY_DOC}"
        )
    return report


def app_config_path(data_dir: Path, project_url: str) -> Path:
    """The project's directory is named as the client names it (escape_project_url)."""
    name = re.sub(r"[^A-Za-z0-9.\-_]", "_", project_url.split("://", 1)[-1]).rstrip("_")
    return data_dir / "projects" / name / "app_config.xml"


def merge_app_limits(
    path: Path, limits: dict[str, int], raise_limits: bool = False
) -> tuple[str | None, dict[str, object]]:
    """Set each app's max_concurrent and keep everything else in the file.

    A lower limit that is already there stays, unless `raise_limits`. Returns the new text (None
    when nothing changes) and a report.
    """
    try:
        # Opened rather than tested with exists(), so that a folder we may not read is an error.
        with path.open("rb") as file:
            parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
            root = ET.parse(file, parser).getroot()
    except FileNotFoundError:
        root = ET.Element("app_config")
    except ET.ParseError as exc:
        raise MacSetupError(f"{path} is not valid XML ({exc}). Correct it and try again.")
    if root.tag != "app_config":
        raise MacSetupError(f"Unexpected XML root '{root.tag}' in {path}")

    changed = False
    apps: dict[str, object] = {}
    for name, limit in limits.items():
        entries = [a for a in root.findall("app") if (a.findtext("name") or "").strip() == name]
        # The client applies the entries in order, so the last one counts.
        try:
            current = int(entries[-1].findall("max_concurrent")[-1].text or "")
        except (IndexError, ValueError):
            current = 0
        if current == limit or (0 < current < limit and not raise_limits):
            apps[name] = {"max_concurrent": current, "change": "none"}
            continue
        if not entries:
            entry = ET.SubElement(root, "app")
            ET.SubElement(entry, "name").text = name
            entries = [entry]
        for entry in entries:
            for elem in entry.findall("max_concurrent") or [ET.SubElement(entry, "max_concurrent")]:
                elem.text = str(limit)
        apps[name] = {
            "max_concurrent": limit,
            "change": f"was {current}" if current > 0 else "was unlimited",
        }
        changed = True

    report: dict[str, object] = {"apps": apps}
    kept = [n for n, limit in limits.items() if apps[n]["max_concurrent"] < limit]
    if kept:
        report["note"] = (
            f"Kept a lower limit for {', '.join(kept)}. The VM has room for more: add "
            "--raise-task-limits to raise it."
        )
    project_limit = (root.findtext("project_max_concurrent") or "").strip()
    if project_limit:
        report["project_max_concurrent"] = f"{project_limit} (not changed)"
    if not changed:
        return None, report
    ET.indent(root, space="  ")
    # The client knows <tag/> but not <tag />.
    return ET.tostring(root, encoding="unicode").replace(" />", "/>") + "\n", report


def require_writable(path: Path) -> None:
    """Fail before anything is changed when the limits can't be written, or when a new file could not
    be given to BOINC (see give_to_boinc)."""
    folder = path.parent
    while not folder.exists():
        folder = folder.parent
    if not os.access(folder, os.W_OK):
        raise PermissionError(f"not writable: {folder}")
    for file in (path, path.with_name(BACKUP_NAME)):
        if file.exists() and not os.access(file, os.W_OK):
            raise PermissionError(f"not writable: {file}")
    creates = not path.exists() or not path.with_name(BACKUP_NAME).exists()
    if creates and os.geteuid() not in (0, folder.stat().st_uid):
        raise PermissionError(f"only root can make a file for the owner of {folder}")


def give_to_boinc(path: Path) -> None:
    """Give a new file the owner and group of its project directory.

    BOINC on a Mac checks them at start, and refuses to run when a file in a project directory
    belongs to anyone but its own users, such as root under sudo.
    """
    folder, file = path.parent.stat(), path.stat()
    if (file.st_uid, file.st_gid) != (folder.st_uid, folder.st_gid):
        os.chown(path, folder.st_uid, folder.st_gid)


def write_app_config(path: Path, text: str) -> list[str]:
    """Write in place, so an existing file keeps its owner and mode. The previous version is kept
    beside it."""
    actions = []
    if path.exists():
        backup = path.with_name(BACKUP_NAME)
        new_backup = not backup.exists()
        backup.write_bytes(path.read_bytes())
        if new_backup:
            give_to_boinc(backup)
        actions.append(f"saved the previous version as {backup}")
        path.write_text(text, encoding="utf-8")
    else:
        path.write_text(text, encoding="utf-8")
        # The client runs as another user and must be able to read it.
        path.chmod(0o644)
        give_to_boinc(path)
    actions.append(f"wrote {path}")
    return actions


def setup_mac(
    *,
    data_dir: Path = DEFAULT_DATA_DIR,
    project_url: str = DEFAULT_PROJECT_URL,
    account_key: str | None = None,
    boinccmd_path: Path | None = None,
    apply: bool = False,
    raise_task_limits: bool = False,
) -> dict[str, object]:
    info = detect_host_resources(data_dir)
    if info["free_disk_bytes"] < MIN_FREE_DISK_QUALITY_BYTES:
        raise MacSetupError(
            f"At least 2 GiB free disk space is required (found {info['free_disk_gib']} GiB)."
        )
    boinccmd = find_boinccmd(boinccmd_path)
    if not data_dir.is_dir():
        raise MacSetupError(
            f"BOINC Data directory not found at '{data_dir}'. Launch BOINC Manager once first."
        )

    prefs_path = data_dir / "global_prefs_override.xml"
    prefs_xml = merge_prefs_xml(prefs_path, MAC_PREFS)
    attached = is_project_attached(data_dir, project_url)

    task_limits = read_boinc_vm(data_dir)
    limits_path = app_config_path(data_dir, project_url)
    limits: dict[str, int] | None = None
    limits_xml: str | None = None
    if task_limits["status"] == "ok":
        limits = app_limits(task_limits["tasks_that_fit"])
        try:
            limits_xml, merged = merge_app_limits(limits_path, limits, raise_task_limits)
            task_limits.update(merged)
            if apply and (attached or account_key):
                require_writable(limits_path)
        except PermissionError as exc:
            if apply:
                raise MacSetupError(
                    f"No permission for {limits_path}. Nothing was changed. "
                    "Run the same command with sudo."
                ) from exc
            task_limits["note"] = (
                f"No permission to read {limits_path}. Run the same command with sudo to see "
                "its limits."
            )

    actions: list[str] = []
    if apply:
        prefs_path.write_text(prefs_xml, encoding="utf-8")
        actions.append(f"wrote {prefs_path}")
        run_boinccmd(boinccmd, data_dir, ["--read_global_prefs_override"])
        actions.append("reloaded global_prefs_override.xml")
        if attached:
            if limits_xml is not None:
                actions += write_app_config(limits_path, limits_xml)
            if limits is not None:
                # Also when the file was right already: an earlier run may have written it and
                # then failed to reload it.
                run_boinccmd(boinccmd, data_dir, ["--read_cc_config"])
                actions.append("reloaded app_config.xml")
            run_boinccmd(boinccmd, data_dir, ["--project", project_url, "update"])
            actions.append(f"updated attached project {project_url}")
        elif account_key:
            run_boinccmd(
                boinccmd,
                data_dir,
                ["--project_attach", project_url, account_key.strip()],
            )
            actions.append(f"attached project {project_url}")
            attached = True
            if limits is not None:
                # Attaching makes the project's directory anew, so the limits come after it.
                try:
                    limits_xml, merged = merge_app_limits(limits_path, limits, raise_task_limits)
                    task_limits.update(merged)
                    if limits_xml is not None:
                        actions += write_app_config(limits_path, limits_xml)
                except OSError as exc:
                    raise MacSetupError(
                        f"The project is attached, but the task limits were not written ({exc}). "
                        "Run the same command again with sudo."
                    ) from exc
                run_boinccmd(boinccmd, data_dir, ["--read_cc_config"])
                actions.append("reloaded app_config.xml")
        elif limits is not None:
            task_limits["note"] = (
                "The limits were not written, because the project is not attached. Attach it, "
                "then run this script again."
            )
    else:
        actions.append(f"previewed {prefs_path} (pass --apply to write and reload)")
        if limits_xml is not None:
            actions.append(f"previewed {limits_path} (pass --apply to write and reload)")

    return {
        "mode": "apply" if apply else "check-only",
        "boinccmd": str(boinccmd),
        "data_dir": str(data_dir),
        "project_url": project_url,
        "project_attached": attached,
        "host": info,
        "container_task_limits": task_limits,
        "actions": actions,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check or configure a macOS BOINC volunteer host for USNewsMap."
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help="BOINC Data directory (default: '/Library/Application Support/BOINC Data')",
    )
    parser.add_argument(
        "--boinccmd",
        type=Path,
        default=None,
        help="Path to boinccmd binary",
    )
    parser.add_argument(
        "--project-url",
        default=DEFAULT_PROJECT_URL,
        help=f"Project URL (default: {DEFAULT_PROJECT_URL})",
    )
    parser.add_argument(
        "--authenticator",
        dest="account_key",
        default=None,
        help="Optional BOINC account authenticator to attach the host automatically when --apply is set",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write global_prefs_override.xml and the container task limits, reload them, and "
        "attach/update project",
    )
    parser.add_argument(
        "--raise-task-limits",
        action="store_true",
        help="Also raise container task limits that are lower than BOINC's Podman VM can hold "
        "(use it after giving the VM more memory)",
    )
    args = parser.parse_args(argv)
    try:
        report = setup_mac(
            data_dir=args.data_dir,
            project_url=args.project_url,
            account_key=args.account_key,
            boinccmd_path=args.boinccmd,
            apply=args.apply,
            raise_task_limits=args.raise_task_limits,
        )
    except MacSetupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    warning = report["container_task_limits"].get("warning")
    if warning:
        print(f"WARNING: {warning}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
