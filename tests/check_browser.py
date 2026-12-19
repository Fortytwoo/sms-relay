"""Opt-in Chromium integration check using only synthetic loopback fixtures.

Requires Playwright and a local Chromium build. The regular unittest suite
remains standard-library only. Use --output for synthetic viewport captures.
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from playwright.sync_api import expect, sync_playwright  # noqa: E402

from app import RelayHandler, RelayServer  # noqa: E402
from central_auth import CentralAuthUnavailable  # noqa: E402
from mail_receiver import MailboxLoginError  # noqa: E402
from test_app import FakeCentralAuth, READ_API_KEY, WRITE_API_KEY  # noqa: E402

PREFIX = "/sms-relay/"
LONG_CODE = "aBcDe12345XyZ67890AbCdEf01234567"
LONG_ADDRESS = "operations-notifications-for-a-very-long-mailbox-address@example.test"


class LoopbackHandler(RelayHandler):
    """Emulate just the public path prefix normally removed by the proxy."""

    def parse_request(self):
        if not super().parse_request():
            return False
        if self.path.startswith(PREFIX):
            self.path = "/" + self.path[len(PREFIX):]
        return True

    def log_message(self, fmt, *args):
        pass


class LoginFixture(FakeCentralAuth):
    def authorization_url(self, state, code_challenge):
        assert len(code_challenge) == 43
        return PREFIX + "auth/callback?" + urlencode({
            "state": state, "iss": self.issuer, "code": "fixture-code",
        })


def seed(server):
    for i, address in enumerate(("team@example.test", LONG_ADDRESS)):
        server.mailbox_config.save({
            "address": address, "password": "fixture-only", "id": f"box-{i}",
            "host": "imap.exmail.qq.com" if not i else "imap.example.test",
        }, apply=server.set_mail_accounts)
    a, b = server.mail_receiver.accounts
    server.mail_receiver._update(a, last_success_at="2026-12-19T11:15:00Z")
    server.mail_receiver._update(b, last_error="mailbox_auth_failed")
    for i in range(67):
        server.ingest_message({
            "sender": "通知中心", "content": "【物流】" + ("历史查找" if not i else "包裹送达") + f" {i}",
            "received_at": f"2026-12-19 15:{i % 60:02d}:00",
        })
    server.ingest_message({
        "type": "email", "sender": LONG_ADDRESS, "recipient": LONG_ADDRESS,
        "subject": "【数据平台】导出文件已准备好", "content": "文件提取码：" + LONG_CODE,
        "source_message_id": "fixture-mail-1", "received_at": "2026-12-19 17:30:00",
    })
    server.ingest_message({
        "type": "email", "sender": "service@example.test", "recipient": "team@example.test",
        "subject": "【协作平台】登录验证", "content": "本次验证码是 a7C91d，请勿转发。",
        "source_message_id": "fixture-mail-2", "received_at": "2026-12-19 17:36:00",
    })
    server.ingest_message({
        "sender": "10690000", "content": "【商城】验证码 362815，5 分钟内有效。",
        "received_at": "2026-12-19 17:38:00", "sim_info": "SIM1", "device": "测试设备", "app_version": "1.1.1",
    })


def check(page, server, base, output, receive):
    loc = page.locator
    viewports = [(1440, 900), (1024, 768), (761, 640), (390, 844), (320, 568)]

    def viewport(width, height):
        page.set_viewport_size({"width": width, "height": height})

    def capture(label):
        page.evaluate("document.fonts.ready")
        overflow = page.evaluate("""() => [...document.querySelectorAll(
            'html, body, main, .inbox-panel, .detail-panel, .detail-card, .mail-editor, .mail-account-card, #code, #detail-code'
        )].filter(e => e.clientWidth && e.scrollWidth > e.clientWidth+1)
            .map(e => [e.id || e.className || e.tagName, e.clientWidth, e.scrollWidth])""")
        if output:
            page.screenshot(path=output / f"{label}-{page.viewport_size['width']}.png", animations="disabled")
        assert not overflow, (label, page.viewport_size, overflow)

    page.goto(base)
    expect(loc("#feishu-login")).to_be_enabled()
    for w, h in viewports:
        viewport(w, h)
        capture("login")
        assert loc("#feishu-login").bounding_box()["y"] >= 0
    viewport(*viewports[0])
    page.goto(base + "auth/callback?code=fixture&state=expired")
    expect(loc("#login-error")).to_have_text("登录链接已失效，请重新登录。")
    expect(page).to_have_url(base)
    with patch.object(server.auth_client, "authorization_url", side_effect=CentralAuthUnavailable):
        loc("#feishu-login").click()
        expect(loc("#login-error")).to_have_text("登录服务暂时不可用，请稍后重试。")
    with patch.object(server.auth_client, "introspect", return_value={"active": False}):
        loc("#feishu-login").click()
        expect(loc("#login-error")).to_contain_text("当前账号无权访问")
        expect(page).to_have_url(base)
        capture("access-denied")
    loc("#feishu-login").click()
    expect(loc(".message-item")).to_have_count(50)
    expect(loc("#mailbox-status")).to_contain_text("2 个邮箱")
    expect(loc("#detail-code")).to_have_text("362815")
    loc("#detail-code").click()
    expect(loc("#toast")).to_have_text("验证码已复制")
    assert page.evaluate("window.fixtureCopy") == "362815"
    loc(".message-item").first.focus()
    page.keyboard.press("ArrowDown")
    expect(loc("#detail-code")).to_have_text("a7C91d")
    expect(loc("#toast")).to_be_hidden()
    page.keyboard.press("Home")
    for w, h in viewports:
        viewport(w, h)
        capture("inbox")
        loc(".message-item").nth(2).click()
        expect(loc("#detail-code")).to_have_text(LONG_CODE)
        expect(loc("#copy-sender")).to_be_visible()
        capture("detail")
        if w <= 760:
            loc("#back-button").click()
            expect(loc(".message-item").nth(2)).to_be_focused()
        loc(".message-item").first.click()
        if w <= 760:
            loc("#back-button").click()
    viewport(*viewports[0])
    loc("#search-input").fill("历史查找")
    expect(loc("#detail-card")).to_be_hidden()
    expect(loc("#load-more")).to_be_visible()
    loc("#load-more").click()
    expect(loc("#detail-content")).to_contain_text("历史查找")
    server.ingest_message({"sender": "通知中心", "content": "【提醒】新消息已到达"})
    # Exercise the real 15-second timer and preserve the historical selection.
    expect(loc("#refresh-label")).to_have_text("查看新消息", timeout=22000)
    expect(loc("#detail-content")).to_contain_text("历史查找")
    loc("#search-input").fill("")
    loc("#refresh-button").click()
    expect(loc("#detail-content")).to_contain_text("新消息已到达")
    loc("#recipient-filter").select_option(LONG_ADDRESS)
    expect(loc("#message-type")).to_have_value("email")
    expect(loc(".message-item")).to_have_count(1)
    expect(loc("#detail-phone")).to_have_text(LONG_ADDRESS)

    loc("#mail-settings-nav").click()
    expect(loc(".mail-account-card")).to_have_count(2)
    for w, h in viewports:
        viewport(w, h)
        capture("mailboxes")
    loc("#mail-add").click()
    expect(loc("#mail-editor")).to_be_visible()
    for w, h in viewports:
        viewport(w, h)
        capture("add")
    loc("#mail-advanced summary").click()
    loc('[name="start_from"]').select_option("all")
    loc("#mail-advanced summary").click()
    expect(loc("#mail-history-warning")).to_be_visible()
    loc("#mail-advanced summary").click()
    loc('[name="start_from"]').select_option("latest")
    loc("#mail-advanced summary").click()
    expect(loc("#mail-history-warning")).to_be_hidden()
    loc("#mail-address").fill("new@example.test")
    loc("#mail-password").fill("fixture-placeholder")
    loc("#mail-password-toggle").click()
    expect(loc("#mail-password")).to_have_attribute("type", "text")
    receive.side_effect = MailboxLoginError("mailbox_auth_failed")
    loc("#mail-save").click()
    expect(loc("#mail-form-error")).to_contain_text("配置已保存")
    expect(loc("#mail-password")).to_have_value("")
    expect(loc("#mail-password")).to_have_attribute("type", "password")
    capture("connection-error")
    receive.side_effect = None
    loc("#mail-password").fill("second-placeholder")
    loc("#mail-save").click()
    expect(loc(".mail-account-card")).to_have_count(3)
    expect(loc("#mail-settings-notice")).to_contain_text("测试通过")
    row = loc(".mail-account-card").filter(has_text="new@example.test")
    row.get_by_text("编辑配置").click()
    loc("#mail-provider").select_option("custom")
    loc("#mail-host").fill("imap.example.test")
    loc("#mail-save-only").click()
    expect(loc("#mail-form-error")).to_contain_text("重新输入")
    page.once("dialog", lambda d: d.accept())
    loc("#mail-cancel").click()
    row.locator("summary").click()
    page.once("dialog", lambda d: d.accept())
    row.get_by_text("删除邮箱").click()
    expect(loc(".mail-account-card")).to_have_count(2)
    loc("#logout-button").click()
    expect(loc("#login-view")).to_be_visible()
    expect(loc("#detail-code")).to_have_text("")
    expect(loc(".message-item")).to_have_count(0)
    expect(loc(".mail-account-card")).to_have_count(0)

    page.goto(base + "copy?message_id=68")
    expect(loc("#login")).to_be_visible()
    loc("#login").click()
    expect(loc("#code")).to_have_text(LONG_CODE)
    expect(page).to_have_url(base + "copy?message_id=68")
    expect(loc("#status")).to_contain_text("已复制")
    assert page.evaluate("window.fixtureCopy") == LONG_CODE
    loc("#source summary").click()
    for w, h in viewports:
        viewport(w, h)
        capture("copy")
    page.evaluate("() => { navigator.clipboard.writeText = async () => { throw new Error('denied'); }; }")
    loc("#copy-code").click()
    expect(loc("#status")).to_contain_text("手动复制")
    assert page.evaluate("window.getSelection().toString()") == LONG_CODE
    page.goto(base + "copy?message_id=999")
    expect(loc("#status")).to_contain_text("消息不存在")
    expect(loc("#message")).to_be_hidden()
    page.goto(base + "copy?message_id=1&message_id=2")
    expect(loc("#status")).to_contain_text("链接无效")
    expect(loc("#message")).to_be_hidden()
    print("PASS: 5 viewports, sign-in, filtering, refresh, mailbox CRUD, logout and copy return")


def check_touch(page, base, output):
    page.goto(base)
    page.locator("#feishu-login").tap()
    page.locator('[data-message-id="70"]').tap()
    expect(page.locator("#back-button")).to_be_visible()
    page.locator("#detail-code").tap()
    expect(page.locator("#toast")).to_have_text("验证码已复制")
    assert page.evaluate("window.fixtureCopy") == "362815"
    page.locator("#back-button").tap()
    expect(page.locator("#toast")).to_be_hidden()
    page.locator("#mail-settings-nav").tap()
    page.locator("#mail-add").tap()
    page.locator("#mail-advanced summary").tap()
    page.locator('[name="start_from"]').select_option("all")
    page.locator("#mail-advanced summary").tap()
    expect(page.locator("#mail-history-warning")).to_be_visible()
    if output:
        page.screenshot(path=output / "touch-history-390.png", animations="disabled")
    page.once("dialog", lambda d: d.dismiss())
    page.locator("#mail-back").tap()
    expect(page.locator("#mail-editor")).to_be_visible()
    page.once("dialog", lambda d: d.accept())
    page.locator("#mail-back").tap()
    expect(page.locator("#mail-editor")).to_be_hidden()
    print("PASS: touch login, message navigation, clipboard fixture, history warning, unsaved changes")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        server = stack.enter_context(RelayServer(
            ("127.0.0.1", 0), WRITE_API_KEY, str(tmp / "browser.db"), read_api_key=READ_API_KEY,
            auth_client=LoginFixture(), public_cookie_path=PREFIX,
        ))
        server.RequestHandlerClass = LoopbackHandler
        base = f"http://127.0.0.1:{server.server_port}{PREFIX}"
        server.auth_success_uri = base
        stack.enter_context(patch("mail_receiver.MailReceiver.start"))
        receive = stack.enter_context(patch("mail_receiver.test_receive"))
        send = stack.enter_context(patch("mail_receiver.test_send", side_effect=AssertionError))
        seed(server)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        stack.callback(thread.join, 3)
        stack.callback(server.shutdown)
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True, args=[
            "--disable-background-networking", "--disable-sync", "--no-proxy-server",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", "--renderer-process-limit=1",
        ])
        stack.callback(browser.close)
        errors = []
        for mobile in (False, True):
            page = browser.new_page(locale="zh-CN", reduced_motion="reduce", service_workers="block",
                                    viewport={"width": 390, "height": 844}, is_mobile=mobile, has_touch=mobile)
            page.set_default_timeout(8000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/*", lambda route: route.continue_()
                       if urlsplit(route.request.url).netloc == urlsplit(base).netloc else route.abort())
            page.add_init_script("""
                Object.defineProperty(navigator, 'clipboard', {value: {
                    writeText: async (text) => { window.fixtureCopy = text; }
                }});
                document.execCommand = () => false;
            """)
            if mobile:
                check_touch(page, base, args.output)
            else:
                check(page, server, base, args.output, receive)
            page.close()
        send.assert_not_called()
        assert not errors, errors


if __name__ == "__main__":
    main()
