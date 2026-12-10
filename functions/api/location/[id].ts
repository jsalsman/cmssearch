import { getActiveReleaseMeta, jsonResponse, withEdgeCache } from "../../_lib/cache";
import type {
  Env,
  LocationDetailResponse,
  NetworkSummary,
  PractitionerSummary,
} from "../../_lib/types";

interface LocationJoinRow {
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
  org_id: string | null;
  provider_type: string;
  accepting_new_patients: number;
  practitioner_count: number;
  primary_specialty: string;
  org_name: string | null;
  org_type: string | null;
}

interface SpecialtyRow {
  id: number;
  nucc_code: string;
  display_name: string;
}

interface NetworkPlanRow {
  network_id: number;
  network_name: string;
  network_payer: string;
  plan_id: number | null;
  plan_name: string | null;
  plan_type: string | null;
}

interface PractitionerJoinRow {
  id: string;
  npi: string;
  name: string;
  credentials: string;
  gender: string;
  languages: string;
  specialty_ids: string;
  accepting_new_patients: number;
}

const MAX_PRACTITIONERS = 200;
const MAX_PLANS_PER_NETWORK = 25;
const MAX_NETWORK_PLAN_ROWS = 1500;

export const onRequestGet: PagesFunction<Env> = async (context) => {
  const rawId = String(context.params.id ?? "").trim();
  if (!/^\d+$/.test(rawId)) {
    return jsonResponse({ error: "Invalid numeric location id." }, "invalid", { status: 400 });
  }
  const locationId = Number(rawId);
  if (!Number.isSafeInteger(locationId) || locationId <= 0) {
    return jsonResponse({ error: "Invalid location id." }, "invalid", { status: 400 });
  }

  const db = context.env.DB;
  const meta = await getActiveReleaseMeta(db);

  return withEdgeCache(context, meta, async () => {
    const locRow = await db
      .prepare(
        `
        SELECT
          l.id, l.fhir_id, l.name, l.address, l.city, l.state, l.zip, l.phone,
          l.lat, l.lon, l.org_id, l.provider_type, l.accepting_new_patients,
          l.practitioner_count, l.primary_specialty,
          o.name AS org_name, o.type AS org_type
        FROM locations l
        LEFT JOIN organizations o ON o.id = l.org_id
        WHERE l.id = ?
        `,
      )
      .bind(locationId)
      .first<LocationJoinRow>();

    if (!locRow) {
      return jsonResponse({ error: "Location not found." }, meta, { status: 404 });
    }

    const [specRes, netRes, pracRes] = await Promise.all([
      db
        .prepare(
          `
          SELECT s.id, s.nucc_code, s.display_name
          FROM location_specialties ls
          JOIN specialties s ON s.id = ls.specialty_id
          WHERE ls.location_id = ?
          ORDER BY s.display_name
          `,
        )
        .bind(locationId)
        .all<SpecialtyRow>(),
      db
        .prepare(
          `
          SELECT
            n.id AS network_id,
            n.name AS network_name,
            n.payer_name AS network_payer,
            ip.id AS plan_id,
            ip.name AS plan_name,
            ip.plan_type AS plan_type
          FROM location_networks ln
          JOIN networks n ON n.id = ln.network_id
          LEFT JOIN plan_networks pn ON pn.network_id = n.id
          LEFT JOIN insurance_plans ip ON ip.id = pn.plan_id
          WHERE ln.location_id = ?
          ORDER BY n.payer_name, n.name, ip.name
          LIMIT ?
          `,
        )
        .bind(locationId, MAX_NETWORK_PLAN_ROWS)
        .all<NetworkPlanRow>(),
      db
        .prepare(
          `
          SELECT
            p.id, p.npi, p.name, p.credentials, p.gender, p.languages,
            lp.specialty_ids, lp.accepting_new_patients
          FROM location_practitioners lp
          JOIN practitioners p ON p.id = lp.practitioner_id
          WHERE lp.location_id = ?
          ORDER BY p.name
          LIMIT ?
          `,
        )
        .bind(locationId, MAX_PRACTITIONERS + 1)
        .all<PractitionerJoinRow>(),
    ]);

    const specialties = specRes.results ?? [];
    const specNameById = new Map<number, string>(
      specialties.map((s) => [s.id, s.display_name]),
    );

    // Group bounded plans under each network
    const networkMap = new Map<number, NetworkSummary>();
    for (const row of netRes.results ?? []) {
      let net = networkMap.get(row.network_id);
      if (!net) {
        net = {
          id: row.network_id,
          name: row.network_name,
          payer_name: row.network_payer,
          total_plan_count: 0,
          plans: [],
        };
        networkMap.set(row.network_id, net);
      }
      if (row.plan_id !== null && row.plan_name !== null) {
        net.total_plan_count += 1;
        if (net.plans.length < MAX_PLANS_PER_NETWORK) {
          net.plans.push({
            id: row.plan_id,
            name: row.plan_name,
            plan_type: row.plan_type ?? "",
          });
        }
      }
    }

    const rawPracs = pracRes.results ?? [];
    const practitionersTruncated = rawPracs.length > MAX_PRACTITIONERS;
    const boundedPracs = practitionersTruncated
      ? rawPracs.slice(0, MAX_PRACTITIONERS)
      : rawPracs;

    const practitioners: PractitionerSummary[] = boundedPracs.map((row) => {
      const specIds = row.specialty_ids
        ? row.specialty_ids
            .split(",")
            .map((s) => Number(s.trim()))
            .filter((n) => Number.isFinite(n) && n > 0)
        : [];
      const languages = row.languages
        ? row.languages
            .split(",")
            .map((l) => l.trim())
            .filter(Boolean)
        : [];
      return {
        id: row.id,
        npi: row.npi,
        name: row.name,
        credentials: row.credentials,
        gender: row.gender,
        languages,
        accepting_new_patients: row.accepting_new_patients === 1,
        specialty_ids: specIds,
        specialties: specIds
          .map((id) => specNameById.get(id))
          .filter((name): name is string => Boolean(name)),
      };
    });

    const response: LocationDetailResponse = {
      location: {
        id: locRow.id,
        fhir_id: locRow.fhir_id,
        name: locRow.name,
        address: locRow.address,
        city: locRow.city,
        state: locRow.state,
        zip: locRow.zip,
        phone: locRow.phone,
        lat: locRow.lat,
        lon: locRow.lon,
        provider_type: locRow.provider_type === "individual" ? "individual" : "organization",
        accepting_new_patients: locRow.accepting_new_patients === 1,
        practitioner_count: locRow.practitioner_count,
        primary_specialty: locRow.primary_specialty,
      },
      organization: locRow.org_id
        ? {
            id: locRow.org_id,
            name: locRow.org_name ?? "",
            type: locRow.org_type ?? "",
          }
        : null,
      specialties,
      networks: Array.from(networkMap.values()),
      practitioners,
      practitioners_truncated: practitionersTruncated,
      release_date: meta.release_date,
    };

    return jsonResponse(response, meta, {
      sMaxAge: 86400,
      maxAge: 600,
      request: context.request,
    });
  });
};
