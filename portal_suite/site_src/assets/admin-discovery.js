// Loaded only on an explicit request from the existing history screen.
const format = n => Number.isSafeInteger(n) ? n.toLocaleString("zh-CN") : "—";
const dateRange = r => r.start + " 至 " + r.end;
const number = field => r => format(r?.[field]);
const conversion = r => r?.sessions > 0 ? (100 * r.registration_sessions / r.sessions).toFixed(1) + "%" : "—";
const share = (n, total) => Number.isSafeInteger(n) && Number.isSafeInteger(total) && n >= 2 && total >= n
  ? format(n) + " / " + format(total) + " · " + (100 * n / total).toFixed(2) + "%" : "—";

export function renderDiscoveryReview(target, {review, formal}) {
  const doc = target.ownerDocument;
  const element = (tag, text, style) => {
    const el = doc.createElement(tag);
    if (text) el.textContent = text;
    if (style) el.className = style;
    return el;
  };
  const note = text => element("p", text, "subtle");
  const card = element("div");
  const grid = (items) => {
    const group = element("div", "", "analytics-day-summary-metrics");
    for (const [title, value] of items) {
      const cell = element("div");
      cell.append(element("span", title), element("strong", format(value)));
      group.append(cell);
    }
    return group;
  };
  const table = (title, fields, rows) => {
    const wrap = element("div", "", "account-admin-table-wrap");
    const view = element("table", "", "account-admin-table");
    view.setAttribute("aria-label", title);
    const heading = element("tr"), head = element("thead"), body = element("tbody");
    for (const name of fields) {
      const th = element("th", name);
      th.scope = "col";
      heading.append(th);
    }
    head.append(heading);
    for (const row of rows) {
      const tr = element("tr");
      const key = element("th", row[0]);
      key.scope = "row";
      tr.append(key);
      for (const value of row.slice(1)) tr.append(element("td", value));
      body.append(tr);
    }
    view.append(head, body);
    wrap.append(view);
    return wrap;
  };
  if (review?.periods?.length) {
    const windows = review.periods;
    const later = windows.at(-1);
    const compare = (source, field) => windows.map(w => field(w.sources[source])).join(" → ");
    const columns = [number("sessions"), number("detail_ready"), number("registration_start"),
      number("registration_sessions"), conversion, number("registration_before_download"),
      number("registration_or_membership")];
    const rows = ([id, name]) => [name, ...columns.map(f => compare(id, f))];
    const headers = ["入口", "来访", "详情就绪", "开始注册", "注册成功", "注册率", "先注册再下载", "注册或申请受理"];
    const chat = later.sources.chatgpt;
    card.append(element("h3", "ChatGPT · " + dateRange(later)),
      grid([["来访会话", chat?.sessions], ["详情就绪", chat?.detail_ready],
        ["注册成功", chat?.registration_sessions], ["先注册再下载", chat?.registration_before_download]]));
    const sources = [["chatgpt","ChatGPT"],["bing","Bing"],["google","Google"],["buffer","Buffer"],
      ...[["perplexity","Perplexity"],["claude","Claude"],["gemini","Gemini"],["copilot","Copilot"]]
        .filter(([key]) => windows.some(w => w.sources[key])),
      ["allAI","全部 AI 引荐"],["search","全部自然搜索"]];
    card.append(element("h3","入口表现"), note(windows.map(dateRange).join(" → ")),
      table("入口表现", headers, sources.map(rows)),
      note("按会话计数。ChatGPT 等已含在全部 AI 引荐中，Bing 和 Google 已含在自然搜索中。Buffer 只含带渠道标记的来访。横线表示没有可单列的记录，不能当成零。"));
    card.append(table("ChatGPT 占比", ["期间", "ChatGPT / 全部 AI 引荐", "ChatGPT 标签 / 全部 AI 标签"],
      windows.map(w => [dateRange(w), share(w.sources.chatgpt?.sessions, w.sources.allAI?.sessions),
        share(w.tagged?.chatgpt, w.tagged?.total)])),
      note("按会话计。标签占比只看带 AI 标签的链接，通用标签和来源有冲突的链接只进分母。来源域名和标签一致时只计一次。"));
    const details = element("details");
    details.append(element("summary", "展开 ChatGPT 来源证据与落地页"),
      note("来源证据和页面类型分别统计，不能相加。标签可能随链接一起转发。表中申请为会员申请受理。"),
      table("来源证据与落地页", headers, [
        ["chatgptBoth","来源域名和标签一致"],["chatgptHost","只有来源域名"],
        ["chatgptTag","只有链接标签"],["chatgptSelf","标签和本站来源"],
        ["chatgptReport","研报原页"],["chatgptArticle","解读文章"],["chatgptHome","首页"],
        ["chatgptLibrary","简体专题"],["chatgptTraditional","繁体页面"]].map(rows)));
    if (windows.some(w => w.navigation)) {
      const phases = [["first", "会话首次进入"], ["return", "同次会话再次进入"]];
      details.append(element("h3", "ChatGPT · 进入之后的行为"),
        table("进入之后的行为", ["期间", "进入时点", "会话", "随后详情就绪", "随后注册", "随后下载"],
          windows.flatMap(w => phases.map(([id, name]) => [dateRange(w), name,
            ...["sessions", "later_detail_ready", "later_registration", "later_download"]
              .map(k => number(k)(w.navigation?.[id]))]))),
        note("只看有新标记的进入记录。每个时点分别按会话去重，只统计之后发生的动作。两行可以重合，再次进入不会覆盖最初来源。"));
    }
    card.append(details);
    const percent = (n, total) => total > 0 ? (100 * n / total).toFixed(1) + "%" : "—";
    if (windows.some(w => w.editions)) {
      const checks = element("details");
      const segments = [["all","全部原页"],["outside_peak","去掉同一篇高峰研报"],["matched","两期都有人看的研报"],
        ["first","首次来访"],["returning","再次来访"],["mobile","手机"],["desktop","电脑"]];
      const body = segments.filter(([key]) => windows.some(w => w.editions?.[key])).map(([key,label]) => {
        const column = fn => windows.map(w => w.editions?.[key] ? fn(w.editions[key]) : "—").join(" → ");
        return [label, ...[number("sessions"), number("requested_same_record"), number("ready_same_record"),
          r => percent(r.ready_same_record, r.sessions), number("ready_then_registration"),
          r => percent(r.ready_then_registration, r.ready_same_record), number("inline_click"), number("no_observed_next")].map(column)];
      });
      checks.append(element("summary","ChatGPT 从原页到同一份研报"),
        note(windows.map(dateRange).join(" → ")),
        table("同份研报路径",["原页来访","会话","开始加载","详情就绪","到达率","就绪后注册","到达后注册率","点会员申请","未记录后续动作"], body),
        note("只看简体研报原页与编号一致的详情。高峰研报按整个区间选取。首次与再次来访按浏览器记录区分，各行可能重合。未记录后续动作的读者也可能已找到所需信息。"));
      card.append(checks);
    }
    if (review.trials?.length) {
      const tests = element("details");
      tests.append(element("summary", "首次访问研报的入口对照"),
        note(windows[0].start + " 至 " + later.end + "。只看从自然搜索或 AI 直接进入原页的首次访客，按浏览器首次分组。ChatGPT 属于合计的一部分。"),
        table("首次访问入口",["来源","版本","访客","顶部详情可见","原按钮可见","点击详情","同份详情就绪","到达率","就绪后注册","注册","新申请","注册或新申请"],
          review.trials.map(r => [r.scope === "chatgpt" ? "ChatGPT" : "搜索与 AI",r.arm === "choice" ? "详情前置" : "原版",
            format(r.sessions),r.arm === "choice" ? format(r.choice_visible) : "—",format(r.original_visible),format(r.detail_click),
            format(r.ready_same_record),percent(r.ready_same_record,r.sessions),format(r.ready_then_registration),
            format(r.registered),format(r.new_application),format(r.registered_or_applied)])),
        note("约四分之三展示前置入口。可见指按钮至少一半进入视口。只看分组后同次来访，申请排除重复回执，末列去重。少量来访不宜判断效果，未列的组不能当成零。"));
      card.append(tests);
    }
    if (review.weeks?.length) {
      card.append(element("h3","ChatGPT · 新研报首周"),
        table("新研报首周", ["入库日期","完成观察的研报","有来访的研报","来访","同份详情就绪","就绪后注册"],
          review.weeks.map(w => [dateRange(w), ...[w.eligible,w.reached,w.sessions,w.ready,w.converted].map(format)])),
        note("从入库当天算 7 个自然日，按同一份原页核对详情与注册的先后顺序。入库日期可能早于公开时间。"));
    }
  } else {
    card.append(note("暂时没有可读取的来源汇总。"));
  }
  if (formal) {
    card.append(element("h3", "正式会员 · 截至 " + formal.through + " 的 28 天"),
      grid([["全站新账号", formal.registrations], ["首次正式开通", formal.grants],
        ["注册时来自 ChatGPT 的开通", formal.chatgpt], ["其中有对应外部域名", formal.external]]),
      note("按首次开通日统计，含更早注册的用户。正式开通按后台权限记录确认，不能据此推算付款。"));
  } else {
    card.append(note("暂时没有可读取的正式会员汇总。"));
  }
  target.replaceChildren(card);
}
