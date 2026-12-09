// Compatibility for cached application bundles. Withdrawn reports cannot be requested.
export function createMemberReports() {
  const language = String(globalThis.document?.documentElement?.lang || "zh").split("-")[0];
  const message = { en: "Report unavailable.", ko: "이 보고서는 제공되지 않습니다.", ja: "このレポートはご利用いただけません。", ar: "هذا التقرير غير متاح." }[language] || "该报告不可用。";
  const missing = '<div class="empty-state">' + message + '</div>';
  return {
    readMemberReports: async () => ({ status: 404, items: [] }),
    memberReportGate: () => missing,
    textSearch: () => () => {},
    readHotReportFirstPageCache: () => null,
    writeHotReportFirstPageCache: () => false,
  };
}
