// Loaded only after the root homepage selects the research view.
let chatReady;

// Only the English guest landing uses these labels. Keep the established form,
// validation, account values, entry points and submission handlers intact.
const guestAccountLabels = new Map([
  ["免费创建账号", "Create a free account"],
  ["登录 KC桌面", "Sign in"],
  ["我的研究账号", "My research account"],
  ["使用账号管理研究和订阅。", "Manage your research and subscriptions with your account."],
  ["用户名", "Username"], ["例如 yourname_01", "e.g. yourname_01"],
  ["3–32 位，以英文字母或数字开头，可包含点、短横线和下划线；不支持中文或空格。", "Use 3–32 characters. Start with a letter or number. Periods, hyphens and underscores are allowed."],
  ["请使用 3–32 位英文字母、数字、点、短横线或下划线，以字母或数字开头。例如 reader_01；中文名可换成拼音。", "Start with a letter or number and use 3–32 letters, numbers, periods, hyphens or underscores, e.g. reader_01."],
  ["用户名需为 3–32 位，以英文字母或数字开头，仅支持英文字母、数字、点、短横线和下划线。", "Use a username of 3–32 characters, starting with a letter or number."],
  ["常用邮箱（必填）", "Email (required)"], ["常用邮箱", "Email"],
  ["密码", "Password"], ["至少 4 位", "At least 4 characters"],
  ["忘记密码？", "Forgot password?"], ["验证码", "Verification challenge"],
  ["换一张", "New challenge"], ["输入结果", "Enter the answer"],
  ["登录", "Sign in"], ["注册并登录", "Create account and sign in"],
  ["已有账号，去登录", "Already registered? Sign in"],
  ["注册新账号", "Create an account"],
  ["登录后可查看账号权益。AI 研究仅向拥有有效全站报告权限的会员开放。", "Sign in to see your account benefits. AI Research is available only to members with active sitewide report access."],
  ["免费注册后可参与报告讨论。AI 研究仅向拥有有效全站报告权限的会员开放。", "Create a free account to join report discussions. AI Research is available only to members with active sitewide report access."],
  ["正在登录…", "Signing in…"], ["正在注册…", "Creating your account…"],
  ["注册成功。你可以在账号中申请加入会员。", "Your account is ready. You can apply for membership from your account."],
  ["注册必须填写有效的常用邮箱。", "Enter a valid email address to register."],
  ["验证码暂时无法加载，请重试。", "The verification challenge could not load. Please try again."],
  ["验证码错误或已过期。", "The verification answer is incorrect or expired."],
  ["用户名或邮箱已被注册。", "This username or email is already registered."],
  ["账号请求失败。", "The account request failed. Please try again."],
  ["申请加入会员", "Apply for membership"], ["提交会员申请", "Submit application"],
  ["留下常用联系方式，KC桌面收到后会与你联系。", "Leave your contact details and our team will follow up."],
  ["无需注册或登录，填写下面的联系方式即可提交申请。", "You can submit this form without signing in."],
  ["← 返回申请表", "← Back to application"], ["收起申请表", "Close form"],
  ["首选即时联系方式", "Preferred contact method"], ["请选择", "Choose a contact method"],
  ["微信", "WeChat"], ["账号或手机号", "Username or phone number"],
  ["请填写对应账号或手机号", "Enter the username or phone number"],
  ["备注（可选）", "Notes (optional)"],
  ["例如：希望开通的报告范围或需要协助的事项", "What would you like to access or get help with?"],
  ["使用当前账号邮箱", "Use account email"],
  ["使用当前账号邮箱，提交时自动关联。", "Your account email will be used."],
  ["已有账号？去登录", "Already registered? Sign in"],
  ["查看我的账号", "View my account"], ["请勿填写", "Leave blank"],
  ["请填写有效的常用邮箱。", "Enter a valid email address."],
  ["请选择微信、WhatsApp 或 Telegram，并填写对应账号或手机号。", "Choose WeChat, WhatsApp or Telegram and enter the matching username or phone number."],
  ["正在提交…", "Submitting…"], ["正在通知 KC桌面，请稍候…", "Sending your application…"],
  ["申请已记录", "Application received"], ["申请已提交", "Application submitted"],
  ["这条申请已经收到，无需重复提交。", "We already received this application."],
  ["申请已提交，KC桌面会通过你留下的联系方式回复。", "Application received. We will reply using the contact details you provided."],
  ["申请提交失败，请稍后重试。", "Your application could not be sent. Please try again."],
]);

function localizeGuestAccountForms(locale) {
  if (locale !== "en" || typeof MutationObserver !== "function") return;
  // Scope translation to the public forms. Personal account data, report
  // titles, field values and the signed-in tools never pass through the map.
  const regions = "#accountModalTitle,#accountWelcome,#membershipRequestBack,#accountAuthForm,#membershipRequestCard,#accountModalStatus";
  const translated = value => guestAccountLabels.get(value.trim());
  function translate(node) {
    if (node.nodeType === Node.TEXT_NODE) {
      const original = node.nodeValue;
      const result = translated(original);
      if (result && result !== original.trim()) node.nodeValue = original.replace(original.trim(), () => result);
      return;
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return;
    for (const attribute of ["placeholder", "alt", "aria-label"]) {
      const original = node.getAttribute(attribute);
      const result = original && translated(original);
      if (result && result !== original) node.setAttribute(attribute, result);
    }
    node.childNodes.forEach(translate);
  }
  let currentModal, labels;
  function attach() {
    const modal = document.getElementById("accountModal");
    if (modal === currentModal) return;
    labels?.disconnect();
    currentModal = modal;
    if (!modal) return;
    modal.querySelectorAll(regions).forEach(translate);
    labels = new MutationObserver(records => {
      for (const record of records) {
        const element = record.target.parentElement;
        if (!(record.target.closest?.(regions) || element?.closest(regions))) continue;
        if (record.type === "childList") record.addedNodes.forEach(translate);
        else translate(record.target);
      }
    });
    labels.observe(modal, { childList: true, subtree: true, characterData: true, attributes: true,
      attributeFilter: ["placeholder", "alt", "aria-label"] });
  }
  new MutationObserver(attach).observe(document.body, { childList: true });
  attach();
}

// The service publishes only curated questions backed by an indexable report or
// topic. Static prompts keep the form usable before weekly data is available.
async function refreshExamples(home) {
  try {
    const res = await fetch("/api/research-examples", { credentials: "omit" });
    if (!res.ok) return;
    const { examples } = await res.json();
    const input = home.querySelector("#homeChatInput");
    if (!Array.isArray(examples) || input.value || home.contains(document.activeElement)) return;
    const slots = home.querySelectorAll("[data-weekly-prompt]");
    const sources = home.querySelectorAll("[data-weekly-source]");
    const publicPath = /^\/reports\/(?:[a-f0-9]{24}\.html|(?:topics|institutions)\/[a-z0-9-]+\/)$/;
    for (const [i, item] of examples.slice(0, Math.min(slots.length, sources.length)).entries()) {
      if (typeof item?.label !== "string" || item.label.length > 40 || !item.label ||
          typeof item.question !== "string" || !item.question || item.question.length > 600 || !publicPath.test(item.path)) continue;
      slots[i].textContent = item.label;
      slots[i].setAttribute("data-research-prompt", item.question);
      sources[i].setAttribute("href", item.path);
      sources[i].textContent = item.label + " · 研究资料";
    }
  } catch { /* The published HTML already contains working prompts and links. */ }
}

export function startGuestResearch() {
  const home = document.getElementById("guestResearchHome");
  if (!home || document.documentElement.dataset.homeMode !== "research") return;
  const drawer = home.querySelector("#guestHomeDrawer");
  if (!drawer.dataset.bound) {
    drawer.dataset.bound = "1";
    localizeGuestAccountForms(document.documentElement.lang);
    if (home.querySelector("[data-weekly-prompt]")) void refreshExamples(home);
    const summary = drawer.querySelector("summary");
    drawer.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !drawer.open) return;
      drawer.open = false;
      summary.focus();
    });
    document.addEventListener("click", (event) => {
      if (drawer.open && !drawer.contains(event.target)) drawer.open = false;
    });
    const discovery = home.querySelector("#guestDiscovery");
    const published = document.querySelector("main.shell .home-discovery");
    if (published && discovery) {
      const parent = published.parentNode;
      const next = published.nextSibling;
      const syncDiscovery = () => {
        if (drawer.open && discovery.open) {
          if (published.parentNode !== discovery) discovery.append(published);
        } else if (published.parentNode === discovery) {
          parent.insertBefore(published, next?.parentNode === parent ? next : null);
        }
      };
      // Move the existing, server-rendered section only while both disclosures
      // are open. Keep every report and article link and its original grouping.
      drawer.addEventListener("toggle", syncDiscovery);
      discovery.addEventListener("toggle", syncDiscovery);
      syncDiscovery();
    }
  }
  // The standard modules implement the existing account quotas, research API,
  // citations, export and membership requests. Importing them submits nothing.
  if (!chatReady) {
    chatReady = Promise.all([
      import("./report-research-export.js"),
      import("./report-chat.js?v=members-v1"),
    ]).catch(() => {
      chatReady = null;
      const status = home.querySelector("#homeChatStatus");
      const english = document.documentElement.lang === "en";
      status.textContent = english ? "Open the research workspace to continue." : "如需继续，可打开独立研究页。";
      const link = document.createElement("a");
      link.href = "/research.html";
      link.textContent = english ? "Open AI Research" : "打开 AI 研究";
      status.append(" ", link);
    });
  }
  return chatReady;
}
