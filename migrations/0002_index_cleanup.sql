-- Migration 0002: Add reverse FK index on location_practitioners(practitioner_id)
-- and drop duplicate junction indexes that mirror existing composite PRIMARY KEY autoindexes.

CREATE INDEX IF NOT EXISTS idx_location_practitioners_prac
  ON location_practitioners(practitioner_id);

DROP INDEX IF EXISTS idx_plan_networks_plan_net;
DROP INDEX IF EXISTS idx_location_practitioners_loc;
DROP INDEX IF EXISTS idx_location_networks_loc_net;
