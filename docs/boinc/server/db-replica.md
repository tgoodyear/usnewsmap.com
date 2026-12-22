# BOINC database replica

A live replica of the BOINC MySQL runs in the BOINC database replica container (`usnm-boinc-db-replica`), on a
different Proxmox host from the primary (the BOINC server container). Keep them on different hosts, because a
replica beside the primary is lost with it. It is asynchronous and read-only, and
nothing fails over by itself. Backups to R2 are in [db-backup.md](db-backup.md).

## How it's built

- **Container:** an unprivileged Debian 12 LXC with podman (nesting, keyctl), 2 cores, 4 GB, 40
  GB on `local-lvm`, made by home-infra `scripts/lab/boinc-db-replica-ct.sh`. MySQL runs from
  the primary's own image digest (`mysql:8.4`, 8.4.13) as `usnm-boinc-mysql-replica.service`,
  with a 2 GB buffer pool for the ~1.6 GB working set.
- **Settings:** `server_id = 2`, `read_only` and `super_read_only` on, `log_replica_updates`,
  `relay_log_recovery`, `enforce_gtid_consistency = ON`, `gtid_mode = ON_PERMISSIVE` until the
  primary runs GTIDs (below), TLS only, listening on 127.0.0.1 only.
- **Transport:** the primary's MySQL listens on 127.0.0.1 only (`mysql-setup.sh`), so the replica
  reaches it through ssh. `usnm-boinc-db-tunnel.service` forwards the replica's 127.0.0.1:13306
  to the primary's 127.0.0.1:3306, as the system user `usnm-db-tunnel` on the BOINC server container. That user's
  one key may only forward to 127.0.0.1:3306, or listen on 127.0.0.1:3306 for a failover. It has
  no shell and no other forwards (`replica-source.sh --tunnel`). The replica pins the BOINC server container's host
  key.
- **TLS:** replication is TLS end to end inside the tunnel. The replica verifies the primary's
  certificate against the database's private CA (`SOURCE_SSL_VERIFY_SERVER_CERT=1`). The
  replica's own server certificate is signed by the same CA, with the same names
  (`usnm-boinc-mysql`, `localhost`, `127.0.0.1`), so after a failover the BOINC daemons trust it
  unchanged.
- **Users:** the replication user is `usnmrepl@127.0.0.1` (`REPLICATION SLAVE`, TLS only). Its
  password is in the home Key Vault as `usnm-boinc-mysql-repl-password` (MySQL caps it at 32
  characters).
- **Seeding:** the replica was seeded with `CLONE INSTANCE` from the primary. That needs the
  clone plugin, installed on the primary online, and a temporary `usnmclone@127.0.0.1` user,
  dropped afterwards. The clone brings the primary's users, and the root password with them, so
  the replica's `/etc/usnm-boinc/secrets/db-root` is the primary's.

## Check it

On the replica's host:

```sh
<home-infra checkout>/scripts/lab/boinc-db-replica-ct.sh --status
```

prints `Replica_IO_Running`, `Replica_SQL_Running`, `Seconds_Behind_Source` and the last errors
as JSON. `--counts` prints row counts per table, which the monthly restore drill compares
against.

The feed monitor's `db_replica` check alerts when either thread stays stopped for 5 minutes or
lag passes 5 minutes ([boundaries-and-monitoring.md](boundaries-and-monitoring.md#optional-checks)).

If the primary restarts or the tunnel drops, the replica retries every 10 s, for up to a million
attempts.

## Build or rebuild it

1. On the replica's host:

   ```sh
   boinc-db-replica-ct.sh --create --image <image of the BOINC server container: podman inspect usnm-boinc-mysql --format '{{.ImageName}}'> --dir /root/boinc-db-replica/xfer
   ```

2. On the BOINC server container, with `server.csr` and `tunnel.pub` from that directory:

   ```sh
   replica-source.sh --sign-csr server.csr --out server-cert.pem
   replica-source.sh --tunnel --pubkey tunnel.pub > source-host-key
   ```

   Bring `server-cert.pem`, `source-host-key` and the BOINC server container's `/srv/usnm-boinc/mysql-tls/ca.pem`
   back to the directory on the replica's host.

3. On the replica's host, run `boinc-db-replica-ct.sh --install-cert --dir ...`.
4. On the BOINC server container, feed each password on stdin (32 hex characters, e.g. `openssl rand -hex 16`):

   ```sh
   replica-source.sh --users --password-stdin         # the Key Vault's repl password
   replica-source.sh --clone-donor on --password-stdin
   ```

5. On the replica's host, with `repl-password`, `clone-password` and `db-root` (the BOINC server container's
   `/etc/usnm-boinc/secrets/db-root`) in the directory, run
   `boinc-db-replica-ct.sh --clone --dir ...`. It moves them into the CT and deletes them from the directory. The clone of the
   ~4 GB data directory takes under a minute, capped at 40 MiB/s.
6. On the BOINC server container, run `replica-source.sh --clone-donor off`.

A replica that fell behind past the primary's 3 days of binlogs can't catch up: rebuild it.
`--clone` refuses a server that already replicates, so first stop the CT's
`usnm-boinc-mysql-replica` and empty `/srv/usnm-boinc/mysql-data`.

## Turn on GTIDs

The primary started with `gtid_mode = OFF`, so replication runs from binlog file and position.
Moving the primary to GTIDs is online in MySQL 8.4, with no restart, one step at a time with
`SET PERSIST`:

1. `enforce_gtid_consistency = WARN`, then watch the primary's log
   (`podman logs usnm-boinc-mysql` on the BOINC server container) for GTID-unsafe statements through at least one full day,
   including the 00:13 UTC maintenance runs.
2. `enforce_gtid_consistency = ON`.
3. `gtid_mode = OFF_PERMISSIVE`, then `ON_PERMISSIVE`.
4. Wait until `Ongoing_anonymous_transaction_count` is 0 on the primary and the replica has
   applied everything.
5. `gtid_mode = ON`.

Then run `boinc-db-replica-ct.sh --gtid-auto-position` on the replica's host. It sets the replica's
`gtid_mode` to ON and replication to `SOURCE_AUTO_POSITION = 1`. Nightly dumps from then on
carry `gtid_purged`, and `restore.sh` starts its server with `gtid_mode = ON` for them.

## Failover

Fail over when the primary's MySQL is lost (its data, or the BOINC server container's disk) and a BOINC host can
run the daemons: the BOINC server container itself, or a rebuilt BOINC host. If the BOINC server container or its host is down as a
whole, BOINC is down whatever the database does: rebuild the BOINC host first, then point it
here the same way.

Writes that hadn't reached the replica are lost, and `Seconds_Behind_Source` doesn't measure
them: it reads 0 when the applier has drained what the receiver fetched, even if the receiver
stalled long ago. Before promoting, run `--status` and compare `Source_Log_File` (the newest binlog
the receiver fetched) with the newest binlog in R2 (`binlog/<server UUID>/`) and, if the BOINC server container is
reachable, with `SHOW BINARY LOGS` there. If R2 or the BOINC server container has later binlogs than the replica, a
restore from R2 ([db-backup.md](db-backup.md)) loses less than promoting.

1. **Stop the writers.** Stop the BOINC daemons in `usnm-boinc-server` on the BOINC server container (the project's
   `bin/stop`) and the timers that write (feeds, bridge steps). Stop
   `usnm-boinc-mysql.service` if it still runs, so nothing writes to it and port 3306 is free.
2. **Promote.** On the replica's host, run `boinc-db-replica-ct.sh --promote`. It waits for the applier to
   finish its relay log, runs `STOP REPLICA; RESET REPLICA ALL`, removes the read-only settings
   and stops the tunnel.
3. **Point the BOINC host at it.** On the replica's host, run `boinc-db-replica-ct.sh --serve-primary-host`.
   It starts `usnm-boinc-db-failover-forward.service`, an `ssh -R` that makes 127.0.0.1:3306 on
   the BOINC server container reach the promoted server. The daemons' `config.xml` (`db_host` `usnm-boinc-mysql`,
   which is 127.0.0.1) and their CA stay as they are; the users and passwords came with the
   clone.
4. **Check it.** In `usnm-boinc-server` on the BOINC server container, read a row through `/project/usnmocr/config.xml`
   (the pattern in `qwen-dispatch-fairness.py`, function `collect`). Start the daemons and the
   timers again, and check that `Com_update` rises on the promoted server.
5. **Back up the new primary.** The R2 dump and binlog timers on the BOINC server container read the BOINC server container's own
   database, so they stop working. Until the database is home again, install `db-backup.sh` in
   the BOINC database replica and run it there with `--container usnm-boinc-mysql-replica`,
   `--datadir /srv/usnm-boinc/mysql-data` and `--ca /srv/usnm-boinc/mysql-tls/ca.pem` (the `usnmbackup` user came
   with the clone).

To move back without losing writes, the BOINC server container must hold everything the promoted server committed:

1. Rebuild the database on the BOINC server container as a replica of the promoted server (the same tunnel, the
   other way round), and let it catch up.
2. Stop the writers on the BOINC server container, as in step 1 of the failover.
3. On the promoted server, read `SHOW BINARY LOGS` (the newest file and its size) or
   `@@gtid_executed`. Wait until the BOINC server container's replica has applied up to exactly that point, then stop
   its replication with `STOP REPLICA; RESET REPLICA ALL`.
4. Stop `usnm-boinc-db-failover-forward` on the BOINC database replica, start `usnm-boinc-mysql` on the BOINC server container, and
   start the writers again.
5. Rebuild the BOINC database replica ("Build or rebuild it").

A rebuild from an R2 dump alone misses whatever the promoted server committed after that dump;
use it only if step 3 can't be done, and say what was lost.
