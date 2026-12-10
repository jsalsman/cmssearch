import type { Env, ReleaseMeta } from "./types";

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

  const meta: ReleaseMeta =
    row && row.release_date
      ? row
      : {
          release_date: "unseeded",
          manifest_hash: "",
          updated_at: "",
        };

  cachedMeta = { value: meta, expiresAt: now + META_TTL_MS };
  return meta;
}

function fnv1aHex(input: string): string {
  let hash = 0x811c9dc5;
  for (let i = 0; i < input.length; i++) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 0x01000193);
  }
  return (hash >>> 0).toString(16).padStart(8, "0");
}

export function buildEtag(meta: ReleaseMeta, cacheIdentity: string): string {
  const version = meta.manifest_hash ? meta.manifest_hash.slice(0, 12) : meta.release_date;
  return `"${version}-${fnv1aHex(cacheIdentity)}"`;
}

/**
 * Build a JSON response with release-versioned Cache-Control and ETag headers.
 * Never caches error responses or unseeded/empty release metadata.
 */
export function jsonResponse(
  payload: unknown,
  metaOrReleaseDate: ReleaseMeta | string,
  options?: {
    status?: number;
    sMaxAge?: number;
    maxAge?: number;
    etagSeed?: string;
    request?: Request;
  },
): Response {
  const meta: ReleaseMeta =
    typeof metaOrReleaseDate === "string"
      ? { release_date: metaOrReleaseDate, manifest_hash: "", updated_at: "" }
      : metaOrReleaseDate;
  const status = options?.status ?? 200;
  const sMaxAge = options?.sMaxAge ?? 86400;
  const maxAge = options?.maxAge ?? 300;
  const isSuccess = status >= 200 && status < 300;
  const isCacheableRelease =
    Boolean(meta.release_date) && meta.release_date !== "unseeded" && meta.release_date !== "invalid";

  const headers = new Headers({
    "Content-Type": "application/json; charset=utf-8",
    "X-CMS-Release-Date": meta.release_date || "unseeded",
    Vary: "Accept-Encoding",
  });

  if (isSuccess && isCacheableRelease) {
    headers.set(
      "Cache-Control",
      `public, max-age=${maxAge}, s-maxage=${sMaxAge}, stale-while-revalidate=3600`,
    );
    const identity = options?.etagSeed ?? options?.request?.url ?? "default";
    const etag = buildEtag(meta, identity);
    headers.set("ETag", etag);

    const ifNoneMatch = options?.request?.headers.get("If-None-Match");
    if (ifNoneMatch && ifNoneMatch.trim() === etag) {
      return new Response(null, { status: 304, headers });
    }
  } else {
    headers.set("Cache-Control", "no-store");
  }

  return new Response(JSON.stringify(payload), { status, headers });
}

/**
 * Edge-cache a GET Pages Function response via Cloudflare Workers Cache API (`caches.default`)
 * keyed by normalized URL + active release manifest hash.
 */
export async function withEdgeCache(
  context: EventContext<Env, string, Record<string, unknown>>,
  meta: ReleaseMeta,
  compute: () => Promise<Response>,
): Promise<Response> {
  const isCacheableRelease =
    Boolean(meta.release_date) && meta.release_date !== "unseeded" && meta.release_date !== "invalid";
  const edgeCache = typeof caches !== "undefined" ? caches.default : undefined;

  if (!isCacheableRelease || !edgeCache || context.request.method !== "GET") {
    return compute();
  }

  const version = meta.manifest_hash ? meta.manifest_hash.slice(0, 12) : meta.release_date;
  const cacheUrl = new URL(context.request.url);
  cacheUrl.searchParams.set("_cv", version);
  const cacheKey = new Request(cacheUrl.toString(), { method: "GET" });

  try {
    const hit = await edgeCache.match(cacheKey);
    if (hit) {
      const hitEtag = hit.headers.get("ETag");
      const ifNoneMatch = context.request.headers.get("If-None-Match");
      if (hitEtag && ifNoneMatch && ifNoneMatch.trim() === hitEtag) {
        return new Response(null, { status: 304, headers: hit.headers });
      }
      return hit;
    }
  } catch {
    // Ignore cache read failures and fall through to D1
  }

  const response = await compute();
  if (response.status === 200) {
    try {
      context.waitUntil(edgeCache.put(cacheKey, response.clone()));
    } catch {
      // Ignore cache write failures in local dev runtimes
    }
  }
  return response;
}
