import type { AppFilterState } from "../types";

// Default starting view: Boston Metro (rich sample dataset + real OpenFreeMap vector tiles)
export const DEFAULT_STATE: AppFilterState = {
  lat: 42.3555,
  lon: -71.084,
  zoom: 12,
  zip: "",
  originLat: null,
  originLon: null,
  radiusMiles: 25,
  specialtyLabel: "",
  specialtyIds: [],
  planLabel: "",
  networkIds: [],
  providerType: "all",
  acceptingOnly: false,
  selectedLocationId: null,
};

function parseIntList(raw: string | null): number[] {
  if (!raw) return [];
  return raw
    .split(",")
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isSafeInteger(n) && n > 0);
}

export function readStateFromUrl(): AppFilterState {
  const qs = new URLSearchParams(window.location.search);

  const lat = Number(qs.get("lat"));
  const lon = Number(qs.get("lon"));
  const zoom = Number(qs.get("z"));
  const originLat = Number(qs.get("olat"));
  const originLon = Number(qs.get("olon"));
  const radius = Number(qs.get("radius"));
  const locId = Number(qs.get("loc"));

  const rawType = (qs.get("type") ?? "all").toLowerCase();
  const providerType =
    rawType === "organization" || rawType === "individual" ? rawType : "all";

  return {
    lat: Number.isFinite(lat) && qs.has("lat") ? lat : DEFAULT_STATE.lat,
    lon: Number.isFinite(lon) && qs.has("lon") ? lon : DEFAULT_STATE.lon,
    zoom: Number.isFinite(zoom) && qs.has("z") ? zoom : DEFAULT_STATE.zoom,
    zip: (qs.get("zip") ?? "").trim(),
    originLat: Number.isFinite(originLat) && qs.has("olat") ? originLat : null,
    originLon: Number.isFinite(originLon) && qs.has("olon") ? originLon : null,
    radiusMiles: Number.isFinite(radius) && qs.has("radius") ? radius : DEFAULT_STATE.radiusMiles,
    specialtyLabel: (qs.get("spec") ?? "").trim(),
    specialtyIds: parseIntList(qs.get("specialty_ids")),
    planLabel: (qs.get("plan") ?? "").trim(),
    networkIds: parseIntList(qs.get("network_ids")),
    providerType,
    acceptingOnly: qs.get("accepting") === "1",
    selectedLocationId: Number.isSafeInteger(locId) && locId > 0 ? locId : null,
  };
}

export function writeStateToUrl(
  state: AppFilterState,
  bounds?: { north: number; south: number; east: number; west: number },
): void {
  const qs = new URLSearchParams();
  qs.set("lat", state.lat.toFixed(4));
  qs.set("lon", state.lon.toFixed(4));
  qs.set("z", state.zoom.toFixed(2));
  if (bounds) {
    qs.set("n", bounds.north.toFixed(4));
    qs.set("s", bounds.south.toFixed(4));
    qs.set("e", bounds.east.toFixed(4));
    qs.set("w", bounds.west.toFixed(4));
  }
  if (state.zip) qs.set("zip", state.zip);
  if (state.originLat !== null && state.originLon !== null) {
    qs.set("olat", state.originLat.toFixed(4));
    qs.set("olon", state.originLon.toFixed(4));
    qs.set("radius", String(state.radiusMiles));
  }
  if (state.specialtyIds.length > 0) {
    qs.set("specialty_ids", state.specialtyIds.join(","));
    if (state.specialtyLabel) qs.set("spec", state.specialtyLabel);
  }
  if (state.networkIds.length > 0) {
    qs.set("network_ids", state.networkIds.join(","));
    if (state.planLabel) qs.set("plan", state.planLabel);
  }
  if (state.providerType !== "all") {
    qs.set("type", state.providerType);
  }
  if (state.acceptingOnly) {
    qs.set("accepting", "1");
  }
  if (state.selectedLocationId !== null) {
    qs.set("loc", String(state.selectedLocationId));
  }

  const nextUrl = `${window.location.pathname}?${qs.toString()}`;
  window.history.replaceState(null, "", nextUrl);
}
