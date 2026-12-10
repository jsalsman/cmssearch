/// <reference types="@cloudflare/workers-types" />

import type { Env } from "./_lib/types";

/**
 * Global error boundary for Cloudflare Pages Functions.
 * Ensures transient D1 timeouts/errors return structured JSON with Cache-Control: no-store
 * rather than raw HTML 500 error pages.
 */
export const onRequest: PagesFunction<Env> = async (context) => {
  try {
    return await context.next();
  } catch (err) {
    console.error("Unhandled Pages Function error:", err);
    return new Response(
      JSON.stringify({
        error: "Internal server error while querying the provider directory.",
      }),
      {
        status: 500,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": "no-store",
        },
      },
    );
  }
};
