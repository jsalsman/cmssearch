/**
 * Live clinician data from the public CMS National Provider Directory FHIR API, called from the browser.
 * It has no distance search and fills only part of a page at a time, so the map never depends on it.
 */
import type { PractitionerSummary } from "../types";
import { tokenize } from "./store";

const BASE = "https://directory.cms.gov/fhir/";
/** NUCC taxonomy codes, recognized by shape because CMS is not consistent about their system URL. */
const NUCC = /^[0-9A-Z]{9}X$/;
const ROSTER_PAGE = 50;
const MAX_CLINICIANS = 30;

interface Coding {
  system?: string;
  code?: string;
  display?: string;
}
interface Concept {
  coding?: Coding[];
  text?: string;
}
interface Ref {
  reference?: string;
}
interface Extension {
  url?: string;
  extension?: Extension[];
  valueBoolean?: boolean;
  valueCodeableConcept?: Concept;
}
interface Resource {
  resourceType: string;
  id: string;
  active?: boolean;
  status?: string;
  extension?: Extension[];
  identifier?: Array<{ system?: string; value?: string }>;
  name?: unknown;
  gender?: string;
  communication?: Concept[];
  qualification?: Array<{ code?: Concept; issuer?: Ref }>;
  practitioner?: Ref;
  location?: Ref[];
  specialty?: Concept[];
  address?: { line?: string[]; city?: string; state?: string; postalCode?: string };
  telecom?: Array<{ system?: string; value?: string }>;
  position?: { latitude?: number; longitude?: number };
}
interface HumanName {
  use?: string;
  text?: string;
  family?: string;
  given?: string[];
  suffix?: string[];
}
interface Bundle {
  entry?: Array<{ resource?: Resource }>;
  link?: Array<{ relation?: string; url?: string }>;
}

export interface RosterPage {
  practitioners: PractitionerSummary[];
  next: string | null;
}

export interface ClinicianPlace {
  fhir_id: string;
  name: string;
  address: string;
  city: string;
  state: string;
  zip: string;
  phone: string;
  lat: number | null;
  lon: number | null;
}

export interface ClinicianHit {
  name: string;
  specialty: string;
  places: ClinicianPlace[];
}

async function getBundle(url: string, signal?: AbortSignal): Promise<Bundle> {
  const resp = await fetch(url, { signal });
  if (!resp.ok) throw new Error(`CMS directory request failed (${resp.status})`);
  return (await resp.json()) as Bundle;
}

function resources(bundle: Bundle, type: string): Resource[] {
  return (bundle.entry ?? []).flatMap((e) => (e.resource?.resourceType === type ? [e.resource] : []));
}

function refId(ref: Ref | undefined): string {
  return ref?.reference?.split("/").pop() ?? "";
}

/** Prefer the clinician's own specialties; state-license entries can name unrelated ones. */
function specialties(p: Resource): Coding[] {
  const quals = p.qualification ?? [];
  const codings = (list: typeof quals) =>
    list.flatMap((q) => (q.code?.coding ?? []).filter((c) => NUCC.test(c.code ?? "")));
  const own = codings(quals.filter((q) => !q.issuer));
  return own.length > 0 ? own : codings(quals);
}

function clinicianName(p: Resource): { name: string; credentials: string } {
  const names = (Array.isArray(p.name) ? p.name : []) as HumanName[];
  const rank = (n: HumanName) => (n.use === "official" ? 0 : n.use === "usual" ? 1 : 2);
  for (const n of [...names].sort((a, b) => rank(a) - rank(b))) {
    const name = [...(n.given ?? []), n.family ?? ""].join(" ").trim() || (n.text ?? "").trim();
    if (name) return { name, credentials: (n.suffix ?? []).join(", ") };
  }
  return { name: "", credentials: "" };
}

/** Same codes as _extract_accepting_new_patients() in ingest/transform.py. */
const ACCEPTING = new Set(["newpt", "newpt-exist", "yes", "true", "accepting", "all"]);

function acceptsNewPatients(role: Resource): boolean {
  return (role.extension ?? []).some(
    (ext) =>
      ext.url?.toLowerCase().includes("newpatients") &&
      (ext.valueBoolean === true ||
        (ext.extension ?? []).some(
          (sub) =>
            sub.valueBoolean === true ||
            (sub.valueCodeableConcept?.coding ?? []).some((c) => ACCEPTING.has((c.code ?? "").toLowerCase())),
        )),
  );
}

/** One page of the clinicians practicing at a location; pass the previous page's `next` to continue. */
export async function fetchRoster(
  locationFhirId: string,
  next: string | null,
  nameByNucc: Map<string, string>,
  signal?: AbortSignal,
): Promise<RosterPage> {
  const url =
    next ??
    `${BASE}PractitionerRole?location=${encodeURIComponent(locationFhirId)}` +
      `&_include=PractitionerRole:practitioner&_count=${ROSTER_PAGE}`;
  const bundle = await getBundle(url, signal);

  const accepting = new Map<string, boolean>();
  const roleSpecs = new Map<string, Coding[]>();
  for (const role of resources(bundle, "PractitionerRole")) {
    if (role.active === false) continue;
    const id = refId(role.practitioner);
    accepting.set(id, (accepting.get(id) ?? false) || acceptsNewPatients(role));
    const specs = (role.specialty ?? []).flatMap((s) => s.coding ?? []);
    roleSpecs.set(id, [...(roleSpecs.get(id) ?? []), ...specs]);
  }

  const practitioners: PractitionerSummary[] = [];
  for (const p of resources(bundle, "Practitioner")) {
    if (p.active === false || !accepting.has(p.id)) continue;
    const { name, credentials } = clinicianName(p);
    if (!name) continue;
    const listed = roleSpecs.get(p.id) ?? [];
    const specs = listed.length > 0 ? listed : specialties(p);
    practitioners.push({
      id: p.id,
      npi: p.identifier?.find((i) => i.system?.toLowerCase().includes("npi"))?.value ?? "",
      name,
      credentials,
      gender: p.gender ?? "",
      languages: (p.communication ?? [])
        .map((c) => c.text || c.coding?.[0]?.display || c.coding?.[0]?.code || "")
        .filter(Boolean),
      accepting_new_patients: accepting.get(p.id) ?? false,
      specialty_ids: [],
      specialties: [...new Set(specs.map((c) => nameByNucc.get(c.code ?? "") ?? c.display ?? "").filter(Boolean))],
    });
  }
  practitioners.sort((a, b) => a.name.localeCompare(b.name));

  // Only follow paging links back to the CMS API itself
  const link = bundle.link?.find((l) => l.relation === "next")?.url ?? null;
  return { practitioners, next: link?.startsWith(BASE) ? link : null };
}

/** Words that mean the user is looking for a facility, so asking for clinicians would only add noise. */
const FACILITY_WORDS = new Set(["hospital", "clinic", "center", "centre", "medical", "health", "pharmacy", "urgent"]);
const TITLES = new Set(["dr", "doctor", "md", "do", "phd", "dds", "dmd", "np", "pa", "rn"]);

/** How many of the query words start a word of the name. */
export function wordsMatched(words: string[], name: string): number {
  const nameWords = tokenize(name);
  return words.filter((w) => nameWords.some((n) => n.startsWith(w))).length;
}

/** Clinicians matching every word of the query, and where they practice; tries `state` first. */
export async function searchClinicians(
  words: string[],
  state: string,
  signal?: AbortSignal,
): Promise<ClinicianHit[]> {
  const terms = words.filter((w) => !TITLES.has(w));
  if (terms.length === 0 || terms.some((w) => /\d/.test(w) || FACILITY_WORDS.has(w)) || !terms.some((w) => w.length >= 3)) return [];
  const byName = terms.map((w) => `name=${encodeURIComponent(w)}`).join("&");

  const found = new Map<string, Resource>();
  const scopes = state ? [`&address-state=${encodeURIComponent(state)}`, ""] : [""];
  for (const scope of scopes) {
    if (found.size >= 5) break;
    const bundle = await getBundle(`${BASE}Practitioner?${byName}${scope}&_count=50`, signal);
    // CMS also matches former names, so keep the clinicians whose current name fits best
    const ranked = resources(bundle, "Practitioner")
      .filter((p) => p.active !== false)
      .map((p) => ({ p, fits: wordsMatched(terms, clinicianName(p).name) }))
      .sort((a, b) => b.fits - a.fits);
    for (const { p } of ranked) {
      if (found.size < MAX_CLINICIANS) found.set(p.id, p);
    }
  }
  if (found.size === 0) return [];

  const roles = await getBundle(
    `${BASE}PractitionerRole?practitioner=${[...found.keys()].join(",")}` +
      `&_include=PractitionerRole:location&_count=100`,
    signal,
  );
  const places = new Map<string, ClinicianPlace>();
  for (const l of resources(roles, "Location")) {
    if (l.status === "inactive" || l.status === "suspended") continue;
    const street = (l.address?.line ?? []).join(", ");
    places.set(l.id, {
      fhir_id: l.id,
      name: (typeof l.name === "string" && l.name.trim()) || street || "Practice location",
      address: street,
      city: l.address?.city ?? "",
      state: l.address?.state ?? "",
      zip: (l.address?.postalCode ?? "").slice(0, 5),
      phone: l.telecom?.find((t) => t.system === "phone")?.value ?? "",
      lat: l.position?.latitude ?? null,
      lon: l.position?.longitude ?? null,
    });
  }
  const byClinician = new Map<string, Map<string, ClinicianPlace>>();
  for (const role of resources(roles, "PractitionerRole")) {
    if (role.active === false) continue;
    const id = refId(role.practitioner);
    for (const ref of role.location ?? []) {
      const place = places.get(refId(ref));
      if (!place) continue;
      if (!byClinician.has(id)) byClinician.set(id, new Map());
      byClinician.get(id)?.set(place.fhir_id, place);
    }
  }
  return [...byClinician].flatMap(([id, at]) => {
    const p = found.get(id);
    const name = p ? clinicianName(p).name : "";
    return p && name ? [{ name, specialty: specialties(p)[0]?.display ?? "", places: [...at.values()] }] : [];
  });
}
