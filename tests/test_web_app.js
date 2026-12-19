// Run with node --test tests/test_web_app.js. No network, browser or packages.
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../web/app.js"), "utf8");
const html = fs.readFileSync(path.join(__dirname, "../web/index.html"), "utf8");
const message = (id) => ({ id, sender: "sender", content: "message-" + id, verification_code: "Ab" + id });
const response = (body, status = 200) => ({ status, ok: status === 200, json: async () => body });
const page = (messages, more = false) => response({ ok: true, messages, has_more: more });
const settled = () => new Promise((resolve) => setImmediate(resolve));

// Exercise the actual handlers with a small DOM stand-in and controlled response order.
function browser() {
  const document = {};
  class Element {
    value = "";
    textContent = "";
    dataset = {};
    listeners = {};
    children = [];
    style = {};
    classList = Object.assign(new Set(), {
      remove(name) { this.delete(name); },
      toggle(name, on) { if (on) this.add(name); else this.delete(name); },
    });
    get options() { return this.children; }
    get childElementCount() { return this.children.length; }
    addEventListener(name, listener) { this.listeners[name] = listener; }
    setAttribute(name, value) { this[name] = value; }
    removeAttribute(name) { delete this[name]; }
    append(...nodes) { this.children.push(...nodes); }
    replaceChildren(...nodes) { this.children = nodes; }
    contains(node) { return this.children.includes(node); }
    focus() { document.activeElement = this; }
    querySelector(selector) {
      if (selector === ".is-selected") return this.children.find((item) => item.classList.has("is-selected"));
      return this[selector] ??= new Element();
    }
    closest() { return this; }
    scrollIntoView() {}
    select() { this.focus(); }
    remove() { document.body.children = document.body.children.filter((item) => item !== this); }
    reset() { for (const field of Object.values(this.elements)) field.value = ""; }
  }
  const fields = Object.fromEntries([...html.matchAll(/<(?:input|select) [^>]*name="([^"]+)"/g)]
    .map(([, name]) => [name, new Element()]));
  Object.assign(document, {
    body: new Element(),
    querySelector(selector) {
      if (selector.startsWith("#")) assert.ok(html.includes('id="' + selector.slice(1) + '"'), selector);
      const node = new Element();
      if (selector === "#mail-form") node.elements = fields;
      return node;
    },
    querySelectorAll: () => [],
    createElement: () => new Element(),
    createElementNS: () => new Element(),
    execCommand: () => false,
  });
  const window = Object.assign(new Element(), {
    location: new URL("https://relay.invalid/sms-relay/"),
    matchMedia: () => ({ matches: false }),
    confirm: () => true,
    setInterval() { return 1; }, clearInterval() {}, setTimeout() {}, clearTimeout() {},
  });
  const requests = [];
  const context = {
    window, document, navigator: {}, URL, URLSearchParams, AbortController,
    Option: class { constructor(text, value) { this.value = value; } },
    FormData: class { constructor() { return Object.entries(fields).map(([name, field]) => [name, field.value]); } },
    async fetch(url, options) {
      assert.equal(url.origin, window.location.origin);
      assert.equal(options.cache, "no-store");
      if (url.pathname.endsWith("/v1/mailboxes")) return context.status;
      requests.push({ url, options });
      return context.reply;
    },
    status: response({ ok: true, mailboxes: [] }),
  };
  const ui = vm.runInNewContext(script + "\n({ state, elements, mailState, fetchMessages, render, copyText })", context);
  ui.state.user = { name: "Example" };
  return { ...ui, context, document, fields, window, requests };
}

test("a quiet refresh preserves history until the reader requests the latest page", async () => {
  const { context, elements, state, fetchMessages, requests } = browser();
  context.reply = page(Array.from({ length: 51 }, (_, i) => message(60 - i)));
  await fetchMessages();
  assert.equal(state.messages.length, 50);
  assert.equal(elements.loadMore.hidden, false);
  context.reply = page([message(10), message(9)]);
  await fetchMessages({ append: true });
  assert.equal(requests[1].url.searchParams.get("before_id"), "11");
  const old = elements.messageList.children.at(-1);
  old.listeners.click();
  assert.equal(old.tabIndex, 0);
  context.reply = page([message(61)], true);
  await fetchMessages({ quiet: true });
  assert.equal(requests[2].url.searchParams.get("after_id"), "60");
  assert.equal(requests[2].url.searchParams.get("limit"), "1");
  assert.equal(state.messages.length, 52);
  assert.equal(state.messages[0].id, 60);
  assert.equal(state.selectedId, 9);
  assert.equal(elements.detailCode.textContent, "Ab9");
  assert.equal(elements.loadMore.hidden, true);
  assert.equal(elements.refreshLabel.textContent, "查看新消息");
  context.reply = page(Array.from({ length: 51 }, (_, i) => message(200 - i)));
  await elements.refreshButton.listeners.click();
  assert.equal(requests[3].url.searchParams.has("after_id"), false);
  assert.equal(state.messages.length, 50);
  assert.equal(state.selectedId, 200);
  assert.equal(elements.refreshLabel.textContent, "刷新");
  assert.equal(elements.loadMore.hidden, false);
});

test("a selection made during a quiet refresh keeps its original details", async () => {
  const { context, elements, state, fetchMessages } = browser();
  context.reply = page([message(3), message(2)]);
  await fetchMessages();
  context.reply = page([message(4), message(3), message(2)]);
  const pending = fetchMessages({ quiet: true });
  elements.messageList.children[0].listeners.click();
  await pending;
  assert.equal(state.selectedId, 3);
  assert.equal(elements.detailCode.textContent, "Ab3");
  assert.equal(elements.refreshLabel.textContent, "查看新消息");
});

test("short-viewport scrolling holds the page and a slow mailbox poll can finish", async () => {
  const { context, elements, state, fetchMessages } = browser();
  let finishStatus;
  context.status = new Promise((resolve) => { finishStatus = resolve; });
  context.reply = page([message(7)]);
  await fetchMessages();
  const pending = state.statusController;
  elements.inboxPanel.scrollTop = 80;
  context.reply = page([message(8)]);
  await fetchMessages({ quiet: true });
  assert.equal(state.statusController, pending);
  assert.equal(state.selectedId, 7);
  assert.equal(elements.inboxPanel.scrollTop, 80);
  finishStatus(response({ ok: true, mailboxes: [{ address: "a@example.invalid", last_error: "mailbox_sync_failed" }] }));
  await settled();
  assert.equal(elements.mailboxStatus.classList.has("is-error"), true);
  await elements.refreshButton.listeners.click();
  assert.equal(elements.inboxPanel.scrollTop, 0);
  assert.equal(state.selectedId, 8);
});

test("idle refresh remains bounded and an older-page request can supersede it", async () => {
  const { context, elements, state, fetchMessages } = browser();
  context.reply = page(Array.from({ length: 51 }, (_, i) => message(60 - i)));
  await fetchMessages();
  context.reply = page(Array.from({ length: 51 }, (_, i) => message(61 - i)));
  await fetchMessages({ quiet: true });
  assert.equal(state.messages.length, 50);
  assert.equal(state.selectedId, 61);
  let resolve;
  context.reply = new Promise((done) => { resolve = done; });
  const pending = fetchMessages({ quiet: true });
  assert.equal(elements.loadMore.disabled, false);
  context.reply = page([message(11)]);
  await elements.loadMore.listeners.click();
  resolve(page([message(62)]));
  await pending;
  assert.equal(state.messages.at(-1).id, 11);
  assert.equal(state.selectedId, 61);
  assert.equal(elements.loadMore.hidden, true);
});

test("search restricts details, clears stale codes and can load earlier matches", async () => {
  const { context, elements, state, render, fetchMessages } = browser();
  state.messages = [message(20), message(19)];
  state.hasMore = true;
  render();
  elements.searchInput.value = "message-19";
  elements.searchInput.listeners.input();
  assert.equal(state.selectedId, 19);
  elements.searchInput.value = "message-18";
  elements.searchInput.listeners.input();
  assert.equal(elements.detailCode.textContent, "");
  assert.equal(elements.detailCard.hidden, true);
  assert.equal(elements.loadMore.hidden, false);
  context.reply = page([message(18)]);
  await fetchMessages({ append: true });
  assert.equal(elements.detailCode.textContent, "Ab18");
  assert.equal(elements.loadMore.hidden, true);
});

test("keyboard navigation moves focus and resets the long-message scroll position", () => {
  const { elements, state, document, render } = browser();
  state.messages = [message(9), message(8)];
  render();
  const [first, next] = elements.messageList.children;
  first.nextElementSibling = next;
  elements.detailPanel.scrollTop = 300;
  elements.messageList.listeners.keydown({ target: first, key: "ArrowDown", preventDefault() {} });
  assert.equal(document.activeElement, next);
  assert.equal(first.tabIndex, -1);
  assert.equal(next.tabIndex, 0);
  assert.equal(elements.detailPanel.scrollTop, 0);
  assert.equal(elements.detailCode.textContent, "Ab8");
});

test("filter changes discard stale replies and switching to all clears the recipient", async () => {
  const { context, elements, state, fetchMessages, requests } = browser();
  let resolve;
  context.reply = new Promise((done) => { resolve = done; });
  elements.recipientFilter.value = "a@example.invalid";
  const pending = fetchMessages();
  context.reply = page([message(3)]);
  elements.messageType.value = "";
  elements.messageType.listeners.change();
  resolve(response({}, 401));
  await pending;
  await settled();
  assert.equal(requests[1].url.searchParams.has("recipient"), false);
  assert.equal(state.selectedId, 3);
  assert.ok(state.user);
});

test("mailbox status rejection clears sensitive DOM, query, form and account data", async () => {
  const { context, state, elements, fields, fetchMessages, mailState } = browser();
  context.status = response({}, 401);
  context.reply = page([message(11)]);
  fields.password.value = "synthetic";
  elements.searchInput.value = "Ab11";
  mailState.accounts = [{ address: "a@example.invalid" }];
  await fetchMessages();
  await settled();
  assert.equal(state.user, null);
  assert.equal(state.messages.length, 0);
  assert.equal(mailState.accounts.length, 0);
  assert.equal(elements.detailCode.textContent, "");
  assert.equal(elements.searchInput.value, "");
  assert.equal(fields.password.value, "");
  assert.equal(elements.loginView.hidden, false);
});

test("history restores recheck sessions, invalid logout responses do not fake success", async () => {
  const { context, elements, state, window, requests } = browser();
  context.reply = response(null);
  await elements.logoutButton.listeners.click();
  assert.ok(state.user);
  assert.match(elements.toast.textContent, /退出失败/);
  window.listeners.pagehide();
  assert.equal(state.user, null);
  context.reply = response({}, 503);
  await window.listeners.pageshow();
  assert.match(elements.loginError.textContent, /暂时无法/);
  context.reply = response({}, 401);
  await window.listeners.pageshow();
  assert.equal(requests.filter(({ url }) => url.pathname.endsWith("/auth/session")).length, 2);
  assert.equal(elements.loginError.hidden, true);
});

test("mailbox validation focuses the password in the right section and guards unsaved edits", async () => {
  const { context, elements, fields, document, window, mailState, requests } = browser();
  const values = { id: "work", address: "a@EXAMPLE.INVALID", host: "imap.example.invalid",
    folder: "INBOX", port: "993", smtp_port: "465" };
  for (const [name, value] of Object.entries(values)) fields[name].value = value;
  mailState.editingId = values.id;
  mailState.dirty = true;
  window.confirm = () => false;
  await elements.logoutButton.listeners.click();
  assert.equal(requests.length, 0);
  context.reply = response({ error: "smtp_password_required" }, 400);
  await elements.mailForm.listeners.submit({ preventDefault() {}, submitter: elements.mailSaveOnly });
  assert.equal(JSON.parse(requests[0].options.body).address, "a@example.invalid");
  assert.equal(elements.mailAdvanced.open, true);
  assert.equal(document.activeElement, fields.smtp_password);
  assert.equal(mailState.dirty, true);
  assert.equal(mailState.busy, false);
});

test("an accepted save followed by a rejected test keeps an editable ID and masks both secrets", async () => {
  const { context, elements, fields, mailState, document } = browser();
  const values = { id: "work", address: "a@example.invalid", host: "imap.example.invalid",
    password: "synthetic", smtp_password: "synthetic", folder: "INBOX", port: "993", smtp_port: "465" };
  for (const [name, value] of Object.entries(values)) fields[name].value = value;
  fields.password.type = "text";
  const responses = [response({ ok: true, mailboxes: [{ id: "work", address: values.address }] }),
    response({ error: "mailbox_auth_failed" }, 502)];
  context.fetch = async () => responses.shift();
  await elements.mailForm.listeners.submit({ preventDefault() {}, submitter: elements.mailSave });
  assert.equal(responses.length, 0);
  assert.equal(mailState.editingId, "work");
  assert.equal(mailState.busy, false);
  assert.equal(fields.password.type, "password");
  assert.equal(fields.password.value, "");
  assert.equal(fields.smtp_password.value, "");
  assert.equal(document.activeElement, fields.password);
  assert.match(elements.mailFormError.textContent, /配置已保存/);
});

test("a timed-out request releases loading state and offers a retry", async () => {
  const { context, window, fetchMessages, state, elements } = browser();
  let expire;
  window.setTimeout = (callback) => { expire = callback; };
  context.fetch = (url, { signal }) => new Promise((resolve, reject) => {
    signal.addEventListener("abort", () => reject(signal.reason));
  });
  const pending = fetchMessages();
  expire();
  assert.equal(await pending, false);
  assert.equal(state.loading, false);
  assert.equal(state.loadFailed, true);
  assert.match(elements.listFooter.textContent, /重试/);
});

test("failed legacy copy removes the transient textarea and restores focus", async () => {
  const { document, elements, copyText } = browser();
  elements.detailCode.focus();
  await copyText("Ab12", "已复制");
  assert.equal(document.body.children.length, 0);
  assert.equal(document.activeElement, elements.detailCode);
  assert.match(elements.toast.textContent, /复制失败/);
});

test("copy feedback belongs to the selected message even if the clipboard is slow", async () => {
  const { context, window, elements, copyText, state, render } = browser();
  state.messages = [message(2), message(1)];
  render();
  window.isSecureContext = true;
  context.navigator.clipboard = { writeText: async () => {} };
  await copyText("Ab2", "已复制");
  assert.equal(elements.toast.hidden, false);
  let complete;
  context.navigator.clipboard.writeText = () => new Promise((resolve) => { complete = resolve; });
  const pending = copyText("Ab2", "已复制");
  elements.messageList.children[1].listeners.click();
  assert.equal(elements.toast.hidden, true);
  complete();
  await pending;
  assert.equal(elements.toast.hidden, true);
  assert.equal(elements.toast.textContent, "");
});
