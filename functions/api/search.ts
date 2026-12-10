import { getActiveReleaseMeta, jsonResponse, withEdgeCache } from "../_lib/cache";
import { parseFiniteNumber } from "../_lib/geo";
import type { Env, SearchMatch, SearchResponse } from "../_lib/types";

interface FtsJoinRow {
  id: number;
  name: string;
  org_name: string;
  practitioner_names: string;
  address: string;
  city: string;
  state: string;
  zip: string;
  lat: number;
  lon: number;
  provider_type: string;
  accepting_new_patients: number;
  practitioner_count: number;
  primary_specialty: string;
}

const MAX_QUERY_LENGTH = 120;

function foldDiacritics(input: string): string {
  return input.normalize("NFD").replace(/\p{Diacritic}/gu, "").toLowerCase();
}

/** Extract sanitized search tokens and build a safe FTS5 prefix MATCH expression. */
function tokenizeForFts(raw: string): { tokens: string[]; ftsQuery: string | null } {
  const bounded = raw.slice(0, MAX_QUERY_LENGTH);
  const tokens = bounded
    .replace(/["'*^():-]/g, " ")
    .trim()
    .split(/\s+/)
    .map((t) => foldDiacritics(t).replace(/[^\p{L}\p{N}]/gu, ""))
    .filter((t) => t.length >= 2)
    .slice(0, 6);

  // Require >= 3 characters for a single-token prefix query to avoid scanning huge FTS posting lists
  if (tokens.length === 0 || (tokens.length === 1 && tokens[0].length < 3)) {
    return { tokens: [], ftsQuery: null };
  }
  return {
    tokens,
    ftsQuery: tokens.map((t) => `"${t}"*`).join(" AND "),
  };
}

export const onRequestGet: PagesFunction<Env> = async (context) => {
  const url = new URL(context.request.url);
  const rawQuery = (url.searchParams.get("q") ?? "").trim().slice(0, MAX_QUERY_LENGTH);
  const requestedLimit = parseFiniteNumber(url.searchParams.get("limit"));
  const limit = Math.min(50, Math.max(1, Math.floor(requestedLimit ?? 15)));

  const meta = await getActiveReleaseMeta(context.env.DB);
  const { tokens, ftsQuery } = tokenizeForFts(rawQuery);
  if (!ftsQuery) {
    const empty: SearchResponse = {
      query: rawQuery,
      results: [],
      release_date: meta.release_date,
    };
    return jsonResponse(empty, meta, { sMaxAge: 3600, maxAge: 120, request: context.request });
  }

  return withEdgeCache(context, meta, async () => {
    const sql = `
      SELECT
        l.id,
        l.name,
        f.org_name,
        f.practitioner_names,
        l.address,
        l.city,
        l.state,
        l.zip,
        l.lat,
        l.lon,
        l.provider_type,
        l.accepting_new_patients,
        l.practitioner_count,
        l.primary_specialty
      FROM name_fts f
      JOIN locations l ON l.id = f.rowid
      WHERE name_fts MATCH ?
      ORDER BY bm25(name_fts, 1.0, 2.0, 2.5, 1.8, 0.5, 0.5, 0.5)
      LIMIT ?
    `;

    const res = await context.env.DB.prepare(sql)
      .bind(ftsQuery, limit)
      .all<FtsJoinRow>();

    const results: SearchMatch[] = (res.results ?? []).map((row) => {
      const allPracs = row.practitioner_names
        ? row.practitioner_names
            .split(" | ")
            .map((p) => p.trim())
            .filter(Boolean)
        : [];
      const matchedPracs = allPracs
        .filter((p) => {
          const folded = foldDiacritics(p);
          return tokens.some((tok) => folded.includes(tok));
        })
        .slice(0, 4);

      return {
        id: row.id,
        name: row.name,
        org_name: row.org_name,
        address: row.address,
        city: row.city,
        state: row.state,
        zip: row.zip,
        lat: row.lat,
        lon: row.lon,
        provider_type: row.provider_type === "individual" ? "individual" : "organization",
        accepting_new_patients: row.accepting_new_patients === 1,
        practitioner_count: row.practitioner_count,
        primary_specialty: row.primary_specialty,
        matched_practitioners: matchedPracs,
      };
    });

    const payload: SearchResponse = {
      query: rawQuery,
      results,
      release_date: meta.release_date,
    };

    return jsonResponse(payload, meta, {
      sMaxAge: 86400,
      maxAge: 300,
      request: context.request,
    });
  });
};
