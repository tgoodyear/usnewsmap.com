# French, Czech, Russian, Danish, Finnish and Spanish blind word check: inputs

Builds the inputs for the `fr`, `cs`, `ru`, `da`, `fi` and `es` check-site sets `tess-loc-v1`: our held Tesseract readings against LoC's OCR, with the frozen plan on the issue linked from the PR. It follows the Italian and Polish build (`../itpl/`); the tasks come from `edge/check/tools/tess_pick.py`.

1. `prep_newlang.py` draws 150 pages per language from the #835 held-page archive, using an index with one row per held page (`--tsv`, built from the archive's quarantine records). The draw is the `prep_itpl.py` rule: pages rotate over (title, decade) cells, each cell ordered by `sha256(seed:doc_id)`. It writes each language's page list and its sha256, links the held ALTO, and extracts LoC's ALTO for the drawn pages from the bulk archives (`lbzip2`). A drawn page with neither a `.jp2` nor a `.jpg` scan on disk is left out of `pages.jsonl`; there are no reserves and nothing is fetched.
2. `../itpl/pick_pages.py` turns each language's list into `tess_pick.py` input, with our reading as `tess_alto`.
3. `tess_pick.py` builds the tasks (`--no-clips` gives counts only).
4. `edge/check/tools/cap_tasks.py` applies the plan's per-title cap: the title with the most tasks keeps at most as many as all the others together, dropping its surplus in `sha256("cap:" + task id)` order. Its report gives the counts before and after and the sha256 of the capped file.

```sh
python3 -I prep_newlang.py --tsv held-newlang.tsv --held-root "$HELD" --out newlang-v1 --n 150 --seed 1
python3 -I prep_newlang.py --tsv held-spa.tsv --held-root "$HELD" --out newlang-v1 --langs es --n 150 --seed 1
python3 -I ../itpl/pick_pages.py --dir newlang-v1/fr   # and cs, ru, da, fi, es
python3 -I edge/check/tools/tess_pick.py --pages newlang-v1/fr/pick-pages.jsonl --lang fr --set tess-loc-v1 \
  --language-config edge/check/languages/fr.json --out-dir newlang-v1/fr/out --seed 1 --clip-band
python3 -I edge/check/tools/cap_tasks.py --tasks newlang-v1/fr/out/tasks.jsonl \
  --out newlang-v1/fr/out/tasks-capped.jsonl --report newlang-v1/fr/out/cap.json
```

The language files (`edge/check/languages/<code>.json`) come with the site change that adds the sets. They set only what a volunteer sees and do not change pairing or sampling, so the count-only run used `it.json` for all six.
