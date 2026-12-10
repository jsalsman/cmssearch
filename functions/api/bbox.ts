import { getActiveReleaseMeta, jsonResponse } from "../_lib/cache";
import {
  haversineMiles,
  parseBoolFlag,
  parseFiniteNumber,
  parsePositiveIntList,
} from "../_lib/geo";
import type { BboxResponse, Env, LocationPin } from "../_lib/types";

interface LocationRow {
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
  provider_type: string;
  accepting_new_patients: number;
  practitioner_count: number;
  primary_specialty: string;
}

const DEFAULT_LIMIT = 400;
const MAX_LIMIT = 1000;

export const onRequestGet: PagesFunction<Env> = async (context) => {
  const url = new URL(context.request.url);
  const params = url.searchParams;

  const north = parseFiniteNumber(params.get("north"));
  const south = parseFiniteNumber(params.get("south"));
  const east = parseFiniteNumber(params.get("east"));
  const west = parseFiniteNumber(params.get("west"));

  if (
    north === null ||
    south === null ||
    east === null ||
    west === null ||
    south > north ||
    south < -90 ||
    north > 90 ||
    west < -180 ||
    east > 180
  ) {
    return jsonResponse(
      { error: "Valid north, south, east, and west bounding-box parameters are required." },
      "invalid",
      { status: 400 },
    );
  }

  const specialtyIds = parsePositiveIntList(params.get("specialty_ids"), 30);
  const networkIds = parsePositiveIntList(params.get("network_ids"), 30);

  const rawProviderType = (params.get("provider_type") ?? "all").trim().toLowerCase();
  const providerType =
    rawProviderType === "organization" || rawProviderType === "individual"
      ? rawProviderType
      : "all";

  const acceptingOnly = parseBoolFlag(params.get("accepting_new_patients"));

  const originLat = parseFiniteNumber(params.get("origin_lat"));
  const originLon = parseFiniteNumber(params.get("origin_lon"));
  const radiusMiles = parseFiniteNumber(params.get("radius_miles"));
  const hasOrigin =
    originLat !== null &&
    originLon !== null &&
    originLat >= -90 &&
    originLat <= 90 &&
    originLon >= -180 &&
    originLon <= 180;

  const requestedLimit = parseFiniteNumber(params.get("limit"));
  const limit = Math.min(
    MAX_LIMIT,
    Math.max(1, Math.floor(requestedLimit ?? DEFAULT_LIMIT)),
  );
  // Fetch slightly more when filtering by exact Haversine radius to avoid premature truncation
  const sqlLimit = hasOrigin && radiusMiles !== null ? Math.min(MAX_LIMIT * 2, limit * 2) : limit;

  const bindings: Array<string | number> = [south, north, west, east];
  const whereClauses: string[] = [
    "rt.min_lat >= ?",
    "rt.max_lat <= ?",
    "rt.min_lon >= ?",
    "rt.max_lon <= ?",
  ];

  // Covering index probes:
  //   idx_location_specialties_spec_loc(specialty_id, location_id)
  //   idx_location_networks_net_loc(network_id, location_id)
  if (specialtyIds.length > 0) {
    const placeholders = specialtyIds.map(() => "?").join(", ");
    whereClauses.push(
      `EXISTS (SELECT 1 FROM location_specialties ls WHERE ls.specialty_id IN (${placeholders}) AND ls.location_id = l.id)`,
    );
    bindings.push(...specialtyIds);
  }

  if (networkIds.length > 0) {
    const placeholders = networkIds.map(() => "?").join(", ");
    whereClauses.push(
      `EXISTS (SELECT 1 FROM location_networks ln WHERE ln.network_id IN (${placeholders}) AND ln.location_id = l.id)`,
    );
    bindings.push(...networkIds);
  }

  if (providerType !== "all") {
    whereClauses.push("l.provider_type = ?");
    bindings.push(providerType);
  }

  if (acceptingOnly) {
    whereClauses.push("l.accepting_new_patients = 1");
  }

  // Handle antimeridian wrap (west > east) safely if a user pans across 180° longitude
  let sql: string;
  if (west <= east) {
    sql = `
      SELECT
        l.id, l.name, l.address, l.city, l.state, l.zip, l.phone,
        l.lat, l.lon, l.org_id, l.provider_type, l.accepting_new_patients,
        l.practitioner_count, l.primary_specialty
      FROM locations_rtree rt
      JOIN locations l ON l.id = rt.id
      WHERE ${whereClauses.join(" AND ")}
      LIMIT ?
    `;
    bindings.push(sqlLimit + 1);
  } else {
    // Split longitude across [-180, east] and [west, 180]
    const extraClauses = whereClauses.slice(4);
    const extraBindings = bindings.slice(4);
    const extraSql = extraClauses.length > 0 ? ` AND ${extraClauses.join(" AND ")}` : "";
    sql = `
      SELECT
        l.id, l.name, l.address, l.city, l.state, l.zip, l.phone,
        l.lat, l.lon, l.org_id, l.provider_type, l.accepting_new_patients,
        l.practitioner_count, l.primary_specialty
      FROM locations_rtree rt
      JOIN locations l ON l.id = rt.id
      WHERE rt.min_lat >= ? AND rt.max_lat <= ?
        AND (rt.min_lon >= ? OR rt.max_lon <= ?)
        ${extraSql}
      LIMIT ?
    `;
    bindings.length = 0;
    bindings.push(south, north, west, east, ...extraBindings, sqlLimit + 1);
  }

  const [meta, queryResult] = await Promise.all([
    getActiveReleaseMeta(context.env.DB),
    context.env.DB.prepare(sql).bind(...bindings).all<LocationRow>(),
  ]);

  const rawRows = queryResult.results ?? [];
  let truncated = rawRows.length > sqlLimit;
  const workingRows = truncated ? rawRows.slice(0, sqlLimit) : rawRows;

  let pins: LocationPin[] = workingRows.map((row) => ({
    id: row.id,
    name: row.name,
    address: row.address,
    city: row.city,
    state: row.state,
    zip: row.zip,
    phone: row.phone,
    lat: row.lat,
    lon: row.lon,
    org_id: row.org_id,
    provider_type: row.provider_type === "individual" ? "individual" : "organization",
    accepting_new_patients: row.accepting_new_patients === 1,
    practitioner_count: row.practitioner_count,
    primary_specialty: row.primary_specialty,
  }));

  if (hasOrigin && originLat !== null && originLon !== null) {
    pins = pins
      .map((pin) => ({
        ...pin,
        distance_miles: Math.round(haversineMiles(originLat, originLon, pin.lat, pin.lon) * 10) / 10,
      }))
      .filter((pin) =>
        radiusMiles !== null && radiusMiles > 0
          ? (pin.distance_miles ?? Infinity) <= radiusMiles
          : true,
      )
      .sort((a, b) => (a.distance_miles ?? Infinity) - (b.distance_miles ?? Infinity));

    if (pins.length > limit) {
      truncated = true;
      pins = pins.slice(0, limit);
    }
  } else if (pins.length > limit) {
    truncated = true;
    pins = pins.slice(0, limit);
  }

  const response: BboxResponse = {
    pins,
    count: pins.length,
    truncated,
    limit,
    release_date: meta.release_date,
  };

  return jsonResponse(response, meta.release_date, {
    sMaxAge: 86400,
    maxAge: 300,
    etagSeed: `bbox-${pins.length}`,
  });
};
