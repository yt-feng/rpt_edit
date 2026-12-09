const publication = /*__TERMS_PUBLICATION__*/ null;

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (!env.SITE_HOST || url.hostname !== env.SITE_HOST) {
      return new Response(null, { status: 404, headers: { "Cache-Control": "no-store" } });
    }
    const file = Object.hasOwn(publication.files, url.pathname)
      ? publication.files[url.pathname]
      : null;
    if (file && (request.method === "GET" || request.method === "HEAD")) {
      try {
        const stateUrl = new URL("/.well-known/edge-state", url);
        const response = await env.ORIGIN.fetch(new Request(stateUrl));
        const state = response.ok ? await response.json() : null;
        if (state?.release_id === publication.release && state?.tree_sha256 === publication.tree) {
          return new Response(request.method === "HEAD" ? null : file.text, {
            headers: {
              ...file.headers,
              "Cache-Control": "no-store",
              "CDN-Cache-Control": "no-store",
              "Cloudflare-CDN-Cache-Control": "no-store",
              "X-Origin-Class": "edge-static",
              "X-Policy-Publication": "current",
            },
          });
        }
      } catch (_) {
        // The existing public site remains the fallback on an unavailable state check.
      }
    }
    return env.ORIGIN.fetch(request);
  },
};
