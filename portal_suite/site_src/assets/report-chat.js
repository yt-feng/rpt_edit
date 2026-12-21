(() => {
  "use strict";

  const AUTH_SESSION_KEY = "portal_auth_session";
  const CHAT_REQUEST_TIMEOUT_MS = 20 * 1000;
  const RESEARCH_REQUEST_TIMEOUT_MS = 60 * 1000;
  const REQUEST_RESEARCH_TIMEOUT_MS = 20 * 1000;
  const LOCALE_NONCRITICAL_IDLE_TIMEOUT_MS = 6 * 1000;
  const LOCALE_NONCRITICAL_FALLBACK_DELAY_MS = 3 * 1000;
  const surfaces = [
    {
      context: "report",
      form: "homeChatForm",
      input: "homeChatInput",
      status: "homeChatStatus",
      messages: "homeChatMessages",
      recommendations: "homeChatRecommendations",
      popular: "homeChatPopular",
      popularList: "homeChatPopularList",
    },
    { context: "course", form: "courseChatForm", input: "courseChatInput", status: "courseChatStatus", messages: "courseChatMessages", recommendations: "courseChatRecommendations" },
  ];

  function startNoncriticalRequest(callback) {
    const locale = String(window.PortalLocale && window.PortalLocale.contentLocale || "").toLowerCase();
    if (!["ko", "ja", "ar"].includes(locale)) {
      callback();
      return;
    }
    if (typeof window.requestIdleCallback === "function") {
      window.requestIdleCallback(callback, { timeout: LOCALE_NONCRITICAL_IDLE_TIMEOUT_MS });
      return;
    }
    window.setTimeout(callback, LOCALE_NONCRITICAL_FALLBACK_DELAY_MS);
  }

  function escapeHtml(value) {
    return String(value || "").replace(/[&<>"']/g, (character) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[character]);
  }

  function session() {
    try {
      const value = JSON.parse(localStorage.getItem(AUTH_SESSION_KEY) || "null");
      return value && value.token && value.user && (value.user.id || value.user.email) ? value : null;
    } catch (_error) {
      return null;
    }
  }

  function analyticsApi() {
    return window.PortalSuiteAnalytics && typeof window.PortalSuiteAnalytics === "object"
      ? window.PortalSuiteAnalytics
      : null;
  }

  function visitorId() {
    const analytics = analyticsApi();
    if (!analytics || typeof analytics.visitorId !== "function") return "";
    try {
      return String(analytics.visitorId() || "").slice(0, 160);
    } catch (_error) {
      return "";
    }
  }

  function journeyLanguage() {
    if (document.documentElement?.dataset.homeMode !== "research") return "";
    const language = document.getElementById("homeChatForm")?.getAttribute("data-research-result-journey");
    return language === "zh" || language === "en" ? language : "";
  }

  function journeyText(zh, en) {
    return journeyLanguage() === "en" ? en : zh;
  }

  function languageParams() {
    const language = journeyLanguage();
    return language === "en" ? { output_language: language } : {};
  }

  function pagePath() {
    return String(window.location && window.location.pathname || "/").slice(0, 240);
  }

  function trackInteraction(action, data = {}) {
    const analytics = analyticsApi();
    if (!analytics || typeof analytics.track !== "function") return;
    const payload = {
      action: String(action || "interaction").slice(0, 80),
      context: String(data.context || "report").slice(0, 24),
    };
    const questionHash = String(data.question_hash || "").replace(/[^a-zA-Z0-9_-]/gu, "").slice(0, 128);
    if (questionHash) payload.question_hash = questionHash;
    for (const key of ["tier", "period", "popular_id", "status", "request_hint", "placement"]) {
      const value = String(data[key] || "").trim().slice(0, 120);
      if (value) payload[key] = value;
    }
    for (const key of ["limit", "remaining", "question_length", "item_count", "source_count", "chart_count"]) {
      if (data[key] === null || data[key] === undefined || data[key] === "") continue;
      const value = Number(data[key]);
      if (Number.isFinite(value)) payload[key] = value;
    }
    try {
      const tracked = analytics.track("report_chat_interaction", payload);
      if (tracked && typeof tracked.catch === "function") tracked.catch(() => {});
    } catch (_error) {
      // Analytics is best effort and must never block research.
    }
  }

  function optionalAuthHeaders(auth, json = false) {
    return {
      ...(json ? { "Content-Type": "application/json" } : {}),
      ...(auth && auth.token ? { "Authorization": `Bearer ${auth.token}` } : {}),
    };
  }

  function responseQuestionHash(data) {
    return String(
      data && data.question_hash
      || data && data.response && data.response.question_hash
      || data && data.usage && data.usage.question_hash
      || "",
    ).replace(/[^a-zA-Z0-9_-]/gu, "").slice(0, 128);
  }

  function usageStatusText(usage) {
    if (!usage || typeof usage !== "object") return "";
    const tier = String(usage.tier || "").trim().toLowerCase();
    if (tier === "public_cache" || tier === "popular_cache") {
      return journeyText("热门问题 · 历史精选结果，不计使用次数。", "Curated research. Viewing it uses no research credits.");
    }
    if (usage.debit_source === "credits" && Number.isFinite(usage.extra_credits_remaining)) {
      const remaining = Math.max(0, Math.floor(usage.extra_credits_remaining));
      return journeyText(`已使用额外研究次数，额外剩余 ${remaining} 次。`, `Extra research credits remaining: ${remaining}.`);
    }
    if (journeyLanguage() === "en") {
      if (usage.unlimited === true || tier === "admin" || usage.limit === null) return journeyText("", "Unlimited research.");
      if (Number.isFinite(usage.remaining)) return journeyText("", `Research requests remaining: ${usage.remaining}.`);
      return "";
    }
    const tierLabels = {
      anonymous: "游客",
      visitor: "游客",
      guest: "游客",
      standard: "普通会员",
      basic: "普通会员",
      member: "普通会员",
      standard_member: "普通会员",
      registered: "注册用户",
      advanced: "高阶会员",
      premium: "高阶会员",
      advanced_member: "高阶会员",
      high_tier: "高阶会员",
      admin: "管理员",
    };
    const tierLabel = String(usage.tier_label || tierLabels[tier] || "当前权益").trim();
    const unlimited = usage.unlimited === true || tier === "admin" || usage.limit === null || usage.limit === "unlimited";
    if (unlimited) return `${tierLabel} · 不限次使用。`;
    const limit = usage.limit === null || usage.limit === undefined ? Number.NaN : Number(usage.limit);
    const remaining = usage.remaining === null || usage.remaining === undefined ? Number.NaN : Number(usage.remaining);
    const period = String(usage.period || "daily").trim().toLowerCase();
    const lifetimeLabel = ["anonymous", "visitor", "guest"].includes(tier) ? "当前设备" : "累计";
    const periodLabel = String(usage.period_label || ({
      day: "今日",
      daily: "今日",
      device: "当前设备",
      once: "当前设备",
      lifetime: lifetimeLabel,
    })[period] || "本周期");
    if (Number.isFinite(limit) && Number.isFinite(remaining)) {
      return `${tierLabel} · ${periodLabel}限 ${limit} 次，剩余 ${Math.max(0, remaining)} 次。`;
    }
    if (Number.isFinite(remaining)) return `${tierLabel} · ${periodLabel}剩余 ${Math.max(0, remaining)} 次。`;
    return tierLabel ? `${tierLabel}。` : "";
  }

  function reportUrl(id, item = {}) {
    if (/^news:[0-9a-f]{64}$/u.test(String(id || ""))) {
      try {
        const url = new URL(item.source_url);
        if (url.protocol === "https:" && !url.username && !url.password) return url.href;
      } catch (_error) { /* Never turn an invalid external source into a report ID. */ }
      return reportSearchUrl(item.title);
    }
    const chartSource = String(id || "").match(/^chart:([0-9a-f]{64})$/u);
    if (chartSource) {
      const localePrefix = !journeyLanguage() && pagePath().match(/^\/(ko|ja|ar|en|zh-Hant)(?:\/|$)/i);
      return `${localePrefix ? `/${localePrefix[1]}` : ""}/charts.html?image=${chartSource[1]}`;
    }
    const params = [["id", String(id || "")]];
    if (window.PortalReportRetired?.(item)) return reportSearchUrl("");
    const preview = {
      title: item.title,
      title_zh: item.title_zh,
      bank_name: item.bank_name || item.institution,
      industry: item.industry,
      date_folder: item.date_folder || item.date,
      page_count: item.page_count,
      size_bytes: item.size_bytes,
      available: item.available,
    };
    for (const [key, value] of Object.entries(preview)) {
      if (value !== undefined && value !== null && value !== "") params.push([key, String(value)]);
    }
    const localePrefix = !journeyLanguage() && pagePath().match(/^\/(ko|ja|ar|en|zh-Hant)(?:\/|$)/i);
    return `${localePrefix ? `/${localePrefix[1]}` : ""}/report.html?${params.map(([key, value]) => (
      `${encodeURIComponent(key)}=${encodeURIComponent(value)}`
    )).join("&")}`;
  }

  function reportSearchUrl(title) {
    const localePrefix = !journeyLanguage() && pagePath().match(/^\/(ko|ja|ar|en|zh-Hant)(?:\/|$)/i);
    return `${localePrefix ? `/${localePrefix[1]}` : ""}/?q=${encodeURIComponent(String(title || "").trim().slice(0, 300))}`;
  }

  function sourceReportUrl(id, item = {}) {
    return String(id || "").trim()
      ? reportUrl(id, item)
      : reportSearchUrl(item.report_title || item.title);
  }

  let chartLightbox = null;
  let chartLightboxOpener = null;

  function closeChartLightbox() {
    if (!chartLightbox || chartLightbox.hidden) return;
    chartLightbox.hidden = true;
    document.body.classList.remove("chart-lightbox-open");
    const opener = chartLightboxOpener;
    chartLightboxOpener = null;
    if (opener && typeof opener.focus === "function") opener.focus();
  }

  function ensureChartLightbox() {
    if (chartLightbox) return chartLightbox;
    chartLightbox = document.createElement("div");
    chartLightbox.id = "reportResearchChartLightbox";
    chartLightbox.className = "chart-lightbox";
    chartLightbox.hidden = true;
    chartLightbox.setAttribute("role", "dialog");
    chartLightbox.setAttribute("aria-modal", "true");
    chartLightbox.setAttribute("aria-labelledby", "reportResearchChartLightboxTitle");
    chartLightbox.setAttribute("aria-describedby", "reportResearchChartLightboxDescription");
    chartLightbox.innerHTML = `<section class="chart-lightbox-panel">
      <header class="chart-lightbox-header">
        <div><span>CHART EVIDENCE</span><h2 id="reportResearchChartLightboxTitle"></h2></div>
        <button class="chart-lightbox-close" type="button" aria-label="关闭图表大图">×</button>
      </header>
      <div class="chart-lightbox-canvas"><img alt="" decoding="async" referrerpolicy="no-referrer"></div>
      <p class="chart-lightbox-description" id="reportResearchChartLightboxDescription"></p>
      <a class="chart-lightbox-source">查看来源报告 ↗</a>
    </section>`;
    document.body.append(chartLightbox);
    chartLightbox.querySelector(".chart-lightbox-close").addEventListener("click", closeChartLightbox);
    chartLightbox.addEventListener("click", (event) => {
      if (event.target === chartLightbox) closeChartLightbox();
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !chartLightbox.hidden) closeChartLightbox();
    });
    return chartLightbox;
  }

  function openChartLightbox(trigger) {
    const overlay = ensureChartLightbox();
    const image = overlay.querySelector(".chart-lightbox-canvas img");
    const title = String(trigger.getAttribute("data-chart-title") || journeyText("研究图表", "Research chart"));
    const description = String(trigger.getAttribute("data-chart-description") || "");
    const sourceLabel = String(trigger.getAttribute("data-chart-source-label") || "来源报告");
    const sourceUrl = String(trigger.getAttribute("data-chart-source-url") || "/");
    image.src = String(trigger.getAttribute("data-chart-image-src") || "");
    image.alt = title;
    overlay.querySelector("#reportResearchChartLightboxTitle").textContent = title;
    const descriptionElement = overlay.querySelector("#reportResearchChartLightboxDescription");
    descriptionElement.textContent = description;
    descriptionElement.hidden = !description;
    const source = overlay.querySelector(".chart-lightbox-source");
    source.href = sourceUrl;
    source.textContent = `${sourceLabel} ↗`;
    chartLightboxOpener = trigger;
    overlay.hidden = false;
    document.body.classList.add("chart-lightbox-open");
    overlay.querySelector(".chart-lightbox-close").focus();
  }

  function recommendationHtml(item) {
    const stars = "★".repeat(Math.max(1, Math.min(5, Number(item.attraction_score) || 1)));
    if (item.kind === "course") {
      const meta = [item.course_title, item.category, item.extension ? String(item.extension).toUpperCase() : "", item.size_label, item.date]
        .map((value) => String(value || "").trim()).filter(Boolean).join(" · ");
      const entities = (Array.isArray(item.entities) ? item.entities : []).slice(0, 5).join(" · ");
      return `<a class="report-chat-card" href="#courseResourceDirectory" data-course-query="${escapeHtml(item.title)}">
        <span class="report-chat-score" aria-label="${journeyText(`资料吸引力 ${escapeHtml(item.attraction_score)} 星`, `Source score: ${escapeHtml(item.attraction_score)} stars`)}">${stars}</span>
        <strong>${escapeHtml(item.title || "课程资料")}</strong>
        <span>${escapeHtml(meta)}</span>
        ${entities ? `<p>${escapeHtml(entities)}</p>` : ""}
        <em>在会员文件目录中查看</em>
      </a>`;
    }
    const isNews = /^news:/u.test(String(item.id || ""));
    const newsDate = item.published_at ? `发布时间 ${item.published_at.slice(0, 10)}` : item.observed_at ? `监测时间 ${item.observed_at.slice(0, 10)}` : "";
    const meta = [item.institution, item.industry, isNews ? newsDate : item.date_folder, item.page_count ? journeyText(`${item.page_count}页`, `${item.page_count} pages`) : ""]
      .map((value) => String(value || "").trim()).filter(Boolean).join(" · ");
    const partialExcerpt = item.partial_excerpt === true || item.text_scope === "partial_excerpt";
    const evidenceLabel = partialExcerpt
      ? (item.evidence_kind === "full_text_and_charts" ? journeyText("报告正文节选与图表", "Report excerpts and charts") : journeyText("报告正文节选", "Report excerpt"))
      : (({ chart_metadata: journeyText("图表来源", "Chart source"), full_text_and_charts: journeyText("正文与图表", "Text and charts"), full_text: journeyText("正文来源", "Report text"), news_description: journeyText("新闻简介", "News description"), news_snippet: journeyText("官方来源摘要", "Official source summary") })[item.evidence_kind] || "");
    return `<a class="report-chat-card" href="${escapeHtml(reportUrl(item.id, item))}" target="_blank" rel="noopener noreferrer">
      <span class="report-chat-score" aria-label="${journeyText(`资料吸引力 ${escapeHtml(item.attraction_score)} 星`, `Source score: ${escapeHtml(item.attraction_score)} stars`)}">${stars}</span>
      <strong>${escapeHtml(item.title || journeyText("报告资料", "Report"))}</strong>
      <span>${escapeHtml(meta)}</span>
      ${evidenceLabel ? `<span class="research-evidence-label">${evidenceLabel}</span>` : ""}
    </a>`;
  }

  function sourceIds(value, sources) {
    if (!Array.isArray(value)) return [];
    const seen = new Set();
    return value.map((id) => String(id || "").trim()).filter((id) => {
      if (!id || seen.has(id) || !sources.has(id)) return false;
      seen.add(id);
      return true;
    }).slice(0, 8);
  }

  function sourceChipsHtml(value, sources) {
    return sourceIds(value, sources).map((id) => {
      const item = sources.get(id);
      return `<a class="report-research-source-chip" href="${escapeHtml(reportUrl(id, item))}" target="_blank" rel="noopener noreferrer">${journeyText("来源", "Source")} · ${escapeHtml(item.institution || item.title || id)}</a>`;
    }).join("");
  }

  function chartFigureHtml(item, sources) {
    const imageId = String(item.image_id || "");
    const reportId = String(item.source_id || item.report_id || "").trim();
    const chartReportTitle = String(item.report_title || "").trim();
    const report = sources.get(reportId) || {
      id: reportId,
      title: chartReportTitle || journeyText("图表所在报告", "Source report"),
      report_title: chartReportTitle || journeyText("图表所在报告", "Source report"),
      date_folder: String(item.date_folder || "").trim(),
    };
    const reportTitle = String(report.report_title || report.title || chartReportTitle || journeyText("图表所在报告", "Source report")).trim();
    const sourceUrl = sourceReportUrl(reportId, report);
    const sourceAction = reportId.startsWith("chart:") ? journeyText("查看图表来源", "View chart source") : reportId ? `${journeyText("来源报告", "Source report")} · ${reportTitle}` : `${journeyText("搜索来源报告", "Find the source report")} · ${reportTitle}`;
    const title = String(item.title || journeyText("研究图表", "Research chart")).trim();
    const description = String(item.description || item.trend_summary || "").trim();
    const metrics = (Array.isArray(item.metrics) ? item.metrics : [])
      .map((value) => String(value || "").trim()).filter(Boolean).slice(0, 5).join(" · ");
    const imageSrc = `/api/charts/image?id=${imageId}`;
    return `<figure class="report-research-chart">
      <button class="report-research-chart-media" type="button" aria-label="${journeyText("放大图表：", "Enlarge chart: ")}${escapeHtml(title)}" aria-haspopup="dialog"
        data-chart-lightbox data-chart-image-src="${escapeHtml(imageSrc)}" data-chart-title="${escapeHtml(title)}"
        data-chart-description="${escapeHtml(description)}" data-chart-source-url="${escapeHtml(sourceUrl)}"
        data-chart-source-label="${escapeHtml(sourceAction)}">
        <img src="${escapeHtml(imageSrc)}" alt="${escapeHtml(title)}" loading="lazy" decoding="async" referrerpolicy="no-referrer">
        <span class="chart-zoom-hint" aria-hidden="true">${journeyText("放大", "Enlarge")}</span>
      </button>
      <figcaption><strong>${escapeHtml(title)}</strong>${description ? `<p>${escapeHtml(description)}</p>` : ""}${metrics ? `<span>${escapeHtml(metrics)}</span>` : ""}<a href="${escapeHtml(sourceUrl)}" target="_blank" rel="noopener noreferrer">${escapeHtml(sourceAction)}</a></figcaption>
    </figure>`;
  }

  function chartsByFinding(findings, charts, sources) {
    const grouped = findings.map(() => []);
    const unmatched = [];
    const findingSources = findings.map((item) => new Set(sourceIds(item.source_ids, sources)));
    charts.forEach((chart) => {
      const reportId = String(chart.source_id || chart.report_id || "").trim();
      const findingIndex = reportId
        ? findingSources.findIndex((ids) => ids.has(reportId))
        : -1;
      if (findingIndex >= 0) grouped[findingIndex].push(chart);
      else unmatched.push(chart);
    });
    return { grouped, unmatched };
  }

  function researchExportHtml() {
    return `<section class="report-research-export" aria-label="${journeyText("导出当前研究结果", "Export research")}">
      <div><strong>${journeyText("保存当前研究结果", "Save this research draft")}</strong><span>${journeyText("直接使用上方已生成内容，不会再次调用模型或消耗额度。", "Downloads use the draft above and cost no additional credits.")}</span></div>
      <div class="report-research-export-actions">
        <button type="button" class="secondary-button" data-report-research-export="docx">${journeyText("下载 Word (.docx)", "Download Word (.docx)")}</button>
        <button type="button" class="secondary-button" data-report-research-export="pdf">${journeyText("下载 PDF", "Download PDF")}</button>
      </div>
      <p class="status-line" data-report-research-export-status role="status" aria-live="polite"></p>
    </section>`;
  }

  function researchResultHtml(data) {
    const sourceRows = (Array.isArray(data.sources) ? data.sources : Array.isArray(data.recommendations) ? data.recommendations : [])
      .filter((item) => !window.PortalReportRetired?.(item) && item && typeof item === "object" && String(item.id || "").trim());
    const sources = new Map(sourceRows.map((item) => [String(item.id).trim(), item]));
    const executiveSummary = String(data.executive_summary || data.answer || "").trim();
    const findings = (Array.isArray(data.findings) ? data.findings : []).filter((item) => item && typeof item === "object").slice(0, 8);
    const dataPoints = (Array.isArray(data.data_points) ? data.data_points : []).filter((item) => item && typeof item === "object").slice(0, 12);
    const charts = (Array.isArray(data.charts) ? data.charts : []).filter((item) => {
      if (!item || typeof item !== "object" || !/^[0-9a-f]{64}$/u.test(String(item.image_id || ""))) return false;
      return Boolean(String(item.source_id || item.report_id || item.report_title || "").trim());
    }).slice(0, 6);
    const chartPlacement = chartsByFinding(findings, charts, sources);
    const sections = [];
    const coverageNotes = (Array.isArray(data.research_scope) ? data.research_scope : [data.research_scope]).filter(Boolean).map((value) => String(value));
    const partialSourceCount = sourceRows.filter((item) => item.partial_excerpt === true || item.text_scope === "partial_excerpt").length;
    if (partialSourceCount) coverageNotes.push(journeyText(`本次包含 ${partialSourceCount} 份报告正文节选，相关结论仅基于已索引的节选内容。`, `Findings for ${partialSourceCount} reports rely on indexed excerpts.`));
    const scope = coverageNotes.join(" · ");
    if (scope) sections.push(`<aside class="research-coverage-note"><strong>${journeyText("本次研究覆盖", "Evidence coverage")}</strong><p>${escapeHtml(scope)}</p></aside>`);
    if (sourceRows.some((item) => item.evidence_kind === "news_description")) sections.push(`<p class="research-coverage-note">${journeyText("新闻来源摘要仅作辅助参考，原文请见各条来源链接。", "News summaries provide context. Open each source for the original material.")}</p>`);
    if (executiveSummary) {
      sections.push(`<section class="report-research-summary"><span>${journeyText("研究摘要", "Research summary")}</span><p>${escapeHtml(executiveSummary)}</p><div class="report-research-source-row">${sourceChipsHtml(data.summary_source_ids, sources)}</div></section>`);
    }
    if (findings.length) {
      sections.push(`<section class="report-research-section"><h3>${journeyText("主要发现", "Findings")}</h3><div class="report-research-findings">${findings.map((item, index) => {
        const title = String(item.title || journeyText("核心发现", "Finding")).trim();
        const summary = String(item.summary || item.analysis || "").trim();
        const inlineCharts = chartPlacement.grouped[index] || [];
        return `<article class="report-research-finding"><div class="report-research-finding-copy"><strong>${escapeHtml(title)}</strong><p>${escapeHtml(summary)}</p><div class="report-research-source-row">${sourceChipsHtml(item.source_ids, sources)}</div></div>${inlineCharts.length ? `<div class="report-research-inline-charts" aria-label="${journeyText("图表证据", "Chart evidence")}"><h4>${journeyText("图表证据", "Chart evidence")}</h4>${inlineCharts.map((chart) => chartFigureHtml(chart, sources)).join("")}</div>` : ""}</article>`;
      }).join("")}</div></section>`);
    }
    if (chartPlacement.unmatched.length) {
      sections.push(`<section class="report-research-section"><h3>${journeyText("补充图表证据", "Additional charts")}</h3><div class="report-research-chart-grid">${chartPlacement.unmatched.map((item) => chartFigureHtml(item, sources)).join("")}</div></section>`);
    }
    if (dataPoints.length) {
      sections.push(`<section class="report-research-section"><h3>${journeyText("关键数据", "Key figures")}</h3><div class="report-research-data-grid">${dataPoints.map((item) => {
        const label = String(item.label || item.metric || journeyText("数据", "Figure")).trim();
        const value = String(item.value || "").trim();
        const context = String(item.context || item.period || "").trim();
        return `<article><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong>${context ? `<p>${escapeHtml(context)}</p>` : ""}<div class="report-research-source-row">${sourceChipsHtml(item.source_ids, sources)}</div></article>`;
      }).join("")}</div></section>`);
    }
    if (sections.length && !charts.length) sections.push(`<p class="research-coverage-note">${journeyText("本次没有匹配到可引用图表，导出以文字和来源为主。", "No supporting chart was found. The export includes text and sources.")}</p>`);
    return sections.length ? `${sections.join("")}${researchExportHtml()}` : "";
  }

  function usageAnalyticsData(usage) {
    if (!usage || typeof usage !== "object") return {};
    return {
      tier: usage.tier,
      period: usage.period,
      limit: usage.limit,
      remaining: usage.remaining,
    };
  }

  function paintResponse(data, surface, messages, recommendations) {
    const journey = surface.context === "report" && journeyLanguage();
    const discovery = journey && data.mode === "discovery";
    const researchHtml = surface.context === "report" && !discovery && (
      data.mode === "research"
      || Array.isArray(data.findings)
      || Array.isArray(data.charts)
      || Array.isArray(data.data_points)
    ) ? researchResultHtml(data) : "";
    const answerHtml = researchHtml || `<article class="report-chat-answer"><span>${journeyText("AI 推荐", "Suggested sources")}</span><p>${escapeHtml(data.answer || "")}</p></article>`;
    const rows = surface.context === "report" && Array.isArray(data.sources) ? data.sources : data.recommendations;
    const sources = (Array.isArray(rows) ? rows : []).filter((item) => item && !window.PortalReportRetired?.(item));
    messages.innerHTML = answerHtml;
    recommendations.innerHTML = sources.map(recommendationHtml).join("");
    return researchHtml;
  }

  function popularRows(data) {
    const rows = Array.isArray(data)
      ? data
      : Array.isArray(data && data.items)
        ? data.items
        : Array.isArray(data && data.popular_questions)
          ? data.popular_questions
          : Array.isArray(data && data.questions) ? data.questions : [];
    return rows.filter((item) => item && typeof item === "object"
      && String(item.id || "").trim()
      && String(item.question || item.title || "").trim()).slice(0, 12);
  }

  function popularResponse(data) {
    if (!data || typeof data !== "object") return {};
    return data.response && typeof data.response === "object"
      ? data.response
      : data.research && typeof data.research === "object"
        ? data.research
        : data.result && typeof data.result === "object"
          ? data.result
          : data.item && typeof data.item === "object" ? data.item : data;
  }

  function popularListHtml(rows) {
    return rows.map((item, index) => {
      const question = String(item.question || item.title || "").trim();
      return `<button class="report-chat-popular-question" type="button" data-popular-id="${escapeHtml(item.id)}" aria-label="${journeyText("查看热门研究：", "Read curated research: ")}${escapeHtml(question)}">
        <span>${String(index + 1).padStart(2, "0")}</span><strong>${escapeHtml(question)}</strong><em>${journeyText("查看研究 →", "Read research →")}</em>
      </button>`;
    }).join("");
  }

  function limitRequestHtml(auth, usage) {
    const accountEmail = auth && auth.user ? String(auth.user.email || "").trim() : "";
    const emailHelp = accountEmail ? journeyText("将发送至当前登录账号邮箱", "Replies will go to your account email address.") : journeyText("请填写接收后续回复的邮箱", "Enter an email address for replies.");
    return `<article class="report-chat-limit-card">
      <div class="report-chat-limit-copy"><span>${journeyText("本次额度已用完", "Research allowance used")}</span><h3>${journeyText("申请继续研究", "Request further research")}</h3><p>${escapeHtml(usageStatusText(usage) || journeyText("提交后，研究问题会通过邮件转交人工继续处理。", "Your inquiry will be sent to the research team."))}</p></div>
      <form class="report-chat-limit-form" data-report-chat-request>
        <label><span>${journeyText("接收回复的邮箱", "Reply email address")}</span><input type="email" name="requester_email" value="${escapeHtml(accountEmail)}" placeholder="name@example.com" autocomplete="email" required${accountEmail ? " readonly" : ""}></label>
        <label class="report-chat-honeypot" aria-hidden="true">${journeyText("请勿填写", "Leave blank")}<input type="text" name="honeypot" tabindex="-1" autocomplete="off"></label>
        <div class="report-chat-limit-actions"><button class="primary" type="submit">${journeyText("申请继续研究", "Request further research")}</button><button class="secondary-button" type="button" data-report-chat-request-dismiss>${journeyText("取消", "Cancel")}</button></div>
        <p class="report-chat-limit-help">${escapeHtml(emailHelp)}</p>
        <p class="status-line" data-report-chat-request-status role="status" aria-live="polite"></p>
      </form>
    </article>`;
  }

  function createProgressCard(form, context) {
    const card = document.createElement("div");
    card.className = "async-action report-chat-async-action";
    card.setAttribute("role", "region");
    card.setAttribute("aria-label", "资料查找进度");
    card.innerHTML = `<div class="async-action-meta">
        <strong data-chat-progress-label role="status" aria-live="polite" aria-atomic="true">${journeyText("检索目录", "Searching the catalog")}</strong>
        <span data-chat-progress-time aria-hidden="true">${journeyText("已用时 0.0 秒", "0.0 seconds elapsed")}</span>
      </div>
      <div class="async-action-track" aria-hidden="true"><span data-chat-progress-bar></span></div>
      <div class="async-action-meta">
        <span data-chat-progress-hint>${context === "course" ? "正在匹配会员资料" : journeyText("正在匹配站内报告", "Finding relevant reports")}</span>
        <button class="secondary-button" type="button" data-chat-cancel>${journeyText("取消", "Cancel")}</button>
      </div>`;
    form.insertAdjacentElement("afterend", card);
    return {
      card,
      label: card.querySelector("[data-chat-progress-label]"),
      elapsed: card.querySelector("[data-chat-progress-time]"),
      bar: card.querySelector("[data-chat-progress-bar]"),
      hint: card.querySelector("[data-chat-progress-hint]"),
      cancel: card.querySelector("[data-chat-cancel]"),
    };
  }

  function updateProgress(progress, startedAt, context) {
    const elapsedMs = Math.max(0, Date.now() - startedAt);
    const elapsedSeconds = (elapsedMs / 1000).toFixed(1);
    progress.elapsed.textContent = journeyText(`已用时 ${elapsedSeconds} 秒`, `${elapsedSeconds} seconds elapsed`);
    if (elapsedMs < 1800) {
      progress.label.textContent = context === "report" ? journeyText("检索证据", "Searching for evidence") : "检索目录";
      progress.hint.textContent = context === "report" ? journeyText("正在跨报告查找正文、数据与 Charts", "Finding text, figures and charts across reports") : "正在查找最匹配的资料";
      progress.bar.style.width = "24%";
    } else if (elapsedMs < 5500) {
      progress.label.textContent = context === "report" ? journeyText("交叉验证", "Comparing evidence") : "整理候选";
      progress.hint.textContent = context === "report" ? journeyText("正在对照多份报告并绑定来源", "Comparing reports and linking sources") : "正在排序并校验实际候选";
      progress.bar.style.width = "58%";
    } else {
      progress.label.textContent = context === "report" ? journeyText("生成研究", "Drafting research") : "生成推荐";
      progress.hint.textContent = context === "report" ? journeyText("证据已就绪，正在形成综合结论", "Drafting conclusions from the evidence") : "候选已就绪，正在组织答案";
      progress.bar.style.width = "84%";
    }
  }

  function finishProgress(progress, kind, message) {
    progress.label.textContent = message;
    progress.hint.textContent = ({
      success: journeyText("推荐已更新", "Sources updated"),
      limit: journeyText("可以提交邮件申请继续研究", "Submit a request for follow-up by email"),
      cancelled: journeyText("本次请求已停止", "Request stopped"),
      timeout: journeyText("可以点击重试", "You can retry"),
      error: journeyText("可以修改问题后再试", "Edit your question and retry"),
    })[kind] || journeyText("可以修改问题后再试", "Edit your question and retry");
    progress.bar.style.width = kind === "success" || kind === "limit" ? "100%" : "0%";
    progress.cancel.hidden = true;
    progress.card.setAttribute("data-state", kind);
  }

  function setup(surface) {
    const form = document.getElementById(surface.form);
    const input = document.getElementById(surface.input);
    const status = document.getElementById(surface.status);
    const messages = document.getElementById(surface.messages);
    const recommendations = document.getElementById(surface.recommendations);
    if (!form || !input || !status || !messages || !recommendations) return;
    const popular = surface.popular ? document.getElementById(surface.popular) : null;
    const popularList = surface.popularList ? document.getElementById(surface.popularList) : null;
    const history = [];
    const button = form.querySelector("button[type=submit]");
    if (!button) return;
    const idleButtonText = String(button.textContent || "").trim();
    let activeRequest = null;
    let activePopularRequest = null;
    let activeLimitRequest = null;
    let activeExport = null;
    let exportPayload = null;
    let limitedQuestion = "";
    let limitedQuestionHash = "";
    let limitedArchiveId = "";
    let popularItems = new Map();
    let progressCard = null;
    let progressRemovalId = 0;
    let waitingForAuth = false;
    let composerStarted = false;
    const placement = document.body && document.body.dataset && document.body.dataset.page === "research" ? "research_workspace" : surface.context === "course" ? "course_composer" : "home_composer";
    const isResearch = surface.context === "report";
    const accessNote = isResearch ? document.querySelector?.(".research-access-note") : null;
    const account = () => {
      const user = session()?.user;
      return user?.id || user?.email || "";
    };
    let owner = account();
    let access = "";
    let revision = 0;
    const questionHint = input.placeholder;
    const accessLabels = {
      login: journeyText("会员登录", "Member sign in"),
      membership: journeyText("申请会员", "Apply for membership"),
      checking: journeyText("正在核验权限…", "Checking access…"),
      retry: journeyText("重新核验权限", "Check access again"),
      member: idleButtonText,
    };
    function renderAccess() {
      if (!isResearch) return;
      input.readOnly = access !== "member";
      input.placeholder = input.readOnly
        ? journeyText("可点击下方示例预览问题。开通全站报告权限后即可提问。", "Select an example below to preview a question. Active sitewide report access is required to ask.")
        : questionHint;
      button.disabled = access === "checking";
      button.textContent = accessLabels[access];
      form.noValidate = access !== "member";
      if (access === "membership") button.setAttribute("data-membership-request-open", "membership");
      else button.removeAttribute?.("data-membership-request-open");
      if (accessNote) {
        accessNote.hidden = access === "member";
        accessNote.textContent = journeyText("AI 研究仅向拥有有效全站报告权限的会员开放。", "AI Research is available only to members with active sitewide report access.");
      }
    }
    function clearResearch() {
      history.length = 0;
      messages.innerHTML = recommendations.innerHTML = "";
      exportPayload = null;
      limitedQuestion = limitedQuestionHash = limitedArchiveId = "";
      if (popular) popular.hidden = true;
      if (popularList) popularList.innerHTML = "";
      popularItems.clear();
      closeChartLightbox();
    }
    function lockResearch(state) {
      access = state;
      clearResearch();
      renderAccess();
      status.textContent = state === "retry" ? journeyText("暂时无法核验权限，请重试。", "Could not verify access. Please retry.") : "";
    }
    function accessDenied(response, data) {
      if (!isResearch) return false;
      if (response.status === 401) lockResearch("login");
      else if (response.status === 403 && data.stage_code === "RESEARCH_MEMBERSHIP_REQUIRED") lockResearch("membership");
      else return false;
      return true;
    }
    async function verifyResearchAccess() {
      const ticket = ++revision;
      owner = account();
      if (!owner) return lockResearch("login");
      access = "checking";
      renderAccess();
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 10000);
      try {
        const response = await fetch("/api/report-chat/access", { cache: "no-store", headers: optionalAuthHeaders(session()), signal: controller.signal });
        const data = await response.json();
        if (ticket !== revision || owner !== account() || accessDenied(response, data)) return;
        if (!response.ok || data.ok !== true) return lockResearch("retry");
        access = "member";
        renderAccess();
        status.textContent = "";
        loadPopular(ticket);
      } catch {
        if (ticket === revision) lockResearch("retry");
      } finally {
        window.clearTimeout(timeout);
      }
    }
    function syncResearchAccount() {
      if (owner === account()) return;
      activeRequest?.controller.abort();
      activeLimitRequest?.controller.abort();
      if (owner) {
        input.value = "";
        try { sessionStorage.removeItem(draftKey); } catch { /* Optional session draft. */ }
      }
      clearResearch();
      void verifyResearchAccess();
    }
    const draftKey = `portal_research_draft:${surface.context}`;
    const persistDraft = () => {
      try { sessionStorage.setItem(draftKey, String(input.value || "").slice(0, 600)); } catch (_error) { /* The current input remains available. */ }
    };
    if (surface.context === "report") {
      const linkedQuestion = new URLSearchParams(window.location.search || "").get("q");
      if (placement === "research_workspace" && linkedQuestion) input.value = String(linkedQuestion).slice(0, 600);
      else {
        try { if (!input.value) input.value = sessionStorage.getItem(draftKey) || ""; } catch (_error) { /* Optional session draft. */ }
      }
    }
    input.addEventListener("input", () => {
      persistDraft();
      if (composerStarted) return;
      composerStarted = true;
      trackInteraction("composer_start", { context: surface.context, placement });
    });
    if (typeof IntersectionObserver === "function") {
      const observer = new IntersectionObserver((entries) => {
        if (!entries.some((entry) => entry.isIntersecting && entry.intersectionRatio >= 0.5)) return;
        trackInteraction("composer_impression", { context: surface.context, placement });
        observer.disconnect();
      }, { threshold: 0.5 });
      observer.observe(form);
    }
    document.querySelectorAll?.("[data-research-prompt]").forEach((prompt) => prompt.addEventListener("click", () => {
      input.value = String(prompt.getAttribute("data-research-prompt") || "").slice(0, 600);
      persistDraft();
      input.focus?.();
      trackInteraction("prompt_selected", { context: surface.context, placement, question_length: input.value.length });
    }));
    document.addEventListener("portal-auth-complete", (event) => {
      if (isResearch) return syncResearchAccount();
      if (!waitingForAuth || !event.detail || !event.detail.resumeIntent || !session()) return;
      waitingForAuth = false;
      trackInteraction("auth_resume", { context: surface.context, placement });
      status.textContent = journeyText("已登录，继续刚才的研究问题。", "Signed in. Resuming your research question.");
      if (typeof form.requestSubmit === "function") form.requestSubmit();
    });
    recommendations.addEventListener("click", (event) => {
      const card = event.target.closest("[data-course-query]");
      if (!card) return;
      const directorySearch = document.getElementById("courseDirectorySearch");
      if (!directorySearch) return;
      event.preventDefault();
      directorySearch.value = card.getAttribute("data-course-query") || "";
      directorySearch.dispatchEvent(new Event("input", { bubbles: true }));
      document.getElementById("courseResourceDirectory")?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    messages.addEventListener("click", async (event) => {
      const exportButton = event.target.closest("[data-report-research-export]");
      if (exportButton) {
        event.preventDefault();
        if (activeExport || !exportPayload || owner !== account() || access !== "member") return;
        const kind = String(exportButton.getAttribute("data-report-research-export") || "");
        const exportApi = window.PortalReportResearchExport;
        if (!exportApi || !["docx", "pdf"].includes(kind)) return;
        const exportStatus = messages.querySelector("[data-report-research-export-status]");
        const originalText = String(exportButton.textContent || "");
        const meta = {
          context: surface.context,
          question_hash: exportPayload.question_hash,
          source_count: Array.isArray(exportPayload.response.sources) ? exportPayload.response.sources.length : 0,
          chart_count: Array.isArray(exportPayload.response.charts) ? exportPayload.response.charts.length : 0,
          status: kind,
        };
        activeExport = kind;
        exportButton.disabled = true;
        exportButton.textContent = kind === "docx" ? journeyText("正在生成 Word…", "Preparing Word…") : journeyText("正在生成 PDF…", "Preparing PDF…");
        messages.setAttribute("aria-busy", "true");
        if (exportStatus) exportStatus.textContent = kind === "docx" ? journeyText("正在嵌入图表并生成 Word 文件…", "Preparing the Word document and charts…") : journeyText("正在排版文字与图表，生成 PDF 文件…", "Preparing the PDF and charts…");
        trackInteraction(`export_${kind}_started`, meta);
        try {
          if (kind === "docx") await exportApi.downloadDocx(exportPayload);
          else await exportApi.downloadPdf(exportPayload);
          if (exportStatus) exportStatus.textContent = kind === "docx" ? journeyText("Word 文件已开始下载。", "Word download started.") : journeyText("PDF 文件已开始下载。", "PDF download started.");
          trackInteraction(kind === "docx" ? "export_docx_ready" : "export_pdf_ready", meta);
        } catch (_error) {
          if (exportStatus) exportStatus.textContent = kind === "docx"
            ? journeyText("Word 文件生成失败，请检查图表后重试。", "Word export failed. Please retry.")
            : journeyText("PDF 文件生成失败，请稍后重试。", "PDF export failed. Please retry.");
          trackInteraction(`export_${kind}_error`, { ...meta, status: "failed" });
        } finally {
          activeExport = null;
          exportButton.disabled = false;
          exportButton.textContent = originalText;
          messages.setAttribute("aria-busy", "false");
        }
        return;
      }
      const trigger = event.target.closest("[data-chart-lightbox]");
      if (trigger) {
        openChartLightbox(trigger);
        return;
      }
      const dismiss = event.target.closest("[data-report-chat-request-dismiss]");
      if (!dismiss) return;
      event.preventDefault();
      const requestForm = dismiss.closest("[data-report-chat-request]");
      if (activeLimitRequest && activeLimitRequest.form === requestForm) {
        activeLimitRequest.abortReason = "cancelled";
        activeLimitRequest.controller.abort();
        return;
      }
      requestForm?.closest(".report-chat-limit-card")?.remove();
      trackInteraction("limit_request_cancel", { context: surface.context, question_hash: limitedQuestionHash });
    });
    messages.addEventListener("submit", async (event) => {
      const requestForm = event.target.closest("[data-report-chat-request]");
      if (!requestForm) return;
      event.preventDefault();
      if (activeLimitRequest || !limitedQuestion || owner !== account() || access !== "member") return;
      const emailInput = requestForm.querySelector("[name=requester_email]");
      const honeypotInput = requestForm.querySelector("[name=honeypot]");
      const requestStatus = requestForm.querySelector("[data-report-chat-request-status]");
      const requestButton = requestForm.querySelector("button[type=submit]");
      const requesterEmail = String(emailInput && emailInput.value || "").trim().slice(0, 254);
      if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/u.test(requesterEmail)) {
        requestStatus.textContent = journeyText("请填写有效的回复邮箱。", "Enter a valid email address.");
        trackInteraction("limit_request_error", { context: surface.context, question_hash: limitedQuestionHash, status: "validation" });
        return;
      }
      const auth = session();
      const controller = new AbortController();
      const request = { abortReason: "", controller, form: requestForm };
      let submitted = false;
      activeLimitRequest = request;
      requestButton.disabled = true;
      requestButton.textContent = journeyText("正在提交…", "Submitting…");
      requestForm.setAttribute("aria-busy", "true");
      requestStatus.textContent = journeyText("正在把研究申请发送给资料团队。", "Sending your request to the research team.");
      trackInteraction("limit_request_submit", { context: surface.context, question_hash: limitedQuestionHash });
      const timeoutId = window.setTimeout(() => {
        if (activeLimitRequest !== request || request.abortReason) return;
        request.abortReason = "timeout";
        controller.abort();
      }, REQUEST_RESEARCH_TIMEOUT_MS);
      try {
        const response = await fetch("/api/report-chat/request", {
          method: "POST",
          cache: "no-store",
          signal: controller.signal,
          headers: optionalAuthHeaders(auth, true),
          body: JSON.stringify({
            archive_id: limitedArchiveId,
            question: limitedQuestion,
            requester_email: requesterEmail,
            visitor_id: visitorId(),
            page_path: pagePath(),
            honeypot: String(honeypotInput && honeypotInput.value || "").slice(0, 160),
          }),
        });
        const data = await response.json().catch(() => ({}));
        if (request.abortReason) throw new DOMException("Aborted", "AbortError");
        if (accessDenied(response, data)) return;
        if (!response.ok) throw new Error(String(data.detail || "申请暂时未能发送，请稍后重试。"));
        const duplicate = String(data.status || "").toLowerCase() === "duplicate";
        requestStatus.textContent = duplicate
          ? journeyText("这条申请已经收到，无需重复提交。", "This request has already been received.")
          : journeyText("申请已发送。资料团队会通过邮件继续处理。", "Request received. The research team will follow up by email.");
        submitted = true;
        requestButton.textContent = duplicate ? journeyText("已收到", "Already received") : journeyText("已发送", "Sent");
        trackInteraction("limit_request_success", {
          context: surface.context,
          question_hash: limitedQuestionHash || responseQuestionHash(data),
          status: duplicate ? "duplicate" : "sent",
        });
      } catch (error) {
        if (request.abortReason === "cancelled") {
          requestStatus.textContent = journeyText("已取消本次申请。", "Request cancelled.");
          trackInteraction("limit_request_cancel", { context: surface.context, question_hash: limitedQuestionHash });
        } else if (request.abortReason === "timeout" || error && error.name === "AbortError") {
          requestStatus.textContent = journeyText("申请提交超过 20 秒，已停止等待，请重试。", "The request timed out. Please retry.");
          trackInteraction("limit_request_timeout", { context: surface.context, question_hash: limitedQuestionHash });
        } else {
          requestStatus.textContent = `${error && error.message || "申请暂时未能发送。"} 请稍后重试。`;
          trackInteraction("limit_request_error", { context: surface.context, question_hash: limitedQuestionHash, status: "request_failed" });
        }
      } finally {
        window.clearTimeout(timeoutId);
        requestForm.setAttribute("aria-busy", "false");
        if (activeLimitRequest === request) activeLimitRequest = null;
        if (!submitted) {
          requestButton.textContent = journeyText("申请继续研究", "Request further research");
          requestButton.disabled = false;
        }
      }
    });

    if (popular && popularList) {
      popularList.addEventListener("click", async (event) => {
        const popularButton = event.target.closest("[data-popular-id]");
        if (!popularButton || activeRequest || activePopularRequest || owner !== account() || access !== "member") return;
        const ticket = revision;
        const popularId = String(popularButton.getAttribute("data-popular-id") || "").trim();
        const popularItem = popularItems.get(popularId);
        if (!popularId || !popularItem) return;
        const question = String(popularItem.question || popularItem.title || "").trim();
        const knownQuestionHash = responseQuestionHash(popularItem);
        trackInteraction("popular_click", {
          context: surface.context,
          popular_id: popularId,
          question_hash: knownQuestionHash,
        });
        input.value = question;
        popularButton.disabled = true;
        popularList.setAttribute("aria-busy", "true");
        status.textContent = journeyText("正在载入已生成的热门研究…", "Loading curated research…");
        const request = {};
        activePopularRequest = request;
        try {
          const response = await fetch(`/api/report-chat/popular?id=${encodeURIComponent(popularId)}${languageParams().output_language ? `&output_language=${languageParams().output_language}` : ""}`, {
            method: "GET",
            cache: "no-store",
            headers: optionalAuthHeaders(session()),
          });
          const data = await response.json().catch(() => ({}));
          if (ticket !== revision || owner !== account() || accessDenied(response, data)) return;
          if (!response.ok) throw new Error(String(data.detail || "热门研究暂时无法载入。"));
          const cachedResearch = popularResponse(data);
          const researchHtml = paintResponse(cachedResearch, surface, messages, recommendations);
          exportPayload = researchHtml ? {
            question,
            question_hash: responseQuestionHash(data) || knownQuestionHash,
            response: cachedResearch,
          } : null;
          history.push(
            { role: "user", content: question },
            { role: "assistant", content: String(cachedResearch.answer || cachedResearch.executive_summary || "") },
          );
          while (history.length > 6) history.shift();
          status.textContent = journeyText("热门研究已载入，不消耗本次生成额度。", "Curated research loaded. No credits were used.");
          trackInteraction("popular_success", {
            context: surface.context,
            popular_id: popularId,
            question_hash: responseQuestionHash(data) || knownQuestionHash,
            status: data.cached === false ? "fresh" : "cached",
          });
          messages.scrollIntoView?.({ behavior: "smooth", block: "start" });
        } catch (_error) {
          if (ticket !== revision) return;
          status.textContent = journeyText("热门研究暂时无法载入，请稍后重试。", "Curated research is temporarily unavailable. Please retry.");
          trackInteraction("popular_error", {
            context: surface.context,
            popular_id: popularId,
            question_hash: knownQuestionHash,
          });
        } finally {
          if (activePopularRequest === request) activePopularRequest = null;
          popularList.setAttribute("aria-busy", "false");
          popularButton.disabled = false;
        }
      });
    }

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (activeRequest || activePopularRequest) {
        status.textContent = activeRequest
          ? journeyText("上一次查找仍在进行，可先取消后再试。", "A request is still running. Cancel it to start another.")
          : journeyText("热门研究仍在载入，请稍候。", "A saved study is loading.");
        return;
      }
      if (isResearch) {
        if (owner !== account()) return syncResearchAccount();
        if (access === "retry") return verifyResearchAccess();
        if (access === "login") {
          persistDraft();
          trackInteraction("auth_prompt", { context: surface.context, placement });
          document.dispatchEvent(new CustomEvent("portal-open-auth", { detail: { mode: "login", placement } }));
        }
        if (access !== "member") return;
      }
      const ticket = revision;
      const question = String(input.value || "").trim();
      if (question.length < 2) {
        status.textContent = journeyText("请输入公司、行业、主题、岗位或指标。", "Enter a company, industry, topic, role or metric.");
        return;
      }
      const auth = session();
      if (!auth && surface.context === "course") {
        waitingForAuth = true;
        persistDraft();
        status.textContent = "登录后继续刚才的问题。";
        document.dispatchEvent(new CustomEvent("portal-open-auth", { detail: { mode: "login", placement: "course_composer", resumeIntent: true } }));
        return;
      }
      persistDraft();
      trackInteraction("submit", { context: surface.context, placement, question_length: question.length });
      if (progressRemovalId) window.clearTimeout(progressRemovalId);
      if (progressCard) progressCard.card.remove();
      progressCard = createProgressCard(form, surface.context);
      const controller = new AbortController();
      const request = { controller, abortReason: "", progress: progressCard };
      activeRequest = request;
      const startedAt = Date.now();
      button.disabled = true;
      button.textContent = journeyText("正在查找…", "Researching…");
      button.classList.add("is-loading");
      form.setAttribute("aria-busy", "true");
      status.textContent = journeyText("已提交，下方会实时显示查找进度。", "Submitted. Research progress appears below.");
      updateProgress(progressCard, startedAt, surface.context);
      const progressId = window.setInterval(() => updateProgress(progressCard, startedAt, surface.context), 1000);
      progressCard.cancel.addEventListener("click", () => {
        if (activeRequest !== request || request.abortReason) return;
        request.abortReason = "cancelled";
        progressCard.label.textContent = journeyText("正在取消…", "Cancelling…");
        progressCard.hint.textContent = journeyText("正在停止本次查找", "Stopping this request");
        progressCard.cancel.disabled = true;
        controller.abort();
      });
      const timeoutId = window.setTimeout(() => {
        if (activeRequest !== request || request.abortReason) return;
        request.abortReason = "timeout";
        controller.abort();
      }, surface.context === "report" ? RESEARCH_REQUEST_TIMEOUT_MS : CHAT_REQUEST_TIMEOUT_MS);
      let responseMeta = {};
      try {
        const response = await fetch("/api/report-chat", {
          method: "POST",
          cache: "no-store",
          signal: controller.signal,
          headers: optionalAuthHeaders(auth, true),
          body: JSON.stringify({ question, history, context: surface.context, visitor_id: visitorId(), include_news: surface.context === "report", ...(surface.context === "report" ? languageParams() : {}) }),
        });
        const data = await response.json().catch(() => ({}));
        responseMeta = {
          status: String(response.status || ""),
          request_hint: data.request_hint,
          question_hash: responseQuestionHash(data),
          ...usageAnalyticsData(data.usage),
        };
        if (request.abortReason) throw new DOMException("Aborted", "AbortError");
        if (ticket !== revision || (isResearch && owner !== account()) || accessDenied(response, data)) {
          request.progress.card.remove();
          return;
        }
        if (response.status === 429 && surface.context === "report") {
          limitedQuestion = question;
          limitedQuestionHash = responseQuestionHash(data);
          limitedArchiveId = String(data.archive_id || "").trim().slice(0, 160);
          const previousMessages = String(messages.innerHTML || "")
            .replace(/<article class="report-chat-limit-card">[\s\S]*$/u, "");
          messages.innerHTML = `${previousMessages}${limitRequestHtml(auth, data.usage)}`;
          const usageText = usageStatusText(data.usage);
          status.textContent = `${usageText ? `${usageText} ` : ""}${journeyText("如需继续，可提交下方邮件申请。", "Use the form below for follow-up by email.")}`;
          trackInteraction("limit_reached", { context: surface.context, ...responseMeta });
          finishProgress(progressCard, "limit", journeyText("本周期额度已用完", "Research allowance used"));
          progressRemovalId = window.setTimeout(() => {
            if (progressCard === request.progress) {
              progressCard.card.remove();
              progressCard = null;
            }
          }, 1200);
          return;
        }
        if (!response.ok) {
          const detail = journeyText(String(data.detail || "资料 Chat 请求失败，请稍后点击重试。"), "The research request could not be completed.");
          const stage = String(data.stage_code || "").replace(/[^A-Z0-9_-]/g, "").slice(0, 32);
          const hint = String(data.request_hint || "").replace(/[^A-Z0-9-]/gi, "").slice(0, 16);
          const diagnostics = [`HTTP ${response.status}`];
          if (stage) diagnostics.push(stage);
          if (hint) diagnostics.push(`${journeyText("请求", "Request")} ${hint}`);
          throw new Error(`${detail}（${diagnostics.join(" · ")}）`);
        }
        history.push({ role: "user", content: question }, { role: "assistant", content: data.answer || data.executive_summary || "" });
        while (history.length > 6) history.shift();
        // Keep the previous answer visible until every part of the new response is ready.
        const researchHtml = paintResponse(data, surface, messages, recommendations);
        exportPayload = researchHtml ? {
          question,
          question_hash: responseQuestionHash(data),
          response: data,
        } : null;
        const followUps = Array.isArray(data.follow_up_questions) ? data.follow_up_questions : [];
        const statusParts = [usageStatusText(data.usage)];
        if (followUps.length) statusParts.push(journeyText(`还可以继续问：${followUps.join("；")}`, `Follow-up questions: ${followUps.join(" · ")}`));
        status.textContent = statusParts.filter(Boolean).join(" ") || journeyText("研究已生成。", "Your draft is ready.");
        trackInteraction("success", { context: surface.context, ...responseMeta });
        finishProgress(progressCard, "success", surface.context === "report" && researchHtml ? journeyText("研究已生成", "Draft ready") : journeyText("推荐已生成", "Sources ready"));
        progressRemovalId = window.setTimeout(() => {
          if (progressCard === request.progress) {
            progressCard.card.remove();
            progressCard = null;
          }
        }, 1200);
      } catch (error) {
        if (ticket !== revision) {
          request.progress.card.remove();
          return;
        }
        if (request.abortReason === "cancelled") {
          status.textContent = journeyText("已取消本次查找，上一次结果仍保留。", "Research cancelled. Your previous result is still here.");
          trackInteraction("cancel", { context: surface.context, ...responseMeta });
          finishProgress(progressCard, "cancelled", journeyText("已取消", "Cancelled"));
        } else if (request.abortReason === "timeout" || error && error.name === "AbortError") {
          status.textContent = surface.context === "report"
            ? journeyText("研究请求超过 60 秒，已停止等待。上一次结果已保留，可点击重试。", "This request timed out after 60 seconds. Your last result is still here. You can retry.")
            : "资料 Chat 请求超过 20 秒，已停止等待。上一次结果已保留，可点击重试。";
          trackInteraction("timeout", { context: surface.context, ...responseMeta });
          finishProgress(progressCard, "timeout", journeyText("请求超时", "Request timed out"));
        } else {
          status.textContent = journeyText(`${error && error.message || "资料 Chat 暂时不可用。"}；上一次结果已保留，请点击重试。`, `${error?.message || "Research is temporarily unavailable."} Your last result is still here. You can retry.`);
          trackInteraction("error", { context: surface.context, ...responseMeta });
          finishProgress(progressCard, "error", journeyText("查找未完成", "Research incomplete"));
        }
      } finally {
        window.clearTimeout(timeoutId);
        window.clearInterval(progressId);
        form.setAttribute("aria-busy", "false");
        button.classList.remove("is-loading");
        button.textContent = idleButtonText;
        button.disabled = false;
        if (activeRequest === request) activeRequest = null;
        renderAccess();
      }
    });

    function loadPopular(ticket) {
      if (!popular || !popularList) return;
      startNoncriticalRequest(() => {
        if (ticket !== revision || owner !== account() || access !== "member") return;
        fetch("/api/report-chat/popular" + (languageParams().output_language ? `?output_language=${languageParams().output_language}` : ""), {
          method: "GET",
          cache: "no-store",
          headers: optionalAuthHeaders(session()),
        }).then(async (response) => {
          const data = await response.json().catch(() => ({}));
          if (ticket !== revision || owner !== account() || access !== "member" || accessDenied(response, data)) return;
          if (!response.ok) throw new Error("popular_unavailable");
          const rows = popularRows(data);
          if (!rows.length) return;
          popularItems = new Map(rows.map((item) => [String(item.id).trim(), item]));
          popularList.innerHTML = popularListHtml(rows);
          popular.hidden = false;
          rows.forEach((item) => trackInteraction("popular_impression", {
            context: surface.context,
            popular_id: item.id,
            question_hash: responseQuestionHash(item),
            item_count: rows.length,
          }));
        }).catch(() => {
          if (ticket !== revision) return;
          popular.hidden = true;
          trackInteraction("popular_error", { context: surface.context, status: "list_unavailable" });
        });
      });
    }
    if (isResearch) {
      document.addEventListener("portal-auth-change", syncResearchAccount);
      window.addEventListener?.("storage", syncResearchAccount);
      window.addEventListener?.("pageshow", (event) => {
        if (event.persisted) {
          clearResearch();
          void verifyResearchAccess();
        }
      });
      void verifyResearchAccess();
    }
  }

  const boot = () => surfaces.forEach(setup);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot, { once: true });
  else boot();
})();
