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
const MILES_PER_DEG_LAT = 69.172;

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
  const hasRadius = hasOrigin && radiusMiles !== null && radiusMiles > 0;

  const requestedLimit = parseFiniteNumber(params.get("limit"));
  const limit = Math.min(
    MAX_LIMIT,
    Math.max(1, Math.floor(requestedLimit ?? DEFAULT_LIMIT)),
  );

  // Tighten R*Tree search bounds to the intersection of the viewport and the radius circle's bounding box
  let querySouth = south;
  let queryNorth = north;
  let queryWest = west;
  let queryEast = east;
  const isAntimeridianWrap = west > east;

  if (hasRadius && originLat !== null && originLon !== null && radiusMiles !== null) {
    // 2% padding guarantees no boundary point is excluded before exact Haversine check
    const padRadius = radiusMiles * 1.02;
    const latDelta = padRadius / 68.7;
    const cosLat = Math.max(0.05, Math.cos((originLat * Math.PI) / 180));
    const lonDelta = padRadius / (68.7 * cosLat);

    querySouth = Math.max(south, originLat - latDelta);
    queryNorth = Math.min(north, originLat + latDelta);

    if (!isAntimeridianWrap) {
      queryWest = Math.max(west, originLon - lonDelta);
      queryEast = Math.min(east, originLon + lonDelta);
    }

    if (querySouth > queryNorth || (!isAntimeridianWrap && queryWest > queryEast)) {
      const meta = await getActiveReleaseMeta(context.env.DB);
      const empty: BboxResponse = {
        pins: [],
        count: 0,
        truncated: false,
        limit,
        release_date: meta.release_date,
      };
      return jsonResponse(empty, meta.release_date, {
        sMaxAge: 86400,
        maxAge: 300,
        etagSeed: "bbox-0",
      });
    }
  }

  const filterClauses: string[] = [];
  const filterBindings: Array<string | number> = [];

  // Covering index probes:
  //   sqlite_autoindex_location_specialties_1 / idx_location_specialties_spec_loc
  //   sqlite_autoindex_location_networks_1 / idx_location_networks_net_loc
  if (specialtyIds.length > 0) {
    const placeholders = specialtyIds.map(() => "?").join(", ");
    filterClauses.push(
      `EXISTS (SELECT 1 FROM location_specialties ls WHERE ls.specialty_id IN (${placeholders}) AND ls.location_id = l.id)`,
    );
    filterBindings.push(...specialtyIds);
  }

  if (networkIds.length > 0) {
    const placeholders = networkIds.map(() => "?").join(", ");
    filterClauses.push(
      `EXISTS (SELECT 1 FROM location_networks ln WHERE ln.network_id IN (${placeholders}) AND ln.location_id = l.id)`,
    );
    filterBindings.push(...networkIds);
  }

  if (providerType !== "all") {
    filterClauses.push("l.provider_type = ?");
    filterBindings.push(providerType);
  }

  if (acceptingOnly) {
    filterClauses.push("l.accepting_new_patients = 1");
  }

  // Apply squared equirectangular distance filter + ORDER BY BEFORE LIMIT when an origin is supplied
  // so dense bounding-box corners can never crowd out nearby in-radius facilities.
  let orderBySql = "";
  const orderBindings: number[] = [];
  if (hasOrigin && originLat !== null && originLon !== null) {
    const lonMilesPerDeg =
      MILES_PER_DEG_LAT * Math.max(0.05, Math.cos((originLat * Math.PI) / 180));
    const distSqExpr =
      `(((l.lat - ?) * ${MILES_PER_DEG_LAT}) * ((l.lat - ?) * ${MILES_PER_DEG_LAT}) ` +
      `+ ((l.lon - ?) * ?) * ((l.lon - ?) * ?))`;

    if (hasRadius && radiusMiles !== null) {
      // Slightly generous (1.03x) squared-mile bound before exact Haversine check in TypeScript
      const maxDistSq = (radiusMiles * 1.03) * (radiusMiles * 1.03);
      filterClauses.push(`${distSqExpr} <= ?`);
      filterBindings.push(
        originLat,
        originLat,
        originLon,
        lonMilesPerDeg,
        originLon,
        lonMilesPerDeg,
        maxDistSq,
      );
    }

    orderBySql = `ORDER BY ${distSqExpr} ASC`;
    orderBindings.push(
      originLat,
      originLat,
      originLon,
      lonMilesPerDeg,
      originLon,
      lonMilesPerDeg,
    );
  }

  const extraSql = filterClauses.length > 0 ? ` AND ${filterClauses.join(" AND ")}` : "";
  // Fetch a small buffer (+20) when radius is active to absorb rare 1-3% equirectangular edge points
  const sqlLimit = hasRadius ? limit + 20 : limit;
  const bindings: Array<string | number> = [
    querySouth,
    queryNorth,
    queryWest,
    queryEast,
    ...filterBindings,
    ...orderBindings,
    sqlLimit + 1,
  ];

  const lonCondition = isAntimeridianWrap
    ? "(rt.min_lon >= ? OR rt.max_lon <= ?)"
    : "rt.min_lon >= ? AND rt.max_lon <= ?";

  const sql = `
    SELECT
      l.id, l.name, l.address, l.city, l.state, l.zip, l.phone,
      l.lat, l.lon, l.org_id, l.provider_type, l.accepting_new_patients,
      l.practitioner_count, l.primary_specialty
    FROM locations_rtree rt
    JOIN locations l ON l.id = rt.id
    WHERE rt.min_lat >= ? AND rt.max_lat <= ?
      AND ${lonCondition}
      ${extraSql}
    ${orderBySql}
    LIMIT ?
  `;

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
        hasRadius && radiusMiles !== null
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
