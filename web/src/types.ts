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
  /** Key in PlansBundle.insurers, for insurers offered as one choice. */
  insurer?: string;
  /** The name is only an internal code, so the network is not offered by itself. */
  coded?: boolean;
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
  /** Plans CMS lists without any provider, by insurer: [insurer, plan names]. */
  unlinked?: Array<[string, string[]]>;
  insurers?: Array<{ key: string; name: string; facilities: number }>;
  /** Present when the ingest was limited to a region (e.g. one county). */
  region?: RegionView;
  /** Release version, equal to the data files' "v". */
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
  /** Managing organization. */
  org_name: string;
  provider_type: "organization" | "individual";
  accepting_new_patients: boolean;
  practitioner_count: number;
  primary_specialty: string;
  distance_miles?: number;
}

/** Listings summarized at one point, for views too wide to load every listing. */
export interface DensityPoint {
  lat: number;
  lon: number;
  count: number;
}

export interface BboxQueryParams {
  north: number;
  south: number;
  east: number;
  west: number;
  specialtyIds?: number[];
  networkIds?: number[];
  /** Set when networkIds are all the networks of this insurer. */
  insurer?: string;
  providerType?: "all" | "organization" | "individual";
  acceptingNewPatients?: boolean;
  originLat?: number | null;
  originLon?: number | null;
  radiusMiles?: number;
}

export interface BboxResponse {
  pins: LocationPin[];
  count: number;
  truncated: boolean;
  limit: number;
  release_date: string;
  /** When present, the map draws these totals and `pins` holds only the nearest matches; `count` is approximate. */
  density?: DensityPoint[];
  /** `pins` starts with this many that list clinicians or specialties, then the rest. */
  with_care_info: number;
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
  /** Set when the match is a clinician from the live CMS API rather than a facility. */
  clinician?: { name: string; specialty: string };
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
  /** Set when networkIds are all the networks of this insurer; shared links name it instead of listing them. */
  insurer: string;
  providerType: "all" | "organization" | "individual";
  acceptingOnly: boolean;
  selectedLocationId: number | null;
  /** Where the selected facility is, so a shared link can open it by loading just the tile around that point. */
  selectedLat: number | null;
  selectedLon: number | null;
}
