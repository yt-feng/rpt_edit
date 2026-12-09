// Slot numbers are public display identities. These append-only shards never
// enter the authentication, entitlement, or administrator user directories.
const PREFIX = "_report-contributors/v1";
const SHARDS = 32;
const META = { contentType: "application/json", cacheControl: "private, no-store" };

// Placement is part of the persisted schema. Never reorder rows, remove a
// reservation or change the historical prefix after the first deployment.
export async function allocateContributorSlot(bucket, identity, reserved, poolSize, { existingOnly = false } = {}) {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(identity)));
  const start = digest[0] % SHARDS;
  const stride = (digest[1] | 1) % SHARDS; // odd visits every power-of-two shard
  for (let offset = 0; offset < SHARDS; offset += 1) {
    const shard = (start + offset * stride) % SHARDS;
    const first = reserved + 1 + shard;
    const capacity = Math.max(0, Math.floor((poolSize - first) / SHARDS) + 1);
    if (!capacity) continue;
    const key = `${PREFIX}/shards/${shard}.json`;
    for (let attempt = 0; ; attempt += 1) {
      const current = await bucket.get(key);
      const state = current ? JSON.parse(await current.text()) : { reserved, reports: [] };
      if ((current && !current.etag) || state?.reserved !== reserved
          || !Array.isArray(state.reports) || state.reports.length > capacity) {
        throw new Error("Invalid contributor registry");
      }
      const rows = state.reports;
      const index = rows.indexOf(identity);
      if (index >= 0) return first + index * SHARDS;
      if (rows.length === capacity) break;
      if (existingOnly) return 0;
      // Never skip a non-full shard under contention: two concurrent reads of
      // the same report must converge even if one loses its conditional write.
      if (attempt >= 7) throw new Error("Contributor registry busy");
      rows.push(identity);
      try {
        const result = await bucket.put(key, JSON.stringify(state), {
          onlyIf: current ? { etagMatches: current.etag } : { etagDoesNotMatch: "*" },
          httpMetadata: META,
        });
        if (result) return first + (rows.length - 1) * SHARDS;
      } catch (error) {
        // The object may already have been committed. Re-read the same shard
        // before issuing another conditional write, including on R2 throttles.
        if (attempt >= 3) throw error;
        await new Promise(resolve => setTimeout(resolve, 250 * 2 ** attempt));
      }
    }
  }
  if (existingOnly) return 0;
  throw Object.assign(new Error("Contributor pool exhausted"), { code: "contributor_pool_exhausted" });
}

export async function handleReportContributor(request, env, deps) {
  const respond = (status, body) => deps.json(request, env, status, body);
  if (request.method !== "GET") return respond(405, { error: "method_not_allowed" });
  const params = new URL(request.url).searchParams;
  const source = params.get("source") || "catalog";
  const id = params.get("report_id") || "";
  if (!id || id.length > 240 || !deps.validId(source, id)) return respond(400, { error: "invalid_report" });

  try {
    let target;
    let verificationError;
    try { target = await deps.resolve(request, env, source, id); }
    catch (error) { verificationError = error; }
    if (target instanceof Response) return target;
    let slot;
    if (target) {
      slot = deps.historicalSlot(target.source, target.id) || await allocateContributorSlot(
        deps.bucket(env), JSON.stringify([target.source, target.id]), deps.reserved, deps.poolSize,
      );
    } else {
      // Public indexes may temporarily lose their upstream after the first
      // verified visit. A lookup can recover an existing byline without ever
      // allocating a slot to a client-supplied ID. Preserve explicit denials.
      const recoverable = ["external", "authority", "report-a", "thinktank"].includes(source)
        || (source === "fxbaogao" && verificationError?.authenticatedMetadataUnavailable === true);
      if (recoverable) slot = await allocateContributorSlot(
        deps.bucket(env), JSON.stringify([source, id]), deps.reserved, deps.poolSize, { existingOnly: true },
      );
      if (!slot) {
        if (verificationError) throw verificationError;
        return respond(404, { error: "report_not_found" });
      }
    }
    return respond(200, { contributor: deps.profile(slot) });
  } catch (error) {
    const status = error?.status === 404 ? 404 : 503;
    return respond(status, { error: error?.code === "contributor_pool_exhausted"
      ? error.code : status === 404 ? "report_not_found" : "contributor_unavailable" });
  }
}
