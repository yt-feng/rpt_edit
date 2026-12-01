const copy = {
  "zh-Hans": {
    title: "发现报告", more: "在发现报告中继续检索", searching: "正在搜索发现报告…",
    empty: "暂无匹配结果。", stale: "当前显示缓存结果。", count: (n) => `${n} 条`,
  },
  ko: {
    title: "FXBaogao", more: "FXBaogao에서 검색 계속", searching: "FXBaogao 검색 중…",
    empty: "검색 결과가 없습니다.", stale: "저장된 검색 결과를 표시합니다.", count: (n) => `${n}건`,
  },
  ja: {
    title: "FXBaogao", more: "FXBaogaoで検索を続ける", searching: "FXBaogaoを検索中…",
    empty: "該当するレポートがありません。", stale: "保存済みの検索結果を表示しています。", count: (n) => `${n}件`,
  },
  ar: {
    title: "FXBaogao", more: "متابعة البحث في FXBaogao", searching: "جارٍ البحث في FXBaogao…",
    empty: "لا توجد نتائج مطابقة.", stale: "تُعرض نتائج البحث المحفوظة.", count: (n) => String(n),
  },
};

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
        <a id="fxbaogaoMore" class="secondary-button" target="_blank" rel="noopener noreferrer">${labels.more}</a>
      </section>
    `);
  }
  const section = doc.getElementById("fxbaogaoSection");
  const results = doc.getElementById("fxbaogaoResults");
  const count = doc.getElementById("fxbaogaoCount");
  const status = doc.getElementById("fxbaogaoStatus");
  const more = doc.getElementById("fxbaogaoMore");

  function setStatus(text, kind) {
    if (!status) return;
    status.className = kind ? `status-line ${kind}` : "status-line";
    status.textContent = text;
  }

  function reportRow(item) {
    const title = String(item && item.title || "").trim();
    const url = String(item && item.url || "");
    if (!title || !/^https:\/\/www\.fxbaogao\.com\/detail\/\d+$/.test(url)) return "";
    const meta = [item.org || item.institution, item.date].filter(Boolean).join(" · ");
    return `
      <a class="related-row" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">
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
    async search(base, query, signal, isCurrent) {
      section.hidden = false;
      const siteParams = new URLSearchParams({ keywords: query, order: "2", nop: "-1" });
      more.href = `https://www.fxbaogao.com/rp?${siteParams}`;
      setStatus(labels.searching);
      const response = await fetch(`${base}/fxbaogao/search?q=${encodeURIComponent(query)}`, { cache: "no-store", signal });
      if (!response.ok) throw new Error("Search unavailable");
      const data = await response.json();
      if (!isCurrent()) return 0;
      if (!Array.isArray(data.items) || data.cache_status === "miss") throw new Error("Search unavailable");
      const rows = data.items.map(reportRow).filter(Boolean);
      count.textContent = rows.length ? labels.count(rows.length) : "";
      results.innerHTML = rows.length ? rows.join("") : `<div class="empty-state">${labels.empty}</div>`;
      setStatus(data.cache_status === "stale" ? labels.stale : "");
      return rows.length;
    },
  };
}
