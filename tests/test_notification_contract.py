"""Offline contracts for the Feishu client and durable notification queue."""

import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import app


TOKEN = {"code": 0, "tenant_access_token": "synthetic-token", "expire": 7200}
PATH = "/open-apis/im/v1/messages"
MESSAGE = {"sender": "test", "content": "验证码：a7C91d"}


class FeishuResponseParserTests(unittest.TestCase):
    def test_partial_or_ambiguous_json_cannot_confirm_delivery(self):
        with patch.object(app, "build_opener") as factory:
            for raw, remaining in ((b'{"code":0}', 11), (b'{"code":1,"code":0}', 0),
                                   (b'{"code":0,"other":NaN}', 0), (b'[]', 0)):
                with self.subTest(raw=raw):
                    stream = io.BytesIO(raw)
                    stream.length = remaining
                    factory.return_value.open.return_value = stream
                    with self.assertRaises(RuntimeError):
                        app._json_request("https://notification.example.test/")


class FeishuClientTests(unittest.TestCase):
    def setUp(self):
        self.client = app.FeishuClient("synthetic-id", "synthetic-secret")
        self.transport = self.enterContext(patch.object(app, "_json_request"))

    def test_failed_token_and_message_requests_also_consume_a_request_slot(self):
        # No sleeping or network. A failed send may need a fresh token on retry.
        clock = Mock()
        clock.now = 100
        clock.time.side_effect = clock.monotonic.side_effect = lambda: clock.now
        clock.sleep.side_effect = lambda delay: setattr(clock, "now", clock.now + delay)
        started = []
        failures = {"token", "message"}

        def fake_request(url, **kwargs):
            started.append(clock.now)
            operation = "message" if url.endswith(PATH) else "token"
            if operation in failures:
                failures.remove(operation)
                raise RuntimeError("synthetic upstream timeout")
            return TOKEN if operation == "token" else {"code": 0}

        self.transport.side_effect = fake_request
        with patch.object(app, "time", clock):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    self.client.request(PATH, method="POST")
            self.client.request(PATH, method="POST")

        self.assertGreaterEqual(len(started), 4)
        for before, after in zip(started, started[1:]):
            self.assertGreaterEqual(after - before, 5, started)

    def test_malformed_token_response_is_not_cached(self):
        for bad in (
            {**TOKEN, "code": False},
            {**TOKEN, "tenant_access_token": {"unexpected": "value"}},
            {**TOKEN, "tenant_access_token": "   "},
            {**TOKEN, "expire": False},
            {**TOKEN, "expire": -1},
        ):
            with self.subTest(bad=bad):
                client = app.FeishuClient("test", "test", request_interval=0)
                self.transport.side_effect = [bad, TOKEN]
                with self.assertRaises(RuntimeError):
                    client.tenant_access_token()
                self.assertEqual(client.tenant_access_token(), TOKEN["tenant_access_token"])

    def test_malformed_or_rejected_message_is_not_success_and_does_not_echo_details(self):
        for code in (False, 1):
            with self.subTest(code=code):
                client = app.FeishuClient("test", "test", request_interval=0)
                self.transport.side_effect = [TOKEN, {"code": code, "msg": "private-response"}]
                with self.assertRaises(RuntimeError) as raised:
                    client.request(PATH, method="POST")
                self.assertNotIn("private-response", str(raised.exception))

    def test_copy_link_rejects_embedded_credentials_even_with_no_username(self):
        message = {"id": 1, "verification_code": "a7C91d"}
        with self.assertRaises(ValueError):
            app.build_verification_card(message, "https://:test@relay.example.test/")


class FeishuTransportTests(unittest.TestCase):
    def test_unauthorized_response_refreshes_token_on_next_attempt_only(self):
        client = app.FeishuClient("test", "test", request_interval=0)
        body = io.BytesIO(b"private-response")
        with patch.object(app, "build_opener") as build:
            send = build.return_value.open
            send.side_effect = [
                io.BytesIO(b'{"code":0,"tenant_access_token":"first"}'),
                HTTPError("https://relay.example.test/", 401, "Unauthorized", {}, body),
                io.BytesIO(b'{"code":0,"tenant_access_token":"second"}'),
                io.BytesIO(b'{"code":0}'),
            ]
            with self.assertRaises(RuntimeError) as raised:
                client.request(PATH, method="POST")
            self.assertNotIn("private-response", str(raised.exception))
            self.assertTrue(body.closed)
            self.assertEqual(send.call_count, 2)
            client.request(PATH, method="POST")
            self.assertEqual(send.call_count, 4)
            self.assertEqual(send.call_args.args[0].get_header("Authorization"), "Bearer second")


class NotificationQueueTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = str(Path(directory) / "notifications.db")
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))
        self.server = self.new_server()
        self.addCleanup(lambda: self.server.server_close())

    def new_server(self):
        # Attach fakes after construction to drive worker cycles deterministically.
        return app.RelayServer(("127.0.0.1", 0), "a" * 64, self.db_path, read_api_key="b" * 64)

    def queue(self, sender, status="pending", attempts=0):
        row_id = self.server.ingest_message({**MESSAGE, "sender": sender})["id"]
        with app.open_db(self.db_path) as db:
            db.execute("UPDATE messages SET lark_push_status=?, lark_push_attempts=? WHERE id=?",
                       (status, attempts, row_id))
        return row_id

    def run_worker(self, cycles=1):
        # Advance the worker manually, including its normal shutdown path.
        def wake(timeout=None):
            nonlocal cycles
            if cycles == 0:
                self.server.notification_stop.set()
            cycles -= 1
            return True

        with patch.object(self.server.notification_event, "wait", wake), \
             patch.object(self.server.notification_stop, "wait", return_value=False):
            self.server._notification_loop()

    def test_failure_survives_restart_and_retry_reuses_uuid_without_replaying_duplicates(self):
        client = Mock()
        client.request.side_effect = [RuntimeError("private-response"), {"code": 0}]
        notifier = app.FeishuNotifier("", "", "fake-chat", client=client,
                                     public_base_url="https://relay.example.test/")
        self.server.notifier = notifier
        with patch.object(app.time, "time", return_value=1000):
            first = self.server.ingest_message(MESSAGE)
        self.assertTrue(first["ok"])
        self.assertEqual(first["lark_push_status"], "failed")
        row_id = first["id"]
        failed = self.server._load_message(row_id)
        self.assertEqual(failed["lark_push_attempts"], 1)
        self.assertNotIn("private-response", failed["lark_push_error"])
        self.assertNotIn("private-response", self.stderr.getvalue())
        self.assertTrue(self.server.ingest_message(MESSAGE)["duplicate"])
        self.assertEqual(client.request.call_count, 1)

        self.server.server_close()
        self.server = self.new_server()
        self.server.notifier = notifier
        with patch.object(app.time, "time", return_value=1059):
            self.assertEqual(self.server._notification_batch(), [])
        with patch.object(app.time, "time", return_value=1060):
            self.run_worker()
        sent = self.server._load_message(row_id)
        self.assertEqual(sent["lark_push_status"], "sent")
        self.assertEqual(sent["lark_push_attempts"], 2)
        self.assertTrue(sent["lark_pushed_at"])
        self.assertEqual(sent["lark_push_error"], "")
        self.assertEqual(self.server.deliver_notification(row_id), "sent")
        self.assertTrue(self.server.ingest_message(MESSAGE)["duplicate"])
        uuids = [call.kwargs["payload"]["uuid"] for call in client.request.call_args_list]
        self.assertEqual(uuids, [f"sms-relay-{row_id}"] * 2)

    def test_batches_reserve_space_for_both_queues_and_reuse_spare_slots(self):
        retries = [self.queue(f"old-{index}", "failed", 1) for index in range(10)]
        fresh = [self.queue(f"fresh-{index}") for index in range(10)]
        self.server.notifier = Mock()
        self.run_worker(cycles=2)
        ids = [call.args[0]["id"] for call in self.server.notifier.send.call_args_list]
        self.assertEqual(ids[:10], fresh[:8] + retries[:2])
        self.assertEqual(ids[10:], fresh[8:] + retries[2:])

    def test_failed_push_backoff_is_capped_and_tenth_attempt_is_terminal(self):
        row_id = self.queue("retry")
        self.server.notifier = Mock()
        self.server.notifier.send.side_effect = RuntimeError("test timeout")
        now = 1000
        with patch.object(app.time, "time", side_effect=lambda: now):
            for seconds in (60, 120, 240, 480, 960, 1920, 3600, 3600, 3600):
                self.assertEqual(self.server.deliver_notification(row_id), "failed")
                now += seconds - 1
                self.assertEqual(self.server._notification_batch(), [])
                now += 1
                self.assertEqual(self.server._notification_batch(), [row_id])
            self.assertEqual(self.server.deliver_notification(row_id), "failed")
            now += 7200
            self.assertEqual(self.server._notification_batch(), [])
            self.assertEqual(self.server.deliver_notification(row_id), "failed")
            self.assertEqual(self.server.notifier.send.call_count, 10)

    def test_transient_queue_scan_failure_does_not_stop_worker(self):
        row_id = self.queue("pending")
        self.server.notifier = Mock()
        open_db = app.open_db
        attempts = 0

        def flaky_open(path):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise sqlite3.OperationalError("synthetic busy")
            return open_db(path)

        with patch.object(app, "open_db", flaky_open):
            self.run_worker(cycles=2)
        self.assertEqual(self.server._load_message(row_id)["lark_push_status"], "sent")
        self.server.notifier.send.assert_called_once()

    def test_one_unreadable_row_does_not_block_next_notification(self):
        first = self.queue("unreadable")
        second = self.queue("next")
        self.server.notifier = Mock()
        load = self.server._load_message

        def flaky_load(row_id):
            if row_id == first:
                raise sqlite3.OperationalError("synthetic busy")
            return load(row_id)

        with patch.object(self.server, "_load_message", flaky_load):
            self.run_worker()
        self.assertEqual(load(second)["lark_push_status"], "sent")
        self.server.notifier.send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
