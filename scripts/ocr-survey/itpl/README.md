# Italian and Polish blind word check: inputs

Builds the inputs for the `it` and `pl` check-site sets `tess-loc-v1`: our held Tesseract readings against LoC's OCR, with the frozen plan on the issue linked from the PR. The tasks themselves come from `edge/check/tools/tess_pick.py`.

1. `prep_itpl.py` draws 150 pages per language from the held #1415 readings (`$HELD/pages.tsv`, a read-only copy of the archive's held results), rotating over title and decade cells. It writes each language's page list and its sha256, links the held ALTO, and extracts LoC's ALTO for the drawn pages from the bulk archives (`lbzip2`).
2. `pick_pages.py` turns each language's list into `tess_pick.py` input, with our reading as `tess_alto`.

```sh
python3 -I prep_itpl.py --held "$HELD" --titles <release>/titles.json --out itpl-v1 --n 150 --seed 1
python3 -I pick_pages.py --dir itpl-v1/it   # and pl
python3 -I edge/check/tools/tess_pick.py --pages itpl-v1/it/pick-pages.jsonl --lang it --set tess-loc-v1 \
  --language-config edge/check/languages/it.json --out-dir itpl-v1/it/out --seed 1
```
