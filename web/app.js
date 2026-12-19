"use strict";

const PAGE_SIZE = 50;
const REFRESH_INTERVAL_MS = 15000;
const REQUEST_TIMEOUT_MS = 90000;

const state = {
  user: null,
  messages: [],
  selectedId: null,
  mailboxAddresses: [],
  hasMore: false,
  hasNewer: false,
  reading: false,
  refreshing: false,
  loading: false,
  loadFailed: false,
  requestController: null,
  statusController: null,
  sessionVersion: 0,
  refreshTimer: null,
};

const elements = {
  loginView: document.querySelector("#login-view"),
  inboxView: document.querySelector("#inbox-view"),
  inboxPanel: document.querySelector(".inbox-panel"),
  mailSettingsView: document.querySelector("#mail-settings-view"),
  mailSettingsNav: document.querySelector("#mail-settings-nav"),
  mailAdd: document.querySelector("#mail-add"),
  mailAccountList: document.querySelector("#mail-account-list"),
  mailEditor: document.querySelector("#mail-editor"),
  mailEditorTitle: document.querySelector("#mail-editor-title"),
  mailForm: document.querySelector("#mail-form"),
  mailSave: document.querySelector("#mail-save"),
  mailCancel: document.querySelector("#mail-cancel"),
  mailBack: document.querySelector("#mail-back"),
  mailReload: document.querySelector("#mail-reload"),
  mailHeadingActions: document.querySelector("#mail-heading-actions"),
  mailSaveOnly: document.querySelector("#mail-save-only"),
  mailProvider: document.querySelector("#mail-provider"),
  mailHostField: document.querySelector("#mail-host-field"),
  mailPasswordToggle: document.querySelector("#mail-password-toggle"),
  mailPasswordHint: document.querySelector("#mail-password-hint"),
  mailDefaultsHint: document.querySelector("#mail-defaults-hint"),
  mailAdvanced: document.querySelector("#mail-advanced"),
  mailAdvancedHint: document.querySelector("#mail-advanced-hint"),
  mailHistoryWarning: document.querySelector("#mail-history-warning"),
  mailFormError: document.querySelector("#mail-form-error"),
  mailSettingsNotice: document.querySelector("#mail-settings-notice"),
  mainNav: document.querySelector("#main-nav"),
  inboxNav: document.querySelector("#inbox-nav"),
  topbarActions: document.querySelector("#topbar-actions"),
  signedInUser: document.querySelector("#signed-in-user"),
  feishuLogin: document.querySelector("#feishu-login"),
  loginError: document.querySelector("#login-error"),
  logoutButton: document.querySelector("#logout-button"),
  searchInput: document.querySelector("#search-input"),
  messageType: document.querySelector("#message-type"),
  recipientFilter: document.querySelector("#recipient-filter"),
  mailboxStatus: document.querySelector("#mailbox-status"),
  subjectRow: document.querySelector("#detail-subject-row"),
  detailSubject: document.querySelector("#detail-subject"),
  receiverLabel: document.querySelector("#receiver-label"),
  refreshButton: document.querySelector("#refresh-button"),
  refreshLabel: document.querySelector("#refresh-label"),
  autoRefresh: document.querySelector("#auto-refresh"),
  messageList: document.querySelector("#message-list"),
  listEmpty: document.querySelector("#list-empty"),
  loadMore: document.querySelector("#load-more"),
  listFooter: document.querySelector("#list-footer"),
  detailPanel: document.querySelector(".detail-panel"),
  detailEmpty: document.querySelector("#detail-empty"),
  detailCard: document.querySelector("#detail-card"),
  detailTagRow: document.querySelector("#detail-tag-row"),
  detailTag: document.querySelector("#detail-tag"),
  detailSender: document.querySelector("#detail-sender"),
  detailContent: document.querySelector("#detail-content"),
  verificationRow: document.querySelector("#verification-row"),
  detailCode: document.querySelector("#detail-code"),
  detailTime: document.querySelector("#detail-time"),
  detailPhone: document.querySelector("#detail-phone"),
  detailSim: document.querySelector("#detail-sim"),
  detailDevice: document.querySelector("#detail-device"),
  detailVersion: document.querySelector("#detail-version"),
  copySender: document.querySelector("#copy-sender"),
  backButton: document.querySelector("#back-button"),
  serviceState: document.querySelector("#service-state"),
  serviceStateText: document.querySelector("#service-state-text"),
  toast: document.querySelector("#toast"),
};

function relativeUrl(path) {
  return new URL(path, window.location.href);
}

function apiUrl({ beforeId, afterId }) {
  const url = relativeUrl("v1/messages");
  // A lookahead avoids presenting an empty page when the total is exactly 50.
  url.searchParams.set("limit", String(afterId ? 1 : PAGE_SIZE + 1));
  if (beforeId) url.searchParams.set("before_id", String(beforeId));
  if (afterId) url.searchParams.set("after_id", String(afterId));
  if (elements.messageType.value) url.searchParams.set("message_type", elements.messageType.value);
  if (elements.recipientFilter.value) url.searchParams.set("recipient", elements.recipientFilter.value);
  return url;
}

async function requestJson(url, { controller = new AbortController(), ...options } = {}) {
  const timeout = window.setTimeout(() => controller.abort(new Error("request_timeout")), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(url, { cache: "no-store", redirect: "error", ...options, signal: controller.signal });
    if (response.status === 401) throw new Error("unauthorized");
    const body = await response.json().catch(() => null);
    if (controller.signal.aborted) throw controller.signal.reason || new Error("request_timeout");
    if (!response.ok) throw new Error(body?.error || `http_${response.status}`);
    if (body?.ok !== true) throw new Error("invalid_response");
    return body;
  } finally {
    window.clearTimeout(timeout);
  }
}

function createSvg(paths, viewBox = "0 0 24 24") {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", viewBox);
  svg.setAttribute("aria-hidden", "true");
  paths.forEach((definition) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", definition.tag || "path");
    Object.entries(definition.attributes).forEach(([name, value]) => node.setAttribute(name, value));
    svg.append(node);
  });
  return svg;
}

function senderIcon() {
  return createSvg([
    { tag: "circle", attributes: { cx: "12", cy: "8", r: "3.5" } },
    { attributes: { d: "M5 21v-2a7 7 0 0 1 14 0v2" } },
  ]);
}

function chevronIcon() {
  return createSvg([{ attributes: { d: "m9 18 6-6-6-6" } }]);
}

function setServiceState(ok) {
  elements.serviceState.classList.toggle("is-error", !ok);
  elements.serviceStateText.textContent = ok ? "已连接" : "连接异常";
}

function setLoginError(message = "") {
  elements.loginError.textContent = message;
  elements.loginError.hidden = !message;
}

function setLoginLoading(loading) {
  elements.feishuLogin.disabled = loading;
  elements.feishuLogin.classList.toggle("is-loading", loading);
}

let copyAttempt = 0;

function clearCopyFeedback() {
  copyAttempt++;
  if (elements.toast.dataset.context === "copy") {
    elements.toast.hidden = true;
    elements.toast.textContent = "";
  }
}

function showToast(message, context = "") {
  elements.toast.dataset.context = context;
  elements.toast.textContent = message;
  elements.toast.hidden = false;
  window.clearTimeout(showToast.timer);
  showToast.timer = window.setTimeout(() => { elements.toast.hidden = true; }, 2200);
}

function showLogin(message = "") {
  state.sessionVersion += 1;
  stopAutoRefresh();
  state.requestController?.abort();
  stopMailboxStatus();
  state.requestController = null;
  state.user = null;
  state.messages = [];
  state.selectedId = null;
  state.mailboxAddresses = [];
  state.hasMore = false;
  state.hasNewer = false;
  state.reading = false;
  state.refreshing = false;
  state.loadFailed = false;
  state.loading = false;
  elements.refreshButton.classList.remove("is-loading");
  elements.signedInUser.textContent = "";
  elements.searchInput.value = "";
  elements.messageType.value = "";
  closeMailEditor(false);
  mailState.accounts = [];
  mailState.testResults.clear();
  mailState.loadVersion += 1;
  mailState.loading = false;
  mailState.loadFailed = false;
  setMailBusy(false);
  elements.mailAccountList.setAttribute("aria-busy", "false");
  elements.mailAccountList.replaceChildren();
  mailNotice();
  render();
  elements.recipientFilter.replaceChildren(new Option("全部邮箱", ""));
  elements.mailboxStatus.hidden = true;
  elements.mailboxStatus.textContent = "";
  elements.toast.hidden = true;
  elements.toast.textContent = "";
  document.body.classList.remove("detail-open");
  document.body.classList.add("is-auth-view");
  elements.inboxView.hidden = true;
  elements.mailSettingsView.hidden = true;
  elements.mainNav.hidden = true;
  elements.topbarActions.hidden = true;
  elements.loginView.hidden = false;
  setLoginLoading(false);
  setLoginError(message);
  elements.feishuLogin.focus();
}

function setActiveView(settings) {
  clearCopyFeedback();
  document.body.classList.remove("detail-open");
  elements.inboxView.hidden = settings;
  elements.mailSettingsView.hidden = !settings;
  for (const [nav, active] of [[elements.inboxNav, !settings], [elements.mailSettingsNav, settings]]) {
    nav.classList.toggle("is-active", active);
    if (active) nav.setAttribute("aria-current", "page");
    else nav.removeAttribute("aria-current");
  }
}

function showInbox(user) {
  state.user = user;
  document.body.classList.remove("is-auth-view");
  elements.signedInUser.textContent = user.name || "统一认证用户";
  elements.loginView.hidden = true;
  elements.mainNav.hidden = false;
  elements.topbarActions.hidden = false;
  setActiveView(false);
  startAutoRefresh();
  fetchMessages();
}

const mailState = { accounts: [], editingId: null, dirty: false, busy: false, loading: false, loadFailed: false,
  loadVersion: 0, testResults: new Map() };

function mailNotice(message = "", kind = "info") {
  elements.mailSettingsNotice.textContent = message;
  elements.mailSettingsNotice.hidden = !message;
  elements.mailSettingsNotice.classList.toggle("is-error", kind === "error");
  elements.mailSettingsNotice.classList.toggle("is-success", kind === "success");
}

function mailError(message = "") {
  elements.mailFormError.textContent = message;
  elements.mailFormError.hidden = !message;
}

function showMailSettings() {
  if (!state.user || !elements.mailSettingsView.hidden) return;
  stopAutoRefresh();
  stopMailboxStatus();
  setActiveView(true);
  loadMailAccounts();
}

async function mailRequest(path, options = {}) {
  const user = state.user;
  if (!user) throw new Error("unauthorized");
  try {
    const body = await requestJson(relativeUrl(path), options);
    if (user !== state.user) throw new Error("unauthorized");
    if (!path.includes("/test/") && options.method !== "DELETE" && !Array.isArray(body.mailboxes)) {
      throw new Error("invalid_response");
    }
    return body;
  } catch (error) {
    if (user !== state.user) throw new Error("unauthorized");
    if (error.message === "unauthorized") showLogin("登录已过期，请重新登录");
    throw error;
  }
}

function mailboxReason(error) {
  return {
    invalid_mailbox: "请检查邮箱地址、服务器、端口与密码，邮箱地址不能重复。",
    mailbox_password_required: "收信服务器或登录信息已更改，请重新输入邮箱密码。",
    smtp_password_required: "请在高级设置中填写发信密码。",
    mailbox_id_cannot_change: "邮箱标识不能修改，请重新打开配置。",
    mailbox_save_failed: "服务端未能保存配置，请稍后重试。",
    invalid_origin: "页面来源校验失败，请重新打开应用后重试。",
    authorization_service_unavailable: "授权服务暂时不可用，请稍后重试。",
    not_found: "邮箱配置已不存在，请刷新列表。",
    smtp_not_configured: "请在高级设置中填写发信服务器。",
    mailbox_auth_failed: "邮箱拒绝登录，请检查服务是否开启、用户名和客户端专用密码。",
    imap_test_failed: "无法连接或读取收件箱，请检查收信服务器、端口和文件夹。",
    smtp_test_failed: "发信失败，请检查 SMTP 服务器、端口和发信凭据。",
    request_timeout: "请求超时，请刷新状态后确认。",
    invalid_response: "未收到有效结果，请刷新状态后确认。",
  }[error.message] || "服务暂时不可用，请稍后重试。";
}

function uncertainResult(error) {
  return error.name === "TypeError" || ["invalid_response", "request_timeout"].includes(error.message);
}

function setMailBusy(busy) {
  mailState.busy = busy;
  elements.mailEditor.setAttribute("aria-busy", String(busy));
  document.querySelectorAll("#mail-form input, #mail-form select, #mail-form button, #mail-back")
    .forEach((control) => { control.disabled = busy; });
  document.querySelectorAll("#mail-account-list button, #mail-add")
    .forEach((control) => { control.disabled = busy || mailState.loading || mailState.loadFailed; });
  elements.logoutButton.disabled = busy;
  elements.mailReload.disabled = busy || mailState.loading;
}

function mailButton(label, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "secondary-button";
  button.textContent = label;
  button.disabled = mailState.busy;
  button.addEventListener("click", action);
  return button;
}

function renderMailAccounts() {
  elements.mailAccountList.replaceChildren();
  if (!mailState.accounts.length) {
    const empty = document.createElement("div");
    empty.className = "mail-empty";
    const title = document.createElement("strong");
    title.textContent = mailState.loading ? "正在读取邮箱配置…" : mailState.loadFailed ? "邮箱列表暂时不可用" : "尚未添加邮箱";
    empty.append(title);
    elements.mailAccountList.append(empty);
    return;
  }
  for (const account of mailState.accounts) {
    const card = document.createElement("article");
    card.className = "mail-account-card";
    const heading = document.createElement("div");
    heading.className = "mail-account-heading";
    const title = document.createElement("strong");
    title.textContent = account.address;
    const status = document.createElement("span");
    status.className = `mail-status-label${account.last_error ? " is-error" : account.last_success_at ? " is-success" : ""}`;
    status.textContent = account.last_error ? "需要处理" : account.last_success_at ? "同步正常" : "等待同步";
    heading.append(title, status);
    const detail = document.createElement("p");
    detail.className = "mail-account-meta";
    detail.textContent = `${account.host === "imap.exmail.qq.com" ? "腾讯企业邮箱" : "自定义邮箱"} · ${account.host} · ${account.folder}`;
    const sync = document.createElement("p");
    sync.className = "mail-account-status";
    if (account.last_error === "mailbox_auth_failed") {
      sync.textContent = "收信登录被拒绝：请检查客户端访问权限和客户端专用密码";
      sync.classList.add("is-error");
    } else if (account.last_error === "uidvalidity_changed") {
      sync.textContent = "文件夹标识已变化，同步已暂停。核对文件夹后请重新添加邮箱。";
      sync.classList.add("is-error");
    } else if (account.last_error) {
      sync.textContent = "收信同步异常，请测试收信连接";
      sync.classList.add("is-error");
    } else {
      sync.textContent = account.last_success_at ? `上次收信同步：${fullDate(account.last_success_at)}` : "等待首次收信同步";
    }
    if (account.last_error && account.last_error !== "uidvalidity_changed" && account.next_retry_at * 1000 > Date.now()) {
      sync.textContent += ` · 将于 ${new Date(account.next_retry_at * 1000).toLocaleTimeString("zh-CN")} 自动重试`;
    }
    const test = document.createElement("p");
    test.className = "mail-test-result";
    test.setAttribute("role", "status");
    const result = mailState.testResults.get(account.id);
    test.hidden = !result;
    if (result) {
      test.textContent = result.message;
      test.classList.toggle("is-error", !result.ok);
    }
    const actions = document.createElement("div");
    actions.className = "mail-account-actions";
    actions.append(mailButton("编辑配置", () => openMailEditor(account)),
      mailButton("测试收信", () => mailAction(account, "receive")));
    const more = document.createElement("details");
    more.className = "mail-account-more";
    const summary = document.createElement("summary");
    summary.textContent = "更多操作";
    const moreActions = document.createElement("div");
    moreActions.className = "mail-more-actions";
    const remove = mailButton("删除邮箱", () => mailAction(account, "delete"));
    remove.classList.add("mail-delete");
    if (account.smtp_host) moreActions.append(mailButton("发送测试邮件", () => mailAction(account, "send")));
    moreActions.append(remove);
    more.append(summary, moreActions);
    actions.append(more);
    card.append(heading, detail, sync, test, actions);
    elements.mailAccountList.append(card);
  }
}

async function loadMailAccounts({ clearNotice = true } = {}) {
  const version = ++mailState.loadVersion;
  mailState.loading = true;
  mailState.loadFailed = false;
  setMailBusy(mailState.busy);
  elements.mailAccountList.setAttribute("aria-busy", "true");
  if (clearNotice) mailNotice();
  if (!mailState.accounts.length) renderMailAccounts();
  try {
    const body = await mailRequest("v1/mailboxes/config");
    if (version !== mailState.loadVersion) return false;
    mailState.accounts = body.mailboxes;
    mailState.loading = false;
    renderMailAccounts();
    return true;
  } catch (error) {
    if (version === mailState.loadVersion && error.message !== "unauthorized") {
      mailState.loading = false;
      mailState.loadFailed = true;
      mailState.accounts = [];
      renderMailAccounts();
      mailNotice(`邮箱配置读取失败。${mailboxReason(error)}`, "error");
    }
    return false;
  } finally {
    if (version === mailState.loadVersion) {
      mailState.loading = false;
      setMailBusy(mailState.busy);
      elements.mailAccountList.setAttribute("aria-busy", "false");
    }
  }
}

function confirmMailDiscard() {
  return !mailState.dirty || window.confirm("配置尚未保存，确定放弃修改？");
}

function closeMailEditor(restoreFocus = true) {
  elements.mailEditor.hidden = true;
  elements.mailAccountList.hidden = false;
  elements.mailAdd.hidden = false;
  elements.mailReload.hidden = false;
  elements.mailHeadingActions.hidden = false;
  elements.mailSettingsView.scrollTop = 0;
  elements.mailForm.reset();
  elements.mailForm.elements.id.value = "";
  setPasswordVisible(false);
  mailState.editingId = null;
  mailState.dirty = false;
  mailError();
  if (restoreFocus) elements.mailAdd.focus();
}

function updateMailProvider({ resetServer = false } = {}) {
  const custom = elements.mailProvider.value === "custom";
  const fields = elements.mailForm.elements;
  elements.mailHostField.hidden = !custom;
  if (resetServer) {
    fields.host.value = custom ? "" : "imap.exmail.qq.com";
    fields.smtp_host.value = "";
  }
  fields.smtp_host.placeholder = custom ? "仅在需要测试发信时填写" : "自动使用 smtp.exmail.qq.com";
  elements.mailDefaultsHint.textContent = custom ? "请输入邮箱服务商提供的 IMAP 服务器。" : "";
  elements.mailDefaultsHint.hidden = !custom;
}

function updateMailHistoryWarning() {
  elements.mailHistoryWarning.hidden = elements.mailForm.elements.start_from.value !== "all";
}

function openMailEditor(account = null) {
  if (!state.user || mailState.busy || mailState.loading || mailState.loadFailed || !confirmMailDiscard()) return;
  if (!account && mailState.accounts.length >= 100) {
    mailNotice("已添加 100 个邮箱，请先移除不再使用的配置。", "error");
    return;
  }
  mailState.editingId = account?.id || null;
  elements.mailForm.reset();
  const fields = elements.mailForm.elements;
  fields.id.value = account?.id || `mail-${crypto.randomUUID()}`;
  if (account) {
    for (const [name, value] of Object.entries(account)) {
      if (elements.mailForm.elements[name] && name !== "password" && name !== "smtp_password") {
        elements.mailForm.elements[name].value = value;
      }
    }
    // Preserve the default linkage when the address is changed.
    if (account.username === account.address) fields.username.value = "";
  }
  elements.mailProvider.value = account && account.host !== "imap.exmail.qq.com" ? "custom" : "exmail";
  fields.password.required = !account?.password_set;
  fields.password.placeholder = account?.password_set ? "留空沿用原密码" : "输入邮箱密码或客户端专用密码";
  fields.smtp_password.placeholder = account?.smtp_password_set ? "留空沿用原发信密码" : "自定义发信服务器需单独填写";
  setPasswordVisible(false);
  elements.mailPasswordHint.textContent = account?.password_set
    ? "更换服务器或登录账号时，请重新输入密码。"
    : "已开启安全登录的邮箱，请使用客户端专用密码。";
  elements.mailAdvanced.open = false;
  const customized = account && (account.port !== 993 || account.folder !== "INBOX"
    || account.username !== account.address || account.start_from !== "latest"
    || account.smtp_port !== 465 || account.smtp_security !== "ssl" || account.smtp_username
    || account.smtp_password_set || (account.smtp_host && account.smtp_host !== "smtp.exmail.qq.com"));
  elements.mailAdvancedHint.textContent = customized ? "已自定义" : "端口、文件夹和发信设置";
  updateMailProvider();
  updateMailHistoryWarning();
  elements.mailEditorTitle.textContent = account ? "编辑邮箱" : "添加邮箱";
  elements.mailEditor.hidden = false;
  elements.mailAccountList.hidden = true;
  elements.mailAdd.hidden = true;
  elements.mailReload.hidden = true;
  elements.mailHeadingActions.hidden = true;
  elements.mailSettingsView.scrollTop = 0;
  mailState.dirty = false;
  mailNotice();
  mailError();
  fields.address.focus({ preventScroll: true });
  elements.mailSettingsView.scrollIntoView({ block: "start" });
}

async function mailAction(account, action) {
  if (!state.user || mailState.busy || mailState.loading) return;
  if (action === "delete" && !window.confirm(`确定删除 ${account.address} 的邮箱配置？已接收邮件仍会保留。`)) return;
  if (action === "send" && !window.confirm(`将向 ${account.address} 发送一封测试邮件，是否继续？`)) return;
  setMailBusy(true);
  mailNotice(action === "receive" ? "正在测试收信…" : action === "send" ? "正在发送测试邮件…" : "正在删除…");
  try {
    const base = `v1/mailboxes/config/${encodeURIComponent(account.id)}`;
    if (action === "delete") {
      await mailRequest(base, { method: "DELETE" });
      mailState.loadVersion += 1;
      mailState.loading = false;
      mailState.testResults.delete(account.id);
      mailState.accounts = mailState.accounts.filter((item) => item.id !== account.id);
      renderMailAccounts();
      mailNotice("邮箱配置已删除，已接收邮件仍保留。", "success");
    } else {
      await mailRequest(`${base}/test/${action}`, { method: "POST" });
      const message = action === "receive" ? "收信测试通过，已只读检查收件箱。" : "发信服务器已接受测试邮件，请在邮箱中确认送达。";
      mailState.testResults.set(account.id, { ok: true, message });
      renderMailAccounts();
      mailNotice(`${account.address}：${message}`, "success");
    }
  } catch (error) {
    if (error.message !== "unauthorized") {
      const label = action === "delete" ? "删除" : action === "receive" ? "收信测试" : "发信测试";
      const message = uncertainResult(error)
        ? (action === "send" ? "无法确认发信结果，请先检查收件箱。" : `无法确认${label}结果，请刷新状态。`)
        : `${label}失败。${mailboxReason(error)}`;
      if (action !== "delete") mailState.testResults.set(account.id, { ok: false, message });
      renderMailAccounts();
      mailNotice(`${account.address}：${message}`, "error");
    }
  } finally { setMailBusy(false); }
}

elements.mailSettingsNav.addEventListener("click", showMailSettings);
elements.inboxNav.addEventListener("click", () => {
  if (!state.user || mailState.busy || !confirmMailDiscard()) return;
  closeMailEditor(false);
  setActiveView(false);
  startAutoRefresh();
  fetchMessages({ quiet: true });
});
elements.mailAdd.addEventListener("click", () => openMailEditor());
elements.mailReload.addEventListener("click", () => loadMailAccounts());
for (const button of [elements.mailCancel, elements.mailBack]) {
  button.addEventListener("click", () => {
    if (!mailState.busy && confirmMailDiscard()) closeMailEditor();
  });
}
elements.mailForm.addEventListener("input", () => { mailState.dirty = true; });
elements.mailProvider.addEventListener("change", () => updateMailProvider({ resetServer: true }));
elements.mailForm.elements.start_from.addEventListener("change", updateMailHistoryWarning);
elements.mailForm.addEventListener("invalid", (event) => {
  if (elements.mailAdvanced.contains(event.target)) elements.mailAdvanced.open = true;
}, true);
function setPasswordVisible(show) {
  elements.mailForm.elements.password.type = show ? "text" : "password";
  elements.mailPasswordToggle.textContent = show ? "隐藏" : "显示";
  elements.mailPasswordToggle.setAttribute("aria-label", show ? "隐藏密码" : "显示密码");
  elements.mailPasswordToggle.setAttribute("aria-pressed", String(show));
}
elements.mailPasswordToggle.addEventListener("click", () =>
  setPasswordVisible(elements.mailForm.elements.password.type === "password"));
window.addEventListener("beforeunload", (event) => {
  if (!mailState.dirty && !mailState.busy) return;
  event.preventDefault();
  event.returnValue = "";
});
elements.mailForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!state.user || mailState.busy || mailState.loading) return;
  mailError();
  const fields = elements.mailForm.elements;
  const data = Object.fromEntries(new FormData(elements.mailForm));
  data.id = mailState.editingId || data.id;
  data.port = Number(data.port);
  data.smtp_port = Number(data.smtp_port);
  for (const name of ["address", "host", "smtp_host"]) data[name] = data[name].trim();
  data.address = data.address.replace(/@.*/, (domain) => domain.toLowerCase());
  if (!data.host) {
    mailError("请输入收信服务器地址。");
    fields.host.focus();
    return;
  }
  if (!data.folder.trim() || /[^ -~]|["\\]/.test(data.folder)) {
    mailError("请填写有效的收件文件夹。中文文件夹请使用 IMAP 编码名称。");
    elements.mailAdvanced.open = true;
    fields.folder.focus();
    return;
  }
  if (mailState.accounts.some((account) => account.id !== mailState.editingId && account.address === data.address)) {
    mailError("此邮箱已添加，请返回列表编辑现有配置。");
    elements.mailForm.elements.address.focus();
    return;
  }
  const testReceive = event.submitter !== elements.mailSaveOnly;
  const submitter = testReceive ? elements.mailSave : elements.mailSaveOnly;
  const label = submitter.textContent;
  setMailBusy(true);
  submitter.textContent = "正在保存…";
  let saved = false;
  let focusAfter = null;
  try {
    const path = mailState.editingId ? `v1/mailboxes/config/${encodeURIComponent(mailState.editingId)}` : "v1/mailboxes/config";
    const body = await mailRequest(path, { method: mailState.editingId ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
    saved = true;
    mailState.loadVersion += 1;
    mailState.loading = false;
    mailState.editingId = data.id;
    mailState.accounts = body.mailboxes;
    mailState.testResults.delete(data.id);
    mailState.dirty = false;
    fields.password.value = "";
    fields.password.required = false;
    fields.password.placeholder = "留空沿用原密码";
    fields.smtp_password.value = "";
    if (fields.password.type !== "password") setPasswordVisible(false);
    if (testReceive) {
      elements.mailSave.textContent = "正在测试收信…";
      await mailRequest(`v1/mailboxes/config/${encodeURIComponent(data.id)}/test/receive`, { method: "POST" });
      mailState.testResults.set(data.id, { ok: true, message: "收信测试通过，已只读检查收件箱。" });
    }
    closeMailEditor(false);
    const refreshed = await loadMailAccounts({ clearNotice: false });
    if (refreshed) mailNotice(testReceive ? "配置已保存，收信测试通过。新邮件将自动同步到收件箱。"
      : "配置已保存，尚未测试连接。可在列表中点击“测试收信”。", "success");
    else if (state.user) mailNotice(`配置已保存${testReceive ? "，收信测试通过" : "，尚未测试连接"}。同步状态读取失败，请刷新状态重试。`, "error");
    if (state.user) focusAfter = elements.mailAdd;
  } catch (error) {
    if (error.message !== "unauthorized") {
      const prefix = saved ? "配置已保存，收信测试未通过"
        : uncertainResult(error) ? "无法确认配置是否已保存" : "配置未保存";
      const message = `${prefix}。${mailboxReason(error)}`;
      if (saved) {
        mailState.testResults.set(data.id, { ok: false, message });
        renderMailAccounts();
        elements.mailEditorTitle.textContent = "编辑邮箱";
        elements.mailPasswordHint.textContent = "更换服务器或登录账号时，请重新输入密码。";
      }
      if (error.message === "smtp_password_required") {
        elements.mailAdvanced.open = true;
        focusAfter = fields.smtp_password;
      } else if (error.message === "mailbox_password_required" || error.message === "mailbox_auth_failed") {
        focusAfter = fields.password;
      }
      mailError(message);
      elements.mailFormError.scrollIntoView({ block: "nearest" });
    }
  } finally {
    submitter.textContent = label;
    setMailBusy(false);
    if (state.user) focusAfter?.focus();
  }
});

function normalizeDate(value) {
  if (!value) return null;
  const normalized = value.includes("T") ? value : value.replace(" ", "T");
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? null : date;
}

function fullDate(value) {
  const date = normalizeDate(value);
  if (!date) return value || "未提供";
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  }).format(date).replaceAll("/", "-");
}

function shortDate(value) {
  const date = normalizeDate(value);
  if (!date) return value || "";
  const today = new Date();
  const sameDay = date.getFullYear() === today.getFullYear()
    && date.getMonth() === today.getMonth()
    && date.getDate() === today.getDate();
  if (sameDay) {
    return new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false }).format(date);
  }
  return new Intl.DateTimeFormat("zh-CN", { month: "2-digit", day: "2-digit" }).format(date);
}

function messageTime(message) {
  return message.source_received_at || message.received_at;
}

function simLabel(message) {
  if (message.message_type === "email") return message.recipient || "未提供";
  if (message.sim_slot && message.sim_phone) return `${message.sim_slot} · ${message.sim_phone}`;
  return message.sim_phone || message.sim_slot || message.sim_info || "未提供";
}

function filteredMessages() {
  const query = elements.searchInput.value.trim().toLocaleLowerCase("zh-CN");
  if (!query) return state.messages;
  return state.messages.filter((message) =>
    `${message.sender} ${message.tag || ""} ${message.subject || ""} ${message.content} ${message.verification_code || ""} ${simLabel(message)}`
      .toLocaleLowerCase("zh-CN").includes(query));
}

function markSelected(button, selected) {
  button.classList.toggle("is-selected", selected);
  button.setAttribute("aria-selected", String(selected));
  button.tabIndex = selected ? 0 : -1;
}

function selectMessage(button, openMobile = false) {
  const previous = elements.messageList.querySelector(".is-selected");
  if (previous) markSelected(previous, false);
  if (previous !== button) elements.detailPanel.scrollTop = 0;
  state.selectedId = Number(button.dataset.messageId);
  state.reading = true;
  markSelected(button, true);
  renderDetail();
  if (openMobile && window.matchMedia("(max-width: 760px)").matches) {
    document.body.classList.add("detail-open");
    elements.backButton.focus();
  } else button.focus();
}

elements.messageList.addEventListener("keydown", (event) => {
  const item = event.target.closest(".message-item");
  if (!item || event.altKey || event.ctrlKey || event.metaKey) return;
  const next = {
    ArrowDown: item.nextElementSibling,
    ArrowUp: item.previousElementSibling,
    Home: elements.messageList.firstElementChild,
    End: elements.messageList.lastElementChild,
  }[event.key];
  if (next === undefined) return;
  event.preventDefault();
  if (next) selectMessage(next);
});

function buildMessageItem(message) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "message-item";
  button.setAttribute("role", "option");
  button.dataset.messageId = message.id;
  markSelected(button, message.id === state.selectedId);

  const avatar = document.createElement("span");
  avatar.className = "message-avatar";
  avatar.append(senderIcon());

  const main = document.createElement("span");
  main.className = "message-main";
  const head = document.createElement("span");
  head.className = "message-head";
  const identity = document.createElement("span");
  identity.className = "message-identity";
  const sender = document.createElement("span");
  sender.className = "message-sender";
  sender.textContent = message.sender || "未知发送方";
  identity.append(sender);
  if (message.tag) {
    const tag = document.createElement("span");
    tag.className = "message-platform-tag";
    tag.textContent = message.tag;
    identity.append(tag);
  }
  const time = document.createElement("time");
  time.className = "message-time";
  time.textContent = shortDate(messageTime(message));
  head.append(identity, time);
  const preview = document.createElement("span");
  preview.className = "message-preview";
  const withoutTag = (text) => {
    const prefix = `【${message.tag}】`;
    return message.tag && text.startsWith(prefix) ? text.slice(prefix.length).trimStart() : text;
  };
  const content = withoutTag(message.content);
  const code = message.verification_code;
  // Keep short codes visible without repeating the same code and tag in one line.
  preview.textContent = code && !content.slice(0, 16 + code.length).includes(code)
    ? [`验证码 ${code}`, content.replace(code, "…")].filter(Boolean).join(" · ")
    : content;
  main.append(head);
  if (message.message_type === "email") {
    const recipient = document.createElement("span");
    recipient.className = "message-preview";
    recipient.textContent = `邮件 · ${message.recipient} · ${withoutTag(message.subject || "") || "无主题"}`;
    main.append(recipient);
  }
  if (preview.textContent) main.append(preview);

  const chevron = document.createElement("span");
  chevron.className = "message-chevron";
  chevron.append(chevronIcon());
  button.append(avatar, main, chevron);
  button.addEventListener("click", () => selectMessage(button, true));
  return button;
}

function renderListStatus() {
  const count = elements.messageList.childElementCount;
  const total = state.messages.length;
  const queryActive = Boolean(elements.searchInput.value.trim());
  elements.messageList.hidden = count === 0;
  elements.messageList.setAttribute("aria-busy", String(state.loading));
  elements.listEmpty.hidden = count !== 0;
  let title = "暂无消息";
  let hint = elements.autoRefresh.checked ? "有新消息时会自动显示" : "点击刷新查看新消息";
  if (state.loading && !total) {
    title = "正在读取消息…";
    hint = "";
  } else if (state.loadFailed && !total) {
    title = "消息读取失败";
    hint = "请点击刷新重试";
  } else if (queryActive) {
    title = "没有匹配结果";
    hint = state.hasMore ? "可继续加载更早的消息" : "请尝试其他关键词";
  }
  elements.listEmpty.querySelector("strong").textContent = title;
  elements.listEmpty.querySelector("span").textContent = hint;
  const parts = [`已加载 ${total} 条`];
  if (queryActive) parts.push(`匹配 ${count} 条`);
  if (state.loadFailed) parts.push("加载失败，请重试");
  else if (state.hasNewer) parts.push("有新消息");
  else if (state.loading && !total) parts[0] = "正在加载…";
  const summary = parts.join(" · ");
  if (elements.listFooter.textContent !== summary) elements.listFooter.textContent = summary;
  elements.loadMore.hidden = !state.hasMore;
  elements.loadMore.disabled = state.loading && !state.refreshing;
  elements.loadMore.textContent = queryActive ? "继续加载并搜索" : "加载更多";
  elements.refreshLabel.textContent = state.hasNewer ? "查看新消息" : "刷新";
  elements.refreshButton.classList.toggle("has-newer", state.hasNewer);
}

function renderDetail() {
  const selected = state.messages.find((message) => message.id === state.selectedId);
  const currentId = String(selected?.id ?? "");
  if (elements.detailCard.dataset.messageId !== currentId) clearCopyFeedback();
  elements.detailCard.dataset.messageId = currentId;
  elements.detailEmpty.hidden = Boolean(selected);
  elements.detailCard.hidden = !selected;
  if (!selected) {
    for (const field of [elements.detailTag, elements.detailSender, elements.detailSubject,
      elements.detailContent, elements.detailCode, elements.detailTime, elements.detailPhone,
      elements.detailSim, elements.detailDevice, elements.detailVersion]) field.textContent = "";
    document.body.classList.remove("detail-open");
    return;
  }
  elements.detailTagRow.hidden = !selected.tag;
  elements.detailTag.textContent = selected.tag || "";
  elements.detailSender.textContent = selected.sender || "未知发送方";
  elements.copySender.disabled = !selected.sender;
  const isEmail = selected.message_type === "email";
  elements.subjectRow.hidden = !isEmail;
  elements.detailSubject.textContent = selected.subject || "无主题";
  elements.receiverLabel.textContent = isEmail ? "接收邮箱" : "接收手机号";
  for (const element of [elements.detailSim, elements.detailDevice, elements.detailVersion]) {
    element.closest(".detail-row").hidden = isEmail;
  }
  elements.detailContent.textContent = selected.content;
  elements.verificationRow.hidden = !selected.verification_code;
  elements.detailCode.textContent = selected.verification_code || "";
  elements.detailTime.textContent = fullDate(messageTime(selected));
  elements.detailPhone.textContent = (isEmail ? selected.recipient : selected.sim_phone) || "未提供";
  elements.detailSim.textContent = selected.sim_slot
    || (selected.sim_phone ? "未提供" : selected.sim_info)
    || "未提供";
  elements.detailDevice.textContent = selected.device_name || "未提供";
  elements.detailVersion.textContent = selected.app_version || "未提供";
}

function render() {
  const list = elements.messageList;
  const messages = filteredMessages();
  if (!messages.some((message) => message.id === state.selectedId)) {
    state.selectedId = messages[0]?.id ?? null;
    elements.detailPanel.scrollTop = 0;
  }
  const focused = list.contains(document.activeElement);
  list.replaceChildren(...messages.map(buildMessageItem));
  renderListStatus();
  if (focused) list.querySelector(".is-selected")?.focus({ preventScroll: true });
  renderDetail();
}

async function copyText(value, successMessage) {
  const user = state.user;
  if (!value || !user) return;
  const attempt = ++copyAttempt;
  const isCurrent = () => state.user === user && copyAttempt === attempt;
  let timer;
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await Promise.race([
        navigator.clipboard.writeText(value),
        new Promise((_, reject) => { timer = window.setTimeout(reject, 2000); }),
      ]);
    } else {
      const textarea = document.createElement("textarea");
      textarea.value = value;
      textarea.setAttribute("readonly", "");
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.append(textarea);
      const focused = document.activeElement;
      try {
        textarea.select();
        if (!document.execCommand("copy")) throw new Error("copy_failed");
      } finally {
        textarea.remove();
        focused?.focus({ preventScroll: true });
      }
    }
    if (isCurrent()) showToast(successMessage, "copy");
  } catch {
    if (isCurrent()) {
      const source = value === elements.detailCode.textContent ? elements.detailCode : elements.detailSender;
      if (value === source.textContent) window.getSelection?.()?.selectAllChildren(source);
      showToast("复制失败，请手动复制", "copy");
    }
  } finally {
    window.clearTimeout(timer);
  }
}

function resetListScroll() {
  elements.messageList.scrollTop = 0;
  elements.inboxPanel.scrollTop = 0;
}

function readingHistory() {
  return state.reading || state.messages.length > PAGE_SIZE || elements.searchInput.value.trim() !== ""
    || elements.inboxPanel.scrollTop > 0 || elements.messageList.scrollTop > 0 || elements.detailPanel.scrollTop > 0
    || elements.messageList.contains(document.activeElement) || elements.detailPanel.contains(document.activeElement);
}

async function fetchMessages({ append = false, quiet = false } = {}) {
  if (!state.user || (state.loading && (quiet || (append && !state.refreshing)))) return false;
  state.requestController?.abort();
  const controller = new AbortController();
  state.requestController = controller;
  state.loading = true;
  state.refreshing = quiet;
  state.loadFailed = false;
  renderListStatus();
  if (!quiet) elements.refreshButton.classList.add("is-loading");
  const beforeId = append ? state.messages.at(-1)?.id : null;
  const newest = state.messages[0]?.id;
  const afterId = quiet && readingHistory() ? newest : null;
  try {
    const payload = await requestJson(apiUrl({ beforeId, afterId }), { controller });
    if (controller !== state.requestController || !state.user) return false;
    if (!Array.isArray(payload.messages)) throw new Error("invalid_response");
    const incoming = payload.messages.slice(0, PAGE_SIZE);
    if (beforeId) {
      state.messages.push(...incoming.filter((message) => message.id < beforeId));
      state.hasMore = payload.messages.length > PAGE_SIZE;
      render();
    } else if (quiet && newest && (afterId || readingHistory())) {
      // A selection may also have been made while the first-page request was in flight.
      state.hasNewer = incoming.some((message) => message.id > newest);
    } else {
      state.hasNewer = false;
      state.hasMore = payload.messages.length > PAGE_SIZE;
      if (!quiet || incoming[0]?.id !== newest) {
        state.messages = incoming;
        state.reading = false;
        state.selectedId = null;
        resetListScroll();
        render();
      }
    }
    setServiceState(true);
    updateRecipients();
    if (!append) fetchMailboxStatus();
    return true;
  } catch (error) {
    if (error.name === "AbortError" || controller !== state.requestController) return false;
    if (error.message === "unauthorized") {
      showLogin("登录已过期，请重新登录");
    } else {
      state.loadFailed = true;
      setServiceState(false);
      if (!quiet) showToast(error.message === "authorization_service_unavailable"
        ? "授权服务暂时不可用，请稍后刷新" : "消息读取失败，请重试");
    }
    return false;
  } finally {
    if (controller === state.requestController) {
      state.loading = false;
      state.refreshing = false;
      state.requestController = null;
      elements.refreshButton.classList.remove("is-loading");
      renderListStatus();
    }
  }
}

function updateRecipients() {
  const filter = elements.recipientFilter;
  const selected = filter.value;
  const addresses = new Set(state.mailboxAddresses);
  for (const message of state.messages) {
    if (message.recipient) addresses.add(message.recipient);
  }
  if (selected) addresses.add(selected);
  const sorted = [...addresses].sort();
  if (filter.options.length === sorted.length + 1 &&
      sorted.every((address, index) => filter.options[index + 1].value === address)) return;
  filter.replaceChildren(new Option("全部邮箱", ""), ...sorted.map((address) => new Option(address, address)));
  filter.value = selected;
}

function stopMailboxStatus() {
  state.statusController?.abort();
  state.statusController = null;
}

async function fetchMailboxStatus() {
  // Polling must not restart a slow status request before it can finish.
  if (elements.inboxView.hidden || state.statusController) return;
  const controller = new AbortController();
  state.statusController = controller;
  try {
    const payload = await requestJson(relativeUrl("v1/mailboxes"), { controller });
    if (!state.user || controller !== state.statusController) return;
    const accounts = payload.mailboxes;
    state.mailboxAddresses = accounts.map((account) => account.address);
    updateRecipients();
    elements.mailboxStatus.hidden = !accounts.length;
    const failed = accounts.filter((account) => account.last_error).length;
    const pending = accounts.filter((account) => !account.last_success_at && !account.last_error).length;
    const skipped = accounts.reduce((sum, account) => sum + (account.skipped_count || 0), 0);
    const parts = [`${accounts.length} 个邮箱`];
    if (failed) parts.push(`${failed} 个同步异常`);
    if (pending) parts.push(`${pending} 个等待首次同步`);
    if (!pending && !failed) parts.push("同步正常");
    if (skipped) parts.push(`已跳过 ${skipped} 封超大邮件`);
    elements.mailboxStatus.classList.toggle("is-error", failed > 0);
    elements.mailboxStatus.textContent = parts.join(" · ");
  } catch (error) {
    if (!state.user || controller !== state.statusController) return;
    if (error.message === "unauthorized") {
      showLogin("登录已过期，请重新登录");
      return;
    }
    elements.mailboxStatus.classList.add("is-error");
    elements.mailboxStatus.hidden = false;
    elements.mailboxStatus.textContent = "邮箱同步状态暂时不可用";
  } finally {
    if (controller === state.statusController) state.statusController = null;
  }
}

function startAutoRefresh() {
  stopAutoRefresh();
  if (!state.user || elements.inboxView.hidden || !elements.autoRefresh.checked) return;
  state.refreshTimer = window.setInterval(() => fetchMessages({ quiet: true }), REFRESH_INTERVAL_MS);
}

function stopAutoRefresh() {
  if (state.refreshTimer) window.clearInterval(state.refreshTimer);
  state.refreshTimer = null;
}

elements.feishuLogin.addEventListener("click", () => {
  setLoginError();
  setLoginLoading(true);
  window.location.assign(relativeUrl("auth/login"));
});

elements.logoutButton.addEventListener("click", async () => {
  const user = state.user;
  if (!user || mailState.busy || !confirmMailDiscard()) return;
  setMailBusy(true);
  try {
    await requestJson(relativeUrl("auth/logout"), { method: "POST" });
    if (state.user === user) showLogin();
  } catch (error) {
    if (state.user !== user) return;
    if (error.message === "unauthorized") showLogin();
    else showToast("退出失败，请稍后重试");
  } finally {
    if (state.user === user) setMailBusy(false);
  }
});
elements.refreshButton.addEventListener("click", () => fetchMessages());
elements.autoRefresh.addEventListener("change", () => {
  startAutoRefresh();
  renderListStatus();
});
elements.searchInput.addEventListener("input", () => {
  resetListScroll();
  render();
});
function reloadFilteredMessages() {
  state.messages = [];
  state.selectedId = null;
  state.hasMore = false;
  state.hasNewer = false;
  state.reading = false;
  state.loadFailed = false;
  resetListScroll();
  render();
  fetchMessages();
}
elements.messageType.addEventListener("change", () => {
  if (elements.messageType.value !== "email") elements.recipientFilter.value = "";
  reloadFilteredMessages();
});
elements.recipientFilter.addEventListener("change", () => {
  if (elements.recipientFilter.value) elements.messageType.value = "email";
  reloadFilteredMessages();
});
elements.loadMore.addEventListener("click", () => fetchMessages({ append: true }));
elements.backButton.addEventListener("click", () => {
  clearCopyFeedback();
  document.body.classList.remove("detail-open");
  const selected = elements.messageList.querySelector(".is-selected");
  if (selected) selected.focus();
});
elements.copySender.addEventListener("click", () =>
  copyText(elements.detailSender.textContent, "发送方已复制"));
elements.detailCode.addEventListener("click", () =>
  copyText(elements.detailCode.textContent, "验证码已复制"));

// Clear private data before a history snapshot and verify every restored page.
window.addEventListener("pagehide", () => showLogin());
window.addEventListener("pageshow", async () => {
  const version = ++state.sessionVersion;
  const query = new URLSearchParams(window.location.search);
  const loginErrors = new Map([
    ["access_denied", "当前账号无权访问，请联系管理员开通权限。"],
    ["expired", "登录链接已失效，请重新登录。"],
    ["unavailable", "登录服务暂时不可用，请稍后重试。"],
  ]);
  const loginError = query.has("login_error")
    ? loginErrors.get(query.get("login_error")) || "登录失败，请重试。" : "";
  if (query.has("login_error")) window.history.replaceState({}, "", window.location.pathname);
  setLoginLoading(true);
  try {
    const session = await requestJson(relativeUrl("auth/session"));
    if (version !== state.sessionVersion) return;
    if (!session.user) throw new Error("invalid_response");
    showInbox(session.user);
  } catch (error) {
    if (version !== state.sessionVersion) return;
    showLogin(error.message === "unauthorized" ? loginError : "暂时无法确认登录状态，请稍后刷新");
  }
});
