-- For a database made before the GitHub sign-in; schema.sql already has these. Run once.
ALTER TABLE accounts ADD COLUMN github INTEGER;
ALTER TABLE accounts ADD COLUMN approved INTEGER NOT NULL DEFAULT 1;
ALTER TABLE accounts ADD COLUMN sent INTEGER NOT NULL DEFAULT 0;
CREATE UNIQUE INDEX accounts_github ON accounts (github);
