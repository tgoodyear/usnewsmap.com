#!/usr/bin/env python3
"""Leave trials of new Tesseract models out of each app's queue on BOINC's server status page.

The production controllers read `usnm_ocr`'s unsent and in-progress counts from that page to decide
how many pages to send. Trials run in the same app but in a batch of their own, 7301, and are not
production's (docs/boinc/apps/trial-models.md). The page's totals of the whole project still count
them.

Run at image build on the pinned source; entrypoint.sh copies the file to the project. Each text
must be there exactly once, so a new BOINC version that changes one stops the build."""
import argparse
from pathlib import Path

PAGE = "user/server_status.php"
# (stock text, replacement)
EDITS = tuple(
    (f"""        $app->{count} = BoincResult::count(
            sprintf('appid=%d and server_state=%d',
                $app->id, {state}
            )
        );
""",
     f"""        $app->{count} = BoincResult::count(
            sprintf('appid=%d and server_state=%d and batch<>7301',
                $app->id, {state}
            )
        );
""") for count, state in (("unsent", "RESULT_SERVER_STATE_UNSENT"),
                          ("in_progress", "RESULT_SERVER_STATE_IN_PROGRESS")))


def patch(html):
    text = (html / PAGE).read_text(encoding="utf-8")
    for stock, replacement in EDITS:
        if text.count(stock) != 1:
            raise SystemExit(f"patch-status-trials: {PAGE}: expected this text once, "
                             f"found it {text.count(stock)} times: {stock!r}")
        text = text.replace(stock, replacement)
    (html / PAGE).write_text(text, encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html", type=Path, required=True, help="BOINC's html directory")
    patch(parser.parse_args().html)
