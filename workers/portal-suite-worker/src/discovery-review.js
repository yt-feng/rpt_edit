// Read only aggregate snapshots. No event listing, account lookup, query text or free-form labels.
const REVIEWS = "_analytics/reviews/weekly/";
const GRANTS = "_analytics/formal-members/v1/";
const detection = {
  chatgpt: ["ai_referral", "provider", "chatgpt"],
  chatgptBoth: ["ai_referral", "provider_signal", "chatgpt/both"],
  chatgptHost: ["ai_referral", "provider_signal", "chatgpt/referrer"],
  chatgptTag: ["ai_referral", "provider_signal", "chatgpt/tag_only"],
  chatgptSelf: ["ai_referral", "provider_signal", "chatgpt/tag_self"],
  chatgptReport: ["ai_referral", "provider_family", "chatgpt/public_report"],
  chatgptHome: ["ai_referral", "provider_family", "chatgpt/home"],
  chatgptArticle: ["ai_referral", "provider_family", "chatgpt/blog_article"],
  chatgptTraditional: ["ai_referral", "provider_language", "chatgpt/zh-Hant"],
  chatgptLibrary: ["ai_referral", "provider_language", "chatgpt/cn"],
  perplexity: ["ai_referral", "provider", "perplexity"],
  claude: ["ai_referral", "provider", "claude"],
  gemini: ["ai_referral", "provider", "gemini"],
  copilot: ["ai_referral", "provider", "copilot"],
  allAI: ["ai_referral", "total", "all"],
  bing: ["organic_search", "provider", "bing"],
  google: ["organic_search", "provider", "google"],
  search: ["organic_search", "total", "all"],
  buffer: ["buffer_social", "total", "all"],
};
const fields = ["sessions", "detail_ready", "registration_start", "registration_sessions",
  "ready_before_registration", "registration_before_download", "registration_or_membership"];
const count = n => Number.isSafeInteger(n) && n >= 0;
const day = s => typeof s === "string" && /^\d{4}-\d{2}-\d{2}$/.test(s)
  && Number.isFinite(Date.parse(s)) && new Date(s).toISOString().slice(0, 10) === s;

function aggregate(data, schema, flags) {
  return data?.schema === schema && flags.every(k => data.privacy?.[k] === false)
    && Object.values(data.privacy).every(value => value === false);
}

function period(row) {
  if (!day(row?.start) || !day(row.end) || row.start > row.end || !Array.isArray(row.rows)) return null;
  // Older reviews put all tagged referrals into one bucket. Their named
  // provider rows covered referrers only, and would understate total visits.
  if (row.rows.some(r => r?.channel === "ai_referral" && r.dimension === "provider" && r.label === "tagged")) return null;
  const sources = {};
  for (const [id, [channel, dimension, label]] of Object.entries(detection)) {
    const matches = row.rows.filter(r => r?.channel === channel && r.dimension === dimension && r.label === label);
    if (matches.length !== 1) continue;
    const r = matches[0];
    const min = dimension === "provider_family" ? 5 : 2;
    if (r.sessions < min || !fields.every(field => count(r[field]) && r[field] <= r.sessions)) continue;
    sources[id] = Object.fromEntries(fields.map(field => [field, r[field]]));
  }
  const result = { start: row.start, end: row.end, sources };
  function unique(channel, dimension, label) {
    const values = row.rows.filter(r => r?.channel === channel && r.dimension === dimension && r.label === label);
    if (values.length === 1 && count(values[0].sessions) && values[0].sessions >= 2) return values[0];
  }
  const total = unique("ai_referral", "tagged_ai", "all")?.sessions;
  const chatgpt = unique("ai_referral", "tagged_ai", "chatgpt")?.sessions;
  if (count(total) && count(chatgpt) && sources.allAI && sources.chatgpt
      && chatgpt <= total && total <= sources.allAI.sessions && chatgpt <= sources.chatgpt.sessions
      && sources.chatgpt.sessions <= sources.allAI.sessions) {
    result.tagged = {chatgpt, total};
  }
  const later = ["sessions", "later_detail_ready", "later_registration", "later_download"];
  for (const key of ["first", "return"]) {
    const record = unique("observed_entry", "navigation_phase", key + "/chatgpt");
    if (record && later.every(k => count(record[k]) && record[k] <= record.sessions)) {
      result.navigation ??= {};
      result.navigation[key] = Object.fromEntries(later.map(k => [k, record[k]]));
    }
  }
  return result;
}

function intake(group) {
  const dates = group?.observation_dates?.["7"];
  if (!Array.isArray(dates) || !day(dates[0]) || !day(dates[1]) || dates[0] > dates[1]) return null;
  const eligible = group.complete_intakes?.["7"];
  if (!count(eligible) || !Array.isArray(group.provider_rows)) return null;
  const r = group.provider_rows.find(v => v?.scope === "cohort" && v.bucket === "7"
    && v.provider === "chatgpt" && v.evidence === "all");
  if (!r || !count(r.sessions) || r.sessions < 2 || !count(r.records_reached)
    || r.records_reached > eligible || r.records_reached > r.sessions
    || !count(r.ready_same_record) || r.ready_same_record > r.sessions
    || !count(r.ready_then_registration) || r.ready_then_registration > r.ready_same_record) return null;
  return { start: dates[0], end: dates[1], eligible, reached: r.records_reached, sessions: r.sessions,
    ready: r.ready_same_record, converted: r.ready_then_registration };
}

// The private history view never needs record keys, free text, individual paths or visitor data.
function continuation(row, trial = false) {
  const n = trial ? row?.rendered : row?.sessions;
  const measures = ["ready_same_record", "ready_then_registration", "registered", "new_application",
    "registered_or_applied", ...(trial ? ["choice_visible", "original_visible", "detail_click"]
      : ["requested_same_record", "inline_click", "no_observed_next"])];
  if (!count(n) || n < (trial ? 2 : 5) || !measures.every(k => count(row[k]) && row[k] <= n)
    || row.ready_then_registration > Math.min(row.ready_same_record, row.registered)
    || row.registered_or_applied < Math.max(row.new_application, row.registered)
    || row.registered_or_applied > row.new_application + row.registered) return null;
  return { sessions: n, ...Object.fromEntries(measures.map(k => [k, row[k]])) };
}

function addContinuations(result, data) {
  const {periods} = result;
  if (Array.isArray(data.report_decisions) && data.report_decisions.length === periods.length) {
    periods.forEach((window, i) => {
      const part = data.report_decisions[i], total = window.sources.chatgptReport?.sessions;
      const all = continuation(part?.segments?.all);
      // The general report family can include language-prefixed records.
      if (!all || !count(total) || all.sessions > total || part.start !== window.start || part.end !== window.end) return;
      window.editions = {all};
      for (const group of ["outside_peak", "first", "returning", "mobile", "desktop", "matched"]) {
        const subset = continuation(part.segments[group]);
        if (subset && Object.keys(subset).every(k => subset[k] <= all[k])) window.editions[group] = subset;
      }
    });
  }
  if (!Array.isArray(data.reader_choice)) return;
  const trials = [];
  for (const scope of ["discovery", "chatgpt"]) {
    for (const arm of ["current", "choice"]) {
      const hits = data.reader_choice.filter(row => row?.scope === scope && row.arm === arm);
      const counts = hits.length === 1 && continuation(hits[0], true);
      if (counts && (arm === "choice" || counts.choice_visible === 0)) trials.push({scope, arm, ...counts});
    }
  }
  if (trials.length) result.trials = trials;
}

export function projectDiscovery(data, from, to) {
  if (!aggregate(data, "portal-growth-review-v1", ["visitor_ids_included", "session_ids_included", "email_addresses_included"])
    || data.start_date !== from || data.end_date !== to || !Array.isArray(data.discovery_outcomes)
    || ![1, 2].includes(data.discovery_outcomes.length)) return null;
  const periods = data.discovery_outcomes.map(period);
  if (periods.some(r => !r) || periods[0].start !== from || periods.at(-1).end !== to) return null;
  if (periods.length === 2 && (Date.parse(periods[0].end) + 86400000 !== Date.parse(periods[1].start)
    || Date.parse(periods[0].end) - Date.parse(from) !== Date.parse(to) - Date.parse(periods[1].start))) return null;
  const groups = data.complete_intake_week?.length ? data.complete_intake_week : data.intake_outcomes;
  const weeks = (Array.isArray(groups) ? groups.slice(0, 2) : []).map(intake)
    .filter(r => r && r.start >= from && r.end <= to);
  const result = { periods, weeks };
  addContinuations(result, data);
  return result;
}

export function projectGrants(data, to) {
  if (!aggregate(data, "portal-formal-members-v1", ["account_identifiers", "private_paths", "raw_events"])
    || data.through !== to || !day(to)) return null;
  const grants = data.first_grants_28d;
  if (!count(data.registrations_28d) || !count(grants?.n)) return null;
  const total = grants.registration_sources?.chatgpt;
  const signals = grants.entry_signals;
  const hasEvidence = signals && Object.values(signals).every(count)
    && Object.values(signals).reduce((a, b) => a + b, 0) === grants.n;
  const sum = (keys) => keys.reduce((v, k) => v + (signals["chatgpt/" + k] ?? 0), 0);
  const external = hasEvidence && count(total) && total >= 2 && total <= grants.n
    && sum(["referrer", "both", "tag_only", "tag_self"]) === total ? sum(["referrer", "both"]) : null;
  return { through: to, registrations: data.registrations_28d, grants: grants.n,
    chatgpt: external === null ? null : total, external };
}

async function readLatest(bucket, prefix, cutoff) {
  // Bound the number of remote reads. Never return a partial listing as the latest report.
  const files = [];
  let cursor;
  for (let i = 0; i < 4; i++) {
    const page = await bucket.list({ prefix, limit: 1000, ...(cursor ? {cursor} : {}) });
    for (const {key} of page.objects) {
      if (!key.startsWith(prefix)) continue;
      const relative = key.slice(prefix.length);
      const match = prefix === GRANTS ? /^(\d{4}-\d\d-\d\d)\.json$/.exec(relative)
        : /^(\d{4}-\d\d-\d\d)_(\d{4}-\d\d-\d\d)\/growth-review\.json$/.exec(relative);
      if (!match) continue;
      const from = match[1], to = match[2] ?? match[1];
      if (!day(from) || !day(to) || to >= cutoff || from > to) continue;
      // Discard one-off short diagnostic windows when choosing the operating review.
      if (prefix === REVIEWS && Date.parse(to) - Date.parse(from) < 13 * 86400000) continue;
      files.push({ key, from, to });
    }
    if (!page.truncated) break;
    if (!page.cursor || i === 3) return null;
    cursor = page.cursor;
  }
  files.sort((a, b) => b.to.localeCompare(a.to) || a.from.localeCompare(b.from));
  for (const {key, from, to} of files.slice(0, 3)) {
    const obj = await bucket.get(key);
    if (!obj || obj.size > 8 * 1024 * 1024) continue;
    let data;
    try { data = await obj.json(); } catch { continue; }
    const result = prefix === GRANTS ? projectGrants(data, to) : projectDiscovery(data, from, to);
    if (result) return result;
  }
  return null;
}

export async function readDiscoveryReview(bucket, now = Date.now()) {
  const cutoff = new Date(now + 8 * 3600000).toISOString().slice(0, 10);
  const [review, formal] = await Promise.all([REVIEWS, GRANTS].map(prefix =>
    readLatest(bucket, prefix, cutoff).catch(() => null)));
  if (!review && !formal) throw new Error("No closed aggregate review");
  return { review, formal };
}
