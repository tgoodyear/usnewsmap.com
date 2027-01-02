SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED;
START TRANSACTION;
UPDATE host_app_version SET max_jobs_per_day=1
WHERE host_id={host} AND app_version_id={version}
  AND consecutive_valid=0 AND max_jobs_per_day>1
  AND NOT EXISTS (
    SELECT 1 FROM result r WHERE r.hostid={host} AND r.app_version_id={version}
      AND r.server_state=5 AND r.outcome IN (1,3,6)
      AND r.received_time>={oldest} AND r.id NOT IN ({seen}))
  AND ({no_gpu}=0 OR {newest}-({failing_since})>={no_gpu});
SELECT ROW_COUNT();
COMMIT
