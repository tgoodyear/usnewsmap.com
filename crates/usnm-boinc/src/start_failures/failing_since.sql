SELECT COALESCE(MIN(r.received_time),UNIX_TIMESTAMP()) FROM result r
WHERE r.hostid={host} AND r.app_version_id={version}
  AND r.server_state=5 AND r.outcome IN (1,3,6)
  AND r.received_time>UNIX_TIMESTAMP()-{within}
  AND r.received_time>(
    SELECT COALESCE(MAX(b.received_time),0) FROM result b
    WHERE b.hostid={host} AND b.app_version_id={version}
      AND b.server_state=5 AND b.outcome IN (1,3,6)
      AND b.received_time>UNIX_TIMESTAMP()-{within}
      AND NOT (b.outcome=3 AND b.exit_status=1))
