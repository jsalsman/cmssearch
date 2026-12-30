export interface ZctaEntry {
  zip: string;
  lat: number;
  lon: number;
  city: string;
  state: string;
}

export interface SpecialtyItem {
  id: number;
  code: string;
  name: string;
}

export interface SpecialtyConcept {
  label: string;
  category: string;
  synonyms: string[];
  specialty_ids: number[];
}

export interface SpecialtyBundle {
  version: number;
  specialties: SpecialtyItem[];
  concepts: SpecialtyConcept[];
}

export interface PlanItem {
  id: number;
  name: string;
  payer: string;
  type: string;
  network_ids: number[];
}

export interface NetworkItem {
  id: number;
  name: string;
  payer: string;
}

export interface RegionView {
  label: string;
  lat: number;
  lon: number;
  zoom: number;
}

export interface PlansBundle {
  version: number;
  release_date: string;
  plans: PlanItem[];
  networks: NetworkItem[];
  /** Present when the ingest was limited to a region (e.g. one county). */
  region?: RegionView;
  /** Static site only: release version, equal to the data files' "v". */
  v?: string;
}

export interface LocationPin {
  id: number;
  name: string;
  address: string;
  city: string;
  state: string;
  zip: string;
  phone: string;
  lat: number;
  lon: number;
  org_id: string | null;
  /** Managing organization; only the static site includes it in search results. */
  org_name?: string;
  provider_type: "organization" | "individual";
  accepting_new_patients: boolean;
  practitioner_count: number;
  primary_specialty: string;
  distance_miles?: number;
}

/** Listings summarized at one point, for views too wide to load every listing (static site only). */
export interface DensityPoint {
  lat: number;
  lon: number;
  count: number;
}

export interface BboxResponse {
  pins: LocationPin[];
  count: number;
  truncated: boolean;
  limit: number;
  release_date: string;
  manifest_hash?: string;
  /** When present, the map draws these totals and `pins` holds only the nearest matches; `count` is approximate. */
  density?: DensityPoint[];
  /** Static site only: `pins` starts with this many that list clinicians or specialties, then the rest. */
  with_care_info?: number;
}

export interface PractitionerSummary {
  id: string;
  npi: string;
  name: string;
  credentials: string;
  gender: string;
  languages: string[];
  accepting_new_patients: boolean;
  specialty_ids: number[];
  specialties: string[];
}

export interface NetworkSummary {
  id: number;
  name: string;
  payer_name: string;
  total_plan_count?: number;
  plans: Array<{
    id: number;
    name: string;
    plan_type: string;
  }>;
}

export interface LocationDetailResponse {
  location: {
    id: number;
    fhir_id: string | null;
    name: string;
    address: string;
    city: string;
    state: string;
    zip: string;
    phone: string;
    lat: number;
    lon: number;
    provider_type: "organization" | "individual";
    accepting_new_patients: boolean;
    practitioner_count: number;
    primary_specialty: string;
  };
  organization: {
    id: string;
    name: string;
    type: string;
  } | null;
  specialties: Array<{
    id: number;
    nucc_code: string;
    display_name: string;
  }>;
  networks: NetworkSummary[];
  practitioners: PractitionerSummary[];
  practitioners_truncated?: boolean;
  release_date: string;
}

export interface SearchMatch {
  id: number;
  name: string;
  org_name: string;
  address: string;
  city: string;
  state: string;
  zip: string;
  lat: number;
  lon: number;
  provider_type: "organization" | "individual";
  accepting_new_patients: boolean;
  practitioner_count: number;
  primary_specialty: string;
  matched_practitioners: string[];
  /** Set when the match is a clinician from the live CMS API rather than a facility. */
  clinician?: { name: string; specialty: string };
}

export interface SearchResponse {
  query: string;
  results: SearchMatch[];
  release_date: string;
}

export interface MetaResponse {
  release_date: string;
  manifest_hash: string;
  updated_at: string;
}

export interface AppFilterState {
  lat: number;
  lon: number;
  zoom: number;
  zip: string;
  originLat: number | null;
  originLon: number | null;
  radiusMiles: number;
  specialtyLabel: string;
  specialtyIds: number[];
  planLabel: string;
  networkIds: number[];
  providerType: "all" | "organization" | "individual";
  acceptingOnly: boolean;
  selectedLocationId: number | null;
  /** Where the selected facility is, so a shared link can open it without a database lookup. */
  selectedLat: number | null;
  selectedLon: number | null;
}
