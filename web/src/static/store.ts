/**
 * Reader for the site's data: listings, filters and name search from static JSON files.
 * File formats are documented in ingest/static_site.py, which writes them; keep both in step.
 */
import type { BboxQueryParams, BboxResponse, DensityPoint, LocationPin } from "../types";

export interface Listing extends LocationPin {
  fhir_id: string;
  specialty_ids: number[];
  /** The name exactly as CMS lists it, which is what the name index holds. */
  listed_name: string;
}

/**
 * CMS names many locations after their street address or metro area ("2452 Watson Ct", "San Jose-Sunnyvale-Santa
 * Clara, CA"). Neither says who is there, so show the organization instead when it is known.
 */
export function displayName(name: string, address: string, orgName: string): string {
  const uninformative =
    address.toLowerCase().startsWith(name.toLowerCase()) || /, [A-Z]{2}(-[A-Z]{2})*$/.test(name);
  return uninformative ? orgName || address || name : name;
}

export interface LatLon {
  lat: number;
  lon: number;
}

type Row = [
  number, string, string, string, string, string, string, string, number, number, string, number, number, number[],
];

/**
 * Most CMS locations list nobody and no specialty (billing addresses, suppliers, plain street addresses). They stay on
 * the map, but the results list puts the ones that help someone find care first.
 */
function hasCareInfo(l: Listing): boolean {
  return l.practitioner_count > 0 || l.specialty_ids.length > 0;
}

interface Tile {
  hash: string;
  listings: Listing[];
}

interface IndexFile {
  format: number;
  v: string;
  release_date: string;
  count: number;
  tiles: string[];
  counts: number[];
  /** Four per tile: listings by row flags (bit 0 individual, bit 1 accepting new patients). */
  flag_counts: number[];
  centers: number[];
  name_shards: string[];
  name_split: string[];
}

interface TileBox {
  south: number;
  north: number;
  west: number;
  east: number;
}

/** Listings per tile with one specialty, network or insurer; an insurer's file also has its network ids. */
interface CountFile {
  v: string;
  t: number[];
  n: number[];
  ids?: number[];
}

const SUPPORTED_FORMAT = 3;
const TILE_CACHE_SIZE = 150;
/** A view needing more than this is drawn from per-tile counts instead of loading every listing. */
const MAX_DETAIL_TILES = 32;
const MAX_DETAIL_ROWS = 40_000;
const LIST_LIMIT = 400;
const WIDE_LIST_TARGET = 60;
const WIDE_LIST_TILES = 12;
const NAME_SEARCH_TILES = 16;
const MAX_READ_ATTEMPTS = 4;

/** Listings in view that belong to at least one of these networks. */
export type NetworkCounts = (networkIds: number[]) => number;

/** Thrown when files from two different releases are mixed, i.e. the site was redeployed under this page. */
class StaleDataError extends Error {}

export function haversineMiles(lat1: number, lon1: number, lat2: number, lon2: number): number {
  const rad = Math.PI / 180;
  const a =
    Math.sin(((lat2 - lat1) * rad) / 2) ** 2 +
    Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(((lon2 - lon1) * rad) / 2) ** 2;
  return 3958.7613 * 2 * Math.asin(Math.min(1, Math.sqrt(a)));
}

/** Same folding as tokenize() in ingest/static_site.py. */
export function tokenize(text: string): string[] {
  const folded = text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
  return [...new Set(folded.match(/[a-z0-9]{2,}/g) ?? [])];
}

async function getJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init);
  // Pages answers unknown paths with index.html and status 200, so check the type as well as the status.
  if (resp.ok && (resp.headers.get("content-type") ?? "").includes("json")) {
    return (await resp.json()) as T;
  }
  if (resp.ok || resp.status === 404) throw new StaleDataError(`${url} is not part of this release`);
  throw new Error(`${url} failed (${resp.status})`);
}

function undelta(deltas: number[]): number[] {
  let acc = 0;
  return deltas.map((d) => (acc += d));
}

/** Listings at position k of an array holding four counts per entry, one for each value of the row flags. */
function sumFlags(counts: number[], k: number, flags: number[]): number {
  return flags.reduce((sum, f) => sum + counts[4 * k + f], 0);
}

function boxFromKey(key: string): TileBox {
  const [z, x, y] = key.split("-").map(Number);
  const n = 2 ** z;
  return {
    west: (x / n) * 360 - 180,
    east: ((x + 1) / n) * 360 - 180,
    south: (y / n) * 180 - 90,
    north: ((y + 1) / n) * 180 - 90,
  };
}

/** Distance from a point to the nearest edge of a tile (0 when inside). */
function milesToBox(p: LatLon, b: TileBox): number {
  let lon = Math.min(b.east, Math.max(b.west, p.lon));
  if (p.lon < b.west || p.lon > b.east) {
    const gap = (edge: number) => Math.abs(((p.lon - edge + 540) % 360) - 180);
    lon = gap(b.west) < gap(b.east) ? b.west : b.east;
  }
  return haversineMiles(p.lat, p.lon, Math.min(b.north, Math.max(b.south, p.lat)), lon);
}

function lonRanges(west: number, east: number): Array<[number, number]> {
  return west > east
    ? [
        [west, 180],
        [-180, east],
      ]
    : [[west, east]];
}

export class StaticStore {
  private index!: IndexFile;
  private boxes: TileBox[] = [];
  private starts: number[] = [];
  private shards = new Set<string>();
  private split = new Set<string>();
  private tiles = new Map<number, Promise<Tile>>();
  private files = new Map<string, Promise<unknown>>();
  private extra = new Map<number, Listing>();
  private specialtyNames = new Map<number, string>();
  /** Set after a redeploy: copies the browser cached around the switch may be from the old release. */
  private skipHttpCache = false;
  private indexReload: Promise<void> | null = null;

  static async open(): Promise<StaticStore> {
    const store = new StaticStore();
    await store.loadIndex();
    return store;
  }

  get releaseDate(): string {
    return this.index.release_date;
  }

  /** Version shared by every file of the loaded release. */
  get version(): string {
    return this.index.v;
  }

  setSpecialtyNames(names: Map<number, string>): void {
    this.specialtyNames = names;
  }

  /** Keep a listing built from the CMS API so it can be opened even if it is not in this release. */
  remember(listing: Listing): void {
    this.extra.set(listing.id, listing);
  }

  private async loadIndex(): Promise<void> {
    const index = await getJson<IndexFile>("/data/static_index.json", { cache: "no-cache" });
    if (index.format !== SUPPORTED_FORMAT) {
      throw new Error("The site was updated. Please reload the page.");
    }
    if (index.v === this.index?.v) return; // same release: nothing loaded so far is out of date
    this.index = index;
    this.boxes = index.tiles.map(boxFromKey);
    let acc = 0;
    this.starts = index.counts.map((n) => {
      const start = acc;
      acc += n;
      return start;
    });
    this.shards = new Set(index.name_shards);
    this.split = new Set(index.name_split);
    this.tiles.clear();
    this.files.clear();
  }

  /**
   * Run a read that may span several files, all against one index. If a redeploy swapped the files underneath us,
   * reload the index and read again. A read also starts over when another one reloaded the index meanwhile: each of
   * its files was valid when fetched, but tile numbers and network positions differ between releases.
   */
  private async fresh<T>(read: () => Promise<T>): Promise<T> {
    let reloaded = false;
    for (let attempt = 1; ; attempt++) {
      const { index } = this;
      try {
        const result = await read();
        if (this.index === index) return result;
      } catch (err) {
        if (this.index === index) {
          if (!(err instanceof StaleDataError) || reloaded) throw err;
          reloaded = true;
          await this.reloadIndex();
        }
      }
      if (attempt >= MAX_READ_ATTEMPTS) throw new Error("The site is being updated. Please try again.");
    }
  }

  /** Shared by reads that notice a redeploy at the same time. */
  private reloadIndex(): Promise<void> {
    this.skipHttpCache = true;
    this.indexReload ??= this.loadIndex().finally(() => {
      this.indexReload = null;
    });
    return this.indexReload;
  }

  /** Fetch a data file, rejecting one from any release other than the loaded index's. */
  private async fetchVersioned<T extends { v: string }>(rel: string): Promise<T> {
    const { v } = this.index;
    const init: RequestInit | undefined = this.skipHttpCache ? { cache: "reload" } : undefined;
    const body = await getJson<T>(`/data/s/${rel}.json?v=${v}`, init);
    if (body.v !== v) throw new StaleDataError(rel);
    return body;
  }

  private file<T extends { v: string }>(rel: string): Promise<T> {
    let pending = this.files.get(rel) as Promise<T> | undefined;
    if (!pending) {
      const started = this.fetchVersioned<T>(rel);
      pending = started;
      this.files.set(rel, started);
      started.catch(() => {
        if (this.files.get(rel) === started) this.files.delete(rel);
      });
    }
    return pending;
  }

  private tile(i: number): Promise<Tile> {
    let pending = this.tiles.get(i);
    if (pending) {
      this.tiles.delete(i); // re-insert below: Map order is the LRU order
    } else {
      const expected = this.index.counts[i];
      const started = this.fetchVersioned<{ v: string; h: string; r: Row[] }>(`t/${this.index.tiles[i]}`).then((raw) => {
        if (raw.r.length !== expected) throw new StaleDataError(this.index.tiles[i]);
        return { hash: raw.h, listings: raw.r.map((r) => this.toListing(r)) };
      });
      pending = started;
      started.catch(() => {
        if (this.tiles.get(i) === started) this.tiles.delete(i);
      });
    }
    this.tiles.set(i, pending);
    if (this.tiles.size > TILE_CACHE_SIZE) {
      this.tiles.delete(this.tiles.keys().next().value as number);
    }
    return pending;
  }

  private toListing(r: Row): Listing {
    return {
      id: r[0],
      fhir_id: r[1],
      name: displayName(r[2], r[3], r[10]),
      listed_name: r[2],
      address: r[3],
      city: r[4],
      state: r[5],
      zip: r[6],
      phone: r[7],
      lat: r[8],
      lon: r[9],
      org_name: r[10],
      org_id: null,
      provider_type: r[11] & 1 ? "individual" : "organization",
      accepting_new_patients: Boolean(r[11] & 2),
      practitioner_count: r[12],
      specialty_ids: r[13],
      primary_specialty: r[13].length > 0 ? (this.specialtyNames.get(r[13][0]) ?? "") : "",
    };
  }

  /**
   * Per-tile listing counts for any of the ids (summed, so a listing with two of them counts twice), limited to
   * listings with one of the given row flags.
   */
  private async tileCounts(folder: "sp" | "nt", ids: Array<number | string>, flags: number[]): Promise<Map<number, number>> {
    const out = new Map<number, number>();
    for (const body of await Promise.all(ids.map((id) => this.countFile(`${folder}/${id}`)))) {
      if (!body) continue;
      undelta(body.t).forEach((tile, k) => out.set(tile, (out.get(tile) ?? 0) + sumFlags(body.n, k, flags)));
    }
    return out;
  }

  private countFile(path: string): Promise<CountFile | null> {
    return this.file<CountFile>(path).catch((err) => {
      // An id from an old shared link that this release no longer has matches nothing; it is not a redeploy
      // unless the index itself is out of date.
      if (err instanceof StaleDataError) return this.confirmMissing(err);
      throw err;
    });
  }

  private async confirmMissing(err: StaleDataError): Promise<null> {
    const live = await getJson<IndexFile>("/data/static_index.json", { cache: "no-cache" });
    if (live.v !== this.index.v) throw err;
    return null;
  }

  /** Row tests for "takes any of these networks", one per tile. */
  private async networkTests(networkIds: number[], tileIds: number[]): Promise<Array<(row: number) => boolean>> {
    const { ids } = await this.file<{ v: string; ids: number[] }>("networks");
    const wanted = new Set(networkIds.map((id) => ids.indexOf(id)).filter((k) => k >= 0));
    return Promise.all(
      tileIds.map(async (i) => {
        const { sets, rows } = await this.tileNetworks(i);
        const hit = sets.map((s) => s.some((k) => wanted.has(k)));
        return (row: number) => hit[rows[row]];
      }),
    );
  }

  private async tileNetworks(i: number): Promise<{ sets: number[][]; rows: number[] }> {
    const [tile, raw] = await Promise.all([
      this.tile(i),
      this.file<{ v: string; h: string; s: number[][]; i: number[] }>(`n/${this.index.tiles[i]}`),
    ]);
    if (raw.h !== tile.hash) throw new StaleDataError(this.index.tiles[i]);
    return { sets: raw.s, rows: raw.i };
  }

  search(params: BboxQueryParams): Promise<BboxResponse> {
    return this.fresh(() => this.searchOnce(params));
  }

  /** How many listings a search would find for any set of networks, or null if the view is too wide to load. */
  networkCounts(params: BboxQueryParams): Promise<NetworkCounts | null> {
    return this.fresh(async () => {
      const view = await this.viewFor({ ...params, networkIds: [], insurer: "" });
      if (!view.small) return null;
      const [{ ids }, tiles, networks] = await Promise.all([
        this.file<{ v: string; ids: number[] }>("networks"),
        Promise.all(view.candidates.map((i) => this.tile(i))),
        Promise.all(view.candidates.map((i) => this.tileNetworks(i))),
      ]);
      // Listings with identical networks are counted together, so one in several networks still counts once
      const sizes: number[] = [];
      const groupsOf = new Map<number, number[]>();
      networks.forEach(({ sets, rows }, t) => {
        const found = new Array<number>(sets.length).fill(0);
        tiles[t].listings.forEach((l, row) => {
          if (view.milesIfMatch(l) !== null) found[rows[row]]++;
        });
        sets.forEach((set, k) => {
          if (found[k] === 0) return;
          const group = sizes.push(found[k]) - 1;
          for (const n of set) {
            const groups = groupsOf.get(ids[n]);
            if (groups) groups.push(group);
            else groupsOf.set(ids[n], [group]);
          }
        });
      });
      return (networkIds) => {
        const groups = new Set(networkIds.flatMap((id) => groupsOf.get(id) ?? []));
        let total = 0;
        for (const g of groups) total += sizes[g];
        return total;
      };
    });
  }

  /** The tiles a search has to look at, and its test for one listing (all filters except networks). */
  private async viewFor(p: BboxQueryParams) {
    const specialtyIds = p.specialtyIds ?? [];
    const networkIds = p.networkIds ?? [];
    const origin: LatLon | null =
      p.originLat != null && p.originLon != null ? { lat: p.originLat, lon: p.originLon } : null;
    const radius = origin && p.radiusMiles && p.radiusMiles > 0 ? p.radiusMiles : Infinity;
    const ranges = lonRanges(p.west, p.east);
    const lonSpan = p.west > p.east ? 360 - p.west + p.east : p.east - p.west;
    const center = origin ?? {
      lat: (p.north + p.south) / 2,
      lon: ((p.west + lonSpan / 2 + 540) % 360) - 180,
    };

    // Row flags (bit 0 individual, bit 1 accepting) that pass the provider-type and accepting-patients filters
    const flags = [0, 1, 2, 3].filter(
      (f) =>
        (!p.providerType || p.providerType === "all" || (f & 1 ? "individual" : "organization") === p.providerType) &&
        (!p.acceptingNewPatients || (f & 2) !== 0),
    );
    const [specTiles, netTiles] = await Promise.all([
      specialtyIds.length > 0 ? this.tileCounts("sp", specialtyIds, flags) : null,
      p.insurer || networkIds.length > 0
        ? this.tileCounts("nt", p.insurer ? [p.insurer] : networkIds, flags)
        : null,
    ]);

    // Upper bound on matches per candidate tile, from the count files alone
    const upTo = new Map<number, number>();
    this.boxes.forEach((b, i) => {
      if (b.south > p.north || b.north < p.south) return;
      if (!ranges.some(([w, e]) => b.west <= e && b.east >= w)) return;
      const n = Math.min(
        sumFlags(this.index.flag_counts, i, flags),
        specTiles ? (specTiles.get(i) ?? 0) : Infinity,
        netTiles ? (netTiles.get(i) ?? 0) : Infinity,
      );
      if (n === 0 || (origin && milesToBox(origin, b) > radius)) return;
      upTo.set(i, n);
    });

    const wantedSpecs = new Set(specialtyIds);
    const inView = (l: Listing) =>
      l.lat <= p.north && l.lat >= p.south && ranges.some(([w, e]) => l.lon >= w && l.lon <= e);

    /** Miles from the origin or map center, or null if the listing is not a match. */
    const milesIfMatch = (l: Listing): number | null => {
      if (!inView(l)) return null;
      if (p.providerType && p.providerType !== "all" && l.provider_type !== p.providerType) return null;
      if (p.acceptingNewPatients && !l.accepting_new_patients) return null;
      if (wantedSpecs.size > 0 && !l.specialty_ids.some((id) => wantedSpecs.has(id))) return null;
      const miles = haversineMiles(center.lat, center.lon, l.lat, l.lon);
      return miles > radius ? null : miles;
    };

    const candidates = [...upTo.keys()];
    const rows = candidates.reduce((sum, i) => sum + this.index.counts[i], 0);
    const small = candidates.length <= MAX_DETAIL_TILES && (rows <= MAX_DETAIL_ROWS || candidates.length <= 4);
    return { origin, center, ranges, upTo, candidates, small, wantedSpecs, milesIfMatch };
  }

  private async searchOnce(p: BboxQueryParams): Promise<BboxResponse> {
    const { origin, center, ranges, upTo, candidates, small, wantedSpecs, milesIfMatch } = await this.viewFor(p);
    // An insurer's networks come from its count file: p.networkIds may be from before a redeploy
    const insurerFile = p.insurer ? await this.countFile(`nt/${p.insurer}`) : null;
    const networkIds = insurerFile?.ids ?? p.networkIds ?? [];

    /** Matches in these tiles, nearest first within each group; the first `withCare` have care information. */
    const collect = async (tileIds: number[]): Promise<{ pins: LocationPin[]; withCare: number }> => {
      const [loaded, takesNetwork] = await Promise.all([
        Promise.all(tileIds.map((i) => this.tile(i))),
        networkIds.length > 0 ? this.networkTests(networkIds, tileIds) : null,
      ]);
      const out: Listing[] = [];
      for (let t = 0; t < tileIds.length; t++) {
        const { listings } = loaded[t];
        for (let row = 0; row < listings.length; row++) {
          const l = listings[row];
          const miles = milesIfMatch(l);
          if (miles === null || (takesNetwork && !takesNetwork[t](row))) continue;
          // Name the specialty that was searched for, not just the location's first one
          const matched = l.specialty_ids.find((id) => wantedSpecs.has(id));
          const shown = matched
            ? { ...l, primary_specialty: this.specialtyNames.get(matched) ?? l.primary_specialty }
            : l;
          // With no ZIP the list is still ordered from the middle of the map, but no distance is shown
          out.push(origin ? { ...shown, distance_miles: miles } : shown);
        }
      }
      const dist = (pin: LocationPin) =>
        pin.distance_miles ?? haversineMiles(center.lat, center.lon, pin.lat, pin.lon);
      const ranked = out
        .map((pin) => ({ pin, care: hasCareInfo(pin), d: dist(pin) }))
        .sort((a, b) => Number(b.care) - Number(a.care) || a.d - b.d || a.pin.id - b.pin.id);
      return { pins: ranked.map((x) => x.pin), withCare: ranked.filter((x) => x.care).length };
    };

    const base = {
      limit: LIST_LIMIT,
      release_date: this.index.release_date,
    };
    if (small) {
      const { pins, withCare } = await collect(candidates);
      return { ...base, pins, with_care_info: withCare, count: pins.length, truncated: pins.length > LIST_LIMIT };
    }

    // Wide view: draw totals per tile, and list only the matches nearest the origin or map center
    const density: DensityPoint[] = [];
    let total = 0;
    for (const [i, n] of upTo) {
      const [lat, lon] = [this.index.centers[2 * i], this.index.centers[2 * i + 1]];
      if (lat > p.north || lat < p.south || !ranges.some(([w, e]) => lon >= w && lon <= e)) continue;
      density.push({ lat, lon, count: n });
      total += n;
    }
    const nearest = candidates
      .map((i) => ({ i, d: milesToBox(center, this.boxes[i]) }))
      .sort((a, b) => a.d - b.d)
      .slice(0, WIDE_LIST_TILES)
      .map((x) => x.i);
    let found: { pins: LocationPin[]; withCare: number } = { pins: [], withCare: 0 };
    for (let k = 4; found.withCare < WIDE_LIST_TARGET && k <= WIDE_LIST_TILES; k += 4) {
      found = await collect(nearest.slice(0, k));
      if (k >= nearest.length) break;
    }
    const pins = found.pins.slice(0, WIDE_LIST_TARGET);
    return { ...base, pins, with_care_info: found.withCare, count: Math.max(total, pins.length), truncated: false, density };
  }

  /** Find a listing by id: already loaded, near `hint`, or remembered from a CMS API search. */
  findListing(id: number, hint: LatLon | null): Promise<{ listing: Listing; networkIds: number[] } | null> {
    return this.fresh(async () => {
      const order = [...this.tiles.keys()].reverse();
      if (hint) {
        const near = this.boxes
          .map((b, i) => ({ i, d: milesToBox(hint, b) }))
          .sort((a, b) => a.d - b.d)
          .slice(0, 8)
          .map((x) => x.i);
        order.push(...near.filter((i) => !this.tiles.has(i)));
      }
      for (const i of order) {
        const { listings } = await this.tile(i);
        const row = listings.findIndex((l) => l.id === id);
        if (row < 0) continue;
        const listing = listings[row];
        try {
          const [{ sets, rows }, { ids }] = await Promise.all([
            this.tileNetworks(i),
            this.file<{ v: string; ids: number[] }>("networks"),
          ]);
          return { listing, networkIds: sets[rows[row]].map((k) => ids[k]) };
        } catch (err) {
          if (err instanceof StaleDataError) throw err;
          return { listing, networkIds: [] };
        }
      }
      const extra = this.extra.get(id);
      return extra ? { listing: extra, networkIds: [] } : null;
    });
  }

  /** Listings whose facility name, organization or city contain every word (as a prefix), nearest first. */
  searchNames(query: string, center: LatLon, limit: number): Promise<Listing[]> {
    // "Dr. Smith" means Smith, not the many facilities named after a street such as "515 South Dr"
    const words = tokenize(query);
    const tokens = (words.length > 1 && /^(dr|doctor)$/.test(words[0]) ? words.slice(1) : words).slice(0, 8);
    if (tokens.length === 0) return Promise.resolve([]);
    return this.fresh(async () => {
      const found = await Promise.all(tokens.map((t) => this.ordinalsFor(t)));
      const lists = found.filter((f): f is number[] => f !== null).sort((a, b) => a.length - b.length);
      const byTile = new Map<number, number[]>();
      if (lists.length > 0) {
        const rest = lists.slice(1).map((l) => new Set(l));
        for (const ord of lists[0]) {
          if (!rest.every((s) => s.has(ord))) continue;
          const tile = this.tileOfOrdinal(ord);
          const rows = byTile.get(tile);
          if (rows) rows.push(ord - this.starts[tile]);
          else byTile.set(tile, [ord - this.starts[tile]]);
        }
      } else {
        // Only very common words ("medical center"): look through the closest tiles instead
        this.boxes.forEach((_b, i) => byTile.set(i, []));
      }
      const order = [...byTile.keys()]
        .map((i) => ({ i, d: milesToBox(center, this.boxes[i]) }))
        .sort((a, b) => a.d - b.d)
        .slice(0, NAME_SEARCH_TILES)
        .map((x) => x.i);

      const hits: Array<{ listing: Listing; inName: boolean; d: number }> = [];
      for (let k = 0; k < order.length && hits.length < limit; k += 4) {
        const batch = order.slice(k, k + 4);
        const loaded = await Promise.all(batch.map((i) => this.tile(i)));
        batch.forEach((tileId, b) => {
          const rows = byTile.get(tileId) ?? [];
          const pool = rows.length > 0 ? rows.map((r) => loaded[b].listings[r]) : loaded[b].listings;
          for (const listing of pool) {
            const nameWords = tokenize(`${listing.listed_name} ${listing.org_name}`);
            const allWords = [...nameWords, ...tokenize(listing.city)];
            if (!tokens.every((t) => allWords.some((w) => w.startsWith(t)))) continue;
            hits.push({
              listing,
              inName: tokens.every((t) => nameWords.some((w) => w.startsWith(t))),
              d: haversineMiles(center.lat, center.lon, listing.lat, listing.lon),
            });
          }
        });
      }
      return hits
        .sort((a, b) => Number(b.inName) - Number(a.inName) || a.d - b.d)
        .slice(0, limit)
        .map((h) => h.listing);
    });
  }

  /** Listing ordinals whose words start with the token; null when it is too common to be indexed. */
  private async ordinalsFor(token: string): Promise<number[] | null> {
    let key = token.slice(0, 2);
    if (this.split.has(key)) {
      if (token.length < 3) return null;
      key = token.slice(0, 3);
    }
    if (!this.shards.has(key)) return [];
    const { t } = await this.file<{ v: string; t: Record<string, number[] | 0> }>(`q/${key}`);
    const out = new Set<number>();
    for (const [word, deltas] of Object.entries(t)) {
      if (!word.startsWith(token)) continue;
      if (deltas === 0) return null;
      for (const ord of undelta(deltas)) out.add(ord);
    }
    return [...out];
  }

  private tileOfOrdinal(ord: number): number {
    let lo = 0;
    let hi = this.starts.length - 1;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (this.starts[mid] <= ord) lo = mid;
      else hi = mid - 1;
    }
    return lo;
  }
}
