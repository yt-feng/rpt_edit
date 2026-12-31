// Delivered with the report byline so previously indexed report URLs also get the form.
const copy = {
  zh: ["申请加入会员", "填写常用联系方式，我们会联系你说明报告访问权限。", "常用邮箱", "首选联系方式", "请选择", "账号或手机号", "备注（选填）", "提交会员申请", "申请已收到，我们会通过你留下的联系方式回复。", "提交未完成，请稍后重试。"],
  "zh-Hant": ["申請加入會員", "請留下常用聯絡方式，我們會聯絡你說明報告查閱權限。", "常用電郵", "首選聯絡方式", "請選擇", "帳號或手機號碼", "備註（選填）", "提交會員申請", "已收到申請，我們會透過你提供的聯絡方式回覆。", "未能提交，請稍後再試。"],
  en: ["Apply for membership", "Leave your contact details and we’ll get in touch about report access.", "Email", "Preferred contact method", "Select a method", "Username or phone number", "Note (optional)", "Submit application", "We received your application and will contact you using the details you provided.", "Couldn’t submit your application. Please try again."],
  bg: ["Кандидатствайте за членство", "Оставете данни за контакт, за да ви разкажем как да получите достъп до докладите.", "Имейл", "Предпочитан начин за връзка", "Изберете начин за връзка", "Потребителско име или телефон", "Бележка (по желание)", "Изпратете заявката", "Получихме заявката ви. Ще се свържем с вас на посочените координати.", "Заявката не беше изпратена. Моля, опитайте отново."],
  es: ["Solicitar membresía", "Déjanos tus datos y te contactaremos para explicarte cómo acceder a los informes.", "Correo electrónico", "Método de contacto", "Selecciona un método", "Usuario o teléfono", "Nota (opcional)", "Enviar solicitud", "Hemos recibido tu solicitud. Te contactaremos con los datos que nos diste.", "No se pudo enviar la solicitud. Inténtalo de nuevo."],
  fr: ["Demander une adhésion", "Laissez vos coordonnées pour être recontacté au sujet de l’accès aux rapports.", "Adresse e-mail", "Mode de contact préféré", "Choisir un moyen de contact", "Identifiant ou téléphone", "Note (facultatif)", "Envoyer la demande", "Votre demande a été reçue. Nous vous recontacterons aux coordonnées indiquées.", "Échec de l’envoi. Veuillez réessayer."],
  ja: ["会員登録を申し込む", "ご連絡先を入力してください。レポートの閲覧について担当者からご案内します。", "メールアドレス", "希望する連絡方法", "選択してください", "アカウント名または電話番号", "備考（任意）", "申し込む", "お申し込みを受け付けました。ご指定の方法でご連絡します。", "送信できませんでした。時間をおいてお試しください。"],
  ko: ["회원 가입 신청", "연락처를 남겨 주시면 보고서 이용 방법을 안내해 드립니다.", "이메일", "연락 방법", "선택해 주세요", "계정 또는 전화번호", "메모 (선택)", "신청서 제출", "신청서를 접수했습니다. 남겨 주신 연락처로 안내해 드립니다.", "제출하지 못했습니다. 다시 시도해 주세요."],
  ar: ["طلب عضوية", "اترك بيانات التواصل لنتواصل معك بشأن الوصول إلى التقارير.", "البريد الإلكتروني", "طريقة التواصل المفضلة", "اختر طريقة", "اسم المستخدم أو رقم الهاتف", "ملاحظة (اختيارية)", "إرسال الطلب", "تلقّينا طلبك وسنتواصل معك عبر بيانات الاتصال التي أدخلتها.", "تعذّر إرسال الطلب. يرجى المحاولة مجددًا."],
};

export const reportLandingMembership = String.raw`(() => {
  const match = /^\/(?:[a-z]{2,3}(?:-[A-Za-z]{2,4})?\/)?reports\/([a-f0-9]{16,64})\.html$/.exec(location.pathname);
  if (!match || window.PortalReportLandingMembership) return;
  const heading = document.querySelector("main article h1");
  if (!heading) return;
  window.PortalReportLandingMembership = true;
  const id = match[1];
  const title = heading.textContent.trim().slice(0, 360);
  const languages = ${JSON.stringify(copy)};
  let lang = document.documentElement.lang || window.navigator?.language || "en";
  if (location.pathname.startsWith("/reports/") && document.referrer) {
    try {
      const from = new URL(document.referrer);
      const locale = from.pathname.split("/")[1];
      if (from.origin === location.origin && Object.hasOwn(languages, locale)) lang = locale;
    } catch (_) { /* Keep the report's language. */ }
  }
  const language = /^zh-(?:Hant|TW|HK)|^yue/i.test(lang) ? "zh-Hant" : lang.split("-")[0];
  const strings = languages[language] || languages.en;
  const [label, intro, emailLabel, channelLabel, choose, handleLabel, noteLabel, submitLabel, success, error] = strings;
  const sessionKey = "portal_auth_session";
  let section, impression, generation = 0;
  function session() {
    try { return JSON.parse(localStorage.getItem(sessionKey) || "null"); }
    catch (_) { return { unknown: true }; }
  }
  function nextSequence() {
    try {
      const key = "portal_report_membership_sequence";
      const previous = Number(sessionStorage.getItem(key) || "0");
      if (!Number.isInteger(previous) || previous < 0 || previous >= 1000000) return {};
      sessionStorage.setItem(key, String(previous + 1));
      return { journey_sequence: previous + 1 };
    } catch (_) { return {}; }
  }
  function track(action, status, extra) {
    try {
      window.PortalSuiteAnalytics?.track("membership_request", Object.assign({
        measurement_version: "membership-v1", request_kind: "membership", placement: "report_landing",
        report_id: id, action, status,
      }, nextSequence(), extra));
    } catch (_) { /* The form works independently of analytics. */ }
  }
  function element(tag, text) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    return node;
  }
  function addField(parent, tag, name, labelText, attrs) {
    const labelNode = element("label", labelText);
    const input = element(tag);
    input.name = name;
    Object.assign(input, attrs);
    labelNode.append(input);
    parent.append(labelNode);
    return input;
  }
  let releaseDetailClick;
  function firstArrival(analytics, summary) {
    if (generation !== 1 || !summary || document.body?.dataset?.reportId !== id
        || document.body.dataset.page !== "seo-report" || !/^[a-f0-9]{24}$/.test(id)
        || location.hash || localStorage.getItem(sessionKey) !== null) return false;
    const params = new URL(location.href).searchParams;
    if (params.has("request") || params.has("member") || (document.referrer && new URL(document.referrer).origin === location.origin)) return false;
    const visit = analytics.currentSession?.();
    return visit?.is_returning === false && visit.landing_path === location.pathname
      && Boolean(visit.first_seen_at) && visit.first_seen_at === localStorage.getItem("portal_analytics_first_seen");
  }
  // Use only facts already confirmed by both the published summary and the native detail link.
  function editionText(params, summary) {
    const parts = [];
    const name = (params.get("bank_name") || "").trim();
    if (name && name.length <= 20 && summary.includes(name)) parts.push(name);
    const pages = params.get("page_count");
    if (/^[1-9]\d{0,4}$/.test(pages) && new RegExp("(?:^|[^0-9])" + pages + "\\s*页").test(summary)) parts.push(pages + " 页");
    const date = (params.get("date_folder") || "").replace(/^(\d{2})(\d{2})(\d{2})$/, "20$1-$2-$3");
    if (/^20\d\d-\d\d-\d\d$/.test(date) && summary.includes("收录日期为" + date)) parts.push(date + " 收录");
    return parts.join(" · ");
  }
  function firstChoice(link, url, visitor, summary, trigger, signal) {
    // One in four retains the old order. Neither assignment changes the native destination.
    const offer = parseInt(visitor.slice(-1), 16) < 12;
    let option, observer;
    if (offer) {
      const actions = element("div");
      Object.assign(actions.style, { display: "flex", flexWrap: "wrap", gap: "8px", alignItems: "center" });
      option = element("a", "查看研报详情与下载方式");
      option.href = url.href;
      option.className = "primary-link";
      Object.assign(option.style, { flex: "2 1 auto", textAlign: "center", padding: "0 10px", outlineOffset: "3px" });
      option.addEventListener("click", () => signal("choice_click"));
      const note = element("p", "详情无需登录，下载需相应权限。");
      Object.assign(note.style, { fontSize: "0.9em", textWrap: "balance" });
      const edition = editionText(url.searchParams, summary.textContent);
      const facts = edition ? [element("strong", edition)] : [];
      if (facts.length) Object.assign(facts[0].style, { fontSize: "0.9em", textWrap: "balance" });
      actions.append(option, trigger);
      trigger.className = "";
      Object.assign(trigger.style, { display: "inline-flex", alignItems: "center", justifyContent: "center",
        flex: "1 1 auto", minHeight: "44px", padding: "0 10px", border: "1px solid var(--line)",
        borderRadius: "8px", color: "inherit", fontWeight: "600", textDecoration: "none" });
      Object.assign(section.style, { gap: "8px", marginTop: "0", minWidth: "0", overflowWrap: "anywhere" });
      section.replaceChildren(...facts, actions, note);
      summary.before(section);
    }
    const clicked = () => signal("original_click");
    link.addEventListener("click", clicked);
    releaseDetailClick = () => { link.removeEventListener("click", clicked); observer?.disconnect(); };
    signal(offer ? "choice_render" : "current_render");
    if ("IntersectionObserver" in window) {
      const seen = new Set();
      observer = new IntersectionObserver(entries => {
        for (const entry of entries) {
          if (!entry.isIntersecting || entry.intersectionRatio < 0.5 || seen.has(entry.target)) continue;
          seen.add(entry.target);
          signal(entry.target === link ? "original_visible" : "choice_visible");
          observer.unobserve(entry.target);
        }
      }, { threshold: 0.5 });
      observer.observe(link);
      if (option) observer.observe(option);
    }
  }
  function detailOption(description, summary, trigger) {
    if (language !== "zh" || location.pathname !== "/reports/" + id + ".html") return;
    const prior = document.querySelector('main article a.primary-link[data-detail-entry="1"]');
    const link = prior || document.querySelector("main article p > a.primary-link[href]");
    if (!link || !link.href) return;
    const url = new URL(link.href, location.href);
    if (url.origin !== location.origin || url.username || url.password || url.pathname !== "/report.html"
        || url.searchParams.getAll("id").length !== 1 || url.searchParams.get("id") !== id
        || url.hash || url.searchParams.has("request") || url.searchParams.has("member")
        || url.searchParams.getAll("available").length !== 1 || url.searchParams.get("available") !== "1"
        || url.searchParams.getAll("pdf_archived").some(value => value !== "0")) return;
    const analytics = window.PortalSuiteAnalytics;
    const visitor = analytics?.visitorId?.();
    // Use the existing pseudonymous assignment. No new storage or URL tags.
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(visitor)
        || localStorage.getItem("portal_visitor_id") !== visitor
        || typeof analytics.track !== "function" || session() !== null) return;
    const initial = firstArrival(analytics, summary);
    if (!initial && !prior) return;
    const atMount = generation;
    const signal = action => {
      if (atMount !== generation || session() !== null) return;
      try {
        analytics.track("journey_interaction", { measurement_version: "journey-v1", placement: initial ? "report_choice" : "report_entry",
          action, status: "guest", page: "seo-report" });
      } catch (_) { /* Native navigation always remains available. */ }
    };
    if (initial) return firstChoice(link, url, visitor, summary, trigger, signal);
    const shortcut = parseInt(visitor.slice(-1), 16) < 8;
    const clicked = () => signal("standard_click");
    link.addEventListener("click", clicked);
    releaseDetailClick = () => link.removeEventListener("click", clicked);
    if (shortcut) {
      const option = element("a", "先看报告详情");
      option.href = url.href;
      option.style.marginInlineStart = "0.6em";
      option.style.whiteSpace = "nowrap";
      option.style.textDecoration = "underline";
      option.addEventListener("click", () => signal("shortcut_click"));
      description.append(option);
    }
    signal(shortcut ? "shortcut_render" : "standard_render");
  }
  function mount(account) {
    section = element("section");
    section.className = "membership-request-card";
    section.style.backgroundColor = "var(--bg)";
    section.style.borderColor = "var(--line)";
    section.lang = languages[language] ? language : "en";
    section.dir = section.lang === "ar" ? "rtl" : "ltr";
    const trigger = element("a", label);
    trigger.className = "primary-link";
    const core = /^\/(ko|ja|ar)\/reports\//.exec(location.pathname);
    trigger.href = (core ? "/" + core[1] : "") + "/report.html?id=" + id + "&request=membership";
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", "reportLandingMembership");
    const description = element("p", intro);
    section.append(description, trigger);
    // Keep the report title, byline and summary together before the first section.
    const header = heading.closest("header");
    const summary = heading.parentElement.querySelector("p.subtle:not(.report-contributor)");
    (header || summary || heading.nextElementSibling || heading).after(section);
    if (account === null) {
      try { detailOption(description, summary, trigger); } catch (_) { /* An optional link cannot disrupt the application. */ }
    }
    const actor = account?.token ? "signed_in" : "guest";
    let seen = false;
    function recordVisible() {
      if (seen || !trigger.isConnected) return;
      seen = true;
      track("cta_impression", actor);
      impression?.disconnect();
    }
    if ("IntersectionObserver" in window) {
      impression = new IntersectionObserver(entries => {
        if (entries.some(entry => entry.isIntersecting)) recordVisible();
      });
      impression.observe(trigger);
    }
    let panel, email, finished = false, formImpression = false;
    trigger.addEventListener("click", event => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      if (!panel || panel.hidden) {
        recordVisible();
        track("cta_click", actor);
      }
      if (!panel) {
        const content = element("div");
        content.id = "reportLandingMembership";
        if (!description.isConnected) content.append(description);
        const form = element("form");
        const fields = element("div");
        fields.className = "membership-request-grid";
        email = addField(fields, "input", "requester_email", emailLabel, { type: "email", required: !account?.token, autocomplete: "email", maxLength: 254, readOnly: Boolean(account?.token), value: account?.user?.email || "" });
        const channel = addField(fields, "select", "contact_channel", channelLabel, { required: true });
        for (const [value, text] of [["", choose], ["wechat", "WeChat"], ["whatsapp", "WhatsApp"], ["telegram", "Telegram"]]) {
          const option = element("option", text);
          option.value = value;
          channel.append(option);
        }
        const handle = addField(fields, "input", "contact_value", handleLabel, { required: true, maxLength: 160, autocomplete: "off" });
        form.append(fields);
        const note = addField(form, "textarea", "note", noteLabel, { rows: 2, maxLength: 600 });
        const trap = element("input");
        trap.type = "text"; trap.name = "website"; trap.tabIndex = -1; trap.autocomplete = "off";
        trap.className = "membership-request-trap"; trap.setAttribute("aria-hidden", "true");
        // The generic field rule on older pages gives even clipped inputs the viewport width.
        Object.assign(trap.style, { width: "1px", minWidth: "0", minHeight: "0", padding: "0", border: "0" });
        const submit = element("button", submitLabel);
        submit.type = "submit"; submit.className = "primary";
        const status = element("p");
        status.setAttribute("role", "status");
        form.append(trap, submit, status);
        form.addEventListener("input", () => track("form_start", actor), { once: true });
        form.addEventListener("invalid", e => track("form_error", "error", {
          error: e.target === email ? "validation_email" : "validation_contact",
        }), true);
        form.addEventListener("submit", async e => {
          e.preventDefault();
          if (submit.disabled || finished) return;
          const current = session();
          if (current?.unknown || current?.token !== account?.token) { refresh(); return; }
          track("form_submit", "pending");
          submit.disabled = true;
          status.textContent = "";
          let received = false;
          try {
            const headers = { "Content-Type": "application/json" };
            if (account?.token) headers.Authorization = "Bearer " + account.token;
            const response = await fetch("/api/membership/request", {
              method: "POST", cache: "no-store", headers, credentials: "same-origin",
              body: JSON.stringify({ request_kind: "membership", requester_email: email.value.trim(),
                contact_channel: channel.value, contact_value: handle.value.trim(), note: note.value.trim(),
                report_id: id, report_title: title, page_path: location.pathname, honeypot: trap.value }),
            });
            received = true;
            const data = await response.json();
            if (!response.ok || !data.ok) throw new Error("submit");
            finished = true;
            [email, channel, handle, note, submit].forEach(input => { input.disabled = true; });
            status.textContent = success;
            track(data.deduplicated ? "deduplicated" : "submitted", "success");
          } catch (_) {
            submit.disabled = false;
            status.textContent = error;
            track("form_error", "error", { error: received ? "server" : "network" });
          }
        });
        content.append(form);
        section.append(content);
        panel = content;
      } else {
        panel.hidden = !panel.hidden;
      }
      event.preventDefault();
      trigger.setAttribute("aria-expanded", String(!panel.hidden));
      if (!panel.hidden) {
        if (!formImpression) { track("form_impression", actor); formImpression = true; }
        track("form_open", actor);
        if (!finished) email.focus();
      }
    });
  }
  async function refresh() {
    const check = ++generation;
    releaseDetailClick?.();
    releaseDetailClick = undefined;
    impression?.disconnect();
    section?.remove();
    const account = session();
    if (account?.unknown) return;
    if (account?.token) {
      try {
        const response = await fetch("/api/entitlement", { cache: "no-store", headers: { Authorization: "Bearer " + account.token } });
        if (!response.ok) return;
        const data = await response.json();
        if (!account.user?.id || data.user?.id !== account.user.id || data.effective_access?.active !== false
          || data.effective_access?.source === "error" || data.effective_access_kind === "error") return;
      } catch (_) { return; }
    }
    if (check === generation && session()?.token === account?.token) mount(account);
  }
  window.addEventListener("storage", event => { if (!event.key || event.key === sessionKey) refresh(); });
  document.addEventListener("portal-auth-change", refresh);
  refresh();
})();`;
