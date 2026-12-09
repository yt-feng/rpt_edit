(() => {
  "use strict";

  const RUNTIME_SCRIPT_URL = document.currentScript && document.currentScript.src;
  const STARTED_AT = Date.parse("2019-10-03T00:00:00+08:00");
  const SECOND = 1000;
  const DAY = 24 * 60 * 60 * SECOND;
  const CONTENT_INTL_LOCALE = window.PortalLocale && window.PortalLocale.intlLocale || "zh-CN";

  function runtimeParts(now) {
    const elapsed = Math.max(0, now - STARTED_AT);
    const days = Math.floor(elapsed / DAY);
    const remainder = elapsed - days * DAY;
    const hours = Math.floor(remainder / (60 * 60 * SECOND));
    const minutes = Math.floor((remainder % (60 * 60 * SECOND)) / (60 * SECOND));
    const seconds = Math.floor((remainder % (60 * SECOND)) / SECOND);
    return { days, hours, minutes, seconds };
  }

  function twoDigits(value) {
    return String(value).padStart(2, "0");
  }

  function createRuntimeBanner() {
    if (document.querySelector("[data-site-runtime]")) return null;
    const banner = document.createElement("section");
    banner.className = "site-runtime-banner";
    banner.dataset.siteRuntime = "";
    banner.setAttribute("aria-label", "平台累计运行时间");
    banner.innerHTML = `
      <span class="site-runtime-indicator" aria-hidden="true"></span>
      <span class="site-runtime-copy">
        <strong>自 2019 年 10 月 3 日持续运行</strong>
        <span>累计运行 <time datetime="2019-10-03T00:00:00+08:00" data-site-runtime-value>--</time></span>
      </span>
    `;
    const footer = document.querySelector(".legal-footer");
    if (footer) footer.before(banner);
    else document.body.append(banner);
    return banner;
  }

  function ensurePrimaryNavigation() {
    document.querySelectorAll(".topbar-actions").forEach((actions) => {
      const createLink = (href, label, matcher) => {
        if (actions.querySelector(`a[href$="${href}"]`)) return null;
        const link = document.createElement("a");
        link.className = "topbar-link";
        link.href = `/${href}`;
        link.textContent = label;
        if (matcher.test(window.location.pathname)) {
          link.classList.add("is-active");
          link.setAttribute("aria-current", "page");
        }
        return link;
      };
      const newsfeed = actions.querySelector('a[href$="newsfeed.html"]');
      const research = createLink("research.html", "AI 研究", /\/research\.html$/i);
      if (research) research.setAttribute("data-research-entry", "navigation");
      const course = createLink("courses.html", "Course", /\/courses\.html$/i);
      const charts = createLink("charts", "Charts", /\/charts(?:\.html)?\/?$/i);
      if (charts) charts.href = "/charts";
      const insert = (link) => {
        if (!link) return;
        const localePrefix = window.location.pathname.match(/^\/(ko|ja|ar|en|zh-Hant)(?:\/|$)/i);
        if (localePrefix) link.href = `/${localePrefix[1]}/${link.getAttribute("href").replace(/^\//, "")}`;
        if (newsfeed) actions.insertBefore(link, newsfeed);
        else {
          const account = actions.querySelector("#accountGate, .account-button");
          if (account) actions.insertBefore(link, account);
          else actions.append(link);
        }
      };
      insert(research);
      insert(course);
      insert(charts);
    });
  }

  function loadFeedback() {
    if (window.PortalFeedback || document.querySelector("script[data-site-feedback-loader]")) return;
    const base = RUNTIME_SCRIPT_URL || new URL("/assets/site-runtime.js", window.location.href).href;
    const stylesheet = document.createElement("link");
    stylesheet.rel = "stylesheet";
    stylesheet.href = new URL("site-feedback.css?v=feedback-v1", base).href;
    stylesheet.dataset.siteFeedbackStyle = "";
    document.head.append(stylesheet);
    const script = document.createElement("script");
    script.src = new URL("site-feedback.js?v=feedback-v1", base).href;
    script.async = true;
    script.dataset.siteFeedbackLoader = "";
    document.head.append(script);
  }

  function chartAccount() {
    try {
      const session = JSON.parse(localStorage.getItem("portal_auth_session") || "null");
      return session?.user?.id && session.token ? session : null;
    } catch (_error) { return null; }
  }

  function chartHeaders(url) {
    const target = new URL(url, window.location.href);
    const session = chartAccount();
    if (target.origin !== window.location.origin || !/^\/api\/charts(?:\/image)?$/.test(target.pathname) || !session) return {};
    return { Authorization: "Bearer " + session.token };
  }

  async function memberChartReports() {
    const base = "/api/charts?member_only=1&page_size=60";
    const headers = chartHeaders(base), owner = chartAccount()?.user.id;
    if (!headers.Authorization) return [];
    const reports = new Map();
    try {
      for (let page = 1; ; page++) {
        const response = await fetch(base + "&page=" + page, { headers, cache: "no-store", redirect: "error" });
        if (!response.ok || chartAccount()?.user.id !== owner) return [];
        const data = await response.json();
        const rows = Array.isArray(data.items) ? data.items.filter((row) => row.member_only) : [];
        for (const row of rows) {
          const key = row.report_id || row.report_title;
          if (!key) continue;
          if (!reports.has(key)) reports.set(key, { member_only: true, report_id: row.report_id, title: row.report_title, date_folder: row.date_folder, charts: [] });
          reports.get(key).charts.push(row);
        }
        if (!rows.length || !data.has_more || page >= data.pages) break;
      }
      return chartAccount()?.user.id === owner ? [...reports.values()] : [];
    } catch (_error) { return []; }
  }

  // Native images cannot send the account bearer. Retry only a same-origin chart
  // image which was unavailable anonymously, keeping credentials out of URLs.
  document.addEventListener("error", async (event) => {
    const image = event.target;
    if (image?.tagName !== "IMG" || !image.src) return;
    const url = new URL(image.src, window.location.href);
    if (url.pathname !== "/api/charts/image" || !/^[a-f0-9]{64}$/.test(url.searchParams.get("id") || "")) return;
    const headers = chartHeaders(url.href), owner = chartAccount()?.user.id;
    if (!headers.Authorization) return;
    try {
      const response = await fetch(url.href, { headers, cache: "no-store", redirect: "error" });
      if (!response.ok || !/^image\/(?:webp|png|jpe?g)$/i.test(response.headers.get("Content-Type")?.split(";")[0] || "")) return;
      const blob = await response.blob();
      if (!image.isConnected || image.src !== url.href || chartAccount()?.user.id !== owner) return;
      const objectUrl = URL.createObjectURL(blob);
      image.addEventListener("load", () => URL.revokeObjectURL(objectUrl), { once: true });
      image.closest(".charts-card")?.classList.remove("is-image-error");
      image.src = objectUrl;
    } catch (_error) { /* Keep the normal unavailable-image state. */ }
  }, true);
  window.PortalMemberCharts = { headers: chartHeaders, reports: memberChartReports };
  if (document.body?.dataset.page === "charts") {
    const owner = chartAccount()?.user.id;
    const refresh = (event) => {
      if (!event.persisted && owner === chartAccount()?.user.id) return;
      document.querySelector("main")?.replaceChildren();
      document.querySelector(".chart-lightbox")?.remove();
      window.location.reload();
    };
    window.addEventListener("storage", refresh);
    window.addEventListener("pageshow", refresh);
  }

  function startCounter() {
    loadFeedback();
    ensurePrimaryNavigation();
    const banner = createRuntimeBanner() || document.querySelector("[data-site-runtime]");
    const value = banner && banner.querySelector("[data-site-runtime-value]");
    if (!value) return;
    const update = () => {
      const parts = runtimeParts(Date.now());
      value.textContent = `${parts.days.toLocaleString(CONTENT_INTL_LOCALE)} 天 ${twoDigits(parts.hours)}:${twoDigits(parts.minutes)}:${twoDigits(parts.seconds)}`;
    };
    update();
    window.setInterval(update, SECOND);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", startCounter, { once: true });
  } else {
    startCounter();
  }
})();
