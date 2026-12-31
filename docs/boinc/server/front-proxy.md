# The BOINC server's front door

A small proxy on the BOINC server host, outside the server container. It serves the job downloads itself and passes everything else to Apache in the container. When the container is replaced for an update, downloads go on, and clients that ask for anything else are told to try again.

**Status: built and tested, carries no traffic.** Moving the public address or the LAN listener to it is a separate step that needs the maintainer's yes.

## Why

Apache in the server container serves the downloads too, so replacing the container cuts every download that is under way. On 26 December 2026 an update did that to a volunteer's computer, and three of its jobs failed their MD5 check.

## What it answers

| Request                                     | Server up | Server away                                                                |
| ------------------------------------------- | --------- | -------------------------------------------------------------------------- |
| `/usnmocr_download/…`                       | The file  | The file                                                                   |
| Scheduler request (`/usnmocr_cgi/cgi`)      | Apache's  | BOINC's own "project is down" reply, with a requested delay of 120 seconds |
| Upload (`/usnmocr_cgi/file_upload_handler`) | Apache's  | 503, which the client tries again after                                    |
| A page of the site                          | Apache's  | 503 with `Retry-After: 120`                                                |

- One kind of download needs Apache: a bundle whose scans are joined on request (`docs/boinc/apps/ocr-bundles.md`, "Bundles from the originals"). It has no file, or while it is being submitted an empty one with a `.joined` marker beside it, so the proxy passes it on, and while the server is away it gets 503. The client then tries again.
- "Away" means that nothing accepts the connection. An error that Apache itself sends is passed on as it is.
- The client chooses the time of its next try: it backs off from about a minute, longer after each failure in a row. The requested delay is the least it waits.
- A request that finds the server away is not held back until the server returns. Debian 12's Caddy (2.6.2) sends a held POST without its body, so a report would arrive empty. `test_front_proxy.py` keeps watch over that.
- The database is not covered. While only the database is down, Apache answers as it does today.

## Parts

In `boinc/scripts/onprem/front/`:

- `Caddyfile`: listens on port 8081, loopback only. `FRONT_PORT`, `FRONT_BACKEND` and `FRONT_DOWNLOAD_DIR` are for the tests.
- `usnm-boinc-front.service`: runs it without privileges. Of the host's files, the process sees only `/usr` and the download directory, read-only, because Caddy follows links: one that leads out of the downloads finds nothing. The LAN listener has a Caddy of its own ([LAN access](onprem.md#lan-access-1357)), because a new certificate restarts that one.

The tests, `boinc/scripts/onprem/test_front_proxy.py`, run the real Caddyfile in front of a stand-in for Apache. They need Debian's `caddy`, or its path in `CADDY`.

## Installing it beside the live server

This changes nothing for clients. As root on the server host, from a directory that holds the two files:

```bash
install -D -m 0644 Caddyfile /etc/usnm-boinc/front/Caddyfile
install -m 0644 usnm-boinc-front.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now usnm-boinc-front.service
```

Then compare a download through port 8081 with the file on disk, and fetch the front page through it. Check too that a link out of the download directory, such as one to `/etc/hostname`, gets a 404, and remove it again.

## Moving traffic

Each step needs the maintainer's yes and is undone by setting the old address again.

1. The LAN listener: `reverse_proxy localhost:8081` in its Caddyfile, then reload it. Watch the project's own computers download, upload and report.
2. The tunnel: the address behind `boinc.usnewsmap.com` from `http://localhost:80` to `http://localhost:8081`.

## Restarting it

Every change of the configuration needs a restart, because Caddy's admin interface is off. A restart is an outage: Caddy stops listening at once, then waits up to ten minutes for the transfers under way, and only then does the new one start. Until then every new download, scheduler request and upload fails to connect, and the client tries again later. A transfer that takes longer than the ten minutes is cut. So change it seldom, and when few downloads are under way.
