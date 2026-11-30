"""prep_itpl.py's per-language folder -> tess_pick.py's input, with absolute paths and our reading as tess_alto.

  python3 pick_pages.py --dir OUT/<lang>   -> OUT/<lang>/pick-pages.jsonl
"""
import argparse
import json
import os


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dir", required=True, help="one language's folder from prep_itpl.py (OUT/it, OUT/pl)")
    d = os.path.abspath(ap.parse_args().dir)
    with open(os.path.join(d, "pick-pages.jsonl"), "w", encoding="utf-8") as out:
        for line in open(os.path.join(d, "pages.jsonl"), encoding="utf-8"):
            p = json.loads(line)
            lccn, date, ed, seq = p["page"].split("/")
            n = int(seq.split("-")[1])
            loc = os.path.join(d, "work", "loc", p["doc_id"] + ".xml")
            if not os.path.exists(loc):
                print("no LoC ALTO:", p["doc_id"])
                continue
            out.write(json.dumps({
                "page": p["page"], "page_id": p["doc_id"], "date": date,
                "source": f"https://www.loc.gov/resource/{lccn}/{date}/{ed}/?sp={n}",
                "label": f"{p['title']}, {date}, page {n}", "alto": loc, "image": "/" + p["scan"],
                "tess_alto": os.path.realpath(os.path.join(d, "ours", p["doc_id"] + ".xml"))}, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
