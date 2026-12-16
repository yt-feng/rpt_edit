// Served only when the Worker has enabled the feature. Keep the labels,
// controls and their CSS outside the shared app and translated bundles.
const styles = `
.daily-goal-button { white-space: nowrap; }
.account-rewards { display:grid; gap:12px; padding:16px; border:1px solid #b7e4dc; border-radius:16px; background:linear-gradient(145deg,#f0fdfa,#fff 72%); }
.account-rewards-heading { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; }
.account-rewards-heading > div { display:grid; gap:3px; padding:12px; border:1px solid #d6eee9; border-radius:12px; background:rgba(255,255,255,.86); }
.account-rewards-heading span { color:var(--muted); font-size:12px; font-weight:700; }
.account-rewards-heading strong { color:var(--accent-strong); font-size:16px; }
.reward-journey { display:grid; grid-template-columns:repeat(7,minmax(0,1fr)); gap:4px; }
.reward-journey b { display:grid; place-items:center; width:100%; max-width:30px; aspect-ratio:1; justify-self:center; border-radius:50%; border:1px solid var(--line); font-size:12px; }
.reward-journey b.is-complete { background:var(--accent); border-color:var(--accent); color:#fff; }
.reward-journey b.is-next { border:2px solid var(--accent); color:var(--accent-strong); }
.account-rewards .status-line:empty { display:none; }
.reward-success-pop { animation:portal-reward-pop 380ms ease-out; }
@keyframes portal-reward-pop { 45% { transform:scale(1.035); } }
@media (max-width:600px) {
  .account-rewards { padding:10px; }
  .account-rewards-heading { grid-template-columns:1fr; gap:6px; }
  .account-rewards-heading > div { grid-template-columns:1fr auto; align-items:center; padding:8px; }
}
@media (prefers-color-scheme:dark) {
  .account-rewards { border-color:#315d58; background:linear-gradient(145deg,#142926,var(--panel) 72%); }
  .account-rewards-heading > div { border-color:#315d58; background:rgba(24,35,46,.86); }
}`;

const client = String.raw`"use strict";
window.PortalDailyCheckin = function ({ workerUrl, current, open, disable }) {
  const owner = current()?.user.id;
  if (!owner) return () => {};
  const labels = {
    zh: ["每日签到", "连续签到天数", "可用积分", "今日签到", "今日已签到", "正在读取签到状态…", "正在签到…", "签到成功。", "请求超时，请重试。", "暂时无法签到，请重试。", "重试", "秒"],
    "zh-Hant": ["每日簽到", "連續簽到天數", "可用積分", "今日簽到", "今日已簽到", "正在讀取簽到狀態…", "正在簽到…", "簽到成功。", "請求逾時，請重試。", "暫時無法簽到，請重試。", "重試", "秒"],
    en: ["Daily check-in", "Consecutive days", "Available points", "Check in today", "Checked in today", "Loading check-in status…", "Checking in…", "Check-in complete.", "Request timed out. Please try again.", "Check-in unavailable. Please try again.", "Retry", "s"],
    ja: ["毎日チェックイン", "連続日数", "利用可能ポイント", "今日のチェックイン", "本日チェックイン済み", "チェックイン状況を確認中…", "チェックイン中…", "チェックインしました。", "タイムアウトしました。再試行してください。", "チェックインできません。再試行してください。", "再試行", "秒"],
    ko: ["매일 출석 체크", "연속 출석 일수", "사용 가능 포인트", "오늘 출석 체크", "오늘 출석 완료", "출석 상태 확인 중…", "출석 처리 중…", "출석이 완료되었습니다.", "시간이 초과되었습니다. 다시 시도해 주세요.", "출석 체크를 할 수 없습니다. 다시 시도해 주세요.", "다시 시도", "초"],
    ar: ["تسجيل الحضور اليومي", "أيام متتالية", "النقاط المتاحة", "تسجيل حضور اليوم", "تم تسجيل حضور اليوم", "جارٍ التحقق من الحضور…", "جارٍ تسجيل الحضور…", "تم تسجيل الحضور.", "انتهت المهلة. حاول مجدداً.", "تعذّر تسجيل الحضور. حاول مجدداً.", "إعادة المحاولة", "ث"],
  };
  const lang = document.documentElement.lang || "zh";
  const [title, days, available, today, done, reading, saving, success, timeout, failure, retry, unit] =
    labels[lang] || labels[lang.split("-")[0]] || labels.en;
  function element(parent, tag, className, text = "", id = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    if (id) node.id = id;
    if (tag === "button") node.type = "button";
    if (parent) parent.append(node);
    return node;
  }
  const style = element(document.head, "style", "", ${JSON.stringify(styles)});
  const entry = element(document.querySelector(".topbar-actions"), "button", "topbar-link daily-goal-button", title);
  let closed = false, summary = null, panel = null;
  const active = () => !closed && current()?.user.id === owner;

  function mount(host) {
    const root = element(null, "section", "account-rewards", "", "accountRewards");
    root.setAttribute("aria-label", title);
    const heading = element(root, "div", "account-rewards-heading");
    function stat(label, id) {
      const block = element(heading, "div", "");
      element(block, "span", "", label);
      return element(block, "strong", "", "–", id);
    }
    const streak = stat(days, "accountRewardStreak");
    const points = stat(available, "accountRewardPoints");
    const journey = element(root, "div", "reward-journey", "", "accountRewardJourney");
    journey.setAttribute("aria-hidden", "true");
    const button = element(root, "button", "primary", today, "accountRewardCheckin");
    const status = element(root, "div", "status-line", "", "accountRewardStatus");
    status.setAttribute("role", "status");
    host.insertBefore(root, document.getElementById("accountPasswordForm"));

    let state = null, pending = null, timer, interval;
    const visible = () => active() && root.isConnected && !host.hidden;
    function render(data) {
      state = data;
      const count = Math.max(0, Math.floor(Number(data.current_streak) || 0));
      const completed = count && !(count % 7) && data.checked_in_today ? 7 : count % 7;
      streak.textContent = String(count);
      points.textContent = String(Math.max(0, Math.floor(Number(data.points) || 0)));
      journey.replaceChildren();
      for (let i = 0; i < 7; i++) {
        const cls = i < completed ? "is-complete" : i === completed && !data.checked_in_today ? "is-next" : "";
        element(journey, "b", cls, String(count - completed + i + 1));
      }
    }
    function progress() {
      const start = Date.now();
      const box = element(status, "div", "async-action");
      const meta = element(box, "div", "async-action-meta");
      element(meta, "strong", "", saving);
      const elapsed = element(meta, "span", "");
      elapsed.setAttribute("aria-hidden", "true");
      const bar = element(element(box, "div", "async-action-track"), "span", "");
      function tick() {
        const seconds = Math.max(0, (Date.now() - start) / 1000);
        elapsed.textContent = seconds.toFixed(1) + " " + unit;
        bar.style.width = Math.min(92, 16 + Math.floor(seconds / 18 * 76)) + "%";
      }
      tick();
      interval = setInterval(tick, 1000);
    }
    function finish() {
      clearTimeout(timer);
      clearInterval(interval);
      pending = null;
      button.disabled = state?.checked_in_today === true;
      button.textContent = button.disabled ? done : state ? today : retry;
      button.classList.remove("is-loading");
    }
    async function request(write) {
      if (pending || !visible() || state?.checked_in_today) return;
      const controller = pending = new AbortController();
      button.disabled = true;
      status.className = "status-line";
      status.textContent = write ? "" : reading;
      if (write) {
        button.textContent = saving;
        button.classList.add("is-loading");
        progress();
      }
      const headers = { Authorization: "Bearer " + current().token };
      const options = { cache: "no-store", method: write ? "POST" : "GET", signal: controller.signal, headers };
      if (write) { headers["Content-Type"] = "application/json"; options.body = "{}"; }
      try {
        const data = await Promise.race([
          fetch(workerUrl + "/rewards", options).then(response => {
            if (visible() && pending === controller && [401, 403, 410].includes(response.status)) disable();
            if (!response.ok) throw new Error();
            return response.json();
          }),
          new Promise((_, reject) => {
            timer = setTimeout(() => { controller.abort(); reject(new Error()); }, 18000);
          }),
        ]);
        if (!visible() || pending !== controller) return;
        if (typeof data?.checked_in_today !== "boolean") throw new Error();
        render(data);
        status.textContent = write ? success : "";
        if (write) { root.classList.add("reward-success-pop"); status.className = "status-line ok"; }
      } catch (_) {
        if (visible() && pending === controller) {
          status.className = "status-line error";
          status.textContent = controller.signal.aborted ? timeout : failure;
        }
      } finally {
        if (pending === controller) finish();
      }
    }
    button.addEventListener("click", () => request(Boolean(state)));
    request(false);
    return { root, close() { pending?.abort(); finish(); root.remove(); } };
  }

  // Account dialogs are inserted directly under body. Only observe the
  // summary's visibility when switching between membership and account forms.
  const observer = new MutationObserver(sync);
  function sync() {
    if (!active()) return;
    const host = document.getElementById("accountSummary");
    if (summary !== host) {
      observer.disconnect();
      observer.observe(document.body, { childList: true });
      if (host) observer.observe(host, { attributes: true, attributeFilter: ["hidden"] });
      summary = host;
      panel?.close();
      panel = null;
    }
    if (host && !host.hidden) {
      if (!panel) panel = mount(host);
    } else {
      panel?.close();
      panel = null;
    }
  }
  entry.addEventListener("click", () => {
    if (!active()) return;
    open();
    sync();
    panel?.root.scrollIntoView?.({ behavior: "smooth", block: "center" });
  });
  observer.observe(document.body, { childList: true });
  sync();
  return () => {
    closed = true;
    observer.disconnect();
    panel?.close();
    entry.remove();
    style.remove();
  };
};`;

export function dailyCheckinClient(request) {
  return new Response(request.method === "HEAD" ? null : client, {
    headers: {
      "Content-Type": "text/javascript; charset=utf-8",
      "Cache-Control": "private, no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}
