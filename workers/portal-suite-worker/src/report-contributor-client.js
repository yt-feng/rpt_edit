// This standalone script also runs on previously published, translated report pages.
const client = String.raw`(() => {
  "use strict";
  if (window.PortalReportContributorMounted) return;
  const params = new URLSearchParams(location.search);
  const page = document.body.dataset.page;
  const staticMatch = /\/reports\/([A-Za-z0-9_-]+)(?:\.html)?\/?$/.exec(location.pathname);
  const staticId = page === "seo-report" ? document.body.dataset.reportId
    : staticMatch && /^[0-9a-f]{16,64}$/i.test(staticMatch[1]) ? staticMatch[1] : "";
  const catalog = page === "report" || Boolean(staticId);
  if (!catalog && page !== "external") return;
  const id = staticId || params.get("id");
  if (!id || params.get("member") === "1") return;

  // Compact delivery URLs may omit source. Use the same prefixes as doc.html.
  function detailSource() {
    if (catalog) return "catalog";
    if (params.get("source") === "fxbaogao") return "fxbaogao";
    if (/^(foreign(?:-rt)?|supplemental):/.test(id)) return "authority";
    for (const kind of ["report-a", "thinktank", "hot"]) {
      if (id.startsWith(kind + ":")) return kind;
    }
    return "external";
  }
  const source = detailSource();
  const panel = staticId ? document.querySelector("main")
    : document.getElementById(catalog ? "detail" : "externalDetail");
  if (!panel) return;
  window.PortalReportContributorMounted = true;
  const locale = document.documentElement.lang.split("-")[0];
  const labels = {
    zh: ["Contributor · 系统分配化名", "重新加载贡献者"],
    en: ["Contributor · assigned alias", "Reload contributor"],
    ja: ["Contributor · システムが割り当てた仮名", "再読み込み"],
    ko: ["Contributor · 시스템 지정 가명", "다시 불러오기"],
    ar: ["Contributor · اسم مستعار يعيّنه النظام", "إعادة التحميل"],
  };
  const [label, retryLabel] = labels[locale] || labels.en;
  const row = document.createElement("p");
  row.className = "subtle report-contributor";
  row.style.cssText = "display:flex;align-items:center;flex-wrap:wrap;gap:.5rem;margin:.6rem 0";
  row.setAttribute("aria-live", "polite");
  const caption = document.createElement("span");
  caption.textContent = label;
  row.append(caption);
  const retry = document.createElement("button");
  retry.type = "button";
  retry.className = "secondary-button";
  retry.textContent = retryLabel;
  retry.addEventListener("click", () => {
    retry.remove();
    load().catch(showRetry);
  });
  const query = new URLSearchParams({source, report_id: id});
  const proof = (source === "report-a" || source === "authority") ? params.get("rt") : "";
  function readerHeaders() {
    try {
      const session = JSON.parse(localStorage.getItem("portal_auth_session") || "null");
      return session?.token ? {Authorization: "Bearer " + session.token} : {};
    } catch (_) { return {}; }
  }
  let started = false;
  function showRetry() {
    row.replaceChildren(caption, retry);
  }
  async function load() {
    const endpoint = new URL("/api/report-contributor", location.origin);
    endpoint.search = query.toString();
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    let contributor;
    try {
      const response = await fetch(endpoint, {
        headers: source === "fxbaogao" ? readerHeaders() : proof ? {"X-Report-Target": proof} : {},
        referrerPolicy: "no-referrer", redirect: "error", signal: controller.signal,
      });
      if (!response.ok) throw new Error("Contributor unavailable");
      contributor = (await response.json()).contributor;
    } finally {
      clearTimeout(timeout);
    }
    if (!contributor?.name || typeof contributor.avatar !== "string" ||
        !contributor.avatar.startsWith("data:image/svg+xml")) throw new Error("Invalid contributor");
    const avatar = document.createElement("img");
    avatar.width = 26;
    avatar.height = 26;
    avatar.alt = "";
    avatar.style.borderRadius = "25%";
    avatar.src = contributor.avatar;
    const name = document.createElement("strong");
    name.textContent = contributor.name;
    name.dir = "auto";
    row.replaceChildren(caption, avatar, name);
  }
  function mount() {
    const title = panel.querySelector("h1");
    if (!title || (source === "fxbaogao" && !panel.querySelector("#reportRequestForm"))) return;
    if (title.nextElementSibling !== row) title.after(row);
    if (started) return;
    started = true;
    load().catch(showRetry);
  }
  // The app replaces detail markup after fetching metadata or refreshing the account.
  // Observe only the detail panel and reuse the same row and outstanding request.
  if (!staticId) new MutationObserver(mount).observe(panel, {childList: true, subtree: true});
  mount();
})();`;

export function reportContributorClientResponse(request) {
  return new Response(request.method === "HEAD" ? null : client, {
    headers: {
      "Content-Type": "text/javascript; charset=utf-8",
      "Cache-Control": "public, max-age=300",
      "X-Content-Type-Options": "nosniff",
    },
  });
}
