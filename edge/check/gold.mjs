// The gold set (README.md, "Reviewing settled words", #1651): the maintainer's own reading of a random sample of settled words,
// and how often the settled outcomes match it. Admin only. Nothing here reads or writes answers, counts, settled or outcome.

// The table, as in schema.sql and migrations/0010-gold.sql, run first for the same reason as the notes table (worker.mjs).
export const GOLD_TABLE_SQL = `CREATE TABLE IF NOT EXISTS gold (
  task_id TEXT PRIMARY KEY,
  choice TEXT CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext', 'badcrop')),
  seen TEXT NOT NULL,
  reviewer TEXT NOT NULL,
  at INTEGER NOT NULL
)`;
export const SAMPLE_MAX = 50;
export const REVIEWER_MAX = 40;
const KEYS = ["a", "b", "neither", "unsure", "notext", "badcrop"];
// The answer that gives this outcome.
export const choiceOf = (outcome) => (outcome === "bad_crop" ? "badcrop" : outcome);

// Settled words that can be reviewed, on a row `t` of `tasks`: two readings to compare (not a gutter, cover or word box task), and
// not taken out of the queue by hand. A word that settled as bad_crop is held by that outcome itself, so it stays in.
const REVIEWABLE = `t.settled = 1 AND (t.held = 0 OR t.outcome = 'bad_crop')
  AND COALESCE(json_extract(t.body, '$.kind'), '') NOT IN ('gutter', 'cover', 'boxes')`;

// What a mark judges, as text: the pictures, the box and the two readings. A task's body can be replaced after its review
// (/admin/tasks), and a mark made on another crop or other readings says nothing about the new ones.
const SEEN = `json_array(${["a", "b", "line", "word", "box"].map((k) => `json_extract(t.body, '$.${k}')`).join(", ")})`;
// The marks `g` that count for a row `t`: made on what the word shows now, and not "can't tell was right" on a word that has since
// got another outcome, which leaves no correct answer to compare. A word whose mark doesn't count is offered again.
const CURRENT = `g.seen = ${SEEN} AND NOT (COALESCE(g.choice, '') = 'unsure' AND t.outcome <> 'unsure')`;

// ?1 language, ?2 1 for disputed words and 0 for words that settled on an answer, ?3 how many.
export const SAMPLE_SQL = `SELECT t.id, t.lang, t.outcome, t.body, ${SEEN} AS seen FROM tasks t
  WHERE t.lang = ?1 AND ${REVIEWABLE} AND (t.outcome = 'disputed') = ?2
    AND NOT EXISTS (SELECT 1 FROM gold g WHERE g.task_id = t.id AND ${CURRENT})
  ORDER BY random() LIMIT ?3`;

// One mark per word; a second one replaces the first. It is stored only while the word still has the
// outcome (?5) and shows the pictures and readings (?6) the reviewer saw.
export const MARK_GOLD_SQL = `INSERT INTO gold (task_id, choice, seen, reviewer, at)
SELECT t.id, ?2, ?6, ?3, ?4 FROM tasks t WHERE t.id = ?1 AND t.outcome = ?5 AND ${SEEN} = ?6 AND ${REVIEWABLE}
ON CONFLICT (task_id) DO UPDATE SET choice = excluded.choice, seen = excluded.seen, reviewer = excluded.reviewer, at = excluded.at`;

// A mark as the review page sends it: {task, outcome, seen, choice, reviewer}. `outcome` and `seen` are the ones the sample gave, `choice` the correct answer, or
// null when the reviewer can't tell. Null when refused. "unsure" is a correct answer only for a word that settled as unsure: on any
// other word a reviewer who can't tell sends null, which is left out of the report.
export function cleanMark(b) {
  if (!b || typeof b.task !== "string" || !b.task || b.task.length > 300 || typeof b.outcome !== "string" || typeof b.seen !== "string") return null;
  if (b.choice !== null && !KEYS.includes(b.choice)) return null;
  if (b.choice === "unsure" && b.outcome !== "unsure") return null;
  if (typeof b.reviewer !== "string" || /\p{Cc}/u.test(b.reviewer)) return null;
  const reviewer = b.reviewer.normalize("NFC").trim();
  if (!reviewer || Array.from(reviewer).length > REVIEWER_MAX) return null;
  return { task: b.task, outcome: b.outcome, seen: b.seen, choice: b.choice, reviewer };
}

export async function sampleGold(env, lang, disputed, limit) {
  await env.DB.prepare(GOLD_TABLE_SQL).run();
  return (await env.DB.prepare(SAMPLE_SQL).bind(lang, disputed ? 1 : 0, limit).all()).results;
}

// True when stored; false when the word is no longer settled with the outcome, or no longer shows the pictures and readings, the reviewer saw.
export async function markGold(env, m, at = Date.now()) {
  await env.DB.prepare(GOLD_TABLE_SQL).run();
  const r = await env.DB.prepare(MARK_GOLD_SQL).bind(m.task, m.choice, m.reviewer, at, m.outcome, m.seen).run();
  return !!r.meta?.changes;
}

// The 95% Wilson interval for k of n: a small sample's share, with how far off it can be.
export function wilson(k, n) {
  if (!n) return null;
  const z = 1.96, p = k / n, d = 1 + (z * z) / n;
  const mid = (p + (z * z) / (2 * n)) / d;
  const half = (z * Math.sqrt((p * (1 - p)) / n + (z * z) / (4 * n * n))) / d;
  return [Math.max(0, mid - half), Math.min(1, mid + half)].map((v) => Math.round(v * 1000) / 1000);
}

const TOTALS_SQL = `SELECT t.lang, t.outcome = 'disputed' AS disputed, COUNT(*) AS words FROM tasks t WHERE ${REVIEWABLE} GROUP BY 1, 2`;
const SPLIT_SQL = `SELECT t.lang, a.choice, COUNT(*) AS k FROM tasks t JOIN answers a ON a.task_id = t.id
  WHERE t.outcome = 'disputed' AND ${REVIEWABLE}
    AND NOT EXISTS (SELECT 1 FROM gold g WHERE g.task_id = t.id AND g.choice IS NULL AND ${CURRENT}) GROUP BY 1, 2`;
const REVIEWED_SQL = `SELECT t.lang, t.outcome, g.choice,
    ${KEYS.map((k) => `COALESCE(SUM(a.choice = '${k}'), 0) AS n_${k}`).join(", ")}
  FROM gold g JOIN tasks t ON t.id = g.task_id LEFT JOIN answers a ON a.task_id = t.id WHERE ${REVIEWABLE} AND ${CURRENT} GROUP BY t.id`;

// Per language with settled words. Each word's outcome is compared as it is now, so the report follows a word whose outcome changed
// after its review. `settled` covers words that settled on an answer: `by_votes` groups them by how many of the answers agreed ("2 of
// 3"). `disputed` covers the words that closed without agreement: `answers` is how volunteers split over all of them but those marked unclear, `correct` what
// the reviewer says of those reviewed, and `leading` whether the answer most people gave was the correct one. Words marked unclear
// are counted in `unclear` only, never in `reviewed`.
export async function goldReport(env) {
  await env.DB.prepare(GOLD_TABLE_SQL).run();
  // One batch, which D1 runs as one transaction, so the totals and the marks come from the same moment.
  const [langs, totals, split, reviewed] = (
    await env.DB.batch(["SELECT code, config FROM languages ORDER BY code", TOTALS_SQL, SPLIT_SQL, REVIEWED_SQL].map((q) => env.DB.prepare(q)))
  ).map((r) => r.results);
  const zeros = () => Object.fromEntries(KEYS.map((k) => [k, 0]));
  const out = new Map();
  for (const l of langs) {
    if (!totals.some((t) => t.lang === l.code)) continue;
    const cfg = JSON.parse(l.config);
    out.set(l.code, {
      lang: l.code, name: cfg.name, ...(cfg.unlisted === true ? { unlisted: true } : {}),
      settled: { words: 0, reviewed: 0, right: 0, wrong: 0, unclear: 0, accuracy: null, range: null, by_outcome: {}, by_votes: {} },
      disputed: { words: 0, answers: zeros(), reviewed: 0, unclear: 0, correct: zeros(), leading: { right: 0, wrong: 0, tied: 0 } },
    });
  }
  for (const t of totals) if (out.has(t.lang)) out.get(t.lang)[t.disputed ? "disputed" : "settled"].words = t.words;
  for (const s of split) if (out.has(s.lang)) out.get(s.lang).disputed.answers[s.choice] = s.k;
  const add = (group, key, right) => {
    const g = (group[key] ||= { reviewed: 0, right: 0 });
    g.reviewed++;
    if (right) g.right++;
  };
  for (const r of reviewed) {
    if (!out.has(r.lang)) continue;
    const { settled: s, disputed: d } = out.get(r.lang);
    const votes = KEYS.map((k) => r["n_" + k]), top = Math.max(...votes);
    if (r.outcome === "disputed") {
      if (r.choice === null) { d.unclear++; continue; }
      d.reviewed++;
      d.correct[r.choice]++;
      const leaders = KEYS.filter((_, i) => votes[i] === top);
      d.leading[leaders.length > 1 ? "tied" : leaders[0] === r.choice ? "right" : "wrong"]++;
      continue;
    }
    if (r.choice === null) { s.unclear++; continue; }
    const right = r.choice === choiceOf(r.outcome);
    s.reviewed++;
    s[right ? "right" : "wrong"]++;
    add(s.by_outcome, r.outcome, right);
    add(s.by_votes, `${top} of ${votes.reduce((x, y) => x + y, 0)}`, right);
  }
  for (const { settled: s } of out.values()) {
    if (!s.reviewed) continue;
    s.accuracy = Math.round((s.right / s.reviewed) * 1000) / 1000;
    s.range = wilson(s.right, s.reviewed);
  }
  return [...out.values()];
}
