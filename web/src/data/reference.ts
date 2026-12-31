import type {
  PlansBundle,
  SpecialtyBundle,
  ZctaEntry,
} from "../types";

export interface SpecialtySuggestion {
  label: string;
  subtitle: string;
  specialtyIds: number[];
  kind: "concept" | "specialty";
}

export interface PlanSuggestion {
  label: string;
  subtitle: string;
  networkIds: number[];
  kind: "plan" | "network";
}

async function fetchJsonSafe<T>(url: string, fallback: T): Promise<T> {
  try {
    const resp = await fetch(url);
    if (!resp.ok) return fallback;
    const ct = resp.headers.get("content-type") ?? "";
    if (ct && !ct.includes("json") && !ct.includes("text/plain")) {
      return fallback;
    }
    return (await resp.json()) as T;
  } catch {
    return fallback;
  }
}

function isPlansBundle(raw: PlansBundle | null): boolean {
  return Array.isArray(raw?.plans) && Array.isArray(raw?.networks);
}

interface PlanOption {
  name: string;
  payer: string;
  type: string;
  networkIds: number[];
}

/** CMS repeats many plans and networks under one name; combine entries a visitor could not tell apart. */
function groupByLabel(items: PlanOption[]): PlanOption[] {
  const groups = new Map<string, PlanOption>();
  for (const item of items) {
    const key = [item.name, item.payer, item.type]
      .map((s) => s.toLowerCase().replace(/\s+/g, " ").trim())
      .join("|");
    const group = groups.get(key);
    if (group) group.networkIds = [...new Set([...group.networkIds, ...item.networkIds])];
    else groups.set(key, { ...item });
  }
  return [...groups.values()];
}

export class ReferenceDataStore {
  private planOptions: { from: PlansBundle; plans: PlanOption[]; networks: PlanOption[] } | null = null;
  private plansReload: Promise<void> | null = null;
  public zctaByZip = new Map<string, ZctaEntry>();
  public zctaList: ZctaEntry[] = [];
  public specialties: SpecialtyBundle = { version: 1, specialties: [], concepts: [] };
  public plans: PlansBundle = { version: 1, release_date: "", plans: [], networks: [] };

  async loadAll(): Promise<void> {
    const [zctaRaw, specRaw, plansRaw] = await Promise.all([
      fetchJsonSafe<Record<string, [number, number, string, string]>>("/data/zcta.json", {}),
      fetchJsonSafe<SpecialtyBundle>("/data/specialties.json", {
        version: 1,
        specialties: [],
        concepts: [],
      }),
      fetchJsonSafe<PlansBundle>("/data/plans.json", {
        version: 1,
        release_date: "",
        plans: [],
        networks: [],
      }),
    ]);

    const entries: ZctaEntry[] = [];
    if (zctaRaw && typeof zctaRaw === "object") {
      for (const [zip, vals] of Object.entries(zctaRaw)) {
        if (!Array.isArray(vals) || vals.length < 2) continue;
        const lat = Number(vals[0]);
        const lon = Number(vals[1]);
        if (!Number.isFinite(lat) || !Number.isFinite(lon)) continue;
        const entry: ZctaEntry = {
          zip,
          lat,
          lon,
          city: String(vals[2] ?? ""),
          state: String(vals[3] ?? ""),
        };
        this.zctaByZip.set(zip, entry);
        entries.push(entry);
      }
    }
    this.zctaList = entries;
    this.specialties =
      specRaw && Array.isArray(specRaw.specialties) && Array.isArray(specRaw.concepts)
        ? specRaw
        : { version: 1, specialties: [], concepts: [] };
    this.plans = isPlansBundle(plansRaw)
      ? plansRaw
      : { version: 1, release_date: "", plans: [], networks: [] };
  }

  /** Replace the plans if they are not from release `version`; keeps the old ones on failure. */
  alignPlans(version: string): Promise<void> {
    if (this.plans.v === version) return Promise.resolve();
    this.plansReload ??= this.reloadPlans(version).finally(() => {
      this.plansReload = null;
    });
    return this.plansReload;
  }

  private async reloadPlans(version: string): Promise<void> {
    try {
      const resp = await fetch(`/data/plans.json?v=${version}`, { cache: "reload" });
      const raw = resp.ok ? ((await resp.json()) as PlansBundle) : null;
      if (raw && isPlansBundle(raw) && raw.v === version) this.plans = raw;
    } catch {
      // Offline, or index.html served in place of the file; the next search or listing tries again
    }
  }

  searchZcta(query: string, limit = 8): ZctaEntry[] {
    const q = query.trim().toLowerCase();
    if (!q) return [];
    const digitsOnly = /^\d+$/.test(q);
    const scored: Array<{ score: number; item: ZctaEntry }> = [];

    for (const item of this.zctaList) {
      if (digitsOnly) {
        if (item.zip === q) {
          scored.push({ score: 100, item });
        } else if (item.zip.startsWith(q)) {
          scored.push({ score: 70, item });
        }
      } else {
        const cityLower = item.city.toLowerCase();
        const cityState = `${cityLower}, ${item.state.toLowerCase()}`;
        if (cityLower === q || cityState === q) {
          scored.push({ score: 95, item });
        } else if (cityLower.startsWith(q)) {
          scored.push({ score: 75, item });
        } else if (cityState.includes(q) || item.zip.startsWith(q)) {
          scored.push({ score: 45, item });
        }
      }
    }

    scored.sort((a, b) => b.score - a.score || a.item.zip.localeCompare(b.item.zip));
    return scored.slice(0, limit).map((s) => s.item);
  }

  searchSpecialties(query: string, limit = 10): SpecialtySuggestion[] {
    const q = query.trim().toLowerCase();
    const specNameById = new Map(this.specialties.specialties.map((s) => [s.id, s.name]));

    if (!q) {
      return this.specialties.concepts.slice(0, 7).map((c) => ({
        label: c.label,
        subtitle: c.specialty_ids
          .map((id) => specNameById.get(id))
          .filter(Boolean)
          .slice(0, 3)
          .join(", "),
        specialtyIds: c.specialty_ids,
        kind: "concept" as const,
      }));
    }

    const scored: Array<{ score: number; item: SpecialtySuggestion }> = [];

    for (const concept of this.specialties.concepts) {
      const labelLower = concept.label.toLowerCase();
      let score = 0;
      let bestSynScore = 0;
      let matchedSynonym = "";

      if (labelLower === q) score = 120;
      else if (labelLower.startsWith(q)) score = 95;
      else if (labelLower.includes(q)) score = 75;

      for (const syn of concept.synonyms) {
        let synScore = 0;
        if (syn === q) synScore = 115;
        else if (syn.startsWith(q)) synScore = 90;
        else if (syn.includes(q)) synScore = 68;

        if (synScore > bestSynScore) {
          bestSynScore = synScore;
          matchedSynonym = syn;
        }
        if (synScore > score) {
          score = synScore;
        }
      }

      if (score > 0) {
        const includedNames = concept.specialty_ids
          .map((id) => specNameById.get(id))
          .filter(Boolean)
          .slice(0, 3)
          .join(", ");
        const subtitle = matchedSynonym
          ? `Matches "${matchedSynonym}" · ${includedNames}`
          : includedNames;
        scored.push({
          score,
          item: {
            label: concept.label,
            subtitle,
            specialtyIds: concept.specialty_ids,
            kind: "concept",
          },
        });
      }
    }

    for (const spec of this.specialties.specialties) {
      const nameLower = spec.name.toLowerCase();
      const codeLower = spec.code.toLowerCase();
      let score = 0;
      if (nameLower === q || codeLower === q) score = 110;
      else if (nameLower.startsWith(q)) score = 88;
      else if (nameLower.includes(q) || codeLower.includes(q)) score = 62;

      if (score > 0) {
        scored.push({
          score,
          item: {
            label: spec.name,
            subtitle: `NUCC ${spec.code}`,
            specialtyIds: [spec.id],
            kind: "specialty",
          },
        });
      }
    }

    scored.sort((a, b) => b.score - a.score || a.item.label.localeCompare(b.item.label));
    return scored.slice(0, limit).map((s) => s.item);
  }

  private groupedPlans(): { plans: PlanOption[]; networks: PlanOption[] } {
    if (this.planOptions?.from !== this.plans) {
      this.planOptions = {
        from: this.plans,
        plans: groupByLabel(this.plans.plans.map((p) => ({ ...p, networkIds: p.network_ids }))),
        networks: groupByLabel(this.plans.networks.map((n) => ({ ...n, type: "", networkIds: [n.id] }))),
      };
    }
    return this.planOptions;
  }

  searchPlansAndNetworks(query: string, limit = 10): PlanSuggestion[] {
    const options = this.groupedPlans();
    const q = query.trim().toLowerCase();
    const scored: Array<{ score: number; item: PlanSuggestion }> = [];

    for (const plan of options.plans) {
      if (plan.networkIds.length === 0) continue;
      const hay = `${plan.name} ${plan.payer} ${plan.type}`.toLowerCase();
      let score = 0;
      if (!q) {
        score = 60;
      } else if (plan.name.toLowerCase().startsWith(q)) {
        score = 100;
      } else if (plan.payer.toLowerCase().startsWith(q)) {
        score = 90;
      } else if (hay.includes(q)) {
        score = 75;
      }
      if (score > 0) {
        scored.push({
          score,
          item: {
            label: plan.name,
            subtitle: [plan.payer, plan.type].filter(Boolean).join(" · "),
            networkIds: plan.networkIds,
            kind: "plan",
          },
        });
      }
    }

    for (const net of options.networks) {
      const hay = `${net.name} ${net.payer}`.toLowerCase();
      let score = 0;
      if (!q) {
        score = 40;
      } else if (net.name.toLowerCase().startsWith(q)) {
        score = 92;
      } else if (hay.includes(q)) {
        score = 68;
      }
      if (score > 0) {
        scored.push({
          score,
          item: {
            label: net.name,
            subtitle: net.payer ? `${net.payer} · Network` : "Provider Network",
            networkIds: net.networkIds,
            kind: "network",
          },
        });
      }
    }

    scored.sort((a, b) => b.score - a.score || a.item.label.localeCompare(b.item.label));
    return scored.slice(0, limit).map((s) => s.item);
  }
}
