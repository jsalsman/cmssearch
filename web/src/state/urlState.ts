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
  insurer: "",
  providerType: "all",
  acceptingOnly: false,
  selectedLocationId: null,
  selectedLat: null,
  selectedLon: null,
};

function parseIntList(raw: string | null): number[] {
  if (!raw) return [];
  return raw
    .split(",")
    .map((s) => Number(s.trim()))
    .filter((n) => Number.isSafeInteger(n) && n > 0);
}

function parseBoundedNumber(
  qs: URLSearchParams,
  key: string,
  min: number,
  max: number,
): number | null {
  const raw = qs.get(key);
  if (raw === null || raw.trim() === "") return null;
  const num = Number(raw);
  if (!Number.isFinite(num) || num < min || num > max) return null;
  return num;
}

/** True when the URL pins the map view (lat/lon), so a region default must not override it. */
export function urlHasViewport(): boolean {
  const qs = new URLSearchParams(window.location.search);
  return parseBoundedNumber(qs, "lat", -85, 85) !== null && parseBoundedNumber(qs, "lon", -180, 180) !== null;
}

export function readStateFromUrl(): AppFilterState {
  const qs = new URLSearchParams(window.location.search);

  const lat = parseBoundedNumber(qs, "lat", -85, 85);
  const lon = parseBoundedNumber(qs, "lon", -180, 180);
  const zoom = parseBoundedNumber(qs, "z", 3, 18);
  const originLat = parseBoundedNumber(qs, "olat", -90, 90);
  const originLon = parseBoundedNumber(qs, "olon", -180, 180);
  const radius = parseBoundedNumber(qs, "radius", 0, 100);
  const locId = parseBoundedNumber(qs, "loc", 1, Number.MAX_SAFE_INTEGER);

  const selectedLat = parseBoundedNumber(qs, "slat", -90, 90);
  const selectedLon = parseBoundedNumber(qs, "slon", -180, 180);

  const rawType = (qs.get("type") ?? "all").toLowerCase();
  const providerType =
    rawType === "organization" || rawType === "individual" ? rawType : "all";

  return {
    lat: lat ?? DEFAULT_STATE.lat,
    lon: lon ?? DEFAULT_STATE.lon,
    zoom: zoom ?? DEFAULT_STATE.zoom,
    zip: (qs.get("zip") ?? "").trim(),
    originLat: originLat !== null && originLon !== null ? originLat : null,
    originLon: originLat !== null && originLon !== null ? originLon : null,
    radiusMiles: radius ?? DEFAULT_STATE.radiusMiles,
    specialtyLabel: (qs.get("spec") ?? "").trim(),
    specialtyIds: parseIntList(qs.get("specialty_ids")),
    planLabel: (qs.get("plan") ?? "").trim(),
    networkIds: parseIntList(qs.get("network_ids")),
    insurer: (qs.get("insurer") ?? "").trim(),
    providerType,
    acceptingOnly: qs.get("accepting") === "1",
    selectedLocationId: locId !== null && Number.isSafeInteger(locId) ? locId : null,
    selectedLat: selectedLat !== null && selectedLon !== null ? selectedLat : null,
    selectedLon: selectedLat !== null && selectedLon !== null ? selectedLon : null,
  };
}

export function writeStateToUrl(state: AppFilterState): void {
  const qs = new URLSearchParams();
  qs.set("lat", state.lat.toFixed(4));
  qs.set("lon", state.lon.toFixed(4));
  qs.set("z", state.zoom.toFixed(2));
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
  if (state.insurer) {
    qs.set("insurer", state.insurer);
  } else if (state.networkIds.length > 0) {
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
    if (state.selectedLat !== null && state.selectedLon !== null) {
      qs.set("slat", state.selectedLat.toFixed(5));
      qs.set("slon", state.selectedLon.toFixed(5));
    }
  }

  const nextUrl = `${window.location.pathname}?${qs.toString()}`;
  window.history.replaceState(null, "", nextUrl);
}
