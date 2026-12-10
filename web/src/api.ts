import type {
  BboxResponse,
  LocationDetailResponse,
  MetaResponse,
  SearchResponse,
} from "./types";

let activeApiVersion = "";

export function setApiReleaseVersion(releaseDate: string, manifestHash = ""): void {
  if (!releaseDate || releaseDate === "unseeded") return;
  if (manifestHash) {
    activeApiVersion = `${releaseDate}-${manifestHash.slice(0, 12)}`;
  } else if (!activeApiVersion.startsWith(`${releaseDate}-`)) {
    activeApiVersion = releaseDate;
  }
}

export async function fetchMeta(): Promise<MetaResponse> {
  const resp = await fetch("/api/meta");
  if (!resp.ok) {
    throw new Error(`Meta request failed (${resp.status})`);
  }
  const data = (await resp.json()) as MetaResponse;
  if (data.release_date && data.release_date !== "unseeded") {
    setApiReleaseVersion(data.release_date, data.manifest_hash);
  }
  return data;
}

export interface BboxQueryParams {
  north: number;
  south: number;
  east: number;
  west: number;
  specialtyIds?: number[];
  networkIds?: number[];
  providerType?: "all" | "organization" | "individual";
  acceptingNewPatients?: boolean;
  originLat?: number | null;
  originLon?: number | null;
  radiusMiles?: number;
  limit?: number;
}

export async function fetchBbox(
  params: BboxQueryParams,
  signal?: AbortSignal,
): Promise<BboxResponse> {
  const qs = new URLSearchParams();
  // Round bounds to 4 decimals (~11m) to maximize edge cache hit rate
  qs.set("north", params.north.toFixed(4));
  qs.set("south", params.south.toFixed(4));
  qs.set("east", params.east.toFixed(4));
  qs.set("west", params.west.toFixed(4));

  if (params.specialtyIds && params.specialtyIds.length > 0) {
    qs.set("specialty_ids", [...params.specialtyIds].sort((a, b) => a - b).join(","));
  }
  if (params.networkIds && params.networkIds.length > 0) {
    qs.set("network_ids", [...params.networkIds].sort((a, b) => a - b).join(","));
  }
  if (params.providerType && params.providerType !== "all") {
    qs.set("provider_type", params.providerType);
  }
  if (params.acceptingNewPatients) {
    qs.set("accepting_new_patients", "1");
  }
  if (
    params.originLat !== null &&
    params.originLat !== undefined &&
    params.originLon !== null &&
    params.originLon !== undefined
  ) {
    const latSpan = params.north - params.south;
    const lonSpan =
      params.west > params.east
        ? 360 - params.west + params.east
        : params.east - params.west;
    const hasRadius = Boolean(params.radiusMiles && params.radiusMiles > 0);
    // Only request origin distance sorting on wide viewports when bounded by radiusMiles
    if (hasRadius || (latSpan <= 3.0 && lonSpan <= 3.0)) {
      qs.set("origin_lat", params.originLat.toFixed(4));
      qs.set("origin_lon", params.originLon.toFixed(4));
      if (hasRadius) {
        qs.set("radius_miles", String(params.radiusMiles));
      }
    }
  }
  if (params.limit) {
    qs.set("limit", String(params.limit));
  }
  if (activeApiVersion) {
    qs.set("v", activeApiVersion);
  }

  const resp = await fetch(`/api/bbox?${qs.toString()}`, { signal });
  if (!resp.ok) {
    throw new Error(`Provider area search failed (${resp.status})`);
  }
  return (await resp.json()) as BboxResponse;
}

export async function fetchLocationDetail(
  locationId: number,
  signal?: AbortSignal,
): Promise<LocationDetailResponse> {
  const qs = activeApiVersion ? `?v=${encodeURIComponent(activeApiVersion)}` : "";
  const resp = await fetch(`/api/location/${locationId}${qs}`, { signal });
  if (!resp.ok) {
    throw new Error(`Facility lookup failed (${resp.status})`);
  }
  return (await resp.json()) as LocationDetailResponse;
}

export async function fetchNameSearch(
  query: string,
  signal?: AbortSignal,
): Promise<SearchResponse> {
  const qs = new URLSearchParams({ q: query, limit: "15" });
  if (activeApiVersion) {
    qs.set("v", activeApiVersion);
  }
  const resp = await fetch(`/api/search?${qs.toString()}`, { signal });
  if (!resp.ok) {
    throw new Error(`Name search failed (${resp.status})`);
  }
  return (await resp.json()) as SearchResponse;
}
