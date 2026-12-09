// Account-specific report data stays in memory and is fetched only from the current site.
export function createMemberReports({ loadAuthSession, readerHeaders, fetchRewardRequest, AUTH_SESSION_KEY, PUBLIC_BRAND, HOT_REPORT_FIRST_PAGE_CACHE_KEY, HOT_REPORT_FIRST_PAGE_CACHE_VERSION, HOT_REPORT_FIRST_PAGE_CACHE_MAX_ITEMS, HOT_REPORT_FIRST_PAGE_CACHE_TTL_MS, HOT_REPORT_SOURCE, isMemberReport, publicBrandText }) {
  async function readMemberReports(base, id = "", textQuery = "") {
    const headers = readerHeaders(base);
    if (!headers.Authorization) return { status: 401 };
    const owner = loadAuthSession()?.user.id;
    try {
      const response = await fetchRewardRequest(
        base + "/member/reports" + (id ? "?id=" + encodeURIComponent(id) : textQuery ? "?scope=text&q=" + encodeURIComponent(textQuery) : ""),
        { headers, cache: "no-store", redirect: "error" }, "暂时无法核验会员权限。", 12000,
      );
      if (owner !== loadAuthSession()?.user.id) return { status: 401 };
      if (!response.ok) return { status: response.status };
      const data = await response.json();
      if (owner !== loadAuthSession()?.user.id) return { status: 401 };
      if (id) return data.item && String(data.item.id) === id
        ? { status: 200, item: { ...data.item, member_only: true } } : { status: 404 };
      return { status: 200, items: (Array.isArray(data.items) ? data.items : []).map((row) => ({ ...row, member_only: true })) };
    } catch (_error) { return { status: 503 }; }
  }

  function memberReportGate(status) {
    const lang = String(window.PortalLocale?.contentLocale || document.documentElement.lang || "zh").split("-")[0];
    const t = ({
      en: ["Report not found.", "Access could not be verified. Please try again.", "An active subscription is required.", "Member sign in", "Request membership"],
      ko: ["보고서를 찾을 수 없습니다.", "이용 권한을 확인하지 못했습니다. 다시 시도해 주세요.", "구독 중인 회원만 이 보고서를 볼 수 있습니다.", "회원 로그인", "회원 신청"],
      ja: ["レポートが見つかりません。", "閲覧権限を確認できませんでした。もう一度お試しください。", "このレポートの閲覧には有効な購読契約が必要です。", "会員ログイン", "購読を申し込む"],
      ar: ["لم نعثر على التقرير.", "تعذر التحقق من صلاحية الوصول. يرجى إعادة المحاولة.", "يتطلب عرض هذا التقرير اشتراكًا ساريًا.", "تسجيل الدخول", "طلب الاشتراك"],
    })[lang] || ["未找到报告。", "暂时无法核验报告权限，请稍后刷新重试。", "仅有效订阅会员可查看此报告。", "会员登录", "申请会员"];
    if (status === 404) return '<div class="empty-state">' + t[0] + '</div>';
    if (status !== 401 && status !== 403) return '<div class="error-state">' + t[1] + '</div>';
    const action = status === 401 ? '<button class="secondary-button" type="button" data-auth-open="login">' + t[3]
      : '<button class="secondary-button" type="button" data-membership-request-open="membership">' + t[4];
    return '<div class="empty-state">' + t[2] + " " + action + '</button></div>';
  }

  function normalizeHotReportFirstPageCache(payload, now = Date.now()) {
    if (!payload || typeof payload !== "object" || Array.isArray(payload)) return null;
    if (Number(payload.version) !== HOT_REPORT_FIRST_PAGE_CACHE_VERSION) return null;
    const savedAt = Number(payload.saved_at || 0);
    const age = now - savedAt;
    if (!Number.isFinite(savedAt) || savedAt <= 0 || age < -5 * 60 * 1000 || age > HOT_REPORT_FIRST_PAGE_CACHE_TTL_MS) {
      return null;
    }
    const rawPage = payload.page;
    if (!rawPage || typeof rawPage !== "object" || Array.isArray(rawPage) || !Array.isArray(rawPage.items)) return null;
    if (rawPage.items.length > HOT_REPORT_FIRST_PAGE_CACHE_MAX_ITEMS) return null;
    const seen = new Set();
    const items = [];
    for (const rawItem of rawPage.items) {
      const id = String(rawItem && rawItem.id || "").trim().toLowerCase();
      if (!/^hot:[a-f0-9]{16}$/.test(id) || seen.has(id)) return null;
      if (isMemberReport(rawItem)) return null;
      seen.add(id);
      const size = Number(rawItem.size_bytes || 0);
      const sortOrder = Number(rawItem.sort_order || 0);
      const requiredMonths = Number(rawItem.required_months || 0);
      items.push({
        id,
        source: HOT_REPORT_SOURCE,
        title: publicBrandText(String(rawItem.title || "").trim().slice(0, 320), "近期热门报告"),
        title_cn: publicBrandText(String(rawItem.title_cn || "").trim().slice(0, 320)),
        institution: publicBrandText(String(rawItem.institution || "").trim().slice(0, 160)),
        date: String(rawItem.date || "").trim().slice(0, 10),
        description: publicBrandText(String(rawItem.description || "").trim().slice(0, 1600)),
        filename: publicBrandText(String(rawItem.filename || "").trim().slice(0, 320), "report.pdf", PUBLIC_BRAND),
        size_bytes: Number.isFinite(size) && size > 0 ? Math.floor(size) : 0,
        sort_order: Number.isSafeInteger(sortOrder) ? sortOrder : 0,
        created_at: String(rawItem.created_at || "").trim().slice(0, 64),
        updated_at: String(rawItem.updated_at || "").trim().slice(0, 64),
        hot_report_generation: String(rawItem.hot_report_generation || "").trim().slice(0, 32),
        required_plan: publicBrandText(String(rawItem.required_plan || "").trim().slice(0, 64)),
        required_months: Number.isFinite(requiredMonths) && requiredMonths > 0 ? Math.floor(requiredMonths) : 0,
      });
    }
    const rawTotal = rawPage.total;
    const total = rawTotal === null || rawTotal === undefined
      ? null
      : Number(rawTotal);
    if (total !== null && (!Number.isSafeInteger(total) || total < items.length)) return null;
    const nextCursor = String(rawPage.nextCursor || "").trim();
    const hasMore = rawPage.hasMore === true;
    if (nextCursor.length > 2048 || hasMore !== Boolean(nextCursor)) return null;
    return {
      items,
      nextCursor,
      hasMore,
      total,
      cachedAt: savedAt,
    };
  }

  function readHotReportFirstPageCache(storage, now = Date.now()) {
    if (!storage || typeof storage.getItem !== "function") return null;
    try {
      const parsed = JSON.parse(storage.getItem(HOT_REPORT_FIRST_PAGE_CACHE_KEY) || "null");
      const normalized = normalizeHotReportFirstPageCache(parsed, now);
      if (!normalized && typeof storage.removeItem === "function") storage.removeItem(HOT_REPORT_FIRST_PAGE_CACHE_KEY);
      return normalized;
    } catch (_error) {
      try {
        if (typeof storage.removeItem === "function") storage.removeItem(HOT_REPORT_FIRST_PAGE_CACHE_KEY);
      } catch (_removeError) {
        // Ignore unavailable browser storage.
      }
      return null;
    }
  }

  function writeHotReportFirstPageCache(page, storage, now = Date.now()) {
    if (!storage || typeof storage.setItem !== "function") return false;
    const normalized = normalizeHotReportFirstPageCache({
      version: HOT_REPORT_FIRST_PAGE_CACHE_VERSION,
      saved_at: now,
      page,
    }, now);
    if (!normalized) return false;
    try {
      storage.setItem(HOT_REPORT_FIRST_PAGE_CACHE_KEY, JSON.stringify({
        version: HOT_REPORT_FIRST_PAGE_CACHE_VERSION,
        saved_at: normalized.cachedAt,
        page: {
          items: normalized.items,
          nextCursor: normalized.nextCursor,
          hasMore: normalized.hasMore,
          total: normalized.total,
        },
      }));
      return true;
    } catch (_error) {
      return false;
    }
  }

  function watchReportAccount() {
    const initialOwner = loadAuthSession()?.user.id || "";
    const refresh = (event) => {
      if (event.type === "storage" && event.key !== null && event.key !== AUTH_SESSION_KEY) return;
      if (!event.persisted && initialOwner === (loadAuthSession()?.user.id || "")) return;
      document.querySelector("main")?.replaceChildren();
      document.title = PUBLIC_BRAND;
      window.location.reload();
    };
    window.addEventListener("storage", refresh);
    window.addEventListener("pageshow", refresh);
    document.addEventListener("portal-auth-change", refresh);
  }

  function textSearch(base, update) {
    let memberTextQuery = "";
    return (rawQuery, scope) => {
      const query = ["fulltext", "all"].includes(scope) ? rawQuery.slice(0, 200) : "";
      if (memberTextQuery === query) return;
      memberTextQuery = query;
      update(new Set(), false);
      if (!query) return;
      void readMemberReports(base, "", query).then((result) => {
        if (memberTextQuery !== query || !Array.isArray(result.items)) return;
        update(new Set(result.items.map((item) => item.id)), true);
      });
    };
  }
  watchReportAccount();
  return { readMemberReports, memberReportGate, textSearch, readHotReportFirstPageCache, writeHotReportFirstPageCache };
}
