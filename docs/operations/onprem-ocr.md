# On-prem OCR

Part of the [operations guide](README.md).

## Offline reading-order reconstruction

`scripts/ocr-node/repair-reading-order.py` repairs retained multi-column ALTO whose **lines**, not only blocks, mix columns (#925). It needs the exact retained scan, its stored pixel ALTO and an explicitly ordered region annotation:

```sh
python3 scripts/ocr-node/repair-reading-order.py \
  --alto /private/original.alto.xml --image /private/original.jp2 \
  --layout scripts/ocr-node/fixtures/reading-order/19101018.json \
  --out /private/new-reconstruction
```

The three annotations freeze the 1910 regression inputs' hashes and scan-inspected candidate regions; they are **not** accepted article-order transcriptions. Review boundaries against the full scan (headlines, portraits and ads can span columns), and never reuse a layout on another page or derive a global seven-column default from it.

It rejects mismatched image/ALTO hashes, ambiguous source image identifiers, overlapping or out-of-page regions, uncovered word centres, non-pixel or multi-page ALTO, explicit reading-order references and existing cross-line substitutions. Nonzero rotation, composed-block style inheritance and line-level language/style overrides need separate review.

Regions are half-open pixel rectangles `[x0,y0,x1,y1]` in reading order; word centres decide membership. Wide or already fused recognized words are not split or corrected. Within a region, fragments go by visual row (half the median word height), then left to right; region geometry does not by itself establish editorial order. The annotation must supply named `order_checks`, each a `word_ids` sequence checked against the scan; each must come out consecutive, and the receipt records whether it was consecutive in the original. These are ordering checks, not spelling, CER or page acceptance.

Output goes to a **new private directory**: `page.alto.xml`, literal unnormalized `page.txt`, and a last-written `receipt.json` binding input/output hashes (including the exact layout file bytes) and preservation counts. Word attributes (content, coordinates, confidence, IDs), hyphen ownership, illustrations and recognition provenance are kept; line/block IDs and bounds are rebuilt, and stale line-level layout attributes and spacing elements dropped. A post-processing record binds the parent ALTO and canonical JSON layout. No new recognition or accuracy measurement is claimed.

The command never runs a worker, submits BOINC work, replaces curated output, publishes search text or changes layout3's retained-source separation. A receipt proves mechanical preservation, not scientific or publication acceptance. Fused cross-column tokens need a separately recorded segmented recognition pass. Before shipping any ordering change, verify scan-supported phrase adjacency and snippet/source attribution on the named originals and the multi-title German cohort (#926); agreement with another OCR system is not human-reference accuracy.

### Column repair without regions

`usnm-ocr-worker column-text` uses only ALTO geometry to find narrow gutters Tesseract read across, cuts those lines and writes the text column by column ([note](../notes/2026-11-05-column-reading-order.md)):

```sh
usnm-ocr-worker column-text --alto /private/stored-alto/ --language deu \
  --ocr-engine tesseract/5.5.0 --out /private/column-text/
```

`--alto` is a file or a directory of `*.xml` (any case); each page goes to `<stem>.txt` in `--out`, with one JSON line reporting `changed` and the gutters, lines and blocks cut. Stored ALTO is in pixels; engine ALTO in `inch1200` or `mm10` also needs the scans' `--dpi`. With the worker's language and engine, a page without such a gutter comes out as the worker wrote it. Words fused across a gutter stay whole on their centre's side. The command reads only local files and changes no ALTO, and its output is not accepted for publication until #926's cohort check.

### Column cut before the read

`--column-cut` (with `--engine tesseract`, off by default) changes what Tesseract reads rather than repairing its output. The worker decodes the scan to grey, finds the gutters and cuts the page into full-height column strips, then runs Tesseract on each strip with the page's own arguments (`--psm`, `--dpi`, models). The strips' ALTO is merged into one page: every `HPOS` moves right by its strip's left edge, the page keeps the scan's full size, the blocks come strip by strip from left to right, element IDs are renumbered to stay unique, and the first strip's description is kept. The text is the strips' texts in the same order. The page timeout covers the whole read: decoding and cutting the scan, writing the strips and reading them, or reading the page whole when it falls back. The strips' text and ALTO together are held to one page's size limits, checked as each strip is read and again on the merged page. Each strip image is created as a new file, so a name already in the scratch directory (a symlink the engine left there, say) fails the read rather than being written through.

```sh
usnm-ocr-worker ocr-file --image /private/page.jp2 --language eng \
  --out /private/cut/ --column-cut
```

The cut, on the grey scan: Otsu threshold (ink is below it); printed vertical rules taken out of the ink (the ink dilated 3 px either side, then any vertical run at least 3% of the page height); the page's tilt (below); the mean ink of each pixel column over rows 10% to 90% of the height, taken along the tilt and smoothed with a 9 px box; a gutter is a run of columns below half the median that touches neither edge and is at least 0.4% of the page width wide, or at least 0.15% wide if its lowest column is at most a quarter of the median, cut at its centre; a strip narrower than 5% of the page width joins its narrower neighbour.

The tilt is the sideways lean of the columns, as pixels across per pixel down. The worker tries leans from -0.04 to 0.04 in steps of 0.002 on the ink reduced four times, then steps of 0.0005 around the best, and keeps the one whose column profile has the sharpest edges (the sum of its squared steps, 5% of each side left out). A lean is used only if it is at least 1.1 times as sharp as an upright profile; otherwise the page counts as upright. The scan is not rotated. On a tilted page each strip is the rectangle that holds its slanted column, with what lies outside the slanted edges painted the page's median grey, so a strip's words keep their places on the scan and neighbouring rectangles overlap.

A page with no gutter is read whole, as without the flag, and so is a page in a language that doesn't read left to right (Hebrew, Yiddish): the strips are put back left to right, which would reverse its columns. The test is `usnm_alto::default_dir`, the one `split_columns` uses. The read's options (`options_json`, and the stored ALTO's processing settings) record `column_cut` as the cut positions in pixels, `none`, `right to left` for a page read whole for its direction, or `not decoded` when the worker could not decode the scan and read it whole. A page that was looked at for gutters also records `column_cut_slope`, the lean used (0 on an upright page). A worker from before the tilt step never writes it, so its presence tells the two cutters apart.

How it differs from `column-text` above (#925): that command works on ALTO already stored and only reorders and splits lines by geometry, so words Tesseract fused across a gutter stay fused. The cut runs before recognition, so Tesseract never sees a gutter to read across. `usnm_alto::split_columns` is unchanged. A worker started without the flag reads exactly as before. A BOINC job carries the cut as `engine.column_cut` (#2122): `usnm-boinc export --column-cut`, or a plan's `column_cut` ([batch scheduler](../boinc/server/batch-scheduler.md#a-column-cut-plan-2122)). Off, the field is not written, so a whole-page job's id is unchanged; on, it is part of the engine, so a cut job has its own id. Only Tesseract page jobs take it: validation, export and the worker refuse it on another engine or a line job. A worker that predates the field refuses such a job (the engine is `deny_unknown_fields`), so a plan sets it only once its image carries a worker that reads it. The native worker refuses it, because its CPU limit is per Tesseract process and a cut page runs one process per strip. A cut job's ALTO carries the read's `options_json` as the `usnm_read_options` file identifier, so cut, no-gutter and fallback reads can be told apart from the result. Host trust scopes are by language and profile, not by the cut, so a host trusted for a scope is trusted for its cut jobs too.

Evidence so far is a dev prototype, not a corpus result. The first cutter, without the tilt step or the narrow gutters: on 40 held-out pages already flagged for cross-column lines (20 from one dense title, 20 pooled from 11 others, Tesseract 5.5.0 `--psm 3 --dpi 300`, English), the median share of lines overlapping another line on the same row fell by 42 and 38 points, the cut read fewer such lines on 20 of 20 and 17 of 20 pages, and real words (alphabetic, 3 letters or more) came to 107% and 103% of the whole-page read. Pages were chosen for high overlap, so this says nothing about pages without the problem.

The tilt step and the narrow gutters were then tested once against that cutter, with the rule and the pass marks fixed first, on 60 other English pages flagged the same way (at most 5 from a title in the 80 drawn, 20 of which were used for development). They changed the cut on 37 of the 60 pages, 26 of them tilted. On those 37 the mean share of lines overlapping another line on the same row was 66.3% read whole, 24.7% with the first cutter and 17.3% with this one (difference 7.4 points, 95% interval 2.2 to 14.0). Dictionary words over all 60 pages came to 94,556, 102,609 and 106,479, and no page lost more than a tenth of its dictionary words. The share got lower on 24 of the 37 pages and higher on 13, by more than 5 points on 3. These pages have no hand-made truth: overlap and dictionary words are signs of a better read, not an error rate.

The worker finds the same tilt and cuts, and makes the same strip images pixel for pixel, as the prototype on 79 of the 80 pages from the same decoded pixels. On the other page two leans one step apart score within 0.2% of each other and rounding picks between them; one cut moves by one pixel. From the JP2 files the cuts and tilts agree on the same 79 pages; the pixels differ slightly because the two JP2 decoders differ.

Re-reading flagged pages of the corpus with the cut is a separate operational step: it needs the maintainer's go, and neither this flag nor the plan field queues anything.

## Rebuilding the dashboard data-flow observer and catalog

The observer/catalog scripts and their five units install separately from the dashboard binary. Pick a reviewed full commit SHA and stage an immutable Git archive:

```sh
COMMIT=<reviewed-40-character-commit>
git archive --format=tar --output=data-flow.tar "$COMMIT" \
  scripts/corpus/data_catalog.py scripts/corpus/data_flow_observer.py \
  scripts/ocr-node/usnm-data-catalog.service \
  scripts/ocr-node/usnm-data-flow-observer.service \
  scripts/ocr-node/usnm-data-flow-observer.timer \
  scripts/ocr-node/usnm-data-catalog-refresh.service \
  scripts/ocr-node/usnm-data-catalog-refresh.timer scripts/ocr-node/install-data-flow.py
git show "${COMMIT}:scripts/ocr-node/install-data-flow.py" > install-data-flow.py
shasum -a 256 data-flow.tar
```

Copy both to the dashboard host, record the digest independently, and validate (Python 3.11+, on a systemd host) before a read-only dashboard maintenance window:

```sh
python3 install-data-flow.py --archive data-flow.tar --commit FULL_SHA --sha256 ARCHIVE_SHA256
```

It checks the digest, the archive's commit header (not a signature), the exact file set, Python syntax and units. `--apply` needs root, the `ocrdash` account, and the catalog service, observer service and timer, and refresh service and timer all stopped: stop only those, wait for an in-flight observer, and note their active/enabled states, since the installer never starts or stops units. Pass `--ocr-url` with the credential-free JSON endpoint (for example `http://127.0.0.1:8090/api/view.json`), not its HTML base URL, on first install only; later installs keep the environment and reject an overwrite.

It replaces code and units atomically, records `COMMIT`, keeps rollback copies under `/var/lib/usnm-data-flow-install` (hard links, so a full disk can't block recovery) and restores them if verification or daemon reload fails, attempting every restoration, reporting all errors and keeping the needed recovery links. After success or failure, restore the original activation; on a new install enable the observer timer. Installing does not start the new refresh timer: once a dashboard accepting `historical` and `max_age_secs` runs, run `systemctl enable --now usnm-data-catalog-refresh.timer` once per host. The catalog listens on `127.0.0.1:8764` only. Nothing (SQLite database, snapshots, evidence, producer timers, queue backend, source budgets) is migrated, deleted or reset; on a rebuilt host restore the catalog through its own procedure first.

## On-prem OCR nodes

**Local OCR runs through BOINC only** (#917, #942, #966; [BOINC pages](../boinc/README.md)). The direct queue worker's unit, installers (`install-worker.sh`, `install-worker-node.sh`) and nightly update (`update-worker.sh`) are removed, and `ocr-bulk` and `ocr-priority` are read by BOINC's [queue-fed work](../boinc/server/batch-scheduler.md#queue-fed-work). Node 4 (`usnm-ocr-node4-arcs-prod`, worker off since 16 October 2026) is shut down and node 3 (`usnm-ocr-node3-arcs-prod`, off since 18 October, #833) is off; both wait to be offboarded and deleted (#966). Nodes were Arc-enabled RHEL 10 / AlmaLinux 9 servers with a managed identity and no stored secret ([ADR-0015](../design/adr/0015-onprem-ocr-workers.md)). Host provisioning, OS subscriptions and lab credentials live outside this repository. Leave the legacy `OCR_KEYVAULT` in its stack until a reviewed ownership transfer.

### Exchange account and nodes' group

The exchange account `stusnmo<suffix>` is what the provision creates for `ocr-out` and, on the Azure Storage Queues backend, the OCR queues. Prod no longer uses it for either since the Azure exit on 19 November 2026 (#1367): `ocr-out` is a local on-prem directory shared over NFS by the BOINC host and the batch container, and the work queues are PostgreSQL with pgmq ([queues](../../scripts/onprem/queue/README.md)). The Azure roles and firewall steps below describe the exchange account and the Azure queue backend; they do not describe where prod's `ocr-out` is. `ocr-out` is what [`ocr-sync`](#ocr-pickup-ocr-sync-296) copies into `curated`. Its firewall allows `USNM_OCR_NODE_IPS` (the nodes' public IP; a list or CIDR ranges also work), kept private in the settings store and never in the repository ([Settings](environments-and-deploys.md#settings)). The provision adds a Microsoft.Storage service endpoint to `snet-cae`, which drops open connections from the subnet to storage public endpoints (not the lake's private endpoint), so run it while no ingest job runs.

```sh
scripts/azure/settings.sh --env prod --key USNM_OCR_NODE_IPS --value 203.0.113.7   # the nodes' public IP, private: the settings store
scripts/azure/settings.sh --env prod --key USNM_OCR_NODES --value true   # committed: pull request, merge, then provision from main
scripts/ocr-node/group.sh --env prod --dry-run
scripts/ocr-node/group.sh --env prod   # writes USNM_OCR_NODE_GROUP to the settings store (the local file until the store exists)
scripts/azure/provision.sh --env prod        # writes OCR_EXCHANGE_ACCOUNT, OCR_NODE_DCR_ID and OCR_NODE_APPINSIGHTS, grants the group
```

When the nodes' public IP changes, the nodes (and the scan archive uploader, which shares this firewall list) lose access until the firewall has the new address. Set it and provision; hidden messages reappear when their timeout ends:

```sh
scripts/azure/settings.sh --env prod --key USNM_OCR_NODE_IPS --value <new IP>
scripts/azure/provision.sh --env prod
```

**The nodes' group**, Entra security group `usnm-ocr-nodes-grp-<env>` (formerly `usnm-ocr-nodes-<env>`), gets Message Processor on `ocr-priority` and `ocr-bulk`, Message Sender on `ocr-deadletter`, the no-delete writer role on `ocr-out`, and Monitoring Metrics Publisher on `usnm-ocr-appi-<env>` only. Node Arc identities are members. Every member gets node roles, and owners can add members.

- `group.sh` creates it once (needs Groups Administrator or the default user right), saves its ID in `USNM_OCR_NODE_GROUP` and makes you owner. A rerun only renames in place (`displayName`/`mailNickname`), which needs rights to update the saved group; `--dry-run` only describes the rename.
- It never adopts a group by name or creates a duplicate of an unsaved legacy group: verify one with `az ad group member list --group <id>` and `az ad group owner list --group <id>` and save its ID by hand.
- Deployment stacks can't manage it (ADR-0015), so teardown leaves it. Delete it by ID (`az ad group delete --group <id>`), never by name.

Membership is a token claim, and managed identity tokens are cached about 24 hours with no forced refresh ([Microsoft](https://learn.microsoft.com/en-us/entra/identity/managed-identities-azure-resources/managed-identity-best-practice-recommendations#limitation-of-using-managed-identities-for-authorization)): a node that got a storage token before joining is refused until it expires, and a removed node keeps access for up to a day.

### Connecting a node

With the direct worker retired, `onboard.sh` is mainly for rerunning against a connected node:

```sh
scripts/ocr-node/onboard.sh --env prod --host admin@node1.example.org --name usnm-ocr-node1-arcs-prod --reboot-day Tue --dry-run
scripts/ocr-node/onboard.sh --env prod --host admin@node1.example.org --name usnm-ocr-node1-arcs-prod --reboot-day Tue
```

- **Requirements.** AlmaLinux 9 or RHEL 10 (registered, with BaseOS, AppStream and CodeReady Builder), key-based SSH, passwordless sudo. `--name` is `usnm-ocr-node<digits>-arcs-<env>`, at most 32 characters (ADR-0017); renaming a node means offboard, rename VM/hostname/DNS, onboard. You need rights to create app registrations, assign roles, write Arc machines, extensions and DCR associations, and own the group; the first run registers `Microsoft.HybridCompute`, `Microsoft.GuestConfiguration` and `Microsoft.HybridConnectivity` (subscription Contributor or Owner).
- **`onboard.sh`** creates a throwaway service principal `usnm-arc-onboard-<name>-<UTC time>` (2-hour secret, Azure Connected Machine Onboarding only; deleted and purged as soon as setup ends or fails), runs `scripts/ocr-node/node-setup.sh`, adds the machine identity to the group, turns on automatic agent upgrade, refuses any Azure extension other than the Azure Monitor Linux Agent, associates `OCR_NODE_DCR_ID` and installs that agent. A node connected before monitoring existed needs a provision, then a rerun (no credential needed for a connected node).
- **`node-setup.sh`** (idempotent) installs the Connected Machine agent, with an extension allow list holding only the monitoring agent, and turns guest configuration and incoming connections off. It also sets up a persistent journal (`/etc/systemd/journald.conf.d/50-usnm.conf`, `SystemMaxUse=1G`); post-quantum-first sshd key exchange (`/etc/ssh/sshd_config.d/40-pq-kex.conf`); users `usnm` and `usnmeng` with the [ADR-0016](../design/adr/0016-pluggable-ocr-engines.md) engine runtime ([13 §13.3](../design/13-ocr-engines.md#133-component-view): Podman socket `/run/usnm-ocr/podman.sock`, tmpfs scratch `/run/usnm-ocr/scratch` sized by `--scratch-size`, default 2G); and removes the retired worker's unit and nightly update. It checks that `usnm` can get a Resource Manager token (not storage, because of the token caching above).
- **TPM key store** (`--identity-key-store tpm`) needs the subscription feature `Microsoft.HybridCompute/HybridComputePreview` Registered; `az feature register --namespace Microsoft.HybridCompute --name HybridComputePreview` stays Pending until Microsoft approves (requested 2026-10-10); until then `onboard.sh` leaves the key in the agent's on-disk store. The store is fixed at connect.

### Node monitoring

The nodes have their own workspace `usnm-ocr-log-<env>` (0.1 GB daily cap) and component `usnm-ocr-appi-<env>` (`infra/modules/ocr-node-monitoring.bicep`), so a node can't write rows the API alerts read or fill the environment's 1 GB cap; at worst it fills the nodes' cap, which stops node monitoring until the reset. Rule `usnm-ocr-dcr-<env>` collects Warning+ syslog, worker `local0` lines at Info+, 60 s performance counters and `InsightsMetrics`, plus a heartbeat a minute; `DCRLogErrors` land in the same workspace. `StorageQueueLogs` on the exchange account (a row per queue request, about 3 MB an hour) are off so they don't eat the cap the BOINC feed alerts share (#1441); the diagnostic settings audit lists that queue service as non-compliant. Raise the cap with `ocrNodeDailyCapGb` in `infra/main.bicep` and `cap_gb` in `ops/queries/ocr-node-health.kql`, then provision.

Alerts, with alert emails set (severity 2): _OCR node log volume high_ (over 10 MB from one node in an hour), _OCR node: loc.gov asked to wait over an hour_ (hourly; `ocr.loc_slowdowns` with `capped`), and _OCR nodes' daily cap reached_ (`OverQuota`, as #279). Until the reset, node alerts and queries see nothing; `Usage | where IsBillable | summarize sum(Quantity) by DataType, bin(TimeGenerated, 1h)` in the nodes' workspace shows what filled it.

```sh
scripts/azure/logs.sh --env prod --query-name ocr-node-health             # per node: heartbeat, counters, CPU, memory, free space on /, worker lines, PerfMB, SyslogMB, InsightsMB and WorkerMB; DayMB and CapPct for the workspace
scripts/azure/logs.sh --env prod --query-name ocr-node-errors --span 2d   # worker warnings and errors, panics, failed units, OOM kills, other errors
scripts/azure/logs.sh --env prod --query-name ocr-node-updates --span 7d  # reboots, and the retired nightly worker update's history (#471)
```

These run against `OCR_NODE_LOG_ANALYTICS_WORKSPACE_ID`; the "usnm OCR nodes (<env>)" workbook on `usnm-ocr-appi-<env>` charts the same. `no heartbeat` means the node is down or lost its agent or rule association (rerun `onboard.sh`); `no counters` with heartbeats means check the rule and `/var/opt/microsoft/azuremonitoragent/log`. The BOINC feed evaluator's host (#1441, [boundaries and monitoring](../boinc/server/boundaries-and-monitoring.md#existing-alert-route-and-deployment-gate)) shows `no counters` too, which is expected. A node silent for the whole span isn't listed: use `--span 7d` or check the Arc machine.

### Updates and reboots (#296)

A record for the two shut-down nodes. `dnf-automatic` (`/etc/dnf/automatic.conf`) installs every update daily at 06:00 UTC (plus up to an hour) with `reboot = never`, excluding the Connected Machine agent. `usnm-ocr-reboot.timer` runs `/usr/local/sbin/usnm-ocr-reboot-if-needed` (`scripts/ocr-node/reboot-if-needed.sh`) at 04:00 US Eastern on the node's `--reboot-day` (without the flag a node keeps its day).

- It reboots only if `dnf needs-restarting -r` says so. Updates that need only a service restart (`dnf needs-restarting -s`) wait for the next reboot.
- It waits up to 30 minutes for a running `dnf-automatic`, else skips that week's reboot.
- It stops the [Serial Set fetch](congress-pages.md#the-serial-set-on-prem) (`usnm-sset`) and waits up to 1,320 s. The fetch starts again at boot until it has finished (`/var/lib/usnm-sset/done`) and takes over its own lock.
- Non-enabled units it stopped are listed in `/var/lib/usnm-ocr-reboot/resume` and restarted by `usnm-ocr-reboot-resume.service`.
- It logs to the journal under `usnm-ocr-reboot`; the reboot and any problem are at Warning, so they reach the nodes' workspace.

| Node                               | Reboot window                |
| ---------------------------------- | ---------------------------- |
| Node 4, `usnm-ocr-node4-arcs-prod` | Sundays, 04:00 US Eastern    |
| Node 3, `usnm-ocr-node3-arcs-prod` | Wednesdays, 04:00 US Eastern |

```sh
systemctl list-timers dnf-automatic.timer usnm-ocr-reboot.timer
journalctl -u dnf-automatic -u usnm-ocr-reboot --since -8d
dnf needs-restarting -r                                  # would the next window reboot?
sudo /usr/local/sbin/usnm-ocr-reboot-if-needed --dry-run # what it would do now
```

By hand, one node at a time: `sudo systemctl stop usnm-sset`, `sudo dnf -y upgrade --exclude=azcmagent`, `sudo systemctl reboot` (the fetch restarts by itself), then check `uname -r` and `getenforce` (Enforcing) before doing the other node.

### Remove a node

```sh
scripts/ocr-node/offboard.sh --env prod --name usnm-ocr-node1 --host admin@node1.example.org --dry-run
scripts/ocr-node/offboard.sh --env prod --name usnm-ocr-node1 --host admin@node1.example.org
```

No provision is needed. It removes the identity from the group and deletes the machine's DCR associations. With `--host` it deletes the monitoring extension and waits while the node uninstalls it, then on the node turns off `dnf-automatic.timer` and the reboot window (stopping a running window before removing its units and script), stops and disables `usnm-ocr-worker.service`, and runs `azcmagent extension remove --all` and `azcmagent disconnect --force-local-only` (no Azure sign-in needed). Without `--host`, for a node that's gone or unreachable (as both shut-down nodes are), the extension goes with the machine and it prints the node commands for later. Last it deletes the Arc machine, and with it the identity. It needs group ownership and delete rights in the resource group. OS registration and Lightspeed reporting are left to the infrastructure operator. It leaves the [Serial Set fetch](congress-pages.md#the-serial-set-on-prem) alone: first run `sudo systemctl disable --now usnm-sset usnm-sset-status.timer`, or it retries every 15 minutes without an identity.

To cut a node off before its token expires, also remove its address from `USNM_OCR_NODE_IPS` and provision (with every node behind one IP, that cuts off all of them).

Offboard every node before turning `USNM_OCR_NODES` off; the provision stops before starting if `OCR_NODE_DCR_ID` still has associations. Turning it off deletes the exchange account with its queues and `ocr-out`, and the nodes' workspace with its data, component, rule and three alerts. Arc machines stay in the resource group, and their identities in the group, until offboarded. **Do not turn `USNM_OCR_NODES` off while BOINC runs:** `infra/main.bicep` gates the exchange account, the scan archive, the OCR Key Vault, the on-prem `ocr-sync` grants and BOINC's on-prem claim/collect grants on it, so BOINC's queue-fed work would lose `ocr-priority`, `ocr-bulk` and `ocr-out`.

### Worker publication catch-up

The `ocr-worker-*` release still carries the binary the scan archive and scan-fetch hosts install, and the LAN dashboard, which [deploys itself](#binary-updates) from it. The release job publishes for `main`, or an older commit if nothing since changes either build (`scripts/ci/head-of-main.sh --unless-changed ocr_worker,ocr_dash`, #1074). A release can still be missing: a newer build-changing commit's run failed or was cancelled, and the older commit's run skipped because the newer one would release. To publish current main without the API rollout:

```sh
gh workflow run ci.yml --repo tgoodyear/usnewsmap.com --ref main \
  -f scope=ocr-worker -f correlation=ocr-worker-catch-up
```

This runs only the Rust checks, the EL9 build, RHEL and engine smoke checks, the private-address check and the attested publication. It does not select API images or rollouts, the BOINC server and bridge builds, infrastructure provisioning or host installation; `scope=full` (the default) does, so it is not publication-only. Worker-only scope refuses a non-main ref or unknown scope, and keeps the main-only guard, build checks, checksums and attestation. If main gains a build-changing commit first the guard skips, and a successful run with skipped publication is not a release: check the publication steps and rerun against new main. Before any separately authorized installation, verify that the tag's source includes the required fix, and the provenance of its binary and checksums. Publishing is not installed-source acceptance; host installation is managed separately.

### Prefetched scans (#368)

`ocr-prefetch-manifest` builds the manifest and `scripts/ocr-node/pull-manifest.sh` verifies and submits it to the scan server. BOINC takes cached scans through the [scan-cache hand-off](../boinc/server/scan-cache-handoff.md) (the `--scan-cache-url` workers are retired). The scan-fetch service's `status-full.json`, `failures-full.jsonl` and journal explain capacity, cooldown and failures.

### The scan archive (#442)

Keep-set scans are copied to Cold container `scans` in `SCAN_ARCHIVE_ACCOUNT` ([ADR-0018](../design/adr/0018-scan-archive.md)): the off-site copy, and the source the contributor-compute bridge reads before LoC. The uploader runs on the host holding the scans as its Arc identity, not through a workstation. The account has shared keys and public access off and firewall default Deny. The buffer set is not archived (ADR-0018, decision 11; `--set buffer` is for tests).

**State.** Installed through #641; JPEG fix #644 in release `ocr-worker-20261016-00fbdd9`. The 16 October 2026 11:26:03 UTC recovery point is fully verified: 148,127 scans, none missing, mismatched, invalid, conflicting, errored or skipped. It was verified against a temporary ZFS snapshot (final top-up 5,203 scans, 17,530,564,063 bytes). Since 17 October the top-up and verify timers are disabled under the local-first cost decision (#783); existing bytes and manual units remain. Scans fetched later aren't covered; read current reports. Direct-client API and tickets: #649. Costs: [local BOINC download hosting](../boinc/server/file-host.md).

1. **Provision.** The account is in the stack with `ocrNodes` and uses `USNM_OCR_NODE_IPS` for its firewall. `scripts/azure/provision.sh --env prod --what-if`, then without it: the policy step adds the exemption first, then the stack adds the account, the writer role and its grant to the nodes' group (`USNM_OCR_NODE_GROUP`). `SCAN_ARCHIVE_BLOB_ENDPOINT` is the account URL.
2. **Identity.** Keep the scan host out of the nodes' group (queue permissions, node pacing). Grant its Arc principal the archive role (create and read, no delete) on `scans`:

   ```sh
   az resource show -g <Arc resource group> -n <Arc machine name> --resource-type Microsoft.HybridCompute/machines --query identity.principalId -o tsv
   scripts/azure/settings.sh --env prod --key USNM_SCAN_ARCHIVE_UPLOADER_ID --value <that object id>
   scripts/azure/provision.sh --env prod --what-if
   scripts/azure/provision.sh --env prod
   ```

   If the preview has unrelated active-job changes, use `bash scripts/ocr-node/grant-archive-uploader.sh --env prod --dry-run`, then without `--dry-run`: it applies only that assignment, consistent with later full provisions.

3. **Host install.** Download `usnm-ocr-worker` and `SHA256SUMS` from the release, verify both with `gh attestation verify --repo tgoodyear/usnewsmap.com --signer-workflow tgoodyear/usnewsmap.com/.github/workflows/ci.yml --source-ref refs/heads/main` and check the digest. Stage them with the four archive units, `usnm-scan-archive.conf` and `check-scan-archive.sh` from reviewed main in a root-owned directory, then run `bash scripts/ocr-node/install-archive-host.sh --dir <staged-directory> --release <release> --binary-sha256 <verified-sha256> --archive-url <archive-container-url> --dry-run`, then without `--dry-run`. It installs the binary at `/usr/local/bin/usnm-ocr-worker`, `usnm` in `himds` and the scan-read group, `jq`, environment, tmpfiles and units; refuses a conflicting environment or an active archive or OCR service; and starts nothing. By hand:

   ```sh
   sudo install -m 0644 scripts/ocr-node/usnm-scan-archive.service scripts/ocr-node/usnm-scan-archive.timer \
     scripts/ocr-node/usnm-scan-archive-verify.service scripts/ocr-node/usnm-scan-archive-verify.timer /etc/systemd/system/
   sudo install -m 0644 scripts/ocr-node/usnm-scan-archive.conf /etc/tmpfiles.d/
   sudo systemd-tmpfiles --create /etc/tmpfiles.d/usnm-scan-archive.conf
   printf 'USNM_ARCHIVE_URL=%s\n' "<SCAN_ARCHIVE_BLOB_ENDPOINT>scans" | sudo tee /etc/usnm/scan-archive.env
   sudo systemctl daemon-reload
   ```

4. **Bounded acceptance.** On the host holding the scans, run the dry run, sample upload and verify:

   ```sh
   sudo bash scripts/ocr-node/check-scan-archive.sh --limit 100
   # Subsequent bounded checks without uploading, sampled across the upload's manifest:
   sudo bash scripts/ocr-node/check-scan-archive.sh --limit 100 --verify-only \
     --sample-from /var/lib/usnm-scan-archive/archived.tsv --deadline 1800 --max-load 20
   ```

   It requires the installed binary, service user, Arc group, tmpfiles configuration and environment file, and never enables timers or starts a full upload. Each phase runs as `usnm` in a transient unit with the Arc environment, under the shared lock in root-owned `/run/lock/usnm-scan-archive` (so the service account can't swap it for a symlink). A concurrent upload, verify or check makes the helper fail before sampling. The dry run writes nothing, the upload creates at most `--limit` (1–1,000, default 100) missing scans, and verify compares size, md5, tier and stored sha256 from properties without downloading. Acceptance needs a nonempty sample, every scan reported and present, and clean reports. The units drop `USNM_ARCHIVE_STATE` and set `RUST_LOG=off`, so the state file is untouched and the JSON report clean.

   The helper fixes the sample itself (#895): the worker lists all of `--scans` before applying `--limit`, and on 28 October 2026 that walk of about 190,000 scans sat in filesystem wait for 8 minutes at load 25. With `--sample-from FILE` it spreads `--limit` names evenly over the file's first column; otherwise it takes the first names depth first. Names must be plain `keep/…/<name>.jp2` or `.jpg` with regular-file scan and sidecar. Each phase sees only those files, bind-mounted read-only on a tmpfs `--scans` root with `ProtectSystem=strict` and `ProtectHome=yes`. Output shows the sample size and a digest, never names.

   It runs at idle I/O, nice 19, `--concurrency 1`. `--deadline` (60–86,400 s, default 1,800) becomes `RuntimeMaxSec`, and a phase that hits it fails. Every `--progress` seconds (default 30) it prints elapsed time, bytes read and load; above `--max-load` it stops its own unit and fails. If the shell may close: `sudo systemd-run --unit=usnm-archive-check-manual --pipe --wait --collect -p RuntimeMaxSec=3600 -p IOSchedulingClass=idle -p Nice=19 bash <reviewed copy>/check-scan-archive.sh …`.

   **Restore drill (#895, maintainer approval each time).** `scripts/ocr-node/restore-drill.sh` restores a sample from Cold and from a ZFS snapshot and checks every copy. Run it only with approval for the scratch dataset and Cold read, while `tank` is quiet (no #1483 copy writing: `zfs get written` unchanged over a minute).

   ```sh
   sudo zfs create -o quota=2G tank/usnm-restore-drill-<date>   # never mounted into a CT
   sudo chmod 0700 /tank/usnm-restore-drill-<date>
   sudo systemd-run --unit=usnm-restore-drill --pipe --wait --collect -p RuntimeMaxSec=900 \
     -p IOSchedulingClass=idle -p Nice=19 bash <reviewed copy>/restore-drill.sh \
     --dir /tank/usnm-restore-drill-<date> --dataset tank/usnm-restore-drill-<date> \
     --snapshot <snapshot-name> --count 20 --budget-bytes 100000000
   sudo zfs destroy tank/usnm-restore-drill-<date>
   sudo umount /tank/ocr/scans/.zfs/snapshot/<snapshot-name>   # if the automount outlives zfs_expire_snapshot
   ```

   `<snapshot-name>` is the part after `@` of a recent daily snapshot from `zfs list -t snapshot -o name tank/ocr/scans` (for example `autosnap_2026-11-05_00:00:03_daily`).
   - It takes `--count` (1–99) distinct names spread over `archived.tsv`, half a step off the acceptance sample, and HEADs them, stopping before `--budget-bytes` (at most 100,000,000) would be exceeded.
   - It GETs each (capped at its HEAD length) and copies the same scans from the snapshot; scans newer than the snapshot are skipped there, and the drill fails if no sampled scan is in the snapshot.
   - Each Cold copy's length, sha256 and md5 must match the HEAD length, the sidecar (format `jp2`/`jpeg` matching the extension, `full` resolution), the blob's `sha256` metadata and Content-MD5, tier `Cold`, and the live and snapshot copies. Only JP2 sidecars carry an md5; one without it fails.
   - It writes only into `--dir` (the empty mountpoint of `--dataset`) and prints timings and a digest, never names or the token; missing files are reported by index.
   - It asks the Arc agent on 127.0.0.1, not `localhost`: curl tries `::1` first, where himds accepted on `[::1]:40342` and never answered. Token requests time out after 30 s.

   **5 Nov 2026 result ([#895](https://github.com/tgoodyear/usnewsmap.com/issues/895#issuecomment-6667800874)):** 20 scans (16 JP2, 4 JPEG), 88.3 MB from Cold in 9.3 s (9.5 MB/s) and 1.3 s from the snapshot, all byte-identical. The 870.6 GB keep set would take about 25 hours from Cold on one stream.

5. **Full upload (manual, cost-approved only).** `sudo systemctl start usnm-scan-archive` uploads the keep set (1.16 TB when the fetcher is done; about 26 hours at 100 Mbps, UNVERIFIED for this uplink); `journalctl -u usnm-scan-archive` shows progress every 1000 scans. It can be stopped and started, and skips what's there. `/var/lib/usnm-scan-archive/archived.tsv` lists archived scans (name, size, mtime ns, inode, ctime; older three-field lines are rechecked), and unchanged listed scans get no request; delete it to recheck all. Don't enable the timers under the local-first policy (rollback in [local BOINC download hosting](../boinc/server/file-host.md)). Verify (`sudo systemctl start usnm-scan-archive-verify`) hashes every local scan and makes a properties request per blob, so get cost approval first. Upload, verify and acceptance share the `flock` on `/run/lock/usnm-scan-archive/lock`: the upload and verify services wait for each other instead of reporting not-yet-uploaded scans as missing, while the acceptance helper fails on contention. A blob without stored MD5 never counts as present (`conflicts` on upload or dry run, `mismatched` on verify) and isn't recorded.
6. **Report fields.** Exit is non-zero unless all are zero; the final JSON lists up to 20 problem paths.
   - `bad_local`: sidecar missing or not matching bytes, resolution or format; not uploaded, so investigate before fetching it again. JPEG sidecars use `format="jpeg"` (old ones without a format default to JPEG). Releases through `ocr-worker-20261016-c66d480` wrongly rejected valid JPEGs: rerun with a fixed release, don't edit sidecars or refetch.
   - `conflicts`: the blob differs from the local file; never overwritten, investigate.
   - `errors`: failed requests; rerun.
   - `skipped`: recorded and unchanged, not in `scanned`.
   - `mismatched` (`--verify`): includes missing or different sha256 metadata.

## OCR pickup: ocr-sync (#296)

`usnm-ingest ocr-sync` imports OCR output from `ocr-out` into the lake ([12 §12.5 Step 8](../design/12-onprem-ocr-pipeline.md)). On-prem it reads `ocr-out` and writes `curated` as local on-prem directories in the batch container. Runs hold the Cosmos lock `ops/ocr-sync` (holder `usnm-batch-<pid>-<nanos>` on-prem, #1133). Logs carry page ids, paths and reason codes, never text.

**Where it runs (#917).** With `USNM_OCR_SYNC_ONPREM` (prod), in the batch container on its Proxmox host (`<batch-ct>` in the commands below is its ID), as the container's Arc identity (`USNM_BATCH_HOST`). Its `usnm-ocr-sync.timer` (home-infra `scripts/lab/batch-ct-ingest.sh`) runs `usnm-ingest ocr-sync --max-runtime-secs 3000` at minute 17 from a commit-pinned released binary, reading `/etc/usnm/ingest.env`, not the stack. After changing any setting below with `scripts/azure/settings.sh` and provisioning, rewrite that file with `scripts/onprem/ingest-env.sh` (shown under seeding). Journal: `journalctl -u usnm-ocr-sync`; metrics go to the environment's Application Insights. Grants (`infra/modules/ocr-sync-runner.bicep`):

- lake read/write/create (no delete) on `curated` (under `ocr-local/`), `reference` (`status/ocr-local.json` only) and `ocr-requests`;
- exchange read/write/create/delete on `ocr-out` and `ocr-quarantine`;
- Message Processor on `ocr-deadletter`, Message Sender and Queue Data Reader on all three queues (`--from-quarantine` puts dead letters back on `ocr-deadletter`);
- Cosmos Data Contributor on `ops`, Monitoring Metrics Publisher, AcrPull.

The Azure job `usnm-ocrs-caj-<env>` (`OCR_SYNC_JOB`; `usnm-ocrsync-caj-<env>` before #309) exists only when `USNM_OCR_NODES` and the ingest jobs are on, runs as `id-usnm-ingest` (0.5 vCPU, 1 GiB) on `USNM_OCR_SYNC_CRON`: hourly at minute 17 by default, while `manual` (as in prod) turns the schedule off. The same condition creates `ocr-quarantine` and the job's two alerts.

Each run:

1. Deletes sources a previous run imported or quarantined but didn't delete (listed with ETags in `curated/ocr-local/import/<run>.json`).
2. Drains `ocr-deadletter`: valid dead letters to `curated/ocr-local/deadletter/<day>/<run>.jsonl` with a `dead_lettered` outcome, the rest to quarantine. An interrupted drain repeats after 10 minutes, so a dead letter can appear twice.
3. Checks up to `--max-parts` (2,000) parts, oldest first, in imports of `--chunk` (200): name and size, strict reader, page outstanding with the same batch and reason, text hash and length, engine, batch, title and image, and the bounded ALTO reader. Passing ALTO goes to `curated/ocr-local/alto/` and the row (with both texts' scores) to `curated/ocr-local/pages/<lccn>/<run>.parquet`, with an `imported` outcome; failures go to `ocr-quarantine` with their ALTO. Sources are deleted with If-Match.
4. Processes user requests, when configured.
5. Tops up `ocr-bulk` with a seed plan.
6. Writes `status/ocr-local.json` to `reference`: last-run and running totals of imports, rejects by reason, dead letters by cause, queue depths, pages outstanding, parts left and oldest age, and seeding.

**User requests.** One oldest incomplete closed UTC day from the API's `ocr-requests` per run, at most 10,000 shuffled IDs, one score each. Only qualifying `/v1/hits` responses count; DNT, GPC, crawler and off-site requests are excluded, and no query text or request metadata is stored. Pages with LoC damage at least 0.1 go to `ocr-priority` with `queued_at` rounded to midnight UTC; the ledger keeps the real time for ordering and the day for the cap, `USNM_OCR_USER_DAILY_MAX` (default 1,000 distinct pages). Imported, outstanding, Japanese and undamaged pages are skipped.

- Lookups scan each damage table once in batch order; `curated/ocr-local/requests/<day>/lookup.json` checkpoints version, IDs, cursor and scores (no query or time). A deadline pause resumes it; a new published version resets it.
- A failed send or runtime deadline leaves the day incomplete for retry. Sent and ambiguous sends stay charged; confirmed-unsent ones and unattempted ones (`not_sent`) stay eligible. Retries skip pages charged to the day, terminal dead letters included.
- On completion it writes `completed/<day>.json` before emptying the payload and checkpoint, and leaves an empty tombstone so concurrent closes can't recreate the day. **Do not delete markers or tombstones: they prevent replay.** Interrupted cleanup doesn't spend the next day's slot. Old versions expire after a day (plus soft-delete retention).
- Request failures are returned after status is published; seeding still runs if time allows.

**Queue pages by hand.** Only the pickup identity can enqueue, so `ocr-enqueue` runs in the batch container through `usnm-ingest-run`, run as root on its Proxmox host (home-infra `docs/lab.md`, "Ingest commands"). It finds each page in the published version (Step 6's damage tables, or the curated text where they lack the batch) and writes a ledger row (`curated/ocr-local/queued/<day>/<run>.parquet`) before each message (base batch, ISO 639-3 language, title's first for `und`, LoC damage as score), skipping outstanding pages and Japanese titles; `--dry-run` only counts. A `--reason bulk` list also skips a page whose latest attempt ended in a `permanent` dead letter (`skipped.permanent_failure`): the BOINC plan that settled it may still hold the page. For a page a plan holds, use the BOINC retry, which keeps the page in its plan. `ocr-requeue --cause permanent` writes a new ledger row and a new message without clearing that hold, so another plan that claims the message reports an ownership conflict and the BOINC retry then refuses the page: use it only for a page no plan holds, or after the hold is reconciled. After a failed send the rest get `not_sent`, so rerun; `--include-outstanding` resends the one that may have gone. For a column-cut re-read, add `--column-cut-reread <sha256>` and the same `--plan`: that resends the reservation's original message with no new ledger row, and plain `--include-outstanding` skips an outstanding re-read (`outstanding_reread`) so its mark is kept. `ocr-enqueue` and `ocr-requeue` hold `ops/ocr-sync` outside `--dry-run`, so they fail during a pickup run.

**The scan gate.** No page goes on `ocr-priority` or `ocr-bulk` unless its scan is held: it must be on the newest list in `ocr-out/fetched/<version>/` (`USNM_OCR_SEED_FETCHED_LIST`, default `USNM_OCR_SEED_MANIFEST`, default the published version). This holds for hit requests, `ocr-enqueue`, `ocr-requeue`, the seeder's new pages and its retries. A page that isn't held still gets its ledger row, so it counts against the window and the daily user cap (a bulk page still times out after 14 days and is retried through the gate), but no message: it is written to `curated/ocr-local/awaiting/<day>/<run>.jsonl` and counted as `skipped.awaiting_scan`. Each `ocr-sync` run then sends the awaiting pages whose scans are now held (user requests first, at most 10,000 a run) and drops those imported, timed out or queued again since. It never sends a page the BOINC controller has settled (its held-pages lists, read through `USNM_OCR_HANDOFF_URL`): that page's row is recorded `not_sent`, and while the lists can't be read nothing is released. A seeded page whose row timed out while it waited isn't sent either: it no longer holds a slot in the bulk window, and the seeder queues it again if it has retries left (pages queued by hand aren't bound by the window and are sent). A seeded page on the pinned frozen page list (`USNM_OCR_SEED_FROZEN`) is never sent, even one parked before the list was pinned: it waits until its row times out, and the seeder never queues it again. While the pinned list can't be verified (missing, or bytes that don't hash to the pin), no seeded page is sent. Pages queued by hand and hit requests aren't bound by the list. Each page goes out under its batch's published version; a page whose batch is no longer published is recorded `not_sent`. A page a release writes a new row for but can't send (the run's deadline, a lost lock, or a failed put ahead of it) keeps that row and waits again; the page whose put failed or timed out may have gone out and is not sent again. Its status has a `scan_gate` block (`released`, `awaiting`, `dropped`, `deferred`, `settled`, `settled_unknown`, `expired`, `unpublished`, `frozen`, `frozen_unknown`). Without a readable list the gate fails closed: nothing is sent and an error is logged. `ocr-enqueue` and `ocr-requeue` read the list through `--out-url` (`USNM_OCR_OUT_URL`) and `--fetched-list` (default `--manifest`); without them every page waits.

```sh
pct exec <batch-ct> -- /usr/local/bin/usnm-ingest-run --command ocr-enqueue -- --pages sn83045462_1890-05-03_ed-1_seq-7,... \
  --reason bulk --plan pilot-german [--batch nbu_gage] [--dry-run]
```

`ocr-requeue` requeues dead letters by cause (`dequeue_count`, `invalid` with kind, `permanent`, `unroutable`), skipping pages queued or imported since, or whose latest dead letter has another cause:

```sh
pct exec <batch-ct> -- /usr/local/bin/usnm-ingest-run --command ocr-requeue -- --cause dequeue_count [--since 2026-10-20] [--dry-run]
```

`ocr-withdraw` takes a seed plan out of the queue: it records every outstanding bulk page the plan queued as `withdrawn` in the ledger. The seeder then stops counting those pages against the window and does not send them again under that plan; another plan may queue them. It writes only the ledger. Each queue message stays until a claim reads it, finds no outstanding row and deletes it, and until then the seeder leaves those messages out of `queue_ready` (`withdrawn_queued`). With `USNM_OCR_HANDOFF_URL` it reads the controller's held-pages lists, keeps each settled page (`kept.controller_settled`) and stops without writing if the lists cannot be read. Nothing records a page a controller has claimed but not yet settled, so use it only for a plan no controller is claiming (for example a language every plan skips). A plan never sends a page withdrawn from it again, even after another plan queued and withdrew the same page, and a damage-source plan goes through the finished units of a title once more after a page of that title is withdrawn from another plan (one pass per withdrawal, recorded under the plan's `reconsidered/`). A result that arrives later for a withdrawn page is not imported: `ocr-sync` quarantines it as `not_requested`, so withdrawing a claimed page does not keep its result. Run it with `--dry-run` first; it prints the page counts by language:

```sh
pct exec <batch-container-id> -- /usr/local/bin/usnm-ingest-run --command ocr-withdraw -- --seed-plan <plan> [--dry-run]
```

`ocr-readings-import` takes page readings made outside the queue: Claude Haiku's block readings of scans the lake holds, as a JSONL package of one page per line (`usnm_ocr_local::readings::Reading`). It checks each page as `ocr-sync` will, that the published batch holds the page, and that the scan archive's sidecar for the page names the scan it was read from (image URL and sha256). A page with no sidecar is refused as `no_scan`, one read from another scan as `other_scan`. `--scans` names a set of the archive (`<archive>/keep`; repeat it for `buffer`) or a copy of its `.jp2.json` sidecars in the same folders. With `--apply` it writes a ledger row for a page that has none and puts each page's ALTO and part in `ocr-out`, and the next `ocr-sync` imports them. It does this for up to 500 pages at a time under the `ocr-sync` lock, so an `ocr-sync` due meanwhile waits for it. A page already waiting for OCR, under any plan, keeps its row and is answered with the reading; if BOINC reads it too, a result that comes after the import is not published. When both are in `ocr-out` at the same `ocr-sync`, both are imported and the release takes the one with the lower damage rate, as for any page with two reads. A page whose OCR is settled is left out (`prior_work`), also when the ledger still has it waiting but the BOINC controller's held-pages lists have it; those are read from `USNM_OCR_HANDOFF_URL`, and the run stops if it can't read them. Only titles whose languages are all in `ocr/engines/claude-languages.toml` are accepted. The readings have a box per block and no word positions. A run stops before it reserves any page of a group if `ocr-out` already holds other bytes under one of their names. A run that stopped can be repeated with the same package and plan. To take the readings back, write a revocation for node `haiku-readings` (see "Revocation" below).

Put the package in the ingest state directory of the batch container (home-infra's `scripts/lab/usnm-ingest-run.sh` names it): `usnm-ingest-run` gives the command its own `/tmp` and `/var/tmp`, so it can't see a file there. `--apply` needs the `usnm-ingest-run` of 24 December 2026 or later (home-infra #389). An older copy leaves `ocr-out` and the ledger read-only for this command, and the run fails with "Read-only file system" before it writes anything. Run it without `--apply` first:

```sh
pct exec <batch-ct> -- /usr/local/bin/usnm-ingest-run --command ocr-readings-import -- --package <state-dir>/<file> --scans <dir> --plan <plan> [--apply]
```

The command prints its result as a formatted JSON object. `refused` should be empty before you add `--apply`; `written` is then `fresh` plus `waiting`. One `ocr-sync` run may not import all of them.

**Seeding** ([12 §12.5 Step 10](../design/12-onprem-ocr-pipeline.md)) is off while `USNM_OCR_SEED_PLAN` is empty. Each run ranks (batch, title) units by damage over 0.1 from Step 6's tables (run `ocr-damage` first; it refuses without them) and queues pages at or above `USNM_OCR_SEED_MIN_DAMAGE` (default 0.25) in issue order.

- **Window.** At most `USNM_OCR_BULK_WINDOW` bulk pages outstanding (ledger or queue count, whichever is larger), topped up when `ocr-bulk` falls below `USNM_OCR_BULK_REFILL_BELOW` (default half). Window 0 (default) is two days at last week's import rate, at least 500. Manual enqueues count toward it but aren't limited. The queue count leaves out messages for pages in a language the run does not seed (#2438): `queue_ready` is `queue_depth` less `settled_hidden` (below) and `other_languages`, the bulk pages the ledger has outstanding in a language outside `USNM_OCR_SEED_LANGUAGES` with no result since they were queued and not settled. Such a message stays on `ocr-bulk` until a plan claims its language, so it is not work a refill can add to. The seeder knows its own languages, not the plans' claims, so `USNM_OCR_SEED_LANGUAGES` should name only languages a running plan claims. If such a page's message has already left the queue, the count is a little low and the ledger's count still bounds the window. Both seed log lines report `other_languages`.
- **Visible target.** `USNM_OCR_BULK_VISIBLE_TARGET` or `--bulk-visible-target N` (`ocr-seed` and `ocr-sync`, off by default) replaces the refill check: a run tops `ocr-bulk` up to N messages a claim could take now, at most 10,000 pages a run, and the window limits only the pages the ledger has outstanding. Use it where a plan claims pages for days: a claimed page's message stays on the queue, hidden, until its result is in, so the message count stays high while nothing is left to claim. Visible messages count whatever their language. It needs a PostgreSQL queue; on another one the run fails. The report has the count as `queue_visible`.
- **Filters.** `USNM_OCR_SEED_LANGUAGES` (ISO 639-3, default `ces,deu,eng,pol,rus,srp`; MARC `ger` reads as `deu`), `USNM_OCR_SEED_BATCHES`, `USNM_OCR_SEED_YEARS` (`1890` or `1850-1919`), `USNM_OCR_SEED_MAX_PAGES` (budget), `USNM_OCR_SEED_PILOT` (one language or batch list, budget at most 10,000), `USNM_OCR_SEED_SKIP_AMERICAN_STORIES` (off; skips pages whose American Stories text scores under the minimum).
- **Skips and retries.** Japanese titles, ledger pages and duplicate copies another batch wins are skipped. A page outstanding 14 days or dead-lettered `dequeue_count` is requeued at most 3 times; `unroutable` after 6 hours, doubling to 48; `not_sent` next run.
- **Settled pages (#1754).** With `USNM_OCR_HANDOFF_URL` (a read-only view of the controller's hand-off state as the batch container sees it, written by `scripts/onprem/ingest-env.sh --handoff <dir>`; the controller writes the lists on its own host since #1367, not to the exchange account's `boinc-handoff`), the seeder reads the BOINC controller's `scheduler/held-pages/` lists ([batch scheduler](../boinc/server/batch-scheduler.md)): the pages whose work is settled for good (published, or kept by a held trust scope, archived or not). It leaves them out of the window count (`settled_held` in the report) and never queues one again, however long it has had no result (`skipped.settled_held`), because a second message for such a page is claimed as new work and stops the controller's tick. It also leaves them out of the queue depth compared with the refill threshold: `settled_hidden` is the settled pages queued less than 21 days ago, whose messages may still be hidden on `ocr-bulk` and counted in its depth. The 21 days are the 14 a page can wait to be claimed plus the longest claim lease, 7. A claim deletes a settled page's message once its lease ends, so older pages aren't discounted; inside the bound a few already-deleted messages may be discounted too. Pages in flight or failed are on no list and are untouched. If the lists can't be read (`settled_unreadable`), pages that timed out aren't queued again that run (`skipped.settled_unknown`); new pages and other retries go on. Unset, nothing is treated as settled. In production the view is `ocr-out/boinc-held-view` on the lake (`--handoff /srv/usnm-lake/ocr-out/boinc-held-view`): the BOINC host's `usnm-boinc-held-view.timer` ([`boinc/scripts/onprem/held-view/`](../../boinc/scripts/onprem/held-view/)) publishes the controller's `scheduler/held-pages/` lists there every 15 minutes as one file per plan, so a page settled since the last run is read one run later. It reads a plan's parts under that plan's hand-off locks, held only for the read, and a plan whose locks are busy or whose parts are not one complete write keeps its last file (the unit's JSON line names it under `busy` or `refused`, and a refusal fails the unit). The unit never removes part files that the earlier file-by-file copy left in the view (`<stem>.<NNNN>.json`): it counts them under `legacy` and fails while any remain, and they read as settled pages until they go. Remove them by hand once, after the unit's first run has written each plan's one file, with the seeder's timer on the ingest host stopped and no seed run active, because a seed run skips a listed file that has gone since its listing. The directory is read-only by use, not by mount: nothing but that unit writes it. Never point the variable at a copy that is no longer refreshed, since stale lists read as fewer settled pages (#1613). The seeder's two log lines ("ocr seed finished" and "ocr-bulk is full enough; nothing seeded") say which case a run was in with `held_lists`: `off` when the variable is unset, `read`, or `unreadable`. A `settled_held` of 0 next to `off` means the lists weren't read, not that no page is held (#1613). After setting the variable, check both in the next seed log line: `held_lists` should be `read` and `settled_held` above zero, since an empty directory reads as no settled pages.
- **State.** `curated/ocr-local/seed/rank/` and `curated/ocr-local/seed/plans/<plan>/done/`. A run that times out before ranking every batch queues nothing new; the next run continues the ranking.

**From fetched scans** (Step 11, #368). `USNM_OCR_SEED_SOURCE=fetched` takes new pages from the keep set of `audit/damage/v2/prefetch/<version>/manifest.parquet` (`USNM_OCR_SEED_MANIFEST`, default the published version) in fetcher order (German before the 1920s first, each issue together), filtered by the plan's languages, years and damage, and limited to the newest list in `ocr-out/fetched/<version>/`. The scan fetcher's host publishes that list from the scan server's index with `usnm-ocr-worker publish-fetched` (#1056); the list only narrows the manifest, so it can't add a page. Window, budget, ledger, retries and skips are as above. `USNM_OCR_SEED_FETCHED_SETS=keep,buffer` (default `keep`) also takes the buffer set, the English pages outside the worst batches ([ADR-0015](../design/adr/0015-onprem-ocr-workers.md) decision 9), after the keep set, worst damage first; they still have to be on the fetched list.

**Fetched English pages the manifest left out.** About 744,000 English pages are on the fetched list but not in `pages-v20261010-2`, because their damage is at or below the manifest's minimum or they have no rate. Their scans are on disk, so they can be read without another fetch. Build their manifest once, in the curated store:

```sh
usnm-ingest ocr-prefetch-manifest --version pages-v20261010-2 --unselected
```

It writes `audit/damage/v2/prefetch/pages-v20261010-2-unselected/` (`--name` to change it): every page of the version's damage tables at or below `--min-damage` (which must match the base manifest's), and pages without a rate (stored as NaN, whatever their decision), less any page the base manifest holds. Copies are handled as for the base. It reads the base manifest and refuses to run without it, a partial build or a name equal to the version; it never writes to the base's folder. `summary.json` records `selection` (`unselected-v1`), `base_manifest`, its SHA-256, `min_damage`, `base_pages_dropped` and `unrated`. `--exchange-url` isn't needed: the scans are already fetched.

The seeder reads the manifest's selection tag. For an unselected manifest it takes every page regardless of set and of `USNM_OCR_SEED_MIN_DAMAGE`, worst damage first, and pages without a rate (`und`, `no_text`) last, with no score in their messages. The damage tables have no LoC word confidence, so the order is by damage rate alone. The fetched list is still the base version's, so set `USNM_OCR_SEED_FETCHED_LIST` to it. The settings for the plan:

```sh
USNM_OCR_SEED_SOURCE=fetched
USNM_OCR_SEED_PLAN=fetched-eng-unselected-20261215
USNM_OCR_SEED_LANGUAGES=eng
USNM_OCR_SEED_MANIFEST=pages-v20261010-2-unselected
USNM_OCR_SEED_FETCHED_LIST=pages-v20261010-2
USNM_OCR_SEED_MAX_PAGES=2000
```

Preview with `ocr-seed --dry-run` first; the report's `fetched` block has `selection`, `unselected_pages`, `unrated_pages` and `on_list`. Import gates are unchanged: each page's output is checked and imported as any other, and the scan gate, window, ledger, frozen list and settled pages apply as above. A page held under a different batch on the fetched list than the copy the manifest kept isn't on the list, so it isn't queued.

**Frozen pages.** Off while `USNM_OCR_SEED_FROZEN` is empty. It pins the SHA-256 of a TSV at `curated/ocr-local/frozen-pages/<sha256>.tsv`: a header row whose first column is `page`, then one LoC page key (`lccn/date/ed-N/seq-N`) per row; other columns are ignored. Seeding never queues a listed page, new or as a retry, from either source, and counts it under `skipped.frozen` (a dry run lists them in `frozen.pages`). A missing list, a hash mismatch or a bad row fails the run. Studies use it for held-out test pages; manual enqueues are unaffected.

**Superseding by verified third-party OCR** (#811). Off while `USNM_OCR_SEED_SUPERSESSION` is empty. Store a reviewed list with `usnm-ingest ocr-alternate-supersession --list list.json` (checks entries, prints its SHA-256), pin the hash in a settings PR and rewrite the on-prem settings file. Seeding then rechecks each listed page and skips it as `superseded_alternate`; a missing list or hash mismatch fails the run, and revoked, baseline or unverifiable selections queue normally. Manual enqueues and retries are unaffected ([note](../notes/2026-11-05-loc-alternate-supersession.md)). `usnm-ingest ocr-alternate-accounting --supersession <sha256>` reports read-only which listed pages are avoidable, imported, in flight, settled or unverified ([accounting note](../notes/2026-11-05-loc-supersession-accounting.md)).

`ocr-seed` runs seeding alone; flags override settings and `--dry-run` prints the JSON plan. It takes the same lock as `ocr-sync` and waits up to 15 minutes for another holder (a dry run takes no lock). For a pilot, preview then set:

```sh
pct exec <batch-ct> -- /usr/local/bin/usnm-ingest-run --command ocr-seed -- --dry-run --seed-plan pilot-deu --seed-pilot \
  --seed-languages deu --seed-years 1850-1919 --seed-max-pages 3000 --bulk-window 1000
scripts/azure/settings.sh --env prod --key USNM_OCR_SEED_PLAN --value pilot-deu
scripts/azure/settings.sh --env prod --key USNM_OCR_SEED_PILOT --value true
scripts/azure/settings.sh --env prod --key USNM_OCR_SEED_LANGUAGES --value deu
scripts/azure/settings.sh --env prod --key USNM_OCR_SEED_YEARS --value 1850-1919
scripts/azure/settings.sh --env prod --key USNM_OCR_SEED_MAX_PAGES --value 3000
scripts/azure/settings.sh --env prod --key USNM_OCR_BULK_WINDOW --value 1000
scripts/azure/provision.sh --env prod
# The batch container reads its own copy of the settings: write it again.
# It writes the whole file. Save it, compare it with the installed one, then install it.
scripts/onprem/ingest-env.sh --env prod --curated <local curated dir> --handoff <held-pages view dir> \
  --queue 'postgres://<queue host>/<database>?user=<role>&sslcert=<client.crt>&sslkey=<client.key>&sslrootcert=<ca.pem>' \
  --ocr-out <local ocr-out dir> --quarantine <local quarantine dir> > ingest.env
ssh root@<proxmox-host> pct exec <batch container id> -- cat /etc/usnm/ingest.env | diff - ingest.env
ssh root@<proxmox-host> /root/batch-ct-ingest.sh --env-file - < ingest.env
```

Install the file only when every line `diff` shows is one you mean to change: the first comment line carries the time and always differs, and a line the installed file has for a reason (a local reference store, say) needs its flag or an edit to `ingest.env` first.

`--queue`, `--ocr-out` and `--quarantine` go together and write the on-prem form of `USNM_OCR_QUEUE_URL`, `USNM_OCR_OUT_URL` and `USNM_OCR_QUARANTINE_URL`: the PostgreSQL queue ([`scripts/onprem/queue/README.md`](../../scripts/onprem/queue/README.md)) and two local directories as the batch container sees them (#2532). The queue URL is the client-certificate form only; the script refuses one with a password, because the file is not a secret. Without the three flags the script writes the Azure exchange account's endpoints from the stack's outputs, which is right only for a stack that still uses that account. `--reference <dir>` writes a local directory as `USNM_REFERENCE_URL` in place of the lake's `reference` container. `--handoff` is described under "Settled pages" above; without it the file has no `USNM_OCR_HANDOFF_URL`.

**Quarantine.** Rejects stay 30 days as `rejects/<run>/<source path>` (dead letters `rejects/<run>/deadletter/<message id>.txt`) with a `.reason.json` (reason, source, ETag, size, creation time; never content; oversized sources get only the record). Read them with an operator's own sign-in from an allowed IP (the firewall allows the node IPs and the subnet). After a fix, put one reason's rejects back where they came from; the same run checks them again:

```sh
pct exec <batch-ct> -- /usr/local/bin/usnm-ingest-run --command ocr-sync -- --from-quarantine --reason not_requested
```

Reason codes: `name`, `part_too_large`, `part_unreadable`, `rows`, `issue_mismatch`, `alto_missing`, `alto_too_large` (checks 1 and 2); `not_requested`, `batch_mismatch`, `reason_mismatch` (3); `text_null`, `text_too_large`, `text_control`, `text_mismatch` (4); `engine`, `engine_tag` (an `ocr_engine` with `image=local`, not printable, or naming Claude when `ocr_source` doesn't, or the reverse), `reason`, `batch_unpublished`, `title_unknown`, `title_japanese`, `image_url`, `engine_language` (a `usnm-xiaomi` row for a language `ocr/engines/xiaomi-languages.toml` does not list, which is every language until it does, or a `usnm-claude-haiku` row for a title with a language `ocr/engines/claude-languages.toml` does not list) (5); `alto_*` from the ALTO reader (6); `deadletter_*` for dead letters.

**Gain estimate.** `ocr-sync --report` applies rule v1 (Step 9) to stored scores without importing and writes `curated/ocr-local/report/<run>.json` (considered, replaced, reasons LoC's text stays, by language and engine):

```sh
pct exec <batch-ct> -- /usr/local/bin/usnm-ingest-run --command ocr-sync -- --report
```

Like a release, the report drops the rows the database's holds drop, so it needs the quality database (`USNM_QUALITY_DSN_FILE`) and stops without it. To estimate without the holds, add `--no-db-holds`.

**Alerts** (with alert emails). `USNM_OCR_SYNC_ALERTS` (on in prod with `USNM_OCR_SYNC_ONPREM`; #1139) deploys three log alerts on the environment's workspace from the run's Application Insights metrics (`infra/modules/ocr-sync-alerts.bicep`), so the batch container needs no agent. Each costs $0.50 a month, and each email's `Detail` gives the relevant time or day:

- `usnm-ocrs-failed-alert-<env>` (severity 2, every 15 min): `ingest.command_failures` for `ocr-sync` in 30 minutes; the error is in the journal. Needs `usnm-ingest` from #1139 or later (`batch-ct-ingest.sh --install`); the other two work with any release.
- `usnm-ocrs-stale-alert-<env>` (severity 2, every 15 min): no `ocr.out.oldest_age_s` for over 2 hours (2 h 20 min): a stopped timer, down container, killed run or lost telemetry.
- `usnm-ocrs-backlog-alert-<env>` (severity 3, hourly): oldest part over 72 hours (`ocr.out.parts_left` has the count). On the Azure exchange account, `ocr-out` deletes blobs 30 days after last change, so an old backlog is lost.

The Azure job instead uses `usnm-ingest-job-failed-alert-<env>` (severity 2; #308) and the backlog alert.

## Our OCR in releases (#296)

With `USNM_OCR_LOCAL` (`--ocr-local`), a release compares `curated/ocr-local/` text with LoC's on the batches it indexes and uses ours where rule v1 prefers it ([12 §12.5 Step 9](../design/12-onprem-ocr-pipeline.md)). Off by default, and then nothing in `ocr-local` is read. No new grant is needed.

```sh
scripts/azure/settings.sh --env prod --key USNM_OCR_LOCAL --value true
scripts/azure/provision.sh --env prod
```

- **Scope.** The weekly delta applies it to batches it indexes; published batches only at a [full rebuild](rebuild-and-index-storage.md#full-rebuild). Main-index releases log `our OCR in ocr-local` and, with published batches, `pages of ocr-local that would replace LoC's text in published batches`. Japanese-overlay-only releases read nothing. `ocr-sync --report` ([above](#ocr-pickup-ocr-sync-296)) estimates without a release.
- **Records.** `reference/<version>/ocr_local.json` (rule and metric versions, parts, pages considered/replaced/kept by reason, language and engine, revocations), `ocr_local_pages.bin`, the manifest's `built_from.ocr_local` and the build record's `features.ocr_local`. Hits on those pages show "Our OCR" with an unhighlighted viewer link; the Japanese overlay wins where both apply.
- **Inputs.** `ocr_local.json` keeps sorted `inputs` (each part's path, length and SHA-256 of decoded bytes), hashed by the manifest. They cover this run only; keep the immutable parts to reconstruct selection. Different bytes at the same path across batches stop the release. Finishing checks the per-batch input digest in the original JSON log; for an older interrupted run without it, finish with the original binary.
- **Revocation.** A create-only `curated/ocr-local/revoked/<stamp>.json` with `reason`, `reference` and at least one of `node`, `engine`, `run`, `from`, `to`, or `column_cut_reread` ([below](#column-cut-re-reads-2122)) (every field given must match) drops matching rows from the next release of their batches; published text stays until a full rebuild. An unreadable file stops the release.
- **Off.** Clearing the setting stops new replacements; deltas still carry `ocr_local_pages.bin` forward, and the next full rebuild without it restores LoC's text.

### Column-cut re-reads (#2122)

A page on a column-cut plan's pinned re-read list ([batch scheduler](../boinc/server/batch-scheduler.md#re-reading-pages-another-plan-read-whole)) is read again with the cut, and its stored row carries the list's sha256 as `column_cut_reread`. The whole-page reading stays stored beside it. At release, a marked row wins its page over every unmarked reading, whatever their damage rates. Between two marked rows of a page the usual rule decides: the lower damage rate, then the newer. A page with no marked row is chosen as before. Rule v1 then compares the chosen row with LoC's text as for any page, so a cut read that is not better than LoC's still keeps LoC's text. The release trusts the marker as stored and does not check the page against the list again. Only the controller writes it: `ocr-enqueue --column-cut-reread` puts the sha256 on the page's ledger row, the bridge refuses a worker's ALTO that already carries the `usnm_column_cut_reread` note and adds the note only to a cut job whose record has the sha256, and `ocr-sync` stores the note only when it equals the outstanding ledger row's mark and the part came from a BOINC node. Any other note is rejected as `column_cut_reread`. This is a check against the ledger, not a signature: a writer to `ocr-out` could still forge the output of an existing re-read reservation under a BOINC node's name, as it could forge any page's text. `ocr-sync --report` picks rows by the same rule as the release, after dropping the rows the release's revocation files and database holds drop; `--no-db-holds` skips the holds, and pages with every row revoked are counted as `revoked`.

Rolling a re-read back. Holds and revocations drop rows before the choice, so once a cut read is held or revoked the page's other readings compete again and its old reading is served.

- **One page:** a hold on the cut read's node.

  ```sh
  usnm-ingest holds add --doc-id <doc id> --node <the cut row's node> \
    --reason 'column-cut re-read worse than the old read (#2122)' --created-by <who>
  ```

  A hold names the node or the engine, not the cut, so it takes every reading of the page by that node (or engine). When the old reading came from the same node and engine, the hold takes both and the page falls back to LoC's text. Use the page form of the revocation file below instead. Remove the row to give the cut read back ([holds](../ocr/revoke-page-list.md#holding-a-single-pages-reading)).

- **The whole list:** a create-only `curated/ocr-local/revoked/<stamp>.json` with `reason`, `reference` and `column_cut_reread` set to the list's sha256. It matches only rows marked under that list. With `doc_ids` (and `at` and `source`, as for any page list) it takes only those pages' cut reads, which is the one-page form when a hold would take too much.

  ```json
  {"reason": "roll the column-cut re-read list back", "reference": "#2122",
   "column_cut_reread": "<the list's sha256>"}
  ```

When each reaches the index: both apply at the next release that indexes the page's batch, a weekly delta for a new batch or a full rebuild. Neither changes a published batch sooner. That is also when the cut read itself reaches a published batch, so a re-read rolled back before the next full rebuild was never served there. The hold needs no upload: the release reads it from the database. A held or revoked re-read keeps its stored row. Deleting the hold row serves it again from the following release. A revocation file is create-only and stays.

### Re-read pages into search (#1415)

Re-read text takes the path above. Nothing new goes into the index. BOINC's `usnm_ocr` and line jobs publish to the local `ocr-out`, the hourly `ocr-sync` checks and imports them into `curated/ocr-local/`, and a release with `USNM_OCR_LOCAL` (on in prod) puts our text in place of LoC's page by page: rule v1 for whole pages, `line-merge-v1` for line jobs. Each replaced page's engine and batch, and which stored reading it is, are in `ocr_local_pages.bin`, the counts by reason, language and engine in `ocr_local.json`, and LoC's text stays in the curated store. Published batches change only at a [full rebuild](rebuild-and-index-storage.md#full-rebuild-on-prem). The serving version on 12 November 2026, `pages-v20261026-1`, replaced 21,290 of 25,846 pages considered (`ocr_local.json`): 20,652 German `frak2021` pages, 636 English and 2 French. Re-reads imported since then, BOINC's and Cherokee's line jobs among them, wait for the next full rebuild.

Before that rebuild:

1. Run `quality_gain.py` ([quality app](../boinc/apps/quality.md#measuring-the-gain-1415)) on the replica and attach `cells.csv` to #1415. A stopped cell gets no new re-reads. Its pages already read still face rule v1, which keeps LoC's text unless ours is at least 0.05 better.
2. Hold German out of publishing until it's calibrated (#835). Every German page read so far is engine `tesseract/5.5.0 frak2021`, so a revocation with `"engine": "tesseract/5.5.0 frak2021"`, reason and reference `#835` keeps LoC's text on those pages. It is create-only and leaves the rows in place for later. The 20,652 German pages already in `pages-v20261026-1` keep our text until that rebuild.
3. Run `ocr-sync --report` for the count rule v1 would replace, by language and engine.
4. Time the rebuild outside other index publish windows. A main merge that touches `crates/`, `web/` or Dockerfiles redeploys the prod API, so hold those during the publish.

The first pages to land: Cherokee's 190 admitted _Phoenix_ pages (`line-merge-v1`, #1621) and the BOINC `usnm_ocr` re-reads in `ocr-local`. The 17 accepted Japanese pages of #296's 42 targets go through the `ocr-ja` overlay at the same release. The 18th, `sn83025522_1944-11-08_ed-1_seq-8`, still had no accepted result on 12 November.

## The OCR dashboard on the LAN (#296)

`usnm-ocrdash` summarizes acquisition, local OCR, volunteer compute, evaluation and publication on an access-controlled internal endpoint ([12 §12.2.5](../design/12-onprem-ocr-pipeline.md#1225-the-lan-dashboard)). Pipelines sit under the summaries; Operational details (workers, batches, pages, queues, hosts, provenance) start collapsed. Phones get step cards instead of SVG maps and tables. Data: `/api/view.json`, and per panel `/api/hosts.json`, `/api/fetch.json`, `/api/nodes.json`, `/api/next.json`, `/api/ocred.json`, `/api/throughput.json`. DNS, TLS, containers, access rules, source URLs, mounts and host-stat collectors belong to infrastructure tooling.

**Counts.** Summaries use fresh reports, not one pipeline percentage. BOINC counts are assigned or unsent replicas, not pages or devices. The evaluation card groups assignments by purpose; campaign readiness and acceptance aren't connected to it. Catalog counts cover imported evidence only. Missing evidence is unknown, never zero, and snapshot time is shown apart from evidence age.

**Rates.** Every active box shows a rate or "rate unknown".

- Fetch rates are last-hour completions shared across keep and buffer.
- Worker rates are last-hour successes across both sets.
- Serial Set throughput is a run-to-date average, not an upload rate.
- The queue, `usnm_ocr`, assigned and validation boxes use the step throughput counters.

Don't add repeated rates together. Queue stock and BOINC assignments are stock, not rates. Steps without telemetry say "not tracked here", and user-driven priority queueing is marked "not built". The dashboard doesn't query Azure ingest, release or search.

**Diagrams** are inline SVG in `crates/usnm-ocr-dash/src/diagrams/`. When the pipeline changes, edit the SVG and the answers in `diagrams.rs`; tests check XML, markers, unique ids, freshness, rate units/scope and that no private addresses or internal host names appear.

### Step throughput (#704)

Per step: the last full hour, last 24 hours, seconds per page, known limit and a week of 4-hour bars; then valid, inconclusive, invalid, error and waiting results for `usnm_ocr`, `usnm_quality` and `usnm_qwen` (replicas; #1420) and controller phases. At `/api/throughput.json` and `throughput` in `/api/view.json`. The scan fetch comes from the fetch index; other sources run `scripts/ocr-node/throughput-collect.py` and PUT hourly counts to `/api/throughput/<source>`, accepted only from the configured address (`--throughput-push <source>=<host>` / `USNM_OCRDASH_THROUGHPUT_PUSH`).

| Source       | Runs on                        | Reads                                                                                                      | Gives                                                                                        |
| ------------ | ------------------------------ | ---------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| `controller` | the priority controller's host | its journal                                                                                                | ticks passed and failed, tick and phase seconds, pages claimed and collected                 |
| `ship`       | the quality shipper's host     | the shippers' and result loaders' journals                                                                 | pages shipped, staged, submitted and loaded                                                  |
| `boinc`      | the BOINC server               | two bounded aggregate queries on `result` and `workunit`, and podman start/died events for step containers | results by outcome, workunits with a canonical result, device seconds, bridge lock hold time |
| `batch`      | the host that runs `ocr-sync`  | `usnm-ocr-sync.service`'s journal                                                                          | pages in committed imports, rejected parts, dead letters, `ocr-bulk`'s depth at each run     |

Collectors recompute whole hours, so reruns correct rather than add. The `boinc` queries are read-only, aggregate-only and stop at 20 seconds each; run it with `USNM_THROUGHPUT_HOURS=72` (quorums settle late) and journal sources with 3. Backfill once with `--hours 336` (`db_purge` keeps results 30 days). History is `throughput.json` in the state directory (two weeks, a few hundred KB). Uncovered hours are unknown. A source silent 45 minutes is stale, and its rates turn unknown as the hours pass. `usnm_quality` and `usnm_qwen` count workunits, not pages, while their load rows count pages. Lock hold time covers step containers only, so it is a minimum: the result loaders and native Qwen submission hold the lock without a container.

**Collected against imported.** The `controller` source's collected count (`ocr_collect_pages`) used to add up `newly_published` from the summary line of each controller tick that finishes, which missed the pages of a tick that fails or never ends, and the draining plans' ticks (their own unit, `usnm-boinc-drain.service`). From 5 November 18:00 to 6 November 13:00 ET, 3,626 pages were imported and the ticks counted 400 (the collect phase ran 101 times, 94 without failing, and 13 of the 20 hours had no tick finish; #1784). The scheduler now logs a `boinc_batch_collected` line (plan, the tick's start time and `pages`, the pages that collect left published) as soon as collect ends, and the collector counts those. The line also carries the plan's cumulative `published`. A finished tick adds its `newly_published` less the pages from collect lines whose tick started from that same baseline (the line's `previous`; no tick since moved it), so a page is counted once, including one a failed tick collected; pages settled by hand or archived follow the scheduler's own baseline, and an older controller that logs no collect lines counts `newly_published` as before. The collector reads every unit that runs a plan's tick, in both layouts, by journal unit pattern, so no plan is named: `usnm-boinc-priority-controller.service`, `usnm-boinc-priority-controller@*.service`, `usnm-boinc-native-feed@*.service` and `usnm-boinc-drain.service`; a plan whose unit is gone keeps counting while its journal lasts. The count changes once the controller host runs the updated `batch_scheduler.py` (its `/opt/usnm` checkout) and the host that runs the `controller` source runs the updated `scripts/ocr-node/throughput-collect.py` (`/usr/local/bin/usnm-throughput-collect`, started by `usnm-throughput-collect.service`); hours before the scheduler update stay as they were unless a plan's ticks finished. The `batch` source's imported count (`ocr_import_pages`) is `ocr-sync`'s own log, and `ocr-sync` keeps up (`parts_left` 0 and `oldest_age_s` 0 on every run since 3 November), so imported remains the count to trust until the two agree again. The public page shows imports only.

### BOINC week

The chart of the BOINC server's last seven days comes from `scripts/ocr-node/boinc-week-collect.py`, installed on the BOINC server as `/usr/local/bin/usnm-boinc-week-collect` with `usnm-boinc-week-collect.service` and `.timer` (every five minutes). Settings in `/etc/usnm/boinc-week-collect.env`:

```sh
USNM_BOINC_WEEK_PUSH_URL=http://<dashboard>/api/boinc-week
```

The dashboard takes the push only from the address configured for the `boinc` throughput source (`--throughput-push boinc=<host>`) and keeps the last document in its state directory (`boinc-week.json`). A run by hand with `--out FILE` and no `--push-url` writes the document without sending it. It is at `boinc_week` in `/api/view.json`.

### Corpus data flow snapshot (#704)

The optional "Corpus data flow" panel polls a local metadata-only `corpus-catalog` JSON file (15 s default), served at `/api/pipeline.json` and as `pipeline` in `/api/view.json`. No database, cloud or credentials. Counts come hourly from the throughput history ([14: Current evidence](../design/14-corpus-data-flow.md#current-evidence)) and are not whole-corpus totals; zero can mean no catalog. The producer publishes atomically, covers absent sources with coverage and issues, and never includes OCR text or storage URIs. Set `--pipeline-snapshot` / `USNM_OCRDASH_PIPELINE_SNAPSHOT`, and `--pipeline-max-age-secs` / `USNM_OCRDASH_PIPELINE_MAX_AGE_SECS` (default 900; 1–604800). Open panels and scroll positions survive refresh.

**Input limits.** 1 MiB, schema version 1, producer `corpus-catalog`. Rejected: unknown fields, invalid UTC RFC3339 times, times over 60 s ahead, negative, fractional or over-trillion counts, `verified + missing > locations`. At most 32 coverage strings (128 chars), 64 stages (id 256, label 128, detail 512), 128 issues (code 64, detail 512); no control characters; unique stage ids; unknown counts null.

**Freshness.** The wrapper reports `retrieved_at`, `last_error`, `age_secs`, `stale`, optional `snapshot` and `stage_freshness`. Source `observed_at` sets freshness, not `generated_at` or retrieval time (null is unknown); per-stage `observed_at` overrides it (explicit null unknown, omitted inherits). Stale stage evidence stays visible even when another source was just observed. A bad or missing file keeps the last valid snapshot with an error and hides its live counts; with none, the panel says unavailable and never falls back to worker totals. The diagnostic heading reads "Some evidence old or unknown".

### Publication monitoring

`--publish-status /existing/publish-fetched.json` (`USNM_OCRDASH_PUBLISH_STATUS`) reads a bounded native record or fresh status-mirror envelope for `usnm-loc-publish-fetched.service` and shows its last completion time, result and exit status. Missing, expired or unreadable metadata is unknown, source observation time is not run time, and a successful run doesn't mean new pages. Metadata can vanish across a restart: wait for the next run rather than forcing one. Install a compatible release before adding the setting.

The home-infra v2 transport reads five properties by typed `busctl get-property` (not `GetAll` or `systemctl show`), never invoking the publisher or reading its environment or journal: `Unit.LoadState`, `Unit.ActiveState` (`s`), `Service.Result` (`s`), `Service.ExecMainStatus` (`i`), `Service.ExecMainExitTimestamp` (`t`). `busctl --json=short` returns scalar `data` (Debian 12: `{"type":"t","data":1793191480159818}`), UTC microseconds, zero for none. The timestamp is read before and after the others and active state rechecked; disagreement is unknown. The [collector](https://github.com/tgoodyear/home-infra/blob/d14176e9ba9798930244dfd2716e1fb7d2ff3d51/scripts/lab/ocrdash-source-status-v2.py) and [tests](https://github.com/tgoodyear/home-infra/blob/d14176e9ba9798930244dfd2716e1fb7d2ff3d51/scripts/lab/test_ocrdash_sources.py) need home-infra access; the dashboard checks only the record, so review the collector, run its tests and confirm the API on the source host before deploying.

### Languages table

The "Languages" section of the overview (public and LAN) shows, per language, the pages, the pages with more than one OCR read, the reads per page, the pages with check-site line readings and the first and last year. `scripts/corpus/language_reads.py` writes it from one release: its page counts by detected language (`page_language_baselines.json`, with `page_languages.json` for the pages whose languages differ from their title's; a release built without page languages falls back to the titles' catalog languages, and `counted_by` says which) and the lake files that release read (`ocr_local.json` inputs, `ocr_ja.json` parts), so pages and reads describe the same release and a reading imported later counts from the next one. Its docstring defines each column. A page counts under each language found on it, so a bilingual page counts twice and the rows add up to more than the collection. LoC's OCR is one read wherever LoC has text; each distinct whole-page reading of ours (engine and text hash, `text_status` ok) is another, held readings included. Readings never imported to the lake are not counted. Line readings come from check.usnewsmap.com's public export (`--check-site`): pages with a volunteer task showing a line or word reading of ours (the Yiddish `yidj2` lines, for one). They are a separate column and add nothing to the reads. If the site can't be reached, that column is empty for the run. To regenerate, on any host or dev container with the lake mounted read-only and pyarrow:

```sh
python3 -I scripts/corpus/language_reads.py --release /data/lake/reference/$(jq -r .index_version /data/lake/reference/current.json) \
  --lake /data/lake/curated --out language-reads.json --markdown language-reads.md --check-site https://check.usnewsmap.com
```

It took 30 minutes over NFS on 28 November 2026 (16 files at a time, `--jobs`) and writes the file atomically. `language-reads.md` is the same table in Markdown, to paste. Point the dashboard at the JSON with `--languages FILE` / `USNM_OCRDASH_LANGUAGES`; it reads the file on each view (256 KiB, schema 1, at most 64 rows, plain names only) and serves it at `/api/languages.json`. Unset, the section is hidden; unreadable, it says so.

Daily, `usnm-language-reads.timer` (`scripts/ocr-node/`) runs it on a host with the lake mounted and a Python with pyarrow: `language-reads.sh` reads `index_version` from `reference/current.json` on each run and writes `language-reads.json` and `language-reads.md` to `<lake>/ocrdash/`, the only lake path the service may write. To install it, as root on that host (the unit runs as `usnm`):

```sh
install -d -m 0755 -o usnm -g usnm /srv/usnm-lake/ocrdash   # over an all_squash NFS export, create it on the server, owned by the export's anonymous user
install -d -m 0755 /opt/usnm-language-reads
install -m 0755 scripts/ocr-node/language-reads.sh /opt/usnm-language-reads/
install -m 0644 scripts/corpus/language_reads.py /opt/usnm-language-reads/
install -m 0644 scripts/ocr-node/usnm-language-reads.service scripts/ocr-node/usnm-language-reads.timer /etc/systemd/system/
# only if python3 lacks pyarrow:
echo 'USNM_LANGUAGES_PYTHON=/path/to/venv/bin/python3' > /etc/usnm/language-reads.env
systemctl daemon-reload
systemctl enable --now usnm-language-reads.timer
systemctl start usnm-language-reads.service   # a first run now; journalctl -u usnm-language-reads shows the release it used
```

`ReadWritePaths` doesn't create the output directory, and the wrapper stops if it is missing, so make it first and check `usnm` can write it. The dashboard's container mounts `<lake>/ocrdash` read-only (the directory, not the file, so each replacement is seen), and its environment points `USNM_OCRDASH_LANGUAGES` at `language-reads.json` there. Each run generates both files in its own staging directory inside `<lake>/ocrdash` and then renames them into place, Markdown first; a lock file there keeps runs from overlapping (a second run exits 0). A run whose generation fails keeps the previous pair and leaves its staging directory. If the final rename fails (very unlikely), the Markdown can be one run ahead of the JSON; the JSON the dashboard reads is always a complete file; the table's `generated_at` and `release` say which run and release it is.

### Public view

The public page is the overview only (12 §12.2.5); the operational panels are on the LAN page, under the same overview. `--public-listen` / `USNM_OCRDASH_PUBLIC_LISTEN` (unset by default) adds a plain-HTTP listener for a Cloudflare Tunnel serving only GET and HEAD of `/`, `/healthz`, `/api/view.json`, `/api/pipeline.json`, `/api/fetch.json` and `/api/languages.json`, redacted (no workbook link, host, node or guest names, container numbers, paths, addresses or seed plan), with `Cache-Control: public, max-age=60`. No pushes, no `--allow` check: bind it to loopback or an address only cloudflared reaches. It starts only with `--lab-names` / `USNM_OCRDASH_LAB_NAMES`, the internal host names and domains to replace on that view, comma-separated: the names aren't in this repository, so the dashboard has to be told them.

### Physical cache stock (#368)

For unindexed files and real disk occupancy, run the read-only stock walker on the cache host, repeating with the same work directory until `finished` is true:

```bash
nice -n 19 ionice -c 3 python3 scripts/corpus/scan_stock_inventory.py \
  --scan-root scans --work-dir stock-20261029 \
  --cache-set keep --cache-set buffer --max-entries 1000 --max-seconds 20
```

- Outputs (SQLite checkpoints, `report.json`) are private and outside the cache; nothing in the cache or fetch index changes. The work directory must be yours with mode 0700. The root is identity-checked and pinned. Metadata calls can still block: use an external deadline and quiet I/O windows, and stop rather than compete with a rebuild. A killed slice rolls back.
- Each directory's names go once into a pending queue (at most 10,000; larger fails). Resumes don't replay; a changed pending directory or root fails. An unchanged resume keeps `observed_until`. Schema changes need a new work directory.
- The report splits keep/buffer bytes, distinct page paths, unplaced paths and other entries; inode counts dedupe hardlinks; sizes are logical, not ZFS blocks; symlinks aren't followed. Errors fail explicitly. Counts span an interval, not a snapshot: finished directories aren't rescanned for later arrivals or removals, so use a new work directory for a fresh observation. No checksum, coverage or acceptance is implied.

### Resumable local scan-cache inventory (#704)

For indexes over the single-batch adapter's 10,000-row/16 MiB limits, run on the machine holding the scans, repeating until `finished` is true:

```bash
python3 scripts/corpus/scan_cache_inventory.py \
  --db catalog.sqlite --index scans/index-full.jsonl --scan-root scans \
  --work-dir inventory-20261017 --source local-cache-stat \
  --cache-set keep --cache-set buffer --max-batches 10
```

- Choose cache sets deliberately; the index doesn't encode membership. Nothing is downloaded, hashed or changed. A file of the right size is `present`, **not checksum-verified**; missing or wrong-size copies are observations, not deletion requests. Counts are index rows, **not unique pages or corpus completeness**.
- The first run fixes the index prefix (bytes, inode, SHA-256, protecting **metadata**, not images); resumes re-stream it in reads of at most 1 MiB and fail on any change. The index must stay append-only during a run, and appends are excluded (use a new directory for a later prefix); a final line without newline stays uncovered.
- Slices are at most 256 rows/1 MiB (64 KiB lines), statted per set and ingested transactionally. `--max-batches` limits new slices per run, not the prefix integrity scan. Output reports covered, captured, uncovered and appended bytes, rows, batches and sets.
- Keep the directory on durable storage: raw slices, immutable `batch-*/keep.jsonl` / `batch-*/buffer.jsonl` evidence and atomic `state.json`. Checkpoints advance after every set commits; crashes replay idempotently, and unpublished builds remain as `.interrupted` scratch. A lock prevents concurrent use; don't share the catalog with another inventory job at once.

To rebuild a lost catalog, replay only the evidence into the **same database path**, then resume (resume refuses a missing catalog checkpoint):

```bash
for batch in inventory-20261017/batch-*/keep.jsonl inventory-20261017/batch-*/buffer.jsonl; do
  [ -f "$batch" ] || continue
  python3 scripts/corpus/data_catalog.py --db catalog.sqlite ingest --batch "$batch" || break
done
```

Don't hand-edit checkpoints or evidence.

### Binary updates

A merge to `main` that changes the dashboard goes live by itself. The `ocr worker release` job of `ci.yml` publishes the binary (`usnm-ocrdash` in the `ocr-worker-*` release), and an updater on the dashboard's host, in the infrastructure repository, looks for a new release every 10 minutes. It installs a release only if:

- its commit is ahead of the live one, and the whole CI run of that commit on `main` succeeded;
- the binary matches the release's `SHA256SUMS`, and its build attestation names this repository, `ci.yml`, `main` and that commit;
- the binary differs from the live one in more than the embedded commit, since a release is also made when only the OCR worker changed.

Then it switches to the new version, restarts the service and checks `/healthz`, `/api/pipeline.json`, `/api/view.json` and which binary is running. If a check fails, the previous version comes back and that release is not tried again: fix the problem on `main`, and the next release replaces it. So these are what a change must keep working: the three paths on the public listener, `snapshot` in `pipeline.json`, `generated_at` in `view.json`, and the full commit in the binary (`USNM_GIT_SHA`), which the updater reads without running it. A change to one of them needs the updater changed first.

If CI failed on the commit that changed the dashboard, a later commit that only fixes CI makes no new release. Rerun the failed jobs of the first run once they can pass. The maintainer can pause the updater, roll back or pin a release on the host.

A deploy proves the service answers, not that its evidence is fresh: for a change to a source, look at `/api/nodes.json` and the UI too. To try a change locally, build with `cargo build --locked --release -p usnm-ocr-dash --bin usnm-ocrdash`. After a restart it reads the fetcher's files for a few minutes (about six and a half with 1,983 queued manifests): `/readyz` on the LAN listener answers 503 `warming`, the view's `warming` is set and queue totals are partial. Wait for 200 `ready`. The data-flow observer records `local-ocr-warming` for warm-ups under 30 minutes (scan stages unknown, run not failed) and `local-ocr-unavailable` beyond.
