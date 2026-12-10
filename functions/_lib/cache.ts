import type { ReleaseMeta } from "./types";

let cachedMeta: { value: ReleaseMeta; expiresAt: number } | null = null;

const META_TTL_MS = 60_000; // Re-check release_meta at most once per minute per isolate

export async function getActiveReleaseMeta(db: D1Database): Promise<ReleaseMeta> {
  const now = Date.now();
  if (cachedMeta && cachedMeta.expiresAt > now) {
    return cachedMeta.value;
  }

  const row = await db
    .prepare("SELECT release_date, manifest_hash, updated_at FROM release_meta WHERE id = 1")
    .first<ReleaseMeta>();

  const meta: ReleaseMeta = row ?? {
    release_date: "unseeded",
    manifest_hash: "",
    updated_at: "",
  };

  cachedMeta = { value: meta, expiresAt: now + META_TTL_MS };
  return meta;
}

/**
 * Build a JSON response with release-date-keyed edge caching headers (s-maxage)
 * so Cloudflare's CDN serves repeated viewport, ZIP, and plan queries without burning D1 reads.
 */
export function jsonResponse(
  payload: unknown,
  releaseDate: string,
  options?: {
    status?: number;
    sMaxAge?: number;
    maxAge?: number;
    etagSeed?: string;
  },
): Response {
  const status = options?.status ?? 200;
  const sMaxAge = options?.sMaxAge ?? 86400; // 24 hours at Cloudflare edge
  const maxAge = options?.maxAge ?? 300; // 5 minutes in browser
  const isSuccess = status >= 200 && status < 300;

  const headers = new Headers({
    "Content-Type": "application/json; charset=utf-8",
    "X-CMS-Release-Date": releaseDate,
    Vary: "Accept-Encoding",
  });

  if (isSuccess && releaseDate !== "unseeded") {
    headers.set(
      "Cache-Control",
      `public, max-age=${maxAge}, s-maxage=${sMaxAge}, stale-while-revalidate=3600`,
    );
    const tag = options?.etagSeed
      ? `"${releaseDate}-${options.etagSeed}"`
      : `"${releaseDate}"`;
    headers.set("ETag", tag);
  } else {
    headers.set("Cache-Control", "no-store");
  }

  return new Response(JSON.stringify(payload), { status, headers });
}
