"""Read API integration tests with a private database and loopback-only HTTP."""

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode

from app import (
    RelayServer,
    extract_email_verification_code,
    extract_verification_code,
    identify_platform,
)


class QueryContractTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="relay-query-")
        self.addCleanup(directory.cleanup)
        self.server = RelayServer(
            ("127.0.0.1", 0), "w" * 64, str(Path(directory.name) / "query.db"),
            read_api_key="r" * 64,
        )
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def get(self, path: str, status: int = 200, **params) -> dict:
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            target = path + ("?" + urlencode(params, doseq=True) if params else "")
            connection.request("GET", target, headers={"X-API-Key": "r" * 64})
            response = connection.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, status)
            self.assertEqual(data["ok"], status == 200)
            return data
        finally:
            connection.close()

    def email(self, recipient: str, key: str, subject: str = "", content: str = "正文") -> int:
        return self.server.ingest_message({
            "type": "email", "recipient": recipient, "source_message_id": key,
            "subject": subject, "content": content,
        })["id"]

    def test_filtered_pages_keep_their_order_and_cursor_when_other_mailboxes_advance(self):
        address = "Alert+east@example.test"
        first = self.email(address, "first")
        self.server.ingest_message({"content": "短信"})
        self.email("second@example.test", "first")
        last = self.email(address, "next")
        self.email("second@example.test", "next")
        filters = {"message_type": "email", "recipient": address, "limit": 1}

        latest = self.get("/v1/messages", **filters)
        self.assertEqual(set(latest), {"ok", "count", "messages"})
        self.assertEqual([row["id"] for row in latest["messages"]], [last])
        earlier = self.get("/v1/messages", before_id=last, **filters)
        self.assertEqual([row["id"] for row in earlier["messages"]], [first])

        page = self.get("/v1/messages", after_id=0, **filters)
        self.assertEqual([row["id"] for row in page["messages"]], [first])
        self.assertTrue(page["has_more"])
        self.assertEqual(page["next_after_id"], first)
        page = self.get("/v1/messages", after_id=page["next_after_id"], **filters)
        self.assertEqual([row["id"] for row in page["messages"]], [last])
        self.assertFalse(page["has_more"])
        self.assertEqual(page["next_after_id"], last)
        empty = self.get("/v1/messages", after_id=last, **filters)
        self.assertEqual(empty["messages"], [])
        self.assertEqual(empty["next_after_id"], last)
        self.assertFalse(empty["has_more"])

    def test_recipient_filter_uses_the_same_domain_normalization_as_ingestion(self):
        address = "Alert+east@EXAMPLE.TEST"
        expected = self.email(address, "one")
        self.email(address.lower(), "two")
        result = self.get("/v1/messages", recipient=address)
        self.assertEqual([row["id"] for row in result["messages"]], [expected])
        self.assertEqual(result["messages"][0]["recipient"], "Alert+east@example.test")

    def test_invalid_cursors_return_json_instead_of_dropping_the_connection(self):
        for field in ("before_id", "after_id"):
            for value in (-1, 2**63, [0, 1]):
                with self.subTest(field=field, value=value):
                    result = self.get("/v1/messages", status=400, **{field: value})
                    self.assertEqual(result["error"], "invalid_query")
        last = self.get("/v1/messages", after_id=2**63 - 1)
        self.assertEqual(last["next_after_id"], 2**63 - 1)
        self.assertEqual(last["messages"], [])

    def test_code_page_and_listing_agree_on_case_tags_and_ambiguous_codes(self):
        valid = self.email("a@example.test", "one", "【】 【平台】OTP a7C91d", "【正文】OTP a7C91d")
        ambiguous = self.email("a@example.test", "two", "OTP a7C91d", "OTP A7C91D")
        sms = self.server.ingest_message({"content": "【快手】文件提取码：aBCDeF"})["id"]
        ambiguous_sms = self.server.ingest_message({"content": "验证码：123456，备用验证码：654321"})["id"]
        rows = {row["id"]: row for row in self.get("/v1/messages")["messages"]}
        self.assertEqual(rows[valid]["tag"], "平台")
        for row_id, expected in (
            (valid, "a7C91d"), (ambiguous, ""), (sms, "aBCDeF"), (ambiguous_sms, ""),
        ):
            with self.subTest(row_id=row_id):
                self.assertEqual(rows[row_id]["verification_code"], expected)
                code = self.get(f"/v1/messages/{row_id}/code")["message"]
                self.assertEqual(code["verification_code"], expected)
                self.assertFalse({"content", "source_message_id", "message_key"} & code.keys())
        self.assertEqual(rows[ambiguous_sms]["lark_push_status"], "skipped")


class RecognitionBoundaryTests(unittest.TestCase):
    def test_sms_requires_one_distinct_code_at_the_highest_priority(self):
        cases = (
            ("验证码：123456，备用验证码：654321", ""),
            ("OTP: aB1D。AB1D 是您的验证码", ""),
            ("OTP: aB1D。aB1D 是您的验证码", "aB1D"),
            ("文件提取码：aBCDeF，解压密码：z3Xy90", ""),
            ("文件提取码：aBCDeF，解压密码：aBCDeF", "aBCDeF"),
            ("登录验证码：739205，文件提取码：aBCDeF", "aBCDeF"),
            ("解压密码：z3Xy90，登录验证码：739205", "z3Xy90"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(extract_verification_code(text), expected)

    def test_platform_requires_valid_authority_and_exact_host(self):
        self.assertEqual(identify_platform("https://ARK.XIAOHONGSHU.COM.:443/orders"), "小红书")
        for url in (
            "https://ark.xiaohongshu.com:abc/",
            "https://ark.xiaohongshu.com:65536/",
            "https://ark.xiaohongshu.com../",
            r"https://other.example.test\@ark.xiaohongshu.com/",
            "https://ark.xiaohongshu.com@other.example.test/",
        ):
            with self.subTest(url=url):
                self.assertEqual(identify_platform(url), "")

    def test_date_parts_are_not_codes_but_standalone_four_digits_still_are(self):
        self.assertEqual(extract_email_verification_code("验证码", "2026-09-22 登录提醒"), "")
        self.assertEqual(extract_email_verification_code("", "OTP: 2026/10/22"), "")
        self.assertEqual(extract_email_verification_code("", "OTP: 2026"), "2026")
        self.assertEqual(extract_verification_code("验证码：2026，请勿泄露。"), "2026")
