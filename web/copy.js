"use strict";

const elements = Object.fromEntries(["title", "status", "message", "source", "receiver", "subject", "code", "login", "retry"]
  .map((id) => [id, document.getElementById(id)]));
const copyButton = document.getElementById("copy-code");
const ids = new URLSearchParams(window.location.search).getAll("message_id");
const messageId = ids.length === 1 ? ids[0] : "";
let pendingRead = null;
let needsRead = true;
let autoCopy = true;
let revision = 0;

function setStatus(text, state = "") {
  elements.status.textContent = text;
  elements.status.dataset.state = state;
}

function clearMessage() {
  revision++;
  elements.message.hidden = true;
  elements.source.open = false;
  elements.title.textContent = "验证码";
  copyButton.disabled = true;
  copyButton.textContent = "复制验证码";
  for (const id of ["code", "receiver", "subject"]) elements[id].textContent = "";
}

function selectCode() {
  try {
    const selection = window.getSelection();
    selection.selectAllChildren(elements.code);
    return selection;
  } catch {
    return null;
  }
}

// Some in-app browsers support only synchronous copy during a tap.
function copySelection() {
  if (typeof document.execCommand !== "function") return false;
  const selection = selectCode();
  if (!selection) return false;
  try {
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    selection.removeAllRanges();
  }
}

async function copyCurrentCode(manual) {
  if (copyButton.disabled || elements.message.hidden || document.hidden) return;
  const current = revision;
  const code = elements.code.textContent;
  const restoreFocus = manual && document.activeElement === copyButton;
  let timer;
  copyButton.disabled = true;
  setStatus("正在复制…");
  try {
    if (!document.hasFocus()) throw new Error("not_focused");
    if (!copySelection()) {
      if (!window.isSecureContext || !navigator.clipboard?.writeText) throw new Error("clipboard_unavailable");
      await Promise.race([
        navigator.clipboard.writeText(code),
        new Promise((_, reject) => { timer = window.setTimeout(reject, 1500); }),
      ]);
    }
    if (current !== revision) return;
    copyButton.textContent = "再次复制";
    setStatus("已复制到剪贴板", "success");
  } catch {
    if (current !== revision) return;
    copyButton.textContent = "复制验证码";
    if (manual) {
      elements.code.focus({ preventScroll: true });
      selectCode();
      setStatus("请长按或选中验证码，手动复制。");
    } else {
      setStatus("未能自动复制，请点击按钮。");
    }
  } finally {
    window.clearTimeout(timer);
    if (current === revision) {
      copyButton.disabled = false;
      if (restoreFocus && document.activeElement === document.body) copyButton.focus({ preventScroll: true });
    }
  }
}

function showMessage(message) {
  const code = message.verification_code;
  if (code === "") {
    setStatus("这条消息未识别到唯一验证码。");
    return;
  }
  if (typeof code !== "string" || !/^[A-Za-z0-9]{4,32}$/.test(code)) throw new Error("invalid_code");

  const email = message.message_type === "email";
  elements.title.textContent = email ? "邮箱验证码" : "短信验证码";
  elements.code.textContent = code;
  elements.code.classList.toggle("long", code.length > 8);
  const receiver = email ? message.recipient : message.sim_phone || message.sim_slot;
  const label = email ? "接收邮箱" : message.sim_phone ? "接收号码" : "接收卡槽";
  elements.receiver.textContent = receiver ? label + "：" + receiver : "";
  elements.subject.textContent = message.subject ? "邮件主题：" + message.subject
    : message.sender ? "发送方：" + message.sender : "";
  elements.source.hidden = !receiver && !elements.subject.textContent;
  elements.message.hidden = false;
  copyButton.disabled = false;
  if (autoCopy) {
    autoCopy = false;
    copyCurrentCode(false);
  } else {
    setStatus("");
  }
}

async function readMessage() {
  if (pendingRead || document.hidden) return;
  needsRead = false;
  if (!/^[1-9][0-9]{0,17}$/.test(messageId)) {
    setStatus("链接无效，请返回收件箱。", "error");
    return;
  }
  clearMessage();
  elements.login.hidden = true;
  elements.retry.hidden = true;
  setStatus("正在读取…");
  const request = new AbortController();
  pendingRead = request;
  const timer = window.setTimeout(() => request.abort(), 30000);
  try {
    const response = await fetch(new URL("v1/messages/" + messageId + "/code", window.location.href), {
      cache: "no-store", mode: "same-origin", redirect: "error", signal: request.signal,
    });
    if (pendingRead !== request) return;
    if (response.status === 401) {
      setStatus("登录后将自动返回本页。");
      elements.login.href = "auth/login?copy_message_id=" + messageId;
      elements.login.hidden = false;
      elements.retry.hidden = false;
      return;
    }
    if (response.status === 403 || response.status === 404) {
      setStatus(response.status === 403 ? "当前账号无权读取这条消息。" : "消息不存在，请返回收件箱。", "error");
      return;
    }
    if (!response.ok) throw new Error("read_failed");
    const payload = await response.json();
    if (pendingRead !== request) return;
    const id = payload?.message?.id;
    if (payload?.ok !== true || !(id === messageId || (Number.isSafeInteger(id) && String(id) === messageId))) {
      throw new Error("wrong_message");
    }
    showMessage(payload.message);
  } catch {
    if (pendingRead !== request) return;
    clearMessage();
    setStatus(request.signal.aborted ? "读取超时，请重试。" : "暂时无法读取，请稍后重试。", "error");
    elements.retry.hidden = false;
  } finally {
    window.clearTimeout(timer);
    if (pendingRead === request) pendingRead = null;
  }
}

// Re-check access after leaving the page without overwriting a newer clipboard.
function suspend() {
  if (!pendingRead && elements.message.hidden && elements.login.hidden) return;
  needsRead = true;
  pendingRead?.abort();
  pendingRead = null;
  clearMessage();
  setStatus("正在读取…");
}

function resume() {
  if (needsRead) readMessage();
}

copyButton.addEventListener("click", () => copyCurrentCode(true));
elements.retry.addEventListener("click", readMessage);
document.addEventListener("visibilitychange", () => document.hidden ? suspend() : resume());
window.addEventListener("pagehide", suspend);
window.addEventListener("pageshow", resume);
window.addEventListener("focus", resume);
resume();
