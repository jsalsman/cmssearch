import { getActiveReleaseMeta, jsonResponse } from "../_lib/cache";
import type { Env } from "../_lib/types";

export const onRequestGet: PagesFunction<Env> = async (context) => {
  const db = context.env.DB;
  const meta = await getActiveReleaseMeta(db);

  return jsonResponse(
    {
      release_date: meta.release_date,
      manifest_hash: meta.manifest_hash,
      updated_at: meta.updated_at,
    },
    meta,
    {
      sMaxAge: 300,
      maxAge: 60,
      etagSeed: "meta",
      request: context.request,
    },
  );
};
