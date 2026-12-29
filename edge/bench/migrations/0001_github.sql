-- For a database made before the GitHub sign-in; schema.sql already has these. Run once.
ALTER TABLE accounts ADD COLUMN github INTEGER;
ALTER TABLE accounts ADD COLUMN approved INTEGER NOT NULL DEFAULT 1;
CREATE UNIQUE INDEX accounts_github ON accounts (github);
CREATE INDEX members_by ON members (account, model);
