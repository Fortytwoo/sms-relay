import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from configure_smsforwarder import configure, main


KEY = "k" * 64
URL = "https://relay.example.test/team_a/v1/messages"


class ConfigureForwarderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "forwarder #1.db"

    def create_db(self, *, legacy=False):
        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.executescript("""
                CREATE TABLE Sender (
                    id INTEGER PRIMARY KEY, type INTEGER, name TEXT,
                    json_setting TEXT, status INTEGER, time INTEGER
                );
                CREATE TABLE Rule (
                    id INTEGER PRIMARY KEY, type TEXT, filed TEXT, [check] TEXT, value TEXT,
                    sender_id INTEGER REFERENCES Sender(id), sms_template TEXT,
                    regex_replace TEXT, sim_slot TEXT, status INTEGER, time INTEGER
                );
            """)
            if not legacy:
                db.executescript("""
                    ALTER TABLE Rule ADD sender_list TEXT;
                    ALTER TABLE Rule ADD sender_logic TEXT;
                    ALTER TABLE Rule ADD silent_period_start INTEGER;
                    ALTER TABLE Rule ADD silent_period_end INTEGER;
                    ALTER TABLE Rule ADD silent_day_of_week TEXT;
                """)

    def sql(self, statement, params=()):
        with contextlib.closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(statement, params).fetchall()

    def test_configure_and_rotate_on_wal_database(self):
        self.create_db()
        self.sql("PRAGMA journal_mode=WAL")
        first = configure(self.db, KEY, URL, "手机")
        second = configure(self.db, "z" * 64, URL, "设备 B")
        self.assertEqual(first["sender_action"], "inserted")
        self.assertEqual(second["rule_action"], "updated")
        self.assertEqual(second["journal_mode"], "delete")
        self.assertEqual(self.sql("SELECT sender_id, sender_list, sim_slot, status FROM Rule"),
                         [(1, "1", "ALL", 1)])
        [(setting,)] = self.sql("SELECT json_setting FROM Sender")
        sender = json.loads(setting)
        self.assertEqual(sender["headers"]["X-API-Key"], "z" * 64)
        self.assertEqual(sender["response"], '"ok":true')
        body = json.loads(sender["webParams"])
        self.assertEqual(body["device_name"], "设备 B")
        self.assertEqual(body["content"], "{{SMS}}")

    def test_single_sender_schema_without_optional_columns(self):
        self.create_db(legacy=True)
        configure(self.db, KEY, URL, "phone")
        configure(self.db, KEY, URL, "phone")
        self.assertEqual(self.sql("SELECT sender_id, sim_slot, status FROM Rule"), [(1, "ALL", 1)])

    def test_compares_decoded_urls_exactly(self):
        self.create_db()
        other = '{"webServer":"' + URL.replace("team_a", "teamXa") + '"}'
        self.sql("INSERT INTO Sender VALUES (1, 3, 'other', ?, 1, 0)", (other,))
        self.sql("INSERT INTO Sender VALUES (2, 3, 'renamed', ?, 1, 0)",
                 (json.dumps({"webServer": URL}),))
        result = configure(self.db, KEY, URL, "phone")
        self.assertEqual(result["sender_id"], 2)
        self.assertEqual(self.sql("SELECT json_setting FROM Sender WHERE id=1"), [(other,)])

    def test_ambiguous_match_leaves_channels_intact(self):
        self.create_db()
        self.sql("INSERT INTO Sender VALUES (1, 3, 'SMS Relay', '{}', 1, 0)")
        self.sql("INSERT INTO Sender VALUES (2, 3, 'another', ?, 1, 0)",
                 (json.dumps({"webServer": URL}),))
        before = self.sql("SELECT * FROM Sender")
        with self.assertRaises(RuntimeError):
            configure(self.db, KEY, URL, "phone")
        self.assertEqual(self.sql("SELECT * FROM Sender"), before)
        self.assertEqual(self.sql("SELECT * FROM Rule"), [])

    def test_name_alone_cannot_redirect_a_working_rule(self):
        self.create_db()
        configure(self.db, KEY, URL, "phone")
        sender = self.sql("SELECT * FROM Sender")
        rule = self.sql("SELECT * FROM Rule")
        with self.assertRaisesRegex(RuntimeError, "同名通道"):
            configure(self.db, "z" * 64, "https://another.example.test/relay", "another")
        self.assertEqual(self.sql("SELECT * FROM Sender"), sender)
        self.assertEqual(self.sql("SELECT * FROM Rule"), rule)

    def test_never_rewrites_custom_rules(self):
        self.create_db()
        configure(self.db, KEY, URL, "phone")
        before = self.sql("SELECT * FROM Sender")
        for column, value in (
            ("sender_list", "1,2"), ("sim_slot", "SIM1"), ("sms_template", "custom"),
            ("silent_period_end", 120), ("filed", "contains"), ("type", "app"),
        ):
            with self.subTest(column=column):
                [(old,)] = self.sql(f"SELECT {column} FROM Rule")
                self.sql(f"UPDATE Rule SET {column}=?", (value,))
                with self.assertRaises(RuntimeError):
                    configure(self.db, "z" * 64, URL, "phone")
                self.assertEqual(self.sql("SELECT * FROM Sender"), before)
                self.assertEqual(self.sql(f"SELECT {column} FROM Rule"), [(value,)])
                self.sql(f"UPDATE Rule SET {column}=?", (old,))

    def test_respects_other_channels_and_secondary_references(self):
        self.create_db()
        self.sql("INSERT INTO Sender VALUES (1, 3, 'another', '{}', 1, 0)")
        self.sql("""INSERT INTO Rule (type, filed, sender_id, sender_list)
                    VALUES ('sms', 'contains', 1, '1')""")
        result = configure(self.db, KEY, URL, "phone")
        self.assertEqual(result["sender_id"], 2)
        self.assertEqual(self.sql("SELECT filed, sender_list FROM Rule WHERE id=1"),
                         [("contains", "1")])
        for targets in ("1,2", '[1, "2"]'):
            with self.subTest(targets=targets):
                self.sql("UPDATE Rule SET sender_list=? WHERE id=1", (targets,))
                with self.assertRaises(RuntimeError):
                    configure(self.db, "x" * 64, URL, "phone")

    def test_duplicate_rules_stop_rotation_and_restore_wal(self):
        self.create_db()
        configure(self.db, KEY, URL, "phone")
        self.sql("INSERT INTO Rule (type, filed, sender_id) VALUES ('sms', 'transpond_all', 1)")
        self.sql("PRAGMA journal_mode=WAL")
        before = self.sql("SELECT * FROM Sender")
        with self.assertRaises(RuntimeError):
            configure(self.db, "z" * 64, URL, "phone")
        self.assertEqual(self.sql("SELECT * FROM Sender"), before)
        self.assertEqual(self.sql("PRAGMA journal_mode"), [("wal",)])

    def test_rule_failure_rolls_back_sender_and_restores_wal(self):
        self.create_db()
        self.sql("""CREATE TRIGGER reject_rule BEFORE INSERT ON Rule
                    BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
        self.sql("PRAGMA journal_mode=WAL")
        with self.assertRaises(sqlite3.IntegrityError):
            configure(self.db, KEY, URL, "phone")
        self.assertEqual(self.sql("SELECT * FROM Sender"), [])
        self.assertEqual(self.sql("PRAGMA journal_mode"), [("wal",)])

    def test_missing_file_never_creates_a_database(self):
        with self.assertRaises(FileNotFoundError):
            configure(self.db, KEY, URL, "phone")
        self.assertFalse(self.db.exists())

    def test_rejects_invalid_header_url_and_device_before_writing(self):
        self.create_db()
        for key, url, name in (
            (KEY[:-1] + "\n", URL, "phone"), ("密" * 64, URL, "phone"),
            (KEY, "https://", "phone"), (KEY, "https://user:pw@example.test", "phone"),
            (KEY, "https://relay.example.test:bad", "phone"), (KEY, URL, "a" * 257),
        ):
            with self.subTest(url=url, name_length=len(name)), self.assertRaises(ValueError):
                configure(self.db, key, url, name)
        self.assertEqual(self.sql("SELECT * FROM Sender"), [])

    def test_cli_does_not_echo_secrets(self):
        self.create_db()
        url = URL + "?token=private-value"
        args = ["configure_smsforwarder.py", str(self.db), "--webhook-url", url,
                "--device-name", "phone"]
        out = io.StringIO()
        with (
            patch.dict(os.environ, SMS_RELAY_API_KEY=KEY),
            patch.object(sys, "argv", args),
            contextlib.redirect_stdout(out),
        ):
            main()
        self.assertNotIn(KEY, out.getvalue())
        self.assertNotIn("private-value", out.getvalue())
        [(setting,)] = self.sql("SELECT json_setting FROM Sender")
        self.assertEqual(json.loads(setting)["webServer"], url)

    def test_cli_error_explains_incompatible_schema_without_echoing_secrets(self):
        self.sql("CREATE TABLE Sender (id INTEGER PRIMARY KEY)")
        args = ["configure_smsforwarder.py", str(self.db), "--webhook-url", URL + "?token=hidden",
                "--device-name", "phone"]
        err = io.StringIO()
        with (
            patch.dict(os.environ, SMS_RELAY_API_KEY=KEY),
            patch.object(sys, "argv", args),
            contextlib.redirect_stderr(err),
            self.assertRaises(SystemExit) as exit_status,
        ):
            main()
        self.assertEqual(exit_status.exception.code, 2)
        self.assertIn("SmsForwarder 版本", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn(KEY, err.getvalue())
        self.assertNotIn("hidden", err.getvalue())


if __name__ == "__main__":
    unittest.main()
