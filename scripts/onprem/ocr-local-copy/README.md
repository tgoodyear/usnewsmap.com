# On-prem copy of the OCR output

These files copy `curated/ocr-local/` from the lake to an on-prem dataset every day. The lake's copy is one Standard_LRS account, and this output takes real work to make again. `requests/` is left out: it's rewritten in place, and it can be made again from the `ocr-requests` container.

It runs on the search log copy's host, as that host's identity and user. It reads nothing from the storage pool except its own dataset. The BOINC server never mounts this dataset.

The dataset's real name and owner ids are in the private operations repository. `<ocr-copy-dataset>` stands for its mount point here.

## Files

| File                          | What it does                                                                                    |
| ----------------------------- | ----------------------------------------------------------------------------------------------- |
| `usnm-ocr-local-copy.service` | Runs `usnm-ingest ocr-local-copy`, with write access to the dataset only                        |
| `usnm-ocr-local-copy.timer`   | Starts the service at 03:30 UTC every day, with up to 20 minutes' delay, and after a missed run |
| `test_units.py`               | Checks the units against the command's flags. Runs in CI and locally                            |

The command is `crates/usnm-ingest/src/cli/ocr_local_copy.rs` and the logic `crates/usnm-ingest/src/ocr_local_copy.rs`.

## Setup

1. **The dataset and mount.** Create the dataset (`zstd-3`, 128K records), its daily, weekly and monthly snapshots and the bind mount. The commands are in the private operations repository.
2. **The grant.** `USNM_OCR_LOCAL_COPY` is on in `infra/env/prod.json`, so a provision creates it. `infra/modules/ocr-local-copy.bicep` allows read and list on `ocr-local/` only.
3. **The binary.** Install a reviewed `usnm-ingest` as for the search log copy.
4. **The units and settings.** Install them on the host that runs the copy:

   ```sh
   sudo install -m 0644 scripts/onprem/ocr-local-copy/usnm-ocr-local-copy.service scripts/onprem/ocr-local-copy/usnm-ocr-local-copy.timer /etc/systemd/system/
   sudo install -d -m 0755 /etc/usnm
   printf 'USNM_OCR_LOCAL_COPY_FROM=%s\n' "https://<data account>.blob.core.windows.net/curated" | sudo tee /etc/usnm/ocr-local-copy.env
   sudo systemctl daemon-reload
   ```

5. **Seed.** On the host that holds the dataset, copy what's already there, so only the gap crosses the network:

   ```sh
   rsync -a --ignore-existing --chmod=F440,D2750 --chown=<copy user id>:<readers group id> \
     --exclude requests/ <existing ocr-local copy>/ <ocr-copy-dataset>/
   ```

   `D2750` keeps the group on directories, so a file the copy writes later is in `searchlog-readers` like the seeded ones. Without it the copy's files are in its own group and the serving container can't read them.

6. **First run.** Check the seeded bytes against the lake's Content-MD5, then enable the timer. `--verify` lists the lake, reads only the local copy, and copies nothing:

   ```sh
   sudo systemctl edit usnm-ocr-local-copy.service   # [Service], an empty ExecStart=, then the unit's ExecStart line with --verify
   sudo systemctl start usnm-ocr-local-copy.service
   sudo systemctl revert usnm-ocr-local-copy.service
   sudo systemctl enable --now usnm-ocr-local-copy.timer
   ```

   This runs through the service so it has the Arc identity, and systemd creates the state directory. Objects the seed didn't cover are reported as missing, and fail this check once they're older than 48 hours. The timer's run copies them; `systemctl start usnm-ocr-local-copy.service` does it sooner. Read `mismatched_objects` in the status file: only those need a person.

   The run checks and copies 8 runs of objects at once (`--jobs`) and logs a progress line as each run of 250 ends. A seeded dataset on a busy spinning pool read one file at a time at under 1 MB/s, so one at a time is not enough there.

## File times

Each new copy keeps the time the lake created the object as its modification time. The site compares a revocation's `from` with that time when it reads the dataset. Copies made by earlier versions have the time of copying, and the command doesn't change them: correct those times before using a revocation with `from`, or older readings copied after it are hidden too.

## The alert

A run fails, and the unit with it, when an object is still missing, different or unverified more than 48 hours after it was written. Only `--verify` reports unverified objects: those listed with no Content-MD5, which it can't check. `/var/lib/usnm-ocr-local-copy/status.json` has `ok`, the counts, the first overdue paths and every path that differs. A watcher on the host reads it each hour.

A copy that differs is left alone. Move it aside by hand and run the copy again. The daily run checks sizes only, but it reads `mismatched_paths` from the last status file and hashes those copies again, so a same-sized mismatch stays reported until it's fixed. That reads local files only.

Keep the status file: deleting it forgets those paths. A run fails if the file is there and can't be read or parsed, rather than start without them. To recover, move it aside and run with `--verify`, as in the first run.
