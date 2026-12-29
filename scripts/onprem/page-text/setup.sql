-- Where each page's stored text is (#1907): the database usnm_page_text, separate from the
-- BOINC queue's (docs/ocr/loc-alto-packs.md, "The table"). Run as a
-- PostgreSQL superuser, which setting up the roles needs; safe to run again:
--
--   psql -d usnm_page_text -f setup.sql
--
-- Roles log in only with a client certificate whose CN is the role (ADR-0025); none has a
-- password. test_roles.sql checks what each may do:
--   page_text_loader  `usnm-ocr-worker loc-alto-load`: adds packs and their pages. It can't
--                     change or delete a row.
--   page_text_reader  the public API: reads only.
\set ON_ERROR_STOP on
BEGIN;

DO $$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['page_text_loader', 'page_text_reader'] LOOP
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('CREATE ROLE %I LOGIN', r);
    END IF;
    EXECUTE format('ALTER ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT PASSWORD NULL', r);
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), r);
  END LOOP;
  EXECUTE format('REVOKE CONNECT, TEMPORARY ON DATABASE %I FROM PUBLIC', current_database());
END $$;

CREATE SCHEMA IF NOT EXISTS loc_alto;
REVOKE ALL ON SCHEMA loc_alto FROM PUBLIC;

-- One row per pack file. A pack is never rewritten, so neither is its row. The row and the
-- pack's pages are added in one transaction: a pack that is here has all its pages.
CREATE TABLE IF NOT EXISTS loc_alto.packs (
  id        integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  -- The file's name. Byte order, as the pack builder sorts names: of two packs that hold a
  -- page, the one whose name sorts last is served.
  name      text COLLATE "C" NOT NULL UNIQUE CHECK (name ~ '^[A-Za-z0-9_][A-Za-z0-9_.-]*\.pack$'),
  bytes     bigint NOT NULL CHECK (bytes > 0),
  pages     integer NOT NULL CHECK (pages >= 0),
  loaded_at timestamptz NOT NULL DEFAULT now()
);

-- One row per page and pack: where the page's frame is in the file.
CREATE TABLE IF NOT EXISTS loc_alto.pages (
  -- loc_alto.doc_hash(doc_id). The frame starts with the doc id itself, which a reader checks.
  doc_hash     bigint NOT NULL,
  frame_offset bigint NOT NULL CHECK (frame_offset > 0),
  pack_id      integer NOT NULL REFERENCES loc_alto.packs,
  frame_bytes  integer NOT NULL CHECK (frame_bytes > 0),
  -- 1: the ALTO has at least one word. 2: it has none.
  kind         smallint NOT NULL CHECK (kind IN (1, 2)),
  PRIMARY KEY (doc_hash, pack_id)
);

-- A doc id's key in `pages`, to join tables that hold doc ids: the first 8 bytes of its SHA-256,
-- big-endian, as a signed number (`usnm_store::pack::key_hash`).
CREATE OR REPLACE FUNCTION loc_alto.doc_hash(doc_id text) RETURNS bigint
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN ('x' || encode(substr(sha256(convert_to(doc_id, 'UTF8')), 1, 8), 'hex'))::bit(64)::bigint;
REVOKE ALL ON FUNCTION loc_alto.doc_hash(text) FROM PUBLIC;

GRANT USAGE ON SCHEMA loc_alto TO page_text_loader, page_text_reader;
GRANT SELECT ON loc_alto.packs, loc_alto.pages TO page_text_loader, page_text_reader;
GRANT INSERT ON loc_alto.packs, loc_alto.pages TO page_text_loader;
GRANT EXECUTE ON FUNCTION loc_alto.doc_hash(text) TO page_text_loader, page_text_reader;

COMMIT;
