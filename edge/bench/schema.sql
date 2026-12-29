-- Open reading test: people run their own model over our newspaper pictures and send back what it read.
CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  token_hash TEXT UNIQUE,         -- sha256 of the token; the token itself is never stored
  created INTEGER NOT NULL,
  disabled INTEGER NOT NULL DEFAULT 0,
  github INTEGER,                 -- GitHub's number for the person, if they signed in that way; their name is then their GitHub username
  approved INTEGER NOT NULL DEFAULT 1, -- 0: signed in with GitHub and not confirmed by an admin, so nothing it sends counts for a place
  sent INTEGER NOT NULL DEFAULT 0 -- readings sent, counted only until it is approved
);
CREATE UNIQUE INDEX IF NOT EXISTS accounts_github ON accounts (github);
CREATE TABLE IF NOT EXISTS invites (
  code_hash TEXT PRIMARY KEY,
  account TEXT,                   -- set: signs this existing account in again
  created INTEGER NOT NULL,
  used INTEGER                    -- unix milliseconds, once
);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY,            -- random, so it says nothing about the page or the kind of task
  ord INTEGER NOT NULL UNIQUE,    -- one shuffled order for everyone, so models read the same pictures first
  lang TEXT NOT NULL,
  year INTEGER,
  page TEXT NOT NULL,
  image TEXT NOT NULL,            -- key in IMAGES
  width INTEGER NOT NULL,
  height INTEGER NOT NULL,
  word TEXT,                      -- check lines only: the word volunteers settled on (private)
  word_at REAL                    -- its middle across the line, 0 to 1 (private)
);
CREATE INDEX IF NOT EXISTS tasks_lang ON tasks (lang, ord);
-- A model is its name, where it ran and its settings: any change is another model. Accounts share it.
CREATE TABLE IF NOT EXISTS models (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  provider TEXT NOT NULL,
  settings TEXT NOT NULL,         -- canonical JSON
  own INTEGER NOT NULL DEFAULT 0, -- 1: one of this project's readers
  created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
  model TEXT NOT NULL,
  account TEXT NOT NULL,
  terms_at INTEGER NOT NULL,      -- when they confirmed their account's terms allow sharing the output
  PRIMARY KEY (model, account)
);
CREATE TABLE IF NOT EXISTS readings (
  task TEXT NOT NULL,
  model TEXT NOT NULL,
  account TEXT NOT NULL,          -- "own" for this project's readers
  text TEXT NOT NULL,             -- untrusted: plain text, never shown as HTML
  status TEXT NOT NULL CHECK (status IN ('ok', 'cut_off', 'refused')),
  boxes TEXT,                     -- JSON {unit: line|word, source: native|aligned, items: [[text, x0, y0, x1, y1, line]]}; null: no positions
  word_ok INTEGER,                -- check lines: 1 if the settled word is there
  tokens_in INTEGER,
  tokens_out INTEGER,
  at INTEGER NOT NULL,
  PRIMARY KEY (task, model, account)
);
CREATE INDEX IF NOT EXISTS readings_by ON readings (model, account);
-- One reading compared with another: `against` is one of our readers' model id, or 'self' for another account's run of the same
-- model. A pair of runs has one row, with the two accounts in order (account < other).
CREATE TABLE IF NOT EXISTS compared (
  task TEXT NOT NULL,
  model TEXT NOT NULL,
  account TEXT NOT NULL,
  against TEXT NOT NULL,
  other TEXT NOT NULL,            -- the other reading's account
  d INTEGER NOT NULL,
  m INTEGER NOT NULL,
  lines INTEGER,                  -- boxes that pair up, and boxes in all; null unless both readings have positions
  lines_of INTEGER,
  words INTEGER,                  -- null unless both have word boxes
  words_same INTEGER,             -- of those, the ones with the same text
  words_of INTEGER,
  PRIMARY KEY (task, model, account, against, other)
);
CREATE INDEX IF NOT EXISTS compared_by ON compared (model, against);
