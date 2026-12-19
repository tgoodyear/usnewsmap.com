#!/usr/bin/env python3
"""Inventory, back up and transactionally refresh copied BOINC runtime code only."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat

TREES = ("bin", "cgi-bin", "py", "html/inc")
# Links of apps the image no longer carries (#2523, #2533). A project made by an older image
# still has them in bin, pointing into the image's own directory, where nothing answers now.
# Apply removes exactly these and rollback puts them back. Add a name here in the change that
# removes its file from the image, never a pattern.
RETIRED_LINKS = frozenset((
    "usnm_assess_check",
    "usnm_assess_compare",
    "usnm_iris_check",
    "usnm_qwen_train_check",
    "usnm_surya_check",
    "usnm_surya_compare",
))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(project, source, templates):
    rows = []
    for tree in TREES:
        root = project / tree
        if not root.is_dir() or root.is_symlink():
            raise ValueError(f"missing or linked runtime tree: {tree}")
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(project)
            if any(parent.is_symlink() for parent in path.parents if parent != project and project in parent.parents):
                raise ValueError(f"linked parent: {rel}")
            if path.is_dir() and not path.is_symlink():
                continue
            row = {"path": str(rel)}
            if path.is_symlink():
                # Links resolve inside each image or to the existing start script; never rewrite them.
                target = os.readlink(path)
                allowed = (tree == "bin" and
                           ((path.name in ("stop", "status") and path.resolve() == (project / "bin/start").resolve()) or
                            (path.name.startswith("usnm_") and path.resolve().is_relative_to(templates.resolve()) and path.is_file())))
                # Only a link directly in bin, with a retired name, that points into the image's
                # own directory. A file of that name or a link elsewhere is still refused.
                is_retired = (not allowed and tree == "bin" and path.parent == root and path.name in RETIRED_LINKS
                           and path.resolve().is_relative_to(templates.resolve()))
                # What a removal that failed half way left: a retired link under its stage name.
                is_stage = (tree == "bin" and path.parent == root and path.name.endswith(STAGE)
                            and path.name[:-len(STAGE)] in RETIRED_LINKS
                            and path.resolve().is_relative_to(templates.resolve()))
                if is_stage:
                    row.update(kind="retired-stage", target=target)
                elif is_retired:
                    row.update(kind="retired-link", target=target, uid=path.lstat().st_uid, gid=path.lstat().st_gid)
                elif not allowed:
                    raise ValueError(f"unrecognized runtime link: {rel}")
                else:
                    row.update(kind="symlink", target=target)
            elif path.is_file():
                row.update(kind="file", before=digest(path), mode=stat.S_IMODE(path.stat().st_mode),
                           uid=path.stat().st_uid, gid=path.stat().st_gid)
                if "__pycache__" in rel.parts or path.suffix == ".pyc" or str(rel) == "bin/boinc_path_config.py":
                    row["preserve"] = "generated project path or bytecode"
                else:
                    if tree == "bin":
                        candidates = [source / d / path.name for d in ("sched", "tools", "vda", "lib")]
                    elif tree == "cgi-bin":
                        candidates = [source / "sched" / path.name]
                    else:
                        candidates = [source / rel]
                    candidates = [p for p in candidates if p.is_file()]
                    if not candidates or len({digest(p) for p in candidates}) != 1:
                        raise ValueError(f"missing or ambiguous image source: {rel}")
                    row.update(source=str(candidates[0]), after=digest(candidates[0]))
            else:
                raise ValueError(f"unsupported runtime entry: {rel}")
            rows.append(row)
    if not rows:
        raise ValueError("empty runtime inventory")
    return rows


def replace(source, target, mode, uid=None, gid=None, expected=None, root=None):
    root = target.parent if root is None else root
    relative = target.relative_to(root)
    if ".." in relative.parts:
        raise ValueError("replacement outside project")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    stage = target.name + ".usnm-tls-stage"
    created = False
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        created = True
        with os.fdopen(descriptor, "wb") as out, source.open("rb") as src:
            shutil.copyfileobj(src, out)
            out.flush()
            if uid is not None and gid is not None:
                os.fchown(out.fileno(), uid, gid)
            os.fchmod(out.fileno(), mode)
            os.fsync(out.fileno())
        if expected is not None:
            descriptor = os.open(target.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(descriptor, "rb") as current:
                if hashlib.file_digest(current, "sha256").hexdigest() != expected:
                    raise ValueError(f"target drift before replacement: {target.name}")
        os.replace(stage, target.name, src_dir_fd=directory, dst_dir_fd=directory)
        created = False
    finally:
        if created:
            os.unlink(stage, dir_fd=directory)
        os.close(directory)


def changed(rows):
    return [row for row in rows if "after" in row and row["before"] != row["after"]]


def retired(rows):
    return [row for row in rows if row.get("kind") == "retired-link"]


def staged(rows):
    return [row for row in rows if row.get("kind") == "retired-stage"]


def remove_staged(directory, stage, target):
    """Remove what is left under a stage name if it is the link with `target`. True when the
    name is free afterwards, False when something else has it, which is left alone."""
    pinned, current = pinned_target(directory, stage)
    if pinned is None:
        return True
    os.close(pinned)
    if current != target:
        return False
    os.unlink(stage, dir_fd=directory)
    return True


def open_bin(project):
    """The project's bin directory, opened without following a link at either step."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = os.open(project, flags)
    try:
        return os.open("bin", flags, dir_fd=root)
    finally:
        os.close(root)


STAGE = ".usnm-retired-stage"


def pinned_target(directory, name):
    """Open the entry `name` of the open directory itself, never what it points at. Returns
    (descriptor, target): the target is None when the entry is no link, and the descriptor is
    None when nothing has that name. The descriptor stays on that one entry whatever takes
    its name later, so a check and a change through it are about the same thing."""
    try:
        pinned = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return None, None
    if not stat.S_ISLNK(os.fstat(pinned).st_mode):
        return pinned, None
    return pinned, os.readlink("", dir_fd=pinned)


def remove_link(directory, name, target):
    """Remove the link `name` only if it still points at `target`. The entry is first moved to
    a name of our own in one step, then checked there, so whatever another writer put at
    `name` in between is never deleted: it is moved back, or kept under the stage name."""
    stage = name + STAGE
    pinned, _ = pinned_target(directory, stage)
    if pinned is not None:
        os.close(pinned)
        raise ValueError(f"left from an earlier run, look at it first: bin/{stage}")
    try:
        os.rename(name, stage, src_dir_fd=directory, dst_dir_fd=directory)
    except FileNotFoundError:
        raise ValueError("runtime code changed after inventory") from None
    pinned, current = pinned_target(directory, stage)
    if pinned is not None:
        os.close(pinned)
    if current == target:
        os.unlink(stage, dir_fd=directory)
        return
    try:
        # A hard link never replaces: it fails if something new has the name by now.
        os.link(stage, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.unlink(stage, dir_fd=directory)
    except OSError:
        raise ValueError(f"runtime code changed after inventory, the entry is kept as bin/{stage}") from None
    raise ValueError("runtime code changed after inventory")


def restore_link(directory, row):
    """Make the removed link again and give it its owner. Returns a failure text or None.
    Making a link never replaces an entry, and the owner is set through a descriptor on the
    link itself, after the check, so a file that took the name is neither changed nor counted
    as restored."""
    name = Path(row["path"]).name
    try:
        os.symlink(row["target"], name, dir_fd=directory)
    except FileExistsError:
        pass
    pinned, current = pinned_target(directory, name)
    if pinned is None:
        return f"rollback link restore failed: {row['path']}"
    try:
        if current != row["target"]:
            return f"rollback conflict: {row['path']}"
        # Also for a link that was already there: an earlier rollback may have made it and
        # then failed to set its owner.
        found = os.fstat(pinned)
        if (found.st_uid, found.st_gid) != (row["uid"], row["gid"]):
            os.chown(f"/proc/self/fd/{pinned}", row["uid"], row["gid"])
            found = os.fstat(pinned)
            if (found.st_uid, found.st_gid) != (row["uid"], row["gid"]):
                return f"rollback link restore failed: {row['path']}"
    finally:
        os.close(pinned)
    return None


def rollback(project, backup, only=None):
    if not (backup / "manifest.json").exists():
        # Apply writes the manifest before its first change to the project, so an apply that
        # failed earlier (a refused inventory, a failed backup copy) changed nothing.
        return {"case": "project-code-rollback", "restored": 0, "restored_links": 0,
                "note": "no manifest in the backup: nothing was changed, nothing to roll back"}
    manifest = json.loads((backup / "manifest.json").read_text())
    if str(project.resolve()) != manifest["project"]:
        raise ValueError("rollback project mismatch")
    for row in manifest["files"]:
        rel = Path(row["path"])
        if rel.is_absolute() or ".." in rel.parts or str(rel) == "." or not any(str(rel).startswith(tree + "/") for tree in TREES):
            raise ValueError("invalid manifest path")
        target = project / rel
    rows = [row for row in changed(manifest["files"]) if only is None or row["path"] in only]
    links = [row for row in retired(manifest["files"]) if only is None or row["path"] in only]
    failures = []
    restore = []
    for row in rows:
        target, saved = project / row["path"], backup / "files" / row["path"]
        try:
            if target.is_symlink() or digest(target) not in (row["before"], row["after"]):
                failures.append(f"rollback conflict: {row['path']}")
                continue
            if saved.is_symlink() or digest(saved) != row["before"]:
                failures.append(f"backup hash mismatch: {row['path']}")
                continue
            restore.append(row)
        except OSError:
            failures.append(f"rollback validation read failed: {row['path']}")
    for row in reversed(restore):
        try:
            target = project / row["path"]
            if not target.is_symlink() and digest(target) == row["before"]:
                continue
            replace(backup / "files" / row["path"], target, row["mode"], row["uid"], row["gid"], row["after"], project)
        except (OSError, ValueError):
            failures.append(f"rollback replacement failed: {row['path']}")
    for row in links:
        # A removed retired link is made again as it was. Anything else now at that name is
        # left alone and reported.
        name = Path(row["path"]).name
        if Path(row["path"]).parent != Path("bin") or name not in RETIRED_LINKS:
            failures.append(f"not a retired link: {row['path']}")
            continue
        try:
            # Through the open bin directory, so a bin swapped for a link is never followed.
            directory = open_bin(project)
        except OSError:
            failures.append(f"rollback link restore failed: {row['path']}")
            continue
        try:
            failure = restore_link(directory, row)
            if failure:
                failures.append(failure)
                continue
            # A removal that failed after its first step left the link under the stage name.
            # The link is back under its own name now, so that copy goes.
            try:
                cleared = remove_staged(directory, name + STAGE, row["target"])
            except OSError:
                cleared = False
            if not cleared:
                failures.append(f"rollback incomplete, bin/{name}{STAGE} remains")
        except OSError:
            failures.append(f"rollback link restore failed: {row['path']}")
        finally:
            os.close(directory)
    if failures:
        raise ValueError("; ".join(failures))
    if any(digest(project / row["path"]) != row["before"] for row in rows):
        raise ValueError("rollback verification failed")
    return {"case": "project-code-rollback", "restored": len(rows), "restored_links": len(links)}


def apply(project, source, templates, backup):
    project, source, templates = project.resolve(), source.resolve(), templates.resolve()
    if project == Path("/") or project in backup.resolve().parents or backup.resolve() == project:
        raise ValueError("backup must be outside project")
    rows = inventory(project, source, templates)
    backup.mkdir(mode=0o700)
    for row in changed(rows):
        saved = backup / "files" / row["path"]
        saved.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(project / row["path"], saved)
        if digest(saved) != row["before"]:
            raise ValueError("backup verification failed")
    (backup / "manifest.json").write_text(json.dumps({"project": str(project), "files": rows}, indent=2) + "\n")
    completed = []
    try:
        for row in changed(rows):
            target = project / row["path"]
            if target.is_symlink() or digest(target) != row["before"] or digest(Path(row["source"])) != row["after"]:
                raise ValueError("runtime code changed after inventory")
            replace(Path(row["source"]), target, row["mode"], row["uid"], row["gid"], row["before"], project)
            completed.append(row["path"])
        if any(digest(project / row["path"]) != row["after"] for row in changed(rows)):
            raise ValueError("migration verification failed")
        if retired(rows) or staged(rows):
            # Through the open bin directory, so a bin swapped for a link is never followed.
            directory = open_bin(project)
            try:
                # First what an earlier failed removal left under a stage name. Rollback does
                # not make these again.
                for row in staged(rows):
                    if not remove_staged(directory, Path(row["path"]).name, row["target"]):
                        raise ValueError("runtime code changed after inventory")
                for row in retired(rows):
                    # Listed before the removal, so a failure here still has the link put back.
                    completed.append(row["path"])
                    try:
                        remove_link(directory, Path(row["path"]).name, row["target"])
                    except ValueError:
                        # Refused: our link was not removed, so there is none to put back.
                        completed.pop()
                        raise
            finally:
                os.close(directory)
    except Exception:
        rollback(project, backup, only=completed)
        raise
    return {"case": "project-code-refresh", "inventoried": len(rows), "replaced": len(changed(rows)),
            "removed_retired_links": [row["path"] for row in retired(rows)],
            "removed_stage_leftovers": [row["path"] for row in staged(rows)]}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("inventory", "apply", "rollback"))
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--source", type=Path, default=Path("/usr/local/boinc"))
    p.add_argument("--templates", type=Path, default=Path("/usr/local/lib/usnm-boinc"))
    p.add_argument("--backup", type=Path)
    p.add_argument("--ack-server-stopped", action="store_true")
    a = p.parse_args()
    if a.mode == "inventory":
        print(json.dumps({"case": "project-code-inventory", "files": inventory(a.project, a.source, a.templates)}))
        return
    if not a.ack_server_stopped or a.backup is None:
        p.error("mutation requires --ack-server-stopped and --backup; never change running job templates")
    result = rollback(a.project, a.backup) if a.mode == "rollback" else apply(a.project, a.source, a.templates, a.backup)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
