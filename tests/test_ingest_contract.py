"""SMS identity, upgrades and retries against an isolated SQLite database."""

import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import Mock

from app import MAX_CONTENT_CHARS, RelayServer, _dedup_coordinates, _find_existing_message, init_db, open_db, parse_message


class IngestContractTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = str(Path(directory) / "relay.db")
        self.notifier = Mock(spec=["send"])

    def make_server(self):
        server = RelayServer(("127.0.0.1", 0), "w" * 64, self.db_path, read_api_key="r" * 64)
        # Install a synchronous recorder after startup so no background worker runs.
        server.notifier = self.notifier
        return server

    def test_sms_identity_preserves_original_text_and_unparseable_timestamp(self):
        server = self.enterContext(self.make_server())
        original = {"sender": "Fixture", "content": "OTP a7C91d", "source_received_at": "unknown"}
        variants = [
            original,
            dict(original, content="  OTP a7C91d\r\n"),
            dict(original, content="OTP A7C91d"),
            dict(original, sender=" Fixture"),
            dict(original, source_received_at="unknown "),
            dict(original, message_type="notification"),
        ]
        for payload in variants:
            with self.subTest(payload=payload):
                saved = server.ingest_message(payload)
                self.assertFalse(saved["duplicate"])
                row = server._load_message(saved["id"])
                self.assertEqual({field: row[field] for field in payload}, payload)
                retry = server.ingest_message(dict(payload, device_name="second client"))
                self.assertTrue(retry["duplicate"])
                self.assertEqual(retry["message_key"], saved["message_key"])
        self.assertEqual(self.notifier.send.call_count, len(variants))

    def test_blank_content_rejected_and_raw_length_enforced(self):
        for text in (" \r\n\t", "a" + " " * MAX_CONTENT_CHARS):
            with self.assertRaises(ValueError):
                parse_message({"content": text})

    def test_batched_upgrade_and_nearest_matching_use_the_time_window_index(self):
        init_db(self.db_path)
        with open_db(self.db_path) as db:
            # Simulate a previous release writing rows without the new columns.
            db.executemany(
                "INSERT INTO messages (received_at,message_type,sender,content,source_received_at,"
                "sim_info,device_name,app_version,message_key,source_ip) "
                "VALUES ('','sms','batch',?,?,'','','',?,'')",
                [(f"historical {i}", "invalid", f"old-{i}") for i in range(620)]
                + [("test", "2026-01-01 00:00:00", "first"), ("test", "2026-01-01 00:01:40", "second")],
            )
            db.execute("CREATE TRIGGER fail_backfill BEFORE UPDATE ON messages WHEN OLD.id=300 "
                       "BEGIN SELECT RAISE(ABORT,'fixture failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            init_db(self.db_path)
        with open_db(self.db_path) as db:
            self.assertEqual(db.execute("SELECT count(dedup_identity) FROM messages").fetchone()[0], 0)
            db.execute("DROP TRIGGER fail_backfill")
        barrier = threading.Barrier(2)

        def upgrade():
            barrier.wait(timeout=5)
            init_db(self.db_path)

        with ThreadPoolExecutor(max_workers=2) as workers:
            jobs = [workers.submit(upgrade) for _ in range(2)]
            for job in jobs:
                job.result(timeout=20)
        with open_db(self.db_path) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT count(dedup_identity) FROM messages").fetchone()[0], 622)
            message = parse_message({"from": "batch", "content": "test", "received_at": "2026-01-01 00:00:50"})
            queries = []
            db.set_trace_callback(queries.append)
            stored = _find_existing_message(db, message, _dedup_coordinates(message))
            db.set_trace_callback(None)
            self.assertEqual(stored["message_key"], "first")  # same delta, lower original ID
            plan = db.execute("EXPLAIN QUERY PLAN " + queries[-1]).fetchall()
            self.assertTrue(any("idx_messages_dedup_window" in row[3] for row in plan))
            message["source_received_at"] = "2026-01-01 00:00:51"
            stored = _find_existing_message(db, message, _dedup_coordinates(message))
            self.assertEqual(stored["message_key"], "second")

    def test_unpaired_surrogates_are_client_errors_before_storage(self):
        server = self.enterContext(self.make_server())
        server.timeout = 3
        for field in ("content", "app_version"):
            with self.subTest(field=field):
                data = json.dumps({"content": "OTP a7C91d", field: "\ud800"})
                client = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
                try:
                    client.request("POST", "/v1/messages", data, {
                        "Content-Type": "application/json", "X-API-Key": "w" * 64,
                    })
                    server.handle_request()
                    response = client.getresponse()
                    self.assertEqual(response.status, 400)
                    self.assertFalse(json.loads(response.read())["ok"])
                finally:
                    client.close()
        with open_db(self.db_path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
        self.notifier.send.assert_not_called()

    def test_timestamp_boundaries_and_timezone_compatibility(self):
        server = self.enterContext(self.make_server())
        pairs = [
            ("2026-01-01T00:00:00Z", "2026-01-01T08:01:00+08:00", True),
            ("2026-01-01T00:00:00Z", "2026-01-01T00:01:00.000001Z", False),
            ("2026-01-01T00:00:00Z", "2026-01-01 00:00:00", False),
            ("0001-01-01T00:00:00+01:00", "0001-01-01T00:00:30+01:00", True),
            ("9999-12-31T23:59:30-01:00", "9999-12-31T23:59:59-01:00", True),
        ]
        for idx, (left, right, duplicate) in enumerate(pairs):
            with self.subTest(left=left, right=right):
                sms = {"from": f"test-{idx}", "content": "fixture"}
                first = server.ingest_message(dict(sms, received_at=left))
                retry = server.ingest_message(dict(sms, received_at=right))
                self.assertEqual(retry["duplicate"], duplicate)
                self.assertEqual(first["id"] == retry["id"], duplicate)
                self.assertEqual(first["message_key"] == retry["message_key"], duplicate)

    def test_retry_during_notification_sees_committed_identity_across_servers(self):
        first = self.enterContext(self.make_server())
        second = self.enterContext(self.make_server())
        started, release = threading.Event(), threading.Event()

        def notify(message):
            started.set()
            if not release.wait(timeout=10):
                raise TimeoutError("concurrent retry did not finish")

        self.notifier.send.side_effect = notify
        forwarder = {"from": "Fixture", "content": "OTP a7C91d", "received_at": "2026-12-18 12:00:00"}
        outbox = dict(forwarder, received_at="2026-12-18 12:00:55", app_version="outbox")
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(first.ingest_message, forwarder)
            try:
                self.assertTrue(started.wait(timeout=5))
                retry = second.ingest_message(outbox)
            finally:
                release.set()
            saved = pending.result(timeout=5)
        self.assertFalse(saved["duplicate"])
        self.assertTrue(retry["duplicate"])
        self.assertEqual((saved["id"], saved["message_key"]), (retry["id"], retry["message_key"]))
        self.assertEqual(second.ingest_message(outbox)["lark_push_status"], "sent")
        self.notifier.send.assert_called_once()

    def test_pre_email_upgrade_preserves_notified_row_on_replay_and_restart(self):
        # 3e9d8d4 hashed the full SMS, including empty delivery metadata.
        legacy_key = "386253db2fbafe98aedf73328a1526b769049c291af95c9727a0900dc37bed43"
        with open_db(self.db_path) as db:
            db.execute("""CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL,
                message_type TEXT NOT NULL, sender TEXT NOT NULL, content TEXT NOT NULL,
                source_received_at TEXT NOT NULL, sim_info TEXT NOT NULL,
                device_name TEXT NOT NULL, app_version TEXT NOT NULL,
                message_key TEXT NOT NULL UNIQUE, source_ip TEXT NOT NULL,
                lark_push_status TEXT NOT NULL DEFAULT 'skipped',
                lark_push_attempts INTEGER NOT NULL DEFAULT 0,
                lark_pushed_at TEXT NOT NULL DEFAULT '', lark_push_error TEXT NOT NULL DEFAULT '')""")
            db.execute("""INSERT INTO messages VALUES
                (17, '', 'sms', 'Fixture', 'OTP a7C91d', '2026-12-18 12:00:00', '', '', '',
                 ?, '', 'sent', 2, '2026-12-18T12:02:00Z', '')""", (legacy_key,))
        for _ in range(2):
            with self.make_server() as server:
                retry = server.ingest_message({
                    "sender": "Fixture", "message": "OTP a7C91d", "source_received_at": "2026-12-18 12:00:50",
                })
                row = server._load_message(17)
            self.assertTrue(retry["duplicate"])
            self.assertEqual(retry["id"], 17)
            self.assertEqual(retry["message_key"], legacy_key)
            self.assertEqual(retry["lark_push_status"], "sent")
            self.assertEqual((row["recipient"], row["subject"], row["source_message_id"]), ("", "", ""))
            self.assertEqual((row["lark_push_attempts"], row["lark_pushed_at"]), (2, "2026-12-18T12:02:00Z"))
        self.notifier.send.assert_not_called()
