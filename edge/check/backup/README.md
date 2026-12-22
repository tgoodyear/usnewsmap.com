# Nightly backup of check.usnewsmap.com

The answers live only in Cloudflare D1 (`usnm-check`). D1's own point-in-time restore covers recent days. This job keeps a copy of everything off Cloudflare as well, on the storage host.

Each night at 03:30 ET, `backup.sh` saves into `/tank/backups/usnm-check/<date>/`:

| File                     | What it is                                                                                                                                                                           |
| ------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `dump.jsonl.gz`          | Every row of `languages`, `tasks`, `answers` and `answers_excluded`, from `GET /admin/dump`, one `{"table", "row"}` per line. Contributor ids are included, so this file is private. |
| `export-<lang>.jsonl.gz` | The public CC0 export of each language, as `GET /api/export` gives it.                                                                                                               |
| `SHA256SUMS`             | Hashes of the two kinds of file above.                                                                                                                                               |

`latest` points at the newest day. The script fails, and the timer shows it, if the dump is missing, doesn't parse, or has an empty table. Files are mode 600.

## Install (storage host)

Give the backups their own ZFS dataset, mounted at the backup directory, with 30 daily sanoid snapshots, so a deleted or overwritten night can be recovered from a snapshot. `DATASET` is the dataset name you choose. `BACKUP_DIR` must be the directory the service writes to, `/tank/backups/usnm-check` (`--out-dir` in `usnm-check-backup.service`). To use another directory, change `--out-dir` and the `install -d` line below to match, or the snapshots will cover a dataset that gets no backups:

```sh
zfs create -o mountpoint="$BACKUP_DIR" -o compression=lz4 -o atime=off "$DATASET"
cat >> /etc/sanoid/sanoid.conf <<CONF

[$DATASET]
	hourly = 0
	daily = 30
	weekly = 0
	monthly = 0
	yearly = 0
	autosnap = yes
	autoprune = yes
	recursive = no
CONF
```

Then:

```sh
install -d -m 755 /opt/usnm-check-backup /tank/backups/usnm-check
install -m 755 backup.sh /opt/usnm-check-backup/
install -m 644 usnm-check-backup.service usnm-check-backup.timer /etc/systemd/system/
install -d -m 700 /etc/usnm-check-backup
# <onprem-host> is the storage host. The admin token (Key Vault usnmtlskvprodffapzy, usnm-prod-check-admin-token), written without echoing it:
az keyvault secret show --vault-name usnmtlskvprodffapzy -n usnm-prod-check-admin-token --query value -o tsv |
  ssh root@<onprem-host> 'umask 077; cat > /etc/usnm-check-backup/admin-token'
systemctl daemon-reload && systemctl enable --now usnm-check-backup.timer
```

## Restore

The dump holds every row, so a restore is a load into an empty database with the same schema (`../schema.sql`). For each line, insert `row` into `table`, in file order (languages, tasks, answers, then answers_excluded). The Cloudflare D1 HTTP API or `wrangler d1 execute` can run the inserts in batches.

If the admin token is rotated (`../set-secrets.sh --rotate`), write the new one to `/etc/usnm-check-backup/admin-token` too.
