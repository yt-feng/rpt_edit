const copy = {
  "zh-Hans": {
    title: "F 报告", searching: "正在搜索 F 报告…",
    empty: "暂无匹配结果。", stale: "当前显示缓存结果。", count: (n) => `${n} 条`,
  },
  ko: {
    title: "F 보고서", searching: "F 보고서 검색 중…",
    empty: "검색 결과가 없습니다.", stale: "저장된 검색 결과를 표시합니다.", count: (n) => `${n}건`,
  },
  ja: {
    title: "F レポート", searching: "F レポートを検索中…",
    empty: "該当するレポートがありません。", stale: "保存済みの検索結果を表示しています。", count: (n) => `${n}件`,
  },
  ar: {
    title: "تقارير F", searching: "جارٍ البحث في تقارير F…",
    empty: "لا توجد نتائج مطابقة.", stale: "تُعرض نتائج البحث المحفوظة.", count: (n) => String(n),
  },
};

function validId(id) {
  return /^[1-9]\d{0,15}$/.test(id);
}

function originalReportUrl(value, id) {
  if (typeof value !== "string") return "";
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash) return "";
    return url.pathname.endsWith(`/${id}`) ? url.href : "";
  } catch (_error) {
    return "";
  }
}

function publisherLabel(value, label) {
  const name = String(value || "").trim();
  return /^(?:发现报告|發現報告|(?:www\.)?fxbaogao(?:\.com)?)$/i.test(name) ? label : name;
}

export function mountFxbaogao(anchor, locale, escapeHtml) {
  const labels = copy[locale] || copy["zh-Hans"];
  const doc = anchor.ownerDocument;
  if (!doc.getElementById("fxbaogaoSection")) {
    anchor.insertAdjacentHTML("beforebegin", `
      <section class="external-section" id="fxbaogaoSection" aria-labelledby="fxbaogaoTitle" hidden>
        <div class="results-heading">
          <h2 id="fxbaogaoTitle">${labels.title}</h2>
          <span id="fxbaogaoCount"></span>
        </div>
        <div id="fxbaogaoResults" class="related-list"></div>
        <div id="fxbaogaoStatus" class="status-line" role="status" aria-live="polite"></div>
      </section>
    `);
  }
  const section = doc.getElementById("fxbaogaoSection");
  const results = doc.getElementById("fxbaogaoResults");
  const count = doc.getElementById("fxbaogaoCount");
  const status = doc.getElementById("fxbaogaoStatus");

  function setStatus(text, kind) {
    if (!status) return;
    status.className = kind ? `status-line ${kind}` : "status-line";
    status.textContent = text;
  }

  function reportRow(item) {
    const title = String(item && item.title || "").trim();
    const id = String(item?.id || "");
    if (!title || !validId(id)) return "";
    const institution = publisherLabel(item.org || item.institution, labels.title);
    const meta = [institution, item.date].filter(Boolean).join(" · ");
    return `
      <a class="related-row" href="/doc.html?source=fxbaogao&amp;id=${id}" target="_blank" rel="noopener noreferrer">
        <span class="related-title">${escapeHtml(title)}</span>
        <span class="related-meta">${escapeHtml(meta)}</span>
      </a>
    `;
  }

  return {
    bindings: [results, count, setStatus],
    reset() {
      section.hidden = true;
      count.textContent = "";
      results.innerHTML = "";
      setStatus("");
    },
    async search(base, query, signal, isCurrent, headers) {
      // Older homepage loaders call this module without a verified account.
      if (!headers?.Authorization) {
        this.reset();
        return 0;
      }
      section.hidden = false;
      setStatus(labels.searching);
      const response = await fetch(`${base}/fxbaogao/search?q=${encodeURIComponent(query)}`, { cache: "no-store", headers, signal });
      if (!response.ok) {
        const error = new Error("Search unavailable");
        error.status = response.status;
        throw error;
      }
      const data = await response.json();
      if (!isCurrent()) return 0;
      if (!Array.isArray(data.items) || data.cache_status === "miss") throw new Error("Search unavailable");
      const rows = data.items.filter((item) => !window.PortalReportRetired?.(item)).map(reportRow).filter(Boolean);
      count.textContent = rows.length ? labels.count(rows.length) : "";
      results.innerHTML = rows.length ? rows.join("") : `<div class="empty-state">${labels.empty}</div>`;
      setStatus(data.cache_status === "stale" ? labels.stale : "");
      return rows.length;
    },
  };
}

export async function initFReportDetail(id, {
  loadOptionalJson, workerBaseUrl, initAccountGate, initAdminGate, initNewsfeedNav, fReportToken,
  loadAuthSession, watchFReportSession, waitForAuthSessionRefresh, escapeHtml, field, formatSize, reportRequestMarkup, initReportRequest,
}) {
  const panel = document.getElementById("externalDetail");
  const baseTitle = document.title;
  const workerUrl = workerBaseUrl(await loadOptionalJson("data/config.json", {}));
  initAccountGate(workerUrl);
  initAdminGate(workerUrl);
  initNewsfeedNav();
  if (!validId(id)) {
    panel.innerHTML = '<div class="error-state">未找到报告。</div>';
    return;
  }

  let activeToken = "";
  let controller;
  function clear() {
    controller?.abort();
    activeToken = "";
    panel.replaceChildren();
    document.title = baseTitle;
  }

  async function render() {
    const token = fReportToken();
    if (token && token === activeToken) return;
    clear();
    if (!token) {
      panel.innerHTML = loadAuthSession()
        ? '<div class="empty-state">当前账号暂无查看权限。</div>'
        : '<div class="empty-state">请先登录有权限的账号。 <button class="secondary-button" type="button" data-auth-open="login">登录</button></div>';
      return;
    }
    activeToken = token;
    controller = new AbortController();
    const { signal } = controller;
    const isCurrent = () => !signal.aborted && fReportToken() === token;
    panel.innerHTML = '<p class="subtle" role="status">正在读取报告信息…</p>';
    try {
      const response = await fetch(`${workerUrl}/fxbaogao/detail?id=${id}`, {
        headers: { Authorization: `Bearer ${token}` }, cache: "no-store", signal,
      });
      if (!isCurrent()) return;
      if (response.status === 401 || response.status === 403) {
        panel.innerHTML = '<div class="empty-state">当前账号暂无查看权限。</div>';
        return;
      }
      if (response.status === 404) {
        panel.innerHTML = '<div class="empty-state">未找到报告。</div>';
        return;
      }
      if (!response.ok) throw new Error("Detail unavailable");
      const { item, original_url: originalUrl } = await response.json();
      if (!isCurrent()) return;
      if (!item?.title || window.PortalReportRetired?.(item) || String(item.id) !== id) throw new Error("Invalid report");
      const report = { ...item, id, source: "fxbaogao", institution: publisherLabel(item.institution, "F 报告") };
      const pages = Number(report.page_count);
      const size = Number(report.size_bytes);
      const fields = [
        ["板块", "F 报告"], ["机构", report.institution], ["日期", report.date], ["行业", report.industry],
        ["作者", report.author || (Array.isArray(report.authors) ? report.authors.join("、") : "")],
        ["页数", pages > 0 ? `${pages} 页` : ""], ["文件大小", size > 0 ? formatSize(size) : ""],
      ];
      const originalHref = escapeHtml(originalReportUrl(originalUrl, id));
      const originalLink = originalHref ? `
        <div id="externalAdminSource">
          <span>原始链接</span>
          <a style="overflow-wrap:anywhere" href="${originalHref}" target="_blank" rel="noopener noreferrer">${originalHref}</a>
        </div>` : "";
      const noteField = `
        <label class="report-request-email-label" for="reportRequestNote">
          <span>申请备注（选填）</span>
          <textarea id="reportRequestNote" name="note" rows="3" maxlength="500"></textarea>
        </label>`;
      document.title = `${report.title} | KC桌面`;
      panel.innerHTML = `
        <h1 class="detail-title">${escapeHtml(report.title)}</h1>
        <div class="detail-grid">${fields.filter(([, value]) => value).map(([label, value]) => field(label, value)).join("")}</div>
        ${originalLink}
        ${report.summary ? `<section><h2>摘要</h2><p class="hot-report-description">${escapeHtml(report.summary)}</p></section>` : ""}
        <section class="unlock-box authority-contact-box">
          <h3>申请获取报告</h3>
          ${reportRequestMarkup(report, noteField)}
        </section>`;
      initReportRequest(workerUrl, report, document.getElementById("reportRequestNote"));
    } catch (_error) {
      if (!isCurrent()) return;
      activeToken = "";
      panel.innerHTML = '<div class="error-state">暂时无法读取报告。 <button type="button" class="secondary-button">重试</button></div>';
      panel.querySelector("button").addEventListener("click", render, { once: true });
    }
  }

  watchFReportSession(workerUrl, render);
  window.addEventListener("pagehide", clear);
  window.addEventListener("pageshow", render);
  if (loadAuthSession() && !fReportToken()) await waitForAuthSessionRefresh(workerUrl);
  await render();
}
