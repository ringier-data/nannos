-- rambler up
UPDATE audit_logs SET action = 'token_issue'
WHERE entity_type = 'front_door_client' AND action = 'token_read';

-- rambler down
UPDATE audit_logs SET action = 'token_read'
WHERE entity_type = 'front_door_client' AND action = 'token_issue';
