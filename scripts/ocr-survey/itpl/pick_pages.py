"""prep_itpl.py's per-language pages.jsonl -> tess_pick.py's input (absolute paths; our reading as tess_alto).
  python3 pick_pages.py OUT/<lang>  -> OUT/<lang>/pick-pages.jsonl"""
import json
import os
import sys
d = sys.argv[1]
with open(os.path.join(d, "pick-pages.jsonl"), "w") as out:
    for line in open(os.path.join(d, "pages.jsonl")):
        p = json.loads(line)
        lccn, date, ed, seq = p["page"].split("/")
        loc = os.path.join(d, "work", "loc", p["doc_id"] + ".xml")
        if not os.path.exists(loc):
            print("no LoC ALTO:", p["doc_id"]); continue
        out.write(json.dumps({"page": p["page"], "page_id": p["doc_id"], "date": date,
            "source": f"https://www.loc.gov/resource/{lccn}/{date}/{ed}/?sp={int(seq.split('-')[1])}",
            "label": f"{p['title']}, {date}, page {int(seq.split('-')[1])}",
            "alto": loc, "image": "/" + p["scan"], "tess_alto": os.path.realpath(os.path.join(d, "ours", p["doc_id"] + ".xml"))},
            ensure_ascii=False) + "\n")
