-- Optional, nonsecret per-connection profile settings. NULL preserves legacy defaults.
ALTER TABLE IF EXISTS device_equipment
    ADD COLUMN IF NOT EXISTS remote_options JSON;
