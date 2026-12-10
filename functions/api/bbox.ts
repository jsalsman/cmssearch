import { getActiveReleaseMeta, jsonResponse, withEdgeCache } from "../_lib/cache";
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
const MAX_RADIUS_MILES = 100;
const MAX_UNBOUNDED_SORT_SPAN_DEG = 3.0;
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
    west > 180 ||
    east < -180 ||
    east > 180
  ) {
    return jsonResponse(
      { error: "Valid north, south, east, and west bounding-box parameters are required." },
      "invalid",
      { status: 400 },
    );
  }

  const meta = await getActiveReleaseMeta(context.env.DB);

  return withEdgeCache(context, meta, async () => {
    const specialtyIds = parsePositiveIntList(params.get("specialty_ids"), 40);
    const networkIds = parsePositiveIntList(params.get("network_ids"), 100);

    const rawProviderType = (params.get("provider_type") ?? "all").trim().toLowerCase();
    const providerType =
      rawProviderType === "organization" || rawProviderType === "individual"
        ? rawProviderType
        : "all";

    const acceptingOnly = parseBoolFlag(params.get("accepting_new_patients"));

    const originLat = parseFiniteNumber(params.get("origin_lat"));
    const originLon = parseFiniteNumber(params.get("origin_lon"));
    const rawRadius = parseFiniteNumber(params.get("radius_miles"));
    const radiusMiles =
      rawRadius !== null && rawRadius > 0 ? Math.min(MAX_RADIUS_MILES, rawRadius) : null;
    const hasOrigin =
      originLat !== null &&
      originLon !== null &&
      originLat >= -90 &&
      originLat <= 90 &&
      originLon >= -180 &&
      originLon <= 180;
    const hasRadius = hasOrigin && radiusMiles !== null;

    const requestedLimit = parseFiniteNumber(params.get("limit"));
    const limit = Math.min(
      MAX_LIMIT,
      Math.max(1, Math.floor(requestedLimit ?? DEFAULT_LIMIT)),
    );

    const isAntimeridianWrap = west > east;
    const latSpan = north - south;
    const lonSpan = isAntimeridianWrap ? 360 - west + east : east - west;
    // Prevent whole-country SQL filesorts when origin is passed without a radius
    const useSqlDistanceSort =
      hasOrigin &&
      (hasRadius || (latSpan <= MAX_UNBOUNDED_SORT_SPAN_DEG && lonSpan <= MAX_UNBOUNDED_SORT_SPAN_DEG));

    // Tighten R*Tree search bounds to the intersection of viewport and radius circle
    let querySouth = south;
    let queryNorth = north;
    let lonRanges: Array<[number, number]> = isAntimeridianWrap
      ? [
          [west, 180],
          [-180, east],
        ]
      : [[west, east]];

    if (hasRadius && originLat !== null && originLon !== null && radiusMiles !== null) {
      const padRadius = radiusMiles * 1.02;
      const latDelta = padRadius / 68.7;
      const cosLat = Math.max(0.05, Math.cos((originLat * Math.PI) / 180));
      const lonDelta = Math.min(180, padRadius / (68.7 * cosLat));

      querySouth = Math.max(south, originLat - latDelta);
      queryNorth = Math.min(north, originLat + latDelta);

      const circleWest = originLon - lonDelta;
      const circleEast = originLon + lonDelta;
      const circleRanges: Array<[number, number]> = [];
      if (circleWest < -180) {
        circleRanges.push([circleWest + 360, 180], [-180, Math.min(180, circleEast)]);
      } else if (circleEast > 180) {
        circleRanges.push([Math.max(-180, circleWest), 180], [-180, circleEast - 360]);
      } else {
        circleRanges.push([circleWest, circleEast]);
      }

      const intersected: Array<[number, number]> = [];
      for (const [w1, e1] of lonRanges) {
        for (const [w2, e2] of circleRanges) {
          const w = Math.max(w1, w2);
          const e = Math.min(e1, e2);
          if (w <= e) intersected.push([w, e]);
        }
      }
      lonRanges = intersected;

      if (querySouth > queryNorth || lonRanges.length === 0) {
        const empty: BboxResponse = {
          pins: [],
          count: 0,
          truncated: false,
          limit,
          release_date: meta.release_date,
        };
        return jsonResponse(empty, meta, {
          sMaxAge: 86400,
          maxAge: 300,
          request: context.request,
        });
      }
    }

    const filterClauses: string[] = [];
    const filterBindings: Array<string | number> = [];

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

    // Distance expression wraps longitude across the ±180° antimeridian safely
    let distSelectSql = "";
    let orderBySql = "";
    const distBindings: number[] = [];
    if (useSqlDistanceSort && originLat !== null && originLon !== null) {
      const lonMilesPerDeg =
        MILES_PER_DEG_LAT * Math.max(0.05, Math.cos((originLat * Math.PI) / 180));
      const dLonExpr = "MIN(ABS(l.lon - ?), 360.0 - ABS(l.lon - ?))";
      const distSqExpr =
        `(((l.lat - ?) * ${MILES_PER_DEG_LAT}) * ((l.lat - ?) * ${MILES_PER_DEG_LAT}) ` +
        `+ (${dLonExpr} * ?) * (${dLonExpr} * ?))`;

      if (hasRadius && radiusMiles !== null) {
        const maxDistSq = (radiusMiles * 1.03) * (radiusMiles * 1.03);
        filterClauses.push(`${distSqExpr} <= ?`);
        filterBindings.push(
          originLat,
          originLat,
          originLon,
          originLon,
          lonMilesPerDeg,
          originLon,
          originLon,
          lonMilesPerDeg,
          maxDistSq,
        );
      }

      distSelectSql = `, ${distSqExpr} AS _dist_sq`;
      distBindings.push(
        originLat,
        originLat,
        originLon,
        originLon,
        lonMilesPerDeg,
        originLon,
        originLon,
        lonMilesPerDeg,
      );
      orderBySql = "ORDER BY _dist_sq ASC";
    }

    const extraSql = filterClauses.length > 0 ? ` AND ${filterClauses.join(" AND ")}` : "";
    const sqlLimit = hasRadius ? limit + 25 : limit;

    // Use R*Tree overlap predicates (rt.max_lat >= south AND rt.min_lat <= north) to account for float32 rounding,
    // and split antimeridian-crossing ranges into UNION ALL branches so both keep full R*Tree longitude indexing.
    const branchSelect = (includeDist: boolean): string => `
      SELECT
        l.id, l.name, l.address, l.city, l.state, l.zip, l.phone,
        l.lat, l.lon, l.org_id, l.provider_type, l.accepting_new_patients,
        l.practitioner_count, l.primary_specialty${includeDist ? distSelectSql : ""}
      FROM locations_rtree rt
      JOIN locations l ON l.id = rt.id
      WHERE rt.max_lat >= ? AND rt.min_lat <= ?
        AND rt.max_lon >= ? AND rt.min_lon <= ?
        ${extraSql}
    `;

    let sql: string;
    const bindings: Array<string | number> = [];
    if (lonRanges.length === 1) {
      const [w, e] = lonRanges[0];
      sql = `${branchSelect(useSqlDistanceSort)} ${orderBySql} LIMIT ?`;
      bindings.push(...distBindings, querySouth, queryNorth, w, e, ...filterBindings, sqlLimit + 1);
    } else {
      const branches = lonRanges.map(() => branchSelect(useSqlDistanceSort));
      for (const [w, e] of lonRanges) {
        bindings.push(...distBindings, querySouth, queryNorth, w, e, ...filterBindings);
      }
      sql = `SELECT * FROM (${branches.join(" UNION ALL ")}) ${orderBySql} LIMIT ?`;
      bindings.push(sqlLimit + 1);
    }

    const queryResult = await context.env.DB.prepare(sql).bind(...bindings).all<LocationRow>();
    const rawRows = queryResult.results ?? [];
    const hitSqlLimit = rawRows.length > sqlLimit;
    const workingRows = hitSqlLimit ? rawRows.slice(0, sqlLimit) : rawRows;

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

    let truncated = hitSqlLimit;

    if (hasOrigin && originLat !== null && originLon !== null) {
      const measured = pins.map((pin) => ({
        pin,
        exactMiles: haversineMiles(originLat, originLon, pin.lat, pin.lon),
      }));

      // Filter on EXACT unrounded distance before rounding for display
      const filtered =
        hasRadius && radiusMiles !== null
          ? measured.filter((m) => m.exactMiles <= radiusMiles)
          : measured;

      filtered.sort((a, b) => a.exactMiles - b.exactMiles);

      // Compute truncated accurately AFTER exact Haversine radius filtering
      if (hasRadius && radiusMiles !== null) {
        const lastRawWithinRadius =
          hitSqlLimit &&
          workingRows.length > 0 &&
          haversineMiles(
            originLat,
            originLon,
            workingRows[workingRows.length - 1].lat,
            workingRows[workingRows.length - 1].lon,
          ) <= radiusMiles;
        truncated = filtered.length > limit || lastRawWithinRadius;
      } else {
        truncated = hitSqlLimit || filtered.length > limit;
      }

      pins = filtered.slice(0, limit).map(({ pin, exactMiles }) => ({
        ...pin,
        distance_miles: Math.round(exactMiles * 10) / 10,
      }));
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

    return jsonResponse(response, meta, {
      sMaxAge: 86400,
      maxAge: 300,
      request: context.request,
    });
  });
};
