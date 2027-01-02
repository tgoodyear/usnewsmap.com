SELECT h.host_id, h.app_version_id, n.id, n.outcome, n.exit_status, n.received_time
FROM host_app_version h JOIN LATERAL (
  SELECT r.id, r.outcome, r.exit_status, r.received_time,
    RANK() OVER (ORDER BY r.received_time DESC) AS place
  FROM result r
  WHERE r.hostid=h.host_id AND r.app_version_id=h.app_version_id
    AND r.server_state=5 AND r.outcome IN (1,3,6)
    AND r.received_time>UNIX_TIMESTAMP()-{within}
) n ON n.place<={failures}
WHERE h.app_version_id>0 AND h.consecutive_valid=0 AND h.max_jobs_per_day>1
ORDER BY h.host_id, h.app_version_id, n.received_time DESC, n.id DESC
