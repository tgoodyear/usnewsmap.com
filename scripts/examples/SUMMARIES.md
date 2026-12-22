# Written summaries on example pages

Each example page (`/examples/ID`) can open its "About this search" section
with a short summary of what its matching pages say. Claude, an AI model,
writes them ahead of time from a sample of pages; the page says so below the
text. The site reads them from
`crates/usnm-api/src/site/example_summaries.json` and shows one only while the
example's query is the one its pages were sampled with.

1. Sample the matching pages:
   `python3 scripts/examples/sample_pages.py --out-dir DIR --base URL`.
   It takes up to 24 pages per example, spread over its places by hits. Point
   `--base` at a local API to keep the load off the public site.
2. Have Claude write one `ID.json` per example, by the rules below:
   `{"id": "ID", "summary": "TEXT" or null, "pages_used": N}`.
3. Have every summary checked against its excerpts, claim by claim, by a
   reader that did not write it, and correct what fails. In the first run 258
   of 448 needed a correction. The usual mistake was giving one paper's or one
   speaker's words as what "papers" said; others were a date, place or detail
   the excerpts don't support.
4. Store them:
   `python3 scripts/examples/collect_summaries.py --samples DIR --summaries DIR`.
   It checks lengths, punctuation and queries, not facts.

## Rules for a summary

- 2 to 5 sentences, 40 to 120 words, plain English, past tense for events.
- Say what the sampled pages report or argue: the events, people, places and
  opinions that recur in the excerpts, and how coverage differs by date, place
  or paper when they show it.
- Use only what the excerpts say. Add no facts from elsewhere, however well
  known. Leave out anything uncertain.
- Give no counts of pages, papers or places; the page already shows them.
- Quote only short, clearly legible words, and fix nothing inside a quote.
- Say so when a search limited to another language matches English text.
- Describe slurs and offensive terms; don't repeat them.
- Write `null` when the excerpts are too few (under about five pages on the
  subject), too garbled or mostly off topic.
