ALTER TABLE outbound_actions ADD COLUMN provider_file_id TEXT;
ALTER TABLE outbound_actions ADD COLUMN provider_permalink TEXT;
ALTER TABLE outbound_actions ADD COLUMN provider_accepted_at TEXT;
ALTER TABLE outbound_actions ADD COLUMN workspace_observed_at TEXT;
ALTER TABLE outbound_actions ADD COLUMN observed_event_id TEXT;
ALTER TABLE outbound_actions ADD COLUMN observed_message_ts TEXT;

UPDATE outbound_actions
SET provider_file_id = COALESCE(
      json_extract(response_json, '$.files[0].id'),
      json_extract(response_json, '$.file.id')
    ),
    provider_permalink = COALESCE(
      json_extract(response_json, '$.files[0].permalink'),
      json_extract(response_json, '$.file.permalink')
    ),
    provider_accepted_at = updated_at
WHERE kind = 'file' AND status = 'sent' AND response_json IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_outbound_actions_file_correlation
  ON outbound_actions(workspace_id, channel_id, provider_file_id)
  WHERE kind = 'file' AND provider_file_id IS NOT NULL;
