function adminUserRow(user, helpers) {
  const { escapeHtml } = helpers;
  const view = adminUserViewModel(user, helpers);
  const email = view.email;
  const canEditAccess = user.role === "user";
  const canToggleStatus = user.role !== "super";
  const disabled = view.disabled;
  const status = `<span class="account-admin-user-status${disabled ? " is-disabled" : ""}">${escapeHtml(view.status)}</span>`;
  const details = [
    ["注册站点", view.registered_site || view.site_origin], ["账号", view.account], ["权限来源", view.access_source],
    ["注册", view.registered], ["最近登录", view.last_login],
  ].filter(([, value]) => value);
  return `
    <tr data-email="${escapeHtml(email)}"${disabled ? ' class="is-disabled-user"' : ""}>
      <td><strong>${escapeHtml(view.username)}</strong><span class="account-admin-mobile-user-status">${status}</span></td>
      <td>${escapeHtml(email)}</td>
      <td>${escapeHtml(view.registered_site || view.site_origin)}</td>
      <td>${status}</td>
      <td>${escapeHtml(view.account)}</td>
      <td title="${escapeHtml(view.access_source)}">${escapeHtml(view.access)}</td>
      <td>${escapeHtml(view.expiry)}</td>
      <td>${escapeHtml(view.access_source)}</td>
      <td>${escapeHtml(view.registered)}</td>
      <td>${escapeHtml(view.last_login)}</td>
      <td>${escapeHtml(adminNewsfeedLabel(user))}</td>
      <td>${canEditAccess || canToggleStatus ? `
        <div class="account-admin-row-actions">
          ${canEditAccess ? `<button class="secondary-button account-admin-edit-user" type="button" data-email="${escapeHtml(email)}" aria-expanded="false">报告权限</button><button class="secondary-button account-admin-newsfeed-user" type="button" data-email="${escapeHtml(email)}" aria-expanded="false">Newsfeed</button><button class="secondary-button account-admin-research-user" type="button" data-email="${escapeHtml(email)}" aria-expanded="false">AI / API</button>` : ""}
          ${canEditAccess ? `<button class="secondary-button account-admin-reset-user" type="button" data-email="${escapeHtml(email)}" aria-label="重置 ${escapeHtml(view.username || email)} 的密码">重置密码</button>` : ""}
          ${canToggleStatus ? `<button class="secondary-button account-admin-toggle-user" type="button" data-email="${escapeHtml(email)}" data-disabled="${disabled ? "false" : "true"}">${disabled ? "启用" : "禁用"}</button>` : ""}
        </div>
      ` : ""}<details class="account-admin-mobile-user-details"><summary>账号详情</summary><dl>${details.map(([label, value]) => `<dt>${escapeHtml(label)}</dt><dd>${escapeHtml(value)}</dd>`).join("")}</dl></details></td>
    </tr>
  `;
}

function adminUserSortTimestamp(value) {
  const timestamp = Date.parse(String(value || ""));
  return Number.isFinite(timestamp) ? timestamp : 0;
}

export function compareAdminUsers(left, right) {
  const disabledDifference = Number(Boolean(left && left.disabled)) - Number(Boolean(right && right.disabled));
  if (disabledDifference) return disabledDifference;
  const leftRecent = adminUserSortTimestamp(left && (left.last_login_at || left.created_at));
  const rightRecent = adminUserSortTimestamp(right && (right.last_login_at || right.created_at));
  if (rightRecent !== leftRecent) return rightRecent - leftRecent;
  const leftLogin = adminUserSortTimestamp(left && left.last_login_at);
  const rightLogin = adminUserSortTimestamp(right && right.last_login_at);
  if (rightLogin !== leftLogin) return rightLogin - leftLogin;
  const leftCreated = adminUserSortTimestamp(left && left.created_at);
  const rightCreated = adminUserSortTimestamp(right && right.created_at);
  if (rightCreated !== leftCreated) return rightCreated - leftCreated;
  return String(left && left.email || "").localeCompare(String(right && right.email || ""));
}

function adminUserTableRow(targets, email) {
  return [...targets.users.querySelectorAll("tr[data-email]")].find((item) => item.dataset.email === email);
}

export function revealAdminInlineEditor(targets, heading) {
  heading?.focus({ preventScroll: true });
  // On phones the editor often opens just below the selected card. Keep the
  // existing position if its heading already fits between toolbar and bottom.
  if (!heading || !targets.content || !window.matchMedia("(max-width: 820px)").matches) return;
  const bounds = heading.getBoundingClientRect();
  const limit = targets.content.getBoundingClientRect().bottom;
  const toolbarBottom = targets.userToolbar.getBoundingClientRect().bottom;
  if (bounds.bottom > limit - 12 || bounds.top < toolbarBottom) {
    targets.content.scrollTop += bounds.top - toolbarBottom - 12;
  }
}

export function mountAdminInlineEditor(targets, editor, email) {
    if (!targets || !editor) return;
    if (editor.dataset.email && editor.dataset.email !== email) closeAdminInlineEditor(targets, editor);
    const row = adminUserTableRow(targets, email);
    if (!row) {
      editor.hidden = true;
      targets.editorHome.append(editor);
      return;
    }
    let detail = row.nextElementSibling;
    if (!detail || !detail.classList.contains("account-admin-editor-row")) {
      detail = document.createElement("tr");
      detail.className = "account-admin-editor-row";
      const cell = document.createElement("td");
      cell.colSpan = 12;
      detail.append(cell);
      row.after(detail);
    }
    editor.dataset.email = email;
    editor.hidden = false;
    detail.firstElementChild.append(editor);
    const selector = editor === targets.newsfeedEditor ? ".account-admin-newsfeed-user" : editor === targets.researchEditor ? ".account-admin-research-user" : ".account-admin-edit-user";
    row.querySelector(selector)?.setAttribute("aria-expanded", "true");
  }

export function closeAdminInlineEditor(targets, editor) {
    if (!targets || !editor) return;
    const row = editor.closest(".account-admin-editor-row");
    const trigger = row?.previousElementSibling?.querySelector(editor === targets.newsfeedEditor ? ".account-admin-newsfeed-user" : editor === targets.researchEditor ? ".account-admin-research-user" : ".account-admin-edit-user");
    editor.hidden = true;
    targets.editorHome.append(editor);
    if (row && !row.querySelector(".account-admin-user-editor")) row.remove();
    trigger?.setAttribute("aria-expanded", "false");
    trigger?.focus({ preventScroll: true });
  }

export async function saveAdminNewsfeed(workerUrl, targets, headers) {
    const response = await fetch(`${workerUrl}/account-admin/user-newsfeed`, {
      method: "POST", cache: "no-store", headers: { "Content-Type": "application/json", ...headers },
      body: JSON.stringify({ email: targets.newsfeedEmail.value, newsfeed_mode: targets.newsfeedMode.value,
        expected_updated_at: targets.newsfeedEditor.dataset.updatedAt || "",
        newsfeed_expires_at: targets.newsfeedMode.value === "enabled" && targets.newsfeedExpiry.value
          ? new Date(`${targets.newsfeedExpiry.value}T23:59:59.999+08:00`).toISOString() : "" }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.verified || !data.user) throw new Error(data.detail || "Newsfeed 权限保存或读回失败，请重新读取后重试。");
    return data.user;
  }

async function requestAdminUsers(workerUrl, query, headers, parentSignal, timeout) {
  if (parentSignal?.aborted) throw parentSignal.reason || new Error("User directory request aborted.");
  const controller = new AbortController();
  const abort = () => controller.abort();
  const timer = setTimeout(abort, timeout);
  parentSignal?.addEventListener("abort", abort, { once: true });
  try {
    const response = await fetch(`${workerUrl}/account-admin/users?${query}`, {
      cache: "no-store", headers, signal: controller.signal,
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw Object.assign(new Error(data.detail || `用户读取失败 (${response.status})。`), {
        status: response.status, code: data.code,
      });
    }
    if (!data.verified || !Array.isArray(data.users)) throw new Error("用户数据未核验，请刷新重试。");
    return data;
  } finally {
    clearTimeout(timer);
    parentSignal?.removeEventListener("abort", abort);
  }
}

export async function fetchFreshAdminUsers(workerUrl, headers, signal) {
  const users = new Map();
  const ids = new Set();
  const appendUsers = (rows) => {
    for (const user of rows) {
      const email = String(user?.email || "").trim().toLowerCase();
      const id = String(user?.id || "").trim();
      if (!id || !email || ids.has(id) || users.has(email)) {
        throw new Error("用户目录在读取期间发生变化，请刷新重新读取完整列表。");
      }
      users.set(email, user);
      ids.add(id);
    }
  };
  let firstPage;
  try {
    const directory = await requestAdminUsers(workerUrl, "view=directory", headers, signal, 12000);
    if (directory.complete === true && directory.has_more === false && !directory.next_cursor
      && directory.total === directory.users.length) {
      appendUsers(directory.users);
      return { ...directory, users: [...users.values()] };
    }
    // Older Workers ignore view=directory and respond with the first cursor page.
    if (directory.total === undefined && directory.complete === false && directory.has_more === true) firstPage = directory;
  } catch (error) {
    if (signal?.aborted || (error.status && error.status < 500
      && error.status !== 404 && !(error.status === 409 && error.code === "use_user_cursor"))) throw error;
    users.clear();
    ids.clear();
  }
  const cursors = new Set();
  let cursor = "";
  let generatedAt = "";
  for (let page = 0; page < 1000; page += 1) {
    let data = page === 0 ? firstPage : null;
    const query = `page_size=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`;
    for (let attempt = 0; !data && attempt < 2; attempt += 1) {
      try {
        data = await requestAdminUsers(workerUrl, query, headers, signal, 45000);
      } catch (error) {
        if (signal?.aborted || attempt || (error.status && error.status < 500)) throw error;
        await new Promise((resolve) => setTimeout(resolve, 500));
      }
    }
    appendUsers(data.users);
    generatedAt = data.generated_at || generatedAt;
    if (data.complete === true && data.has_more === false && !data.next_cursor) {
      return { users: [...users.values()], verified: true, complete: true, generated_at: generatedAt };
    }
    const next = String(data.next_cursor || "");
    if (data.complete !== false || data.has_more !== true || !next || cursors.has(next)) {
      throw new Error("用户分页未完成，请刷新重试。");
    }
    cursors.add(next);
    cursor = next;
  }
  throw new Error("用户列表超过本次读取范围，请联系管理员。");
}

export function adminNewsfeedLabel(user) {
    const access = user && user.newsfeed;
    if (user && user.disabled) return "账号已禁用";
    if (!access) return "待核验";
    if (!access.enabled) return access.mode === "disabled" ? "已关闭" : access.mode === "enabled" ? "已到期" : "未开通";
    const expiry = access.source === "admin" ? access.expires_at : (user.effective_access || user.access || {}).current_period_end;
    return `${access.source === "admin" ? "单独开通" : "会员可用"}${expiry ? ` · 至 ${new Date(expiry).toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" })}` : ""}`;
  }

export function fillAdminNewsfeedEditor(user, targets, reveal = true) {
    const access = user.newsfeed || {};
    targets.newsfeedEditor.hidden = false;
    targets.newsfeedEditor.dataset.updatedAt = access.updated_at || "";
    targets.newsfeedEmail.value = user.email;
    targets.newsfeedTitle.textContent = `Newsfeed：${user.username || user.email}`;
    targets.newsfeedState.textContent = `当前状态：${adminNewsfeedLabel(user)}。`;
    targets.newsfeedMode.value = access.mode || "auto";
    const expiry = access.expires_at || (user.effective_access || user.access || {}).current_period_end;
    targets.newsfeedExpiry.value = expiry ? new Date(expiry).toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" }) : "";
    targets.newsfeedMode.disabled = Boolean(targets.newsfeedEditor.dataset.saving);
    targets.newsfeedExpiry.disabled = targets.newsfeedMode.disabled || targets.newsfeedMode.value !== "enabled";
    targets.newsfeedStatus.textContent = "";
    mountAdminInlineEditor(targets, targets.newsfeedEditor, user.email);
    if (reveal && !targets.newsfeedEditor.hidden) revealAdminInlineEditor(targets, targets.newsfeedTitle);
  }

const ADMIN_USERS_PER_PAGE = 25;

function userSearchText(value) {
  return String(value || "").normalize("NFKC").trim().toLowerCase();
}

export function adminUserPage(allRows, search, currentPage, anchorEmail = "") {
  const query = userSearchText(search);
  const matches = query ? directoryMatches(allRows, query) : allRows;
  const totalPages = Math.max(1, Math.ceil(matches.length / ADMIN_USERS_PER_PAGE));
  const anchor = anchorEmail ? matches.findIndex((user) => user.email === anchorEmail) : -1;
  const page = anchor < 0 ? Math.max(0, Math.min(currentPage || 0, totalPages - 1)) : Math.floor(anchor / ADMIN_USERS_PER_PAGE);
  const start = page * ADMIN_USERS_PER_PAGE;
  return { rows: matches.slice(start, start + ADMIN_USERS_PER_PAGE), matches: matches.length, totalPages, page, start, query };
}

export function renderAdminUserTable(targets, accountAdminUsersByEmail, helpers) {
  if (!targets?.users || !targets.usersComplete) return;
  const allRows = targets.sortedUsers ||= [...accountAdminUsersByEmail.values()].sort(compareAdminUsers);
  const editors = [targets.userEditor, targets.newsfeedEditor, targets.researchEditor].filter(Boolean);
  const openEditor = editors.find((editor) => !editor.hidden);
  const { rows, matches, totalPages, page, start, query } = adminUserPage(
    allRows, targets.userSearch?.value, targets.userPage, openEditor?.dataset.email,
  );
  targets.userPage = page;
  targets.userCount.textContent = query ? `匹配 ${matches} / ${allRows.length} 位用户` : `全部 ${allRows.length} 位用户`;
  targets.userPagination.hidden = totalPages <= 1;
  targets.userPageLabel.textContent = totalPages <= 1 ? "" : `${start + 1}–${start + rows.length} / ${matches}`;
  targets.userPrevious.disabled = page === 0;
  targets.userNext.disabled = page + 1 >= totalPages;
  const scrollTop = targets.content.scrollTop;
  const focused = targets.users.contains(document.activeElement) ? document.activeElement : null;
  const focusedRow = focused?.closest("tr[data-email]")?.dataset.email;
  const focusedClass = focused?.classList && [...focused.classList].find((name) => name.startsWith("account-admin-") && name.endsWith("-user"));
  editors.forEach((editor) => { if (!editor.hidden) targets.editorHome.append(editor); });
  targets.users.innerHTML = rows.length
    ? rows.map((user) => adminUserRow(user, helpers)).join("")
    : `<tr><td colspan="12">${query ? "未找到匹配用户，请检查用户名或邮箱。" : "暂无用户。"}</td></tr>`;
  editors.forEach((editor) => {
    if (!editor.hidden) {
      if (rows.some((user) => user.email === editor.dataset.email)) mountAdminInlineEditor(targets, editor, editor.dataset.email);
      else editor.hidden = true;
    }
  });
  if (focused?.isConnected) focused.focus({ preventScroll: true });
  else if (focusedRow && focusedClass) {
    adminUserTableRow(targets, focusedRow)?.querySelector(`.${focusedClass}`)?.focus({ preventScroll: true });
  }
  targets.content.scrollTop = scrollTop;
  targets.refreshPasswordPicker?.(allRows);
}

const adminTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Shanghai", hourCycle: "h23", year: "numeric", month: "2-digit",
  day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
});

function adminBeijingTime(value, seconds = false) {
  let instant = value;
  if (typeof instant !== "number") {
    const raw = String(value || "").trim();
    if (/^\d{4}-\d\d-\d\d$/.test(raw)) return raw;
    if (!/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d/.test(raw)) return "";
    // Older UTC records lack the suffix. Never interpret them in device time.
    instant = Date.parse(raw.replace(" ", "T") + (/(?:Z|[+-]\d\d:?\d\d)$/i.test(raw) ? "" : "Z"));
  }
  if (!Number.isFinite(instant)) return "";
  const parts = Object.fromEntries(adminTime.formatToParts(instant).map(({ type, value }) => [type, value]));
  return parts.year + "-" + parts.month + "-" + parts.day + " " + parts.hour + ":" + parts.minute
    + (seconds ? ":" + parts.second : "");
}

function bindAdminClock(clock, signal) {
  if (!clock || !signal || signal.aborted) return;
  const doc = clock.ownerDocument;
  let timer;
  function tick() {
    clearTimeout(timer);
    if (doc.hidden || signal.aborted) return;
    const now = Date.now();
    const stamp = adminBeijingTime(now, true);
    clock.textContent = "北京时间 " + stamp;
    clock.dateTime = stamp.replace(" ", "T") + "+08:00";
    clock.hidden = false;
    timer = setTimeout(tick, 1000 - now % 1000);
  }
  doc.addEventListener("visibilitychange", tick);
  signal.addEventListener("abort", () => {
    clearTimeout(timer);
    doc.removeEventListener("visibilitychange", tick);
  }, { once: true });
  tick();
}

export function bindAdminUserDirectory(targets, { refresh, exportUsers, render }) {
  bindAdminClock(targets.clock, targets.usersAbort?.signal);
  const { userEditor, newsfeedEditor, researchEditor, userSearch, usersStatus, content } = targets;
  function changePage(page, scrollToTop) {
    targets.editorRequest = (targets.editorRequest || 0) + 1;
    for (const editor of [userEditor, newsfeedEditor, researchEditor]) {
      if (editor && !editor.hidden) closeAdminInlineEditor(targets, editor);
    }
    targets.userPage = page;
    usersStatus.textContent = "";
    render();
    if (scrollToTop) {
      content.scrollTop = 0;
      // Keep keyboard users in the results without opening a phone keyboard.
      targets.userToolbar.focus({ preventScroll: true });
    }
  }
  targets.refreshUsers.addEventListener("click", refresh);
  targets.exportUsers.addEventListener("click", exportUsers);
  targets.userPrevious.addEventListener("click", () => changePage(targets.userPage - 1, true));
  targets.userNext.addEventListener("click", () => changePage(targets.userPage + 1, true));
  userSearch.addEventListener("input", (event) => { if (!event.isComposing) changePage(0, false); });
  userSearch.addEventListener("compositionend", () => changePage(0, false));
}

export function bindNewsfeedEditor(workerUrl, targets, dependencies) {
    const { newsfeedEditor, newsfeedEmail, newsfeedMode, newsfeedExpiry, newsfeedStatus } = targets;
    const { renderAdminUserTable, saveAdminNewsfeed } = dependencies;
    document.getElementById("accountAdminNewsfeedClose")?.addEventListener("click", () => closeAdminInlineEditor(targets, newsfeedEditor));
    newsfeedMode?.addEventListener("change", () => { newsfeedExpiry.disabled = Boolean(newsfeedEditor.dataset.saving) || newsfeedMode.value !== "enabled"; });
    newsfeedEditor?.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (newsfeedEditor.dataset.saving) return;
      const selectedEmail = newsfeedEmail.value;
      const submit = newsfeedEditor.querySelector('button[type="submit"]');
      newsfeedEditor.dataset.saving = "true";
      submit.disabled = true;
      newsfeedMode.disabled = true;
      newsfeedExpiry.disabled = true;
      newsfeedStatus.className = "status-line";
      newsfeedStatus.textContent = "正在保存并核验 Newsfeed 权限…";
      try {
        const user = await saveAdminNewsfeed(workerUrl, targets);
        renderAdminUserTable(targets);
        if (!newsfeedEditor.hidden && newsfeedEmail.value === selectedEmail) {
          fillAdminNewsfeedEditor(user, targets, false);
          newsfeedStatus.className = "status-line ok";
          newsfeedStatus.textContent = "Newsfeed 权限已保存并读回确认。";
        }
      } catch (error) {
        if (newsfeedEmail.value === selectedEmail) {
          newsfeedStatus.className = "status-line error";
          newsfeedStatus.textContent = error.message;
        }
      } finally {
        delete newsfeedEditor.dataset.saving;
        submit.disabled = false;
        newsfeedMode.disabled = false;
        newsfeedExpiry.disabled = newsfeedMode.value !== "enabled";
      }
    });
}

  function adminUserEntitlementLabel(user) {
    if (user && user.role === "super") return "super";
    const entitlement = user && user.entitlement || {};
    if (entitlement.active) return entitlement.plan || "active";
    return "free";
  }

  function adminUserAccessLabel(user, accountRightUsageText) {
    const access = user && (user.effective_access || user.access) || {};
    if (access.source === "disabled") return "账号已禁用（不可下载）";
    if (access.source === "error") return "权限读取失败（已拒绝）";
    if (!access.active) return "未开通";
    const suffix = accountRightUsageText(access);
    if (access.access_mode === "all") return suffix ? `全站报告 · ${suffix}` : "全站报告";
    if (access.access_mode === "filters") {
      const parts = [];
      if (Array.isArray(access.institutions) && access.institutions.length) parts.push(`机构 ${access.institutions.length}`);
      if (Array.isArray(access.industries) && access.industries.length) parts.push(`行业 ${access.industries.length}`);
      if (Array.isArray(access.page_ranges) && access.page_ranges.length) parts.push(`页数 ${access.page_ranges.length}`);
      const label = parts.length ? parts.join(" / ") : "条件报告";
      return suffix ? `${label} · ${suffix}` : label;
    }
    const label = access.access_mode || "active";
    return suffix ? `${label} · ${suffix}` : label;
  }

  function adminUserAccessExpiry(user) {
    const access = user && (user.effective_access || user.access) || {};
    if (access.source === "disabled") return "-";
    if (access.source === "error") return "核验失败";
    if (!access.active) return "-";
    if (access.lifetime) return "长期";
    return access.current_period_end ? String(access.current_period_end).slice(0, 10) : "-";
  }

  function adminUserAccessSource(user) {
    const access = user && (user.effective_access || user.access) || {};
    const entitlement = user && user.entitlement || {};
    if (access.source === "role") return "账号角色";
    if (access.source === "disabled") return "账号已禁用";
    if (["vid2ppt_nova", "vid2ppt_atlas"].includes(access.source)) return "历史会员权益";
    if (access.source === "entitlement+stored") return "会员权益 + 后台授权";
    if (access.source === "entitlement") {
      return ["vid2ppt_nova", "vid2ppt_atlas"].includes(entitlement.grant_source)
        ? "历史会员权益"
        : "会员权益";
    }
    if (access.source === "stored") return "后台授权";
    if (access.source === "error") return "核验失败（已拒绝）";
    return "未授权";
  }

export function adminUserViewModel(user, { PUBLIC_BRAND, publicBrandText, accountRightUsageText }) {
    const disabled = Boolean(user && user.disabled);
    const rawSiteOrigin = String(user && (user.site_origin || user.registered_site) || "portal");
    const rawRegisteredSite = String(user && (user.registered_site || user.site_origin) || "portal");
    const rawSourceSite = String(user && user.entitlement && user.entitlement.source_site || "");
    const rawGrantSource = String(user && user.entitlement && user.entitlement.grant_source || "");
    const historicalLinkedEntitlement = rawSourceSite === "vid2ppt" || ["vid2ppt_nova", "vid2ppt_atlas"].includes(rawGrantSource);
    const publicOriginLabel = (value) => {
      const text = String(value || "").trim();
      if (!text || text === "portal") return PUBLIC_BRAND;
      if (text === "vid2ppt") return "历史会员";
      return publicBrandText(text, PUBLIC_BRAND);
    };
    return {
      username: String(user && user.username || ""),
      email: String(user && user.email || ""),
      site_origin: publicOriginLabel(rawSiteOrigin),
      registered_site: publicOriginLabel(rawRegisteredSite),
      entitlement_source_site: historicalLinkedEntitlement ? "历史会员" : publicOriginLabel(rawSourceSite),
      entitlement_grant_source: historicalLinkedEntitlement ? "历史会员" : publicBrandText(rawGrantSource),
      entitlement_plan_code: historicalLinkedEntitlement ? "" : publicBrandText(user && user.entitlement && user.entitlement.source_plan_code),
      status: disabled ? "已禁用" : "正常",
      account: adminUserEntitlementLabel(user),
      access: adminUserAccessLabel(user, accountRightUsageText),
      expiry: adminUserAccessExpiry(user),
      registered: adminBeijingTime(user?.created_at),
      last_login: adminBeijingTime(user?.last_login_at),
      access_source: adminUserAccessSource(user),
      access_updated: adminBeijingTime((user?.effective_access || user?.access)?.updated_at, true),
      disabled,
    };
  }


export function bindAdminAccountActions(workerUrl, targets, { authHeaders, rememberAdminUser, renderAdminUserTable }) {
  const { newUser, userCreator, userCreatorClose, newUsername, newEmail, newPassword,
    userEditor, newsfeedEditor, usersStatus, users } = targets;

  async function createAdminUser() {
    const payload = {
      username: targets.newUsername.value || "",
      email: targets.newEmail.value || "",
      password: targets.newPassword.value || "",
    };
    const response = await fetch(`${workerUrl}/account-admin/user`, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify(payload),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || "创建用户失败。");
    rememberAdminUser(targets, data.user);
    return data;
  }

  async function updateAdminUserStatus(email, disabled) {
    const response = await fetch(`${workerUrl}/account-admin/user-status`, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ email, disabled: Boolean(disabled) }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.detail || "账号状态更新失败。");
    rememberAdminUser(targets, data.user);
    return data;
  }

  async function resetAdminUserPassword(email) {
    const response = await fetch(`${workerUrl}/account-admin/user-password-reset`, {
      method: "POST",
      cache: "no-store",
      headers: { "Content-Type": "application/json", ...authHeaders() },
      body: JSON.stringify({ email, confirm_reset: true }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || data.verified !== true || !data.user?.email || data.user.email.toLowerCase() !== email.toLowerCase()) {
      throw new Error(data.detail || "密码重置未能核验，请刷新后确认。");
    }
    rememberAdminUser(targets, data.user);
    return data;
  }

  if (newUser && userCreator) {
    newUser.addEventListener("click", () => {
      userCreator.hidden = false;
      closeAdminInlineEditor(targets, userEditor);
      closeAdminInlineEditor(targets, newsfeedEditor);
      usersStatus.className = "status-line ok";
      usersStatus.textContent = "正在新增用户。";
      requestAnimationFrame(() => {
        userCreator.scrollIntoView({ block: "nearest", behavior: "smooth" });
        if (newUsername) newUsername.focus({ preventScroll: true });
      });
    });
  }
  if (userCreatorClose && userCreator) {
    userCreatorClose.addEventListener("click", () => {
      userCreator.hidden = true;
    });
  }
  if (userCreator) {
    userCreator.addEventListener("submit", async (event) => {
      event.preventDefault();
      const submit = userCreator.querySelector("button[type='submit']");
      if (submit) submit.disabled = true;
      usersStatus.className = "status-line";
      usersStatus.textContent = "正在创建用户…";
      try {
        await createAdminUser();
        renderAdminUserTable(targets);
        if (newUsername) newUsername.value = "";
        if (newEmail) newEmail.value = "";
        if (newPassword) newPassword.value = "";
        usersStatus.textContent = "用户已创建。";
        usersStatus.classList.add("ok");
      } catch (error) {
        usersStatus.textContent = error.message || "创建用户失败。";
        usersStatus.classList.add("error");
      } finally {
        if (submit) submit.disabled = false;
      }
    });
  }

  users.addEventListener("click", async (event) => {
    const toggle = event.target.closest(".account-admin-toggle-user");
    if (toggle && !toggle.disabled) {
      const email = String(toggle.dataset.email || "");
      const disabled = toggle.dataset.disabled === "true";
      toggle.disabled = true;
      usersStatus.className = "status-line";
      usersStatus.textContent = disabled ? "正在禁用账号…" : "正在启用账号…";
      try {
        await updateAdminUserStatus(email, disabled);
        renderAdminUserTable(targets);
        usersStatus.textContent = disabled ? "账号已禁用。" : "账号已启用。";
        usersStatus.classList.add("ok");
      } catch (error) {
        usersStatus.textContent = error.message || "账号状态更新失败。";
        usersStatus.classList.add("error");
      } finally {
        toggle.disabled = false;
      }
      return;
    }
  });

  bindAdminPasswordReset(targets, resetAdminUserPassword, () => renderAdminUserTable(targets));
}

// Both searches use the full verified directory, independently of pagination.
export function directoryMatches(rows, search, resetOnly = false) {
  const query = userSearchText(search);
  const groups = [[], [], []];
  for (const user of rows) {
    if (resetOnly && (user.role !== "user" || !user.email)) continue;
    const name = userSearchText(user.username);
    const email = userSearchText(user.email);
    if (name === query || email === query) groups[0].push(user);
    else if (name.startsWith(query) || email.startsWith(query)) groups[1].push(user);
    else if (`${name} ${email}`.includes(query)) groups[2].push(user);
  }
  return groups.flat();
}

export function bindAdminPasswordReset(targets, resetPassword, render) {
  const { passwordTools, userSearch, users, usersStatus } = targets;
  passwordTools.insertAdjacentHTML("beforeend", `
    <form class="account-admin-password-reset" id="accountAdminPasswordReset">
      <label>搜索要重置的用户
        <input type="search" role="combobox" id="accountAdminPasswordResetEmail" placeholder="输入用户名或邮箱"
          aria-autocomplete="list" aria-expanded="false" aria-controls="adminResetOptions" autocomplete="off" disabled>
      </label>
      <div id="adminResetOptions" role="listbox" aria-label="匹配的普通用户" hidden></div>
      <button class="secondary-button" type="submit" disabled>重置为 123456</button>
      <small role="status"></small>
    </form>`);
  const form = passwordTools.querySelector("form");
  const input = form.querySelector("input");
  const list = form.querySelector('[role="listbox"]');
  const hint = form.querySelector("small");
  const submit = form.querySelector("button");
  let selected = null;
  let busy = false;
  let options = [];
  let active = -1;
  let lastSearch = userSearch.value;
  const label = (user) => [user.username, user.email, user.disabled && "已禁用"].filter(Boolean).join(" · ");

  function closeList() {
    active = -1;
    list.hidden = true;
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }
  function suggest() {
    if (!targets.usersComplete || busy) return;
    options = directoryMatches(targets.sortedUsers || [...targets.userDirectory.values()], input.value, true);
    closeList();
    list.replaceChildren(...options.map((user, i) => {
      const option = document.createElement("div");
      option.id = "adminResetOption-" + i;
      option.setAttribute("role", "option");
      option.dataset.index = String(i);
      option.textContent = label(user);
      return option;
    }));
    hint.textContent = options.length ? `可重置 ${options.length} 位用户，请选中账号后再确认。` : "没有匹配的普通用户，请检查用户名或邮箱。";
    list.hidden = !options.length;
    list.scrollTop = 0;
    input.setAttribute("aria-expanded", String(!list.hidden));
  }
  function clearSelection(value) {
    selected = null;
    input.value = value;
    submit.disabled = true;
    closeList();
    hint.textContent = targets.usersComplete ? "仅限普通用户。重置后，原登录会话将失效。" : "正在读取用户目录…";
  }
  function choose(user) {
    if (!user || busy) return;
    selected = user;
    input.value = label(user);
    submit.disabled = false;
    closeList();
    hint.textContent = `已选中 ${label(user)}`;
  }
  function syncPicker() {
    input.disabled = busy || !targets.usersComplete;
    const changed = lastSearch !== userSearch.value;
    lastSearch = userSearch.value;
    const current = selected && targets.userDirectory.get(selected.email.toLowerCase());
    if (changed || !current || current.id !== selected.id || current.role !== "user") {
      clearSelection(changed ? lastSearch : selected ? "" : input.value);
    }
    if (passwordTools.open && !selected && document.activeElement === input) suggest();
    users.querySelectorAll(".account-admin-reset-user").forEach((button) => { button.disabled = busy; });
  }
  targets.refreshPasswordPicker = syncPicker;
  clearSelection(lastSearch);
  syncPicker();
  passwordTools.addEventListener("toggle", () => {
    clearSelection(userSearch.value);
    if (passwordTools.open && !input.disabled) input.focus();
  });
  input.addEventListener("input", (event) => {
    selected = null;
    submit.disabled = true;
    if (!event.isComposing) suggest();
  });
  input.addEventListener("compositionend", suggest);
  input.addEventListener("focus", () => { if (!selected) suggest(); });
  input.addEventListener("click", () => {
    if (selected) input.select();
    else if (list.hidden) suggest();
  });
  input.addEventListener("blur", closeList);
  list.addEventListener("mousedown", (event) => event.preventDefault());
  list.addEventListener("click", (event) => {
    const option = event.target.closest('[role="option"]');
    if (option) choose(options[Number(option.dataset.index)]);
  });
  input.addEventListener("keydown", (event) => {
    if (event.isComposing) return;
    if (event.key === "Escape" && !list.hidden) {
      event.preventDefault();
      event.stopPropagation();
      closeList();
    } else if (event.key === "Enter") {
      event.preventDefault();
      if (!list.hidden) choose(options[active < 0 ? 0 : active]);
    } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault();
      if (selected) clearSelection("");
      if (list.hidden) suggest();
      if (!options.length) return;
      const down = event.key === "ArrowDown";
      active = active < 0 ? (down ? 0 : options.length - 1) : (active + (down ? 1 : -1) + options.length) % options.length;
      Array.from(list.children).forEach((el, i) => el.setAttribute("aria-selected", String(active === i)));
      const option = list.children[active];
      input.setAttribute("aria-activedescendant", option.id);
      option.scrollIntoView({ block: "nearest" });
    }
  });

  async function confirmReset(email) {
    if (!targets.usersComplete || busy || !email) return;
    const user = targets.userDirectory.get(email.toLowerCase());
    if (user?.role !== "user") return;
    const note = user.disabled ? "该账号仍会保持禁用。" : "该用户需要重新登录。";
    if (!window.confirm(`确认把 ${email} 的密码重置为 123456？\n用户名：${user.username || "—"}\n${note}`)) return;
    busy = true;
    submit.disabled = true;
    syncPicker();
    usersStatus.className = "status-line";
    usersStatus.textContent = `正在重置 ${email} 的密码…`;
    try {
      await resetPassword(email);
      clearSelection("");
      render();
      usersStatus.className = "status-line ok";
      usersStatus.textContent = `已将 ${email} 的密码重置为 123456。${user.disabled ? note : "请通知用户登录后修改密码。"}`;
    } catch (error) {
      usersStatus.className = "status-line error";
      usersStatus.textContent = error.message || "密码重置失败。";
    } finally {
      busy = false;
      syncPicker();
      submit.disabled = !selected;
    }
  }
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (selected) return confirmReset(selected.email);
  });
  users.addEventListener("click", (event) => {
    const button = event.target.closest(".account-admin-reset-user");
    if (button && !button.disabled) return confirmReset(button.dataset.email);
  });
}
