-- CMS National Provider Directory (NPD) - Cloudflare D1 Schema
-- Migration 0001: Normalized tables, R*Tree spatial index, FTS5 name search, covering indexes

PRAGMA foreign_keys = ON;

-- Organizations (hospitals, health systems, clinics, practices)
CREATE TABLE IF NOT EXISTS organizations (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  type TEXT NOT NULL DEFAULT 'prov'
);

-- Practice & facility locations (grouped pin entities)
CREATE TABLE IF NOT EXISTS locations (
  id INTEGER PRIMARY KEY,
  fhir_id TEXT UNIQUE,
  name TEXT NOT NULL,
  address TEXT NOT NULL DEFAULT '',
  city TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT '',
  zip TEXT NOT NULL DEFAULT '',
  phone TEXT NOT NULL DEFAULT '',
  lat REAL NOT NULL,
  lon REAL NOT NULL,
  org_id TEXT REFERENCES organizations(id) ON DELETE SET NULL,
  provider_type TEXT NOT NULL DEFAULT 'organization', -- 'organization' | 'individual'
  accepting_new_patients INTEGER NOT NULL DEFAULT 0, -- 0 or 1
  practitioner_count INTEGER NOT NULL DEFAULT 0,
  primary_specialty TEXT NOT NULL DEFAULT ''
);

-- Individual clinicians / practitioners
CREATE TABLE IF NOT EXISTS practitioners (
  id TEXT PRIMARY KEY,
  npi TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL,
  credentials TEXT NOT NULL DEFAULT '',
  gender TEXT NOT NULL DEFAULT '',
  languages TEXT NOT NULL DEFAULT '' -- comma-separated languages
);

-- Junction: practitioners practicing at a location
CREATE TABLE IF NOT EXISTS location_practitioners (
  location_id INTEGER NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
  practitioner_id TEXT NOT NULL REFERENCES practitioners(id) ON DELETE CASCADE,
  specialty_ids TEXT NOT NULL DEFAULT '', -- comma-separated integer specialty IDs
  accepting_new_patients INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (location_id, practitioner_id)
);

-- NUCC specialty lookup table (integer IDs from specialty_thesaurus build)
CREATE TABLE IF NOT EXISTS specialties (
  id INTEGER PRIMARY KEY,
  nucc_code TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL
);

-- Junction: specialties offered at a location (rolled up from PractitionerRole & HealthcareService)
CREATE TABLE IF NOT EXISTS location_specialties (
  location_id INTEGER NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
  specialty_id INTEGER NOT NULL REFERENCES specialties(id) ON DELETE CASCADE,
  PRIMARY KEY (location_id, specialty_id)
);

-- Insurance plans from 05-InsurancePlan
CREATE TABLE IF NOT EXISTS insurance_plans (
  id INTEGER PRIMARY KEY,
  fhir_id TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  payer_name TEXT NOT NULL DEFAULT '',
  plan_type TEXT NOT NULL DEFAULT ''
);

-- Provider networks (Organizations of type 'ntwk' in 01-Organization)
CREATE TABLE IF NOT EXISTS networks (
  id INTEGER PRIMARY KEY,
  fhir_id TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  payer_name TEXT NOT NULL DEFAULT ''
);

-- Junction: plans to networks
CREATE TABLE IF NOT EXISTS plan_networks (
  plan_id INTEGER NOT NULL REFERENCES insurance_plans(id) ON DELETE CASCADE,
  network_id INTEGER NOT NULL REFERENCES networks(id) ON DELETE CASCADE,
  PRIMARY KEY (plan_id, network_id)
);

-- Junction: locations to accepted networks (rolled up from PractitionerRole.network & OrganizationAffiliation.network)
CREATE TABLE IF NOT EXISTS location_networks (
  location_id INTEGER NOT NULL REFERENCES locations(id) ON DELETE CASCADE,
  network_id INTEGER NOT NULL REFERENCES networks(id) ON DELETE CASCADE,
  PRIMARY KEY (location_id, network_id)
);

-- Active CMS NPD release metadata (singleton row id = 1)
CREATE TABLE IF NOT EXISTS release_meta (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  release_date TEXT NOT NULL,
  manifest_hash TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  pages_deployed_hash TEXT NOT NULL DEFAULT '',
  sync_in_progress INTEGER NOT NULL DEFAULT 0
);

-- 2D Spatial R*Tree index for fast bounding-box queries
CREATE VIRTUAL TABLE IF NOT EXISTS locations_rtree USING rtree(
  id,
  min_lat,
  max_lat,
  min_lon,
  max_lon
);

-- FTS5 full-text search index over organization names, location names, and practitioner names
CREATE VIRTUAL TABLE IF NOT EXISTS name_fts USING fts5(
  location_id UNINDEXED,
  org_name,
  location_name,
  practitioner_names,
  city,
  state,
  zip,
  tokenize = 'unicode61 remove_diacritics 2'
);

-- Covering indexes to minimize D1 rows read per query
CREATE INDEX IF NOT EXISTS idx_location_specialties_spec_loc
  ON location_specialties(specialty_id, location_id);

CREATE INDEX IF NOT EXISTS idx_location_networks_net_loc
  ON location_networks(network_id, location_id);

CREATE INDEX IF NOT EXISTS idx_plan_networks_plan_net
  ON plan_networks(plan_id, network_id);

CREATE INDEX IF NOT EXISTS idx_locations_zip
  ON locations(zip);

-- Secondary indexes for facility detail & reverse lookups
CREATE INDEX IF NOT EXISTS idx_location_practitioners_loc
  ON location_practitioners(location_id, practitioner_id);

CREATE INDEX IF NOT EXISTS idx_location_networks_loc_net
  ON location_networks(location_id, network_id);

CREATE INDEX IF NOT EXISTS idx_plan_networks_net_plan
  ON plan_networks(network_id, plan_id);

CREATE INDEX IF NOT EXISTS idx_locations_org
  ON locations(org_id);
