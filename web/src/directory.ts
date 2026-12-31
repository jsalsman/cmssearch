/**
 * Where the app gets provider data: listings, filters and facility search from the site's static files, clinicians from
 * the public CMS FHIR API.
 */
import type { ReferenceDataStore } from "./data/reference";
import { fetchRoster, searchClinicians, wordsMatched, type ClinicianPlace, type RosterPage } from "./static/cmsApi";
import { displayName, haversineMiles, StaticStore, tokenize, type LatLon, type Listing, type NetworkCounts } from "./static/store";
import type { BboxQueryParams, BboxResponse, LocationDetailResponse, NetworkSummary, SearchMatch } from "./types";

export type { LatLon };

const NAME_RESULTS = 15;
const CLINICIAN_RESULTS = 8;
const PLANS_PER_NETWORK = 8;

/** Same value as stable_int_id("loc", id) in ingest/config.py, so API results share ids with the tiles. */
async function locationIntId(fhirId: string): Promise<number> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(`loc:${fhirId}`)));
  // Low 52 bits of the first 7 bytes, big-endian
  let val = digest[0] & 0x0f;
  for (let i = 1; i < 7; i++) val = val * 256 + digest[i];
  return val || 1;
}

export class Directory {
  private specById: Map<number, { code: string; name: string }>;
  private nameByNucc: Map<string, string>;

  static async open(refData: ReferenceDataStore): Promise<Directory> {
    const store = await StaticStore.open();
    await refData.alignPlans(store.version);
    return new Directory(store, refData);
  }

  private constructor(
    private store: StaticStore,
    private refData: ReferenceDataStore,
  ) {
    const specs = refData.specialties.specialties;
    this.specById = new Map(specs.map((s) => [s.id, s]));
    this.nameByNucc = new Map(specs.map((s) => [s.code, s.name]));
    store.setSpecialtyNames(new Map(specs.map((s) => [s.id, s.name])));
  }

  /** Changes when the site is redeployed under an open page. */
  get version(): string {
    return this.store.version;
  }

  get releaseDate(): string {
    return this.store.releaseDate;
  }

  async search(params: BboxQueryParams, signal: AbortSignal): Promise<BboxResponse> {
    const resp = await this.store.search(params);
    // The search may have moved to a newer release; plan suggestions should follow it
    void this.refData.alignPlans(this.store.version);
    signal.throwIfAborted();
    return resp;
  }

  /** For ranking plan suggestions by what is in view; null means the view is too wide to count. */
  async networkCounts(params: BboxQueryParams): Promise<NetworkCounts | null> {
    const counts = await this.store.networkCounts(params);
    await this.refData.alignPlans(this.store.version);
    return counts;
  }

  async locationDetail(id: number, near: LatLon | null, signal: AbortSignal): Promise<LocationDetailResponse> {
    const found = await this.store.findListing(id, near);
    await this.refData.alignPlans(this.store.version);
    signal.throwIfAborted();
    if (!found) throw new Error("Facility not found in this release");
    const { listing } = found;
    return {
      location: listing,
      organization: listing.org_name ? { id: "", name: listing.org_name, type: "" } : null,
      specialties: listing.specialty_ids.flatMap((sid) => {
        const s = this.specById.get(sid);
        return s ? [{ id: sid, nucc_code: s.code, display_name: s.name }] : [];
      }),
      networks: this.networkSummaries(found.networkIds),
      release_date: this.store.releaseDate,
    };
  }

  private networkSummaries(ids: number[]): NetworkSummary[] {
    const wanted = new Set(ids);
    const { networks, plans, insurers = [] } = this.refData.plans;
    const summarize = (id: number, name: string, payer_name: string, networkIds: number[]): NetworkSummary => {
      const taking = plans.filter((p) => p.network_ids.some((n) => networkIds.includes(n)));
      return {
        id,
        name,
        payer_name,
        total_plan_count: taking.length,
        plans: taking.slice(0, PLANS_PER_NETWORK).map((p) => ({ id: p.id, name: p.name, plan_type: p.type })),
      };
    };
    const listed = networks.filter((n) => wanted.has(n.id));
    const summaries = listed.filter((n) => !n.coded).map((n) => summarize(n.id, n.name, n.payer, [n.id]));
    for (const { key, name } of insurers) {
      const coded = listed.filter((n) => n.coded && n.insurer === key).map((n) => n.id);
      if (coded.length === 0) continue;
      const count = coded.length === 1 ? "1 network" : `${coded.length} networks`;
      summaries.push(summarize(0, name, `${count} CMS lists only by a code`, coded));
    }
    // Never report "no networks" just because their names did not load
    const unnamed = wanted.size - listed.length;
    if (unnamed > 0) {
      const name = `${unnamed} ${summaries.length > 0 ? "more " : ""}${unnamed === 1 ? "network" : "networks"}`;
      summaries.push({ id: 0, name: `${name} (names could not be loaded)`, payer_name: "", total_plan_count: 0, plans: [] });
    }
    return summaries;
  }

  async searchNames(query: string, center: LatLon, signal: AbortSignal): Promise<SearchMatch[]> {
    const listings = await this.store.searchNames(query, center, NAME_RESULTS);
    signal.throwIfAborted();
    return listings;
  }

  async searchClinicians(query: string, center: LatLon, signal: AbortSignal): Promise<SearchMatch[]> {
    const words = tokenize(query);
    const hits = await searchClinicians(words, this.stateNear(center), signal);
    const located = hits.flatMap((hit) => {
      const fits = wordsMatched(words, hit.name);
      const seen = new Set<string>();
      return hit.places
        .flatMap((place) => {
          const at = this.locate(place);
          return at ? [{ hit, place, at, fits, miles: haversineMiles(center.lat, center.lon, at.lat, at.lon) }] : [];
        })
        .sort((a, b) => a.miles - b.miles)
        .filter(({ place }) => {
          // Suites of one building are separate CMS locations; one entry per building is enough here
          const building = `${place.address.split(",")[0]}|${place.city}`.toLowerCase();
          return !seen.has(building) && Boolean(seen.add(building));
        })
        .slice(0, 2);
    });
    located.sort((a, b) => b.fits - a.fits || a.miles - b.miles);
    return Promise.all(
      located.slice(0, CLINICIAN_RESULTS).map(async ({ hit, place, at }) => {
        const listing: Listing = {
          ...place,
          ...at,
          name: displayName(place.name, place.address, ""),
          listed_name: place.name,
          id: await locationIntId(place.fhir_id),
          org_id: null,
          org_name: "",
          provider_type: "organization",
          accepting_new_patients: false,
          practitioner_count: 1,
          primary_specialty: "",
          specialty_ids: [],
        };
        this.store.remember(listing);
        return { ...listing, clinician: { name: hit.name, specialty: hit.specialty } };
      }),
    );
  }

  roster(locationFhirId: string, next: string | null, signal: AbortSignal): Promise<RosterPage> {
    return fetchRoster(locationFhirId, next, this.nameByNucc, signal);
  }

  /** The API leaves out coordinates for about one location in seven; use the middle of its ZIP code then. */
  private locate(place: ClinicianPlace): LatLon | null {
    if (place.lat !== null && place.lon !== null) return { lat: place.lat, lon: place.lon };
    const zip = this.refData.zctaByZip.get(place.zip);
    return zip ? { lat: zip.lat, lon: zip.lon } : null;
  }

  private stateNear(center: LatLon): string {
    let best = "";
    let bestDist = Infinity;
    const cos = Math.cos((center.lat * Math.PI) / 180);
    for (const z of this.refData.zctaList) {
      const d = (z.lat - center.lat) ** 2 + ((z.lon - center.lon) * cos) ** 2;
      if (z.state && d < bestDist) {
        bestDist = d;
        best = z.state;
      }
    }
    return best;
  }
}
