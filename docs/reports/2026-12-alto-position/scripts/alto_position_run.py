#!/usr/bin/env python3
"""Word-position scoring of our ALTO against LoC's and on the gold set (#1438, item 3).

One step per call, each reading only what the one before wrote under --work:

    select   draw the pages (fixed seed) from those that have both readings
    extract  take LoC's ALTO for the drawn pages out of the bulk archives, and
             pack them again as small archives for `usnm-ocr-worker loc-alto-words`
    score    `usnm-ocr-survey alto-position` on each page at each threshold
    gold     Tesseract on the gold set's page images, then `alto-position` and
             `alto-crop --text-is-reference` against the transcriptions
    tables   the report's tables, as Markdown

Every input directory is read only. Needs Python 3.11; `select` also needs
pyarrow, and `gold` needs `tesseract` on PATH. See ../report.md.
"""

import argparse
import collections
import concurrent.futures
import hashlib
import json
import random
import statistics
import shutil
import subprocess
import sys
from pathlib import Path

THRESHOLDS = ("0.3", "0.5", "0.7")
PRIMARY = "0.5"


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def member(doc_id):
    """The path of a page's ALTO in its batch archive."""
    lccn, date, edition, seq = doc_id.split("_")
    year, month, day = date.split("-")
    return f"{lccn}/{year}/{month}/{day}/{edition}/{seq}/ocr.xml"


def our_pages(directory):
    """doc_id -> our newest ALTO file (`<doc_id>.<node>.<stamp>.xml`, or `<doc_id>.xml`)."""
    newest = {}
    for path in Path(directory).iterdir():
        if path.suffix != ".xml":
            continue
        parts = path.name.split(".")
        stamp = parts[2] if len(parts) == 4 else ""
        if parts[0] not in newest or (stamp, path.name) > newest[parts[0]]:
            newest[parts[0]] = (stamp, path.name)
    return {doc_id: name for doc_id, (_, name) in newest.items()}


def select(args):
    import pyarrow.parquet as pq

    sets = {"ocr-local": our_pages(args.ours_local), "ocr-ja": our_pages(args.ours_ja)}
    wanted = set().union(*sets.values())
    # A page LoC delivered in more than one batch is taken from the last by name.
    batch_of = {}
    for path in sorted(Path(args.locstats).glob("*.parquet")):
        for doc_id in pq.read_table(path, columns=["doc_id"]).column(0).to_pylist():
            if doc_id in wanted:
                batch_of[doc_id] = path.stem
    rng = random.Random(args.seed)
    rows = []
    # ocr-local: archives drawn with replacement, each with a chance in proportion to its
    # pages, and the same number of pages from every draw, so each page has about the
    # same chance while the archives to decompress stay few.
    by_batch = collections.defaultdict(list)
    for doc_id in sorted(sets["ocr-local"]):
        if doc_id in batch_of:
            by_batch[batch_of[doc_id]].append(doc_id)
    batches = sorted(by_batch)
    left = {batch: list(by_batch[batch]) for batch in batches}
    draws = rng.choices(batches, weights=[len(by_batch[b]) for b in batches], k=args.draws)
    for draw, batch in enumerate(draws):
        take = rng.sample(left[batch], min(args.per_draw, len(left[batch])))
        left[batch] = [d for d in left[batch] if d not in set(take)]
        rows += [("ocr-local", draw, d, batch, sets["ocr-local"][d]) for d in sorted(take)]
    # ocr-ja: few archives, so a plain random sample of its pages.
    both = sorted(d for d in sets["ocr-ja"] if d in batch_of)
    for d in sorted(rng.sample(both, min(args.ja_pages, len(both)))):
        rows.append(("ocr-ja", -1, d, batch_of[d], sets["ocr-ja"][d]))
    with open(args.out, "w", encoding="utf-8") as out:
        out.write("set\tdraw\tdoc_id\tbatch\tours_file\n")
        for row in rows:
            out.write("\t".join(map(str, row[:4] + (public_name(row[4]),))) + "\n")
    for name, pages in sets.items():
        have = [d for d in pages if d in batch_of]
        print(
            f"{name}: {len(pages)} pages of ours, {len(have)} with LoC's ALTO in "
            f"{len({batch_of[d] for d in have})} archives; "
            f"{sum(r[0] == name for r in rows)} drawn from "
            f"{len({r[3] for r in rows if r[0] == name})} archives"
        )


def public_name(name):
    """The file name with the reader's name replaced by its kind.

    A reading is named <doc_id>.<reader>.<stamp>.xml. The reader is a volunteer
    host id or one of our node names; neither belongs in a published list."""
    parts = name.split(".")
    if len(parts) != 4:
        return name
    parts[1] = "volunteer" if parts[1].startswith("boinc-") else "node"
    return ".".join(parts)


def our_file(directory, name):
    """The reading a selection row names: the page and stamp fix the file."""
    parts = name.split(".")
    if len(parts) != 4:
        return directory / name
    found = sorted(directory.glob(f"{parts[0]}.*.{parts[2]}.xml"))
    if len(found) != 1:
        raise SystemExit(f"{name}: {len(found)} readings match in {directory}")
    return found[0]


def read_selection(path):
    with open(path, encoding="utf-8") as source:
        header = source.readline().rstrip("\n").split("\t")
        return [dict(zip(header, line.rstrip("\n").split("\t"))) for line in source]


def extract_one(batch, doc_ids, archives, work):
    dest = work / "loc" / batch
    dest.mkdir(parents=True, exist_ok=True)
    members = sorted(member(d) for d in doc_ids)
    todo = [m for m in members if not (dest / m).is_file()]
    if todo:
        listing = work / "loc" / f"{batch}.members"
        listing.write_text("".join(m + "\n" for m in todo), encoding="utf-8")
        # --occurrence stops reading once every listed member has been found.
        subprocess.run(
            ["tar", "-xjf", str(archives / f"{batch}.tar.bz2"), "-C", str(dest)]
            + ["--occurrence=1", "-T", str(listing)],
            check=False,
            stderr=subprocess.DEVNULL,
        )
    found = [m for m in members if (dest / m).is_file()]
    small = work / "words-archives" / f"{batch}.tar.bz2"
    # Packed again on every call: an archive left by an earlier call may hold
    # fewer pages than are extracted now.
    small.unlink(missing_ok=True)
    if found:
        small.parent.mkdir(parents=True, exist_ok=True)
        part = small.with_suffix(".part")
        subprocess.run(
            ["tar", "-cjf", str(part), "-C", str(dest), "--owner=0", "--group=0"]
            + ["--mtime=2026-01-01 00:00Z"]
            + found,
            check=True,
        )
        part.rename(small)
    return batch, len(members), len(found)


def drop_stale(work, batches):
    """Remove what an earlier selection left under `work` for `loc-alto-words` to read.

    `loc-alto-words` reads every archive in words-archives, so an archive of a
    batch the selection no longer has would put its pages back in the words
    table. The table itself (words) was made from the earlier archives, so it
    goes too and the next `loc-alto-words` writes it afresh."""
    stale = sorted(
        a for a in (work / "words-archives").glob("*.tar.bz2") if a.name.removesuffix(".tar.bz2") not in batches
    )
    for archive in stale:
        archive.unlink()
    shutil.rmtree(work / "words", ignore_errors=True)
    return [a.name for a in stale]


def extract(args):
    work, archives = Path(args.work), Path(args.archives)
    by_batch = collections.defaultdict(set)
    for row in read_selection(args.selection):
        by_batch[row["batch"]].add(row["doc_id"])
    stale = drop_stale(work, set(by_batch))
    if stale:
        print(f"{len(stale)} archives of batches not in this selection removed")
    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        jobs = [pool.submit(extract_one, b, by_batch[b], archives, work) for b in sorted(by_batch)]
        missing = 0
        for job in concurrent.futures.as_completed(jobs):
            batch, wanted, found = job.result()
            missing += wanted - found
            if found != wanted:
                print(f"{batch}: {found} of {wanted} found", flush=True)
    print(f"{len(by_batch)} archives read, {missing} pages not found")


def run_json(command):
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        return {"error": done.stderr.strip().splitlines()[-1] if done.stderr.strip() else "failed"}
    return json.loads(done.stdout)


def position(survey, reference, hypothesis, threshold):
    out = run_json(
        [survey, "alto-position", "--reference", str(reference)]
        + ["--hypothesis", str(hypothesis), "--min-iou", threshold]
    )
    out.pop("reference", None)
    out.pop("hypothesis", None)
    return out


def score(args):
    work = Path(args.work)
    ours = {"ocr-local": Path(args.ours_local), "ocr-ja": Path(args.ours_ja)}
    rows = read_selection(args.selection)

    def one(row):
        loc = work / "loc" / row["batch"] / member(row["doc_id"])
        hyp = our_file(ours[row["set"]], row["ours_file"])
        out = []
        for threshold in THRESHOLDS:
            keys = {k: row[k] for k in ("set", "draw", "doc_id", "batch")}
            if not loc.is_file():
                out.append(keys | {"min_iou": float(threshold), "error": "no LoC ALTO"})
                continue
            out.append(keys | {"min_iou": float(threshold)} | position(args.survey_bin, loc, hyp, threshold))
        out[0]["ours_sha256"] = sha256(hyp)
        return out

    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool, open(
        work / "position.jsonl", "w", encoding="utf-8"
    ) as out:
        for results in pool.map(one, rows):
            for result in results:
                out.write(json.dumps(result, ensure_ascii=False) + "\n")
    print(f"{len(rows)} pages scored at {len(THRESHOLDS)} thresholds")


def tesseract_output(base):
    """The file Tesseract writes for an output base: the base with ".xml" added.

    Not Path.with_suffix, which would replace ".part" and name a file Tesseract
    never writes."""
    return Path(f"{base}.xml")


def check_image(path, want):
    """Stop unless the page image is the one the frozen manifest hashed."""
    got = sha256(path)
    if got != want:
        sys.exit(f"{path}: SHA-256 {got}, not the manifest's page_image_sha256 {want}")


def gold(args):
    work, root = Path(args.work) / "gold", Path(args.gold_root)
    gold_set = Path(args.gold_set)
    for name, want in (("manifest.jsonl", args.manifest_sha256), ("crops.jsonl", args.crops_sha256)):
        got = sha256(gold_set / name)
        if got != want:
            sys.exit(f"{name}: SHA-256 {got}, not the frozen {want}")
    manifest = [json.loads(line) for line in open(gold_set / "manifest.jsonl", encoding="utf-8")]
    truth = {}
    for line in open(gold_set / "crops.jsonl", encoding="utf-8"):
        crop = json.loads(line)
        truth[crop["crop_id"]] = crop["transcription"]
    loc_alto = {p["file"]: root / p["alto"] for p in json.load(open(args.provenance, encoding="utf-8"))}
    pages, hashes = {}, {}
    for row in manifest:
        pages[row["page_id"]] = (row["source_image"], row["master_size"])
        hashes[row["page_id"]] = row["page_image_sha256"]
    (work / "tess").mkdir(parents=True, exist_ok=True)
    (work / "text").mkdir(exist_ok=True)

    def tesseract(page_id):
        done = work / "tess" / f"{page_id}.xml"
        # Checked whether the ALTO is made now or kept from an earlier call: a kept one
        # was read from whatever image had this name then, so `--work` is for one image set.
        check_image(Path(args.page_images) / pages[page_id][0], hashes[page_id])
        if not done.is_file():
            # Tesseract creates its output file before it has read the page.
            part = work / "tess" / f"{page_id}.part"
            subprocess.run(
                ["tesseract", str(Path(args.page_images) / pages[page_id][0]), str(part)]
                + ["--tessdata-dir", args.tessdata, "-l", "eng", "--psm", "3", "--dpi", "300"]
                + ["-c", "tessedit_create_alto=1"],
                check=True,
                capture_output=True,
                env={"OMP_THREAD_LIMIT": "1", "PATH": "/usr/local/bin:/usr/bin:/bin"},
            )
            tesseract_output(part).rename(done)
        return page_id

    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool:
        list(pool.map(tesseract, sorted(pages)))
    with open(work / "position.jsonl", "w", encoding="utf-8") as out:
        for page_id in sorted(pages):
            for threshold in THRESHOLDS:
                result = position(
                    args.survey_bin, loc_alto[pages[page_id][0]], work / "tess" / f"{page_id}.xml", threshold
                )
                row = {"set": "en-as", "doc_id": page_id, "min_iou": float(threshold)} | result
                out.write(json.dumps(row, ensure_ascii=False) + "\n")

    def crop(row):
        text = work / "text" / f"{row['crop_id']}.txt"
        text.write_text(truth[row["crop_id"]], encoding="utf-8")
        source, (width, height) = pages[row["page_id"]]
        out = []
        for reader, alto in (("loc", loc_alto[source]), ("tesseract", work / "tess" / f"{row['page_id']}.xml")):
            result = run_json(
                [args.survey_bin, "alto-crop", "--alto", str(alto), "--text", str(text)]
                + ["--box", ",".join(map(str, row["box"])), "--text-is-reference"]
                + ["--image-width", str(width), "--image-height", str(height)]
            )
            for key in ("alto", "text", "alto_text"):
                result.pop(key, None)
            keys = {"crop_id": row["crop_id"], "page_id": row["page_id"], "category": row.get("category")}
            out.append(keys | {"reader": reader} | result)
        return out

    with concurrent.futures.ThreadPoolExecutor(args.workers) as pool, open(
        work / "crops.jsonl", "w", encoding="utf-8"
    ) as out:
        for results in pool.map(crop, manifest):
            for result in results:
                out.write(json.dumps(result, ensure_ascii=False) + "\n")
    print(f"{len(pages)} pages, {len(manifest)} crops")


def pooled(rows):
    """The pooled rates of a list of alto-position results."""
    total = collections.Counter()
    for row in rows:
        for key in ("reference_words", "hypothesis_words", "matched", "correct"):
            total[key] += row[key]
        for key in ("substitutions", "deletions", "insertions"):
            total[key] += row[key]
        total["matched_ref_chars"] += row["matched_chars"]["ref_chars"]
        total["matched_char_edits"] += row["matched_chars"]["char_edits"]
        total["text_ref_chars"] += row["text_order"]["ref_chars"]
        total["text_char_edits"] += row["text_order"]["char_edits"]
    div = lambda a, b: a / b if b else float("nan")  # noqa: E731
    return {
        "loc_matched": div(total["matched"], total["reference_words"]),
        "ours_matched": div(total["matched"], total["hypothesis_words"]),
        "same_text": div(total["correct"], total["matched"]),
        "wer": div(total["substitutions"] + total["deletions"] + total["insertions"], total["reference_words"]),
        "matched_cer": div(total["matched_char_edits"], total["matched_ref_chars"]),
        "text_order_cer": div(total["text_char_edits"], total["text_ref_chars"]),
        "loc_words": total["reference_words"],
        "our_words": total["hypothesis_words"],
    }


def median(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else float("nan")


def limits(groups, key, seed):
    """95% limits of a pooled rate, resampling whole groups (draws, or pages) 2,000 times."""
    rng = random.Random(seed)
    names = sorted(groups)
    values = []
    for _ in range(2000):
        rows = [row for name in rng.choices(names, k=len(names)) for row in groups[name]]
        values.append(pooled(rows)[key])
    values.sort()
    return values[49], values[1949]


def pct(value):
    return f"{100 * value:.1f}%"


def position_table(rows, sets, seed):
    lines = [
        "| Pages | Least IoU | Pages scored | LoC words matched | Our words matched "
        "| Matched with the same text | CER in matched words | Position WER "
        "| Median Kendall tau | Median adjacent in order | Text-order CER |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name in sets:
        for threshold in (PRIMARY, "0.3", "0.7"):
            good = [r for r in rows if r["set"] == name and r["min_iou"] == float(threshold) and "error" not in r]
            if not good:
                continue
            p = pooled(good)
            cells = [pct(p[k]) for k in ("loc_matched", "ours_matched", "same_text", "matched_cer", "wer")]
            if threshold == PRIMARY:
                groups = collections.defaultdict(list)
                for row in good:
                    groups[row["draw"] if row.get("draw", "-1") != "-1" else row["doc_id"]].append(row)
                for i, key in enumerate(("loc_matched", "ours_matched", "same_text", "matched_cer", "wer")):
                    low, high = limits(groups, key, seed)
                    cells[i] += f" ({100 * low:.1f} to {100 * high:.1f})"
            tau = median([r["order"]["kendall_tau"] for r in good])
            adjacent = median([r["order"]["adjacent_in_order"] for r in good])
            label = f"**{threshold}**" if threshold == PRIMARY else threshold
            lines.append(
                f"| `{name}` | {label} | {len(good)} | " + " | ".join(cells) + f" | {tau:.3f} | {adjacent:.3f} "
                f"| {pct(p['text_order_cer'])} |"
            )
    return "\n".join(lines)


def tables(args):
    work = Path(args.work)
    rows = [json.loads(line) for line in open(work / "position.jsonl", encoding="utf-8")]
    print("### Agreement with LoC's ALTO\n")
    print(position_table(rows, ("ocr-local", "ocr-ja"), args.seed))
    errors = collections.Counter(
        (r["set"], r["error"]) for r in rows if "error" in r and r["min_iou"] == float(PRIMARY)
    )
    print("\nNot scored:", dict(errors) or "none")
    primary = [r for r in rows if r["min_iou"] == float(PRIMARY) and "error" not in r]
    for name in ("ocr-local", "ocr-ja"):
        good = [r for r in primary if r["set"] == name]
        p = pooled(good)
        share = sorted(r["matched"] / r["reference_words"] for r in good if r["reference_words"])
        quartiles = [share[int(q * (len(share) - 1))] for q in (0.1, 0.25, 0.5, 0.75, 0.9)]
        print(
            f"\n{name}: {p['loc_words']} LoC words, {p['our_words']} of ours; LoC words matched per page, "
            "10th/25th/50th/75th/90th percentile: " + ", ".join(pct(q) for q in quartiles)
        )
    gold_dir = work / "gold"
    if not (gold_dir / "crops.jsonl").is_file():
        return
    gold_rows = [json.loads(line) for line in open(gold_dir / "position.jsonl", encoding="utf-8")]
    print("\n### Gold pages: Tesseract against LoC's ALTO (agreement)\n")
    print(position_table(gold_rows, ("en-as",), args.seed))
    crops = [json.loads(line) for line in open(gold_dir / "crops.jsonl", encoding="utf-8")]
    print("\n### Gold crops: accuracy against the transcriptions\n")
    print("| Reader | Crops | Reference characters | CER | WER | Median crop CER | Crops with no words |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for reader in ("loc", "tesseract"):
        mine = [c for c in crops if c["reader"] == reader and "error" not in c]
        t = collections.Counter()
        for c in mine:
            for key in ("ref_chars", "char_edits", "ref_words", "word_edits"):
                t[key] += c["text_order"][key]
        empty = sum(c["bag"]["alto_words"] == 0 for c in mine)
        cer = median([c["text_order"]["cer"] for c in mine])
        print(
            f"| {reader} | {len(mine)} | {t['ref_chars']} | {pct(t['char_edits'] / t['ref_chars'])} "
            f"| {pct(t['word_edits'] / t['ref_words'])} | {pct(cer)} | {empty} |"
        )
    failed = sum("error" in c for c in crops)
    print(f"\nCrops that failed: {failed}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--step", required=True, choices=("select", "extract", "score", "gold", "tables"))
    parser.add_argument("--work", help="directory for everything this run writes")
    parser.add_argument("--selection", help="the drawn pages (select writes it with --out)")
    parser.add_argument("--out", help="select: where to write the drawn pages")
    parser.add_argument("--ours-local", help="curated/ocr-local/alto")
    parser.add_argument("--ours-ja", help="curated/ocr-ja/alto")
    parser.add_argument("--locstats", help="loc-alto-stats Parquet directory (page to batch)")
    parser.add_argument("--archives", help="LoC's bulk OCR archives, <batch>.tar.bz2")
    parser.add_argument("--survey-bin", help="the usnm-ocr-survey binary")
    parser.add_argument("--seed", type=int, default=1438)
    parser.add_argument("--draws", type=int, default=100, help="select: archive draws for ocr-local")
    parser.add_argument("--per-draw", type=int, default=12, help="select: pages per draw")
    parser.add_argument("--ja-pages", type=int, default=200, help="select: pages of ocr-ja")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--gold-set", help="gold: the frozen set (manifest.jsonl, crops.jsonl)")
    parser.add_argument("--gold-root", help="gold: the directory provenance.json's alto paths are under")
    parser.add_argument("--provenance", help="gold: provenance.json (page file to LoC ALTO)")
    parser.add_argument("--page-images", help="gold: the page images the crop boxes are in")
    parser.add_argument("--tessdata", help="gold: tessdata directory with the pinned eng model")
    parser.add_argument("--manifest-sha256", help="gold: the frozen manifest.jsonl SHA-256")
    parser.add_argument("--crops-sha256", help="gold: the frozen crops.jsonl SHA-256")
    args = parser.parse_args()
    {"select": select, "extract": extract, "score": score, "gold": gold, "tables": tables}[args.step](args)


if __name__ == "__main__":
    main()
