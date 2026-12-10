// Choose the root landing surface before either layout paints. This is only a
// presentation hint. Report access always goes through the existing Worker.
(() => {
  const url = new URL(window.location.href);
  if (!/^\/(?:en\/)?(?:index\.html)?$/.test(url.pathname)) return;
  const html = document.documentElement;
  const researchTitle = document.title;
  const catalogTitle = document.currentScript?.dataset.catalogTitle || "KC桌面 | 中文金融研报检索与报告索引";
  function display(mode) {
    html.dataset.homeMode = mode;
    if (mode !== "pending") document.title = mode === "catalog" ? catalogTitle : researchTitle;
  }
  const params = url.searchParams;
  if (params.has("q") || params.has("request") || ["catalog", "commentary"].includes(params.get("view")) || params.has("type") || url.hash) {
    display("catalog");
    return;
  }

  const SESSION = "portal_auth_session";
  const CACHE = "portal_home_access_v1";
  const MINUTE = 60_000;
  const get = key => {
    try { return JSON.parse(localStorage.getItem(key) || "null"); } catch { return null; }
  };
  function session() {
    const row = get(SESSION);
    return typeof row?.token === "string" && row.token.trim() && typeof row.user?.id === "string" && row.user.id
      ? row : null;
  }
  function outageMode(receipt, owner) {
    // Unknown existing sessions used the report homepage before this rollout.
    // This layout fallback grants no report access and is never persisted.
    if (receipt?.owner !== owner || !Number.isFinite(receipt.verified) || receipt.verified > Date.now()) return "catalog";
    if (receipt.mode === "research" || (receipt.mode === "catalog" && Number.isFinite(receipt.end)
      && receipt.end <= Date.now())) return "research";
    return "catalog";
  }
  let receipt = get(CACHE);
  let owner = session()?.user.id || "";
  // An admin may have just upgraded or revoked this account in another browser.
  // Use a cached visual decision only if the current verification fails.
  html.dataset.homeMode = owner ? "pending" : "research";
  let selected = "", selectedOwner = "", pending, timer, lastCheck = 0;
  let ready;
  const initial = new Promise(resolve => { ready = resolve; });

  function show(mode) {
    display(mode);
    if (mode === "pending") return;
    // Rebuild sensitive report state when an already initialized account or
    // surface changes. A free login can resume the existing research composer.
    if (selected && (selected !== mode || (selectedOwner && selectedOwner !== owner))) {
      window.location.reload();
      return;
    }
    selected = mode;
    selectedOwner = owner;
    ready(mode);
  }
  function schedule(delay = MINUTE) {
    window.clearTimeout(timer);
    if (!owner || document.hidden) return;
    if (receipt?.owner === owner && receipt.mode === "catalog" && receipt.end > Date.now()) {
      delay = Math.min(delay, receipt.end - Date.now());
    }
    timer = window.setTimeout(check, Math.max(30, delay));
  }
  function save(value) {
    receipt = value;
    try { localStorage.setItem(CACHE, JSON.stringify(value)); } catch { /* Keep the in-tab result. */ }
  }
  function check() {
    const current = session();
    const nextOwner = current?.user.id || "";
    const switched = owner !== nextOwner;
    owner = nextOwner;
    if (pending && (!current || pending.token !== current.token)) {
      pending.abort.abort();
      pending = null;
    }
    if (!owner) {
      window.clearTimeout(timer);
      show("research");
      return;
    }
    if (switched) {
      receipt = get(CACHE);
      show("pending");
    } else if (receipt?.owner === owner && receipt.mode === "catalog" && Number.isFinite(receipt.end) && receipt.end <= Date.now()) {
      html.dataset.homeMode = "pending";
    }
    if (pending) return;
    const work = { token: current.token, abort: new AbortController() };
    pending = work;
    lastCheck = Date.now();
    const timeout = window.setTimeout(() => work.abort.abort(), 5000);
    (async () => {
      let delay = MINUTE;
      try {
        const response = await fetch("/api/entitlement", { cache: "no-store", credentials: "same-origin",
          signal: work.abort.signal, headers: { Authorization: `Bearer ${current.token}` } });
        if (pending !== work || session()?.token !== current.token) return;
        let mode = "research", end = null;
        if (response.ok) {
          const data = await response.json();
          const access = data?.effective_access;
          if (data?.user?.id !== owner || typeof access?.active !== "boolean" || access.source === "error"
            || data.effective_access_kind === "error") throw new Error("unverified_access");
          // A three-day trial can provide broader access than a paid filtered
          // grant. Use the server's admitted components and their own expiries.
          const components = Array.isArray(data.effective_access_components) ? data.effective_access_components
            : [{ kind: access.source === "role" ? "role" : data.effective_access_kind, access }];
          for (const component of components) {
            const grant = component?.access;
            if (!access.active || !grant?.active || !["entitlement", "admin", "role"].includes(component.kind)
              || !["all", "filters"].includes(grant.access_mode) || grant.duration_value === "trial_3d"
              || grant.source_plan_code === "NOVA-3D") continue;
            const expires = grant.lifetime === true ? null : Date.parse(grant.current_period_end || "");
            if (expires !== null && !Number.isFinite(expires)) throw new Error("invalid_access_expiry");
            if (expires !== null && expires <= Date.now()) continue;
            end = expires === null || (mode === "catalog" && end === null) ? null : Math.max(end || 0, expires);
            mode = "catalog";
          }
        } else if (response.status !== 401 && response.status !== 403) throw new Error("entitlement_unavailable");
        if (pending !== work || session()?.token !== current.token) return;
        save({ owner, mode, end, verified: Date.now() });
        show(mode);
      } catch {
        if (pending !== work || session()?.token !== current.token) return;
        show(outageMode(receipt, owner));
        delay = 15_000;
      } finally {
        window.clearTimeout(timeout);
        if (pending === work) { pending = null; schedule(delay); }
      }
    })();
  }
  function visibleRefresh() {
    if (document.hidden) { window.clearTimeout(timer); return; }
    if (Date.now() - lastCheck >= 2000) check();
    else schedule();
  }
  window.PortalHomeMode = { start() {
    // Delay committing to a surface until app.js can actually initialize it.
    // A verified result arriving during HTML parsing is already reflected here.
    if (html.dataset.homeMode !== "pending") show(html.dataset.homeMode);
    return initial;
  } };
  document.addEventListener("portal-auth-change", check);
  window.addEventListener("storage", e => { if (e.key === SESSION || e.key === null) check(); });
  document.addEventListener("visibilitychange", visibleRefresh);
  window.addEventListener("focus", visibleRefresh);
  window.addEventListener("pageshow", e => { if (e.persisted) check(); });
  check();
})();
