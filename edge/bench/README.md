# Open reading test

People run their own model over pictures cut from historic American newspapers, and the site compares what it read with this project's own readers. It runs at bench.usnewsmap.com. People sign in with GitHub or with an invite code.

## How it works

1. The contributor signs in, with GitHub or with an invite code that works once, and gets a site token. The site stores only the token's SHA-256.
2. The contributor downloads `run.py` and runs it with their own provider key. The key stays on their computer. The script fetches pictures, asks the model to transcribe them, sends back the text, and stops at the cost they set.
3. A model is its name, where it ran and its settings. Any change makes another model. Every model gets the pictures in the same order, so two models that stop early have still read the same ones.
4. The first reading of a picture by an account and model stays. A submission gets no score back.

## What the figures mean

- **Agreement** is 1 minus the edits between two readings divided by the length of the longer one, summed over pictures. Line breaks, runs of spaces, words split at a line end and the long s don't count as differences. A hyphen at a line end is dropped before a small letter and kept before a capital or a figure. Capitals do, and so does a missing space between two words. The range is a 95% range that treats each newspaper page as one draw, and is left out when every page gives the same share. Agreement isn't accuracy, because two readers can share a mistake.
- **Same places** compares where two readers say the text is. Boxes are paired one to one where they overlap by at least half (intersection over union). The figure is twice the pairs divided by all the boxes in both readings, so a missing box and a made-up box both lower it. It is given for lines, for words when both readers have word boxes, and for words that also have the same text. It is agreement too: no boxes drawn by people are loaded, so there is no position accuracy yet. A model that sends no boxes shows "no positions", not zero.
- **Settled words** measure accuracy. On check lines, volunteers looked at the print and settled one word. A reading is right if that word appears near its place in the line. How far along the text the word comes stands in for its place, so this is approximate: it may be off by up to a fifth of the line. As on the check site, only letters and digits count: capitals, punctuation, joined letters and the way a fraction is written make no difference. Only sets that have closed are used.
- **Repeat** is the agreement between different accounts' runs of the same model.
- When several accounts run one model over the same picture, their results are averaged first, so a picture counts once however many people ran it.
- A figure from fewer than 100 pages is held back. The site then gives only the number of pages. Other shares are rounded to a tenth of a percent, and settled words to a whole percent.
- One of this project's own readers gets a column only when it has read at least 100 of the pages in view.
- A model is ranked only with settled words from 300 pages, a repeat of 95% or more, and at least three accounts whose own runs each agree with the others' at 95% or more on 100 pages. The one closed English set loaded so far has 63 pages, so no model can be ranked yet.

## Accounts

Anyone whose GitHub account is at least 30 days old can sign in with it. The site asks GitHub for no permissions and uses GitHub's token once, to read the public profile. It keeps only the username and account number.

Such an account starts unconfirmed. Its readings are added up on their own and marked "unconfirmed". They get no place and don't change the figures of confirmed accounts that ran the same model. An unconfirmed run is listed for everyone once it covers 100 pages. Before that, only its sender sees it, and nobody does if two unconfirmed accounts ran the same model. It gets no repeat figure. Until an admin approves the account, it can run 3 models and send `TRIAL_READINGS` readings (in `wrangler.jsonc`); pictures it was already given when it reaches that number are still accepted. Approving it counts everything it has already sent; `admin.sh` then adds the comparisons with other confirmed accounts. An account made with an invite code is confirmed from the start.

## Positions

`run.py --boxes` asks the model for a box round every printed line. The request differs, so it counts as another model than the same one run without boxes. The interface also takes word boxes with line numbers. Boxes that another program added to a model's text afterwards must be marked `aligned`.

## Limits

- The settled words come from places where Tesseract and the Library of Congress text differ and one of them is right. That favours Tesseract, so it gets no word score. The pages were also picked for damage, so the words are harder than usual.
- Check lines are single lines and other pictures are blocks of text, so a contributor could tell them apart by shape.
- Someone who sends many nearly equal runs could still work out something about single pictures from how the shares move. Rounding makes that slower; it doesn't prevent it.
- Someone can send text a person typed or another model wrote. Three accounts per model and the repeat figure make that harder; they don't rule it out.
- The pictures come from pages the Library of Congress has already put online, so a model may have seen them in training.
- The 120 Cherokee pictures all come from one newspaper, the Cherokee Phoenix, 1828 to 1833. Our own reader for them is the Tesseract model `chr_phoenix`, which was trained on lines from 91 of those 120 pages. It may read them better than pages it has never seen, so a high agreement with it says little about accuracy.

## Running it

`dev/test.sh` needs Node 22 or later and Python 3.9 or later. It runs the unit tests, then starts the site locally and walks through invites, `run.py`, scoring and refusals. `--keep` leaves the site running.

## Operating it

An operator deploys the site from merged main with `deploy.sh`, which checks that the live `/build.txt` then names the same files. No workflow deploys it. The Worker `usnm-bench` keeps its data in the D1 database `usnm-bench` and its pictures in the R2 bucket `usnm-bench-images`. The Workers deploy token can't create or change either one: `schema.sql` is run by hand with an account token, once, as `npx wrangler d1 execute usnm-bench --remote --file schema.sql`. A database made before the GitHub sign-in needs `migrations/0001_github.sql` before the new Worker is deployed.

The GitHub sign-in needs a GitHub OAuth app with the callback address `https://bench.usnewsmap.com/api/github/callback`. Its client id and secret go into Key Vault as `usnm-prod-bench-github-client-id` and `usnm-prod-bench-github-client-secret`. The button stays hidden until `admin.sh --action set-github` has put them on the Worker.

`admin.sh` runs the admin actions, with the admin token from Key Vault (`usnm-prod-bench-admin-token`):

| Command                                  | What it does                                                                                           |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------ |
| `admin.sh --action set-token`            | Makes the token if there is none and sets it on the Worker. Until then every admin request is refused. |
| `admin.sh --action invite`               | Prints an invite code for a new contributor.                                                           |
| `admin.sh --action invite --account ID`  | Prints a code that signs an existing contributor in again with a new token.                            |
| `admin.sh --action accounts`             | Lists the accounts and how many readings each has sent.                                                |
| `admin.sh --action approve --account ID` | Confirms an account that signed in with GitHub, so its readings count.                                 |
| `admin.sh --action set-github`           | Turns the GitHub sign-in on.                                                                           |
| `admin.sh --action disable --account ID` | Stops an account and deletes its readings. This can't be undone.                                       |
| `admin.sh --action load --dir DIR`       | Loads a set, then compares it. `--readings-from N` resumes a load that stopped.                        |

`load.mjs` loads a set: `tasks.jsonl`, `images.jsonl` and `readings.jsonl` in one folder. Task ids and picture names are random, so they don't give away the page.

The results table is kept in memory for `RESULTS_SECONDS` (in `wrangler.jsonc`), so a new reading can take a minute to show.
