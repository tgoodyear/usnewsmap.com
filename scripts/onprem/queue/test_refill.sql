-- refill.sql's grants and constraints. Leaves nothing behind.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE controller_service;
INSERT INTO usnm_controller.refill_plans(plan) VALUES ('p');
INSERT INTO usnm_controller.refill_entries(plan, seq, entry) VALUES ('p', 1, '{}');
INSERT INTO usnm_controller.refill_holds(plan) VALUES ('p');
INSERT INTO usnm_controller.refill_slices(hold, pages) SELECT id, '{a}' FROM usnm_controller.refill_holds;
INSERT INTO usnm_controller.refill_refusals(plan, job, reason, refused_at, stamp, next_try)
  VALUES ('p', 'j', 'r', 't', 's', now());
DO $$
BEGIN
  BEGIN
    INSERT INTO usnm_controller.refill_entries(plan, seq, entry) VALUES ('p', 1, '{}');
    RAISE EXCEPTION 'two entries with one number';
  EXCEPTION WHEN unique_violation THEN NULL;
  END;
  BEGIN
    UPDATE usnm_controller.refill_slices SET submitted_at = now();
    RAISE EXCEPTION 'a submit that ended without a start';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    UPDATE usnm_controller.refill_slices SET submit_started_at = now();
    RAISE EXCEPTION 'a submit without its jobs on record';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    UPDATE usnm_controller.refill_refusals SET ended = 'other';
    RAISE EXCEPTION 'a refused job with an unknown end';
  EXCEPTION WHEN check_violation THEN NULL;
  END;
  BEGIN
    DELETE FROM usnm_controller.refill_plans;
    RAISE EXCEPTION 'the entries'' numbers can be forgotten';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
UPDATE usnm_controller.refill_slices SET jobs = '{j}', submit_started_at = now();
UPDATE usnm_controller.refill_slices SET submitted_at = now(), submitted = 1, reconciled_at = now();
UPDATE usnm_controller.refill_refusals SET tries = tries + 1, ended = 'given_up';
DELETE FROM usnm_controller.refill_refusals;
DELETE FROM usnm_controller.refill_holds;
ROLLBACK;
