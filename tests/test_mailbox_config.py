import json
import os
import sqlite3
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from mail_receiver import MailReceiver, load_accounts, smtp_can_reuse_password
from mailbox_config import MailboxConfig


class MailboxConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "mailboxes.json"
        self.config = MailboxConfig(str(self.path), [])
        self.record = {
            "id": "one", "address": "one@example.test", "host": "imap.example.test",
            "password": "synthetic-imap", "smtp_host": "smtp.example.test",
            "smtp_password": "synthetic-smtp",
        }

    def edit(self, **values):
        return self.config.save({"id": "one", **values}, original_id="one")

    def test_partial_edit_preserves_order_advanced_settings_and_secret_privacy(self):
        self.config.save({**self.record, "folder": "Incoming", "port": 1993,
                          "smtp_username": "sender", "smtp_port": 587, "smtp_security": "starttls"})
        self.config.save({**self.record, "id": "two", "address": "two@example.test"})
        original = self.config.get("one")
        updated = self.edit(password="", smtp_password="")
        self.assertEqual([a.id for a in updated], ["one", "two"])
        self.assertEqual(original, updated[0])
        self.assertEqual(load_accounts(str(self.path)), updated)
        updated.clear()
        public = self.config.list_public()
        self.assertEqual(len(public), 2)
        self.assertTrue(public[0]["password_set"])
        self.assertTrue(public[0]["smtp_password_set"])
        self.assertNotIn("synthetic-", json.dumps(public))
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_imap_destination_change_requires_explicit_password(self):
        self.config.save(self.record)
        previous = self.path.read_bytes()
        for change in ({"host": "other.example.test"}, {"port": 1993},
                       {"username": "other"}, {"address": "other@example.test"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "^mailbox_password_required$"):
                self.edit(**change, password="")
        self.assertEqual(self.path.read_bytes(), previous)
        result = self.edit(host="other.example.test", password="new-imap")
        self.assertEqual(result[0].password, "new-imap")
        self.assertEqual(result[0].smtp_password, self.record["smtp_password"])

    def test_smtp_destination_change_requires_its_own_password(self):
        self.config.save(self.record)
        previous = self.path.read_bytes()
        for change in ({"smtp_host": "other.example.test"}, {"smtp_port": 587},
                       {"smtp_security": "starttls"}, {"smtp_username": "other"},
                       {"username": "other"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "^smtp_password_required$"):
                self.edit(**change, password="new-imap", smtp_password="")
        self.assertEqual(self.path.read_bytes(), previous)
        result = self.edit(smtp_port=587, smtp_security="starttls", smtp_password="new-smtp")
        self.assertEqual(result[0].smtp_password, "new-smtp")
        self.assertEqual(result[0].password, self.record["password"])

    def test_disabling_smtp_forgets_its_secret_and_reenabling_does_not_reuse_imap(self):
        self.config.save(self.record)
        disabled = self.edit(smtp_host="")[0]
        self.assertEqual(disabled.smtp_password, "")
        self.assertNotIn("synthetic-smtp", self.path.read_text(encoding="utf-8"))
        updated = self.edit(smtp_host="other.example.test")[0]
        self.assertEqual(updated.password, self.record["password"])
        self.assertEqual(updated.smtp_password, "")
        self.assertFalse(smtp_can_reuse_password(updated))

    def test_same_target_allows_hostname_case_change_and_effective_login(self):
        original = self.config.save({**self.record, "host": "Imap.example.test", "start_from": "all"})[0]
        updated = self.edit(host="IMAP.example.test", smtp_host="SMTP.example.test",
                            smtp_username=self.record["address"])[0]
        self.assertEqual(updated.password, self.record["password"])
        self.assertEqual(updated.smtp_password, self.record["smtp_password"])
        self.assertEqual(updated.state_key, original.state_key)
        self.assertEqual(load_accounts(str(self.path))[0].state_key, original.state_key)
        self.assertNotEqual(self.edit(folder="Archive")[0].state_key, original.state_key)

    def test_invalid_edits_leave_previous_configuration_unchanged(self):
        self.config.save(self.record)
        previous = self.path.read_bytes()
        with self.assertRaisesRegex(KeyError, "not_found"):
            self.config.save(self.record, original_id="missing")
        with self.assertRaisesRegex(KeyError, "not_found"):
            self.config.delete("missing")
        with self.assertRaisesRegex(ValueError, "^mailbox_id_cannot_change$"):
            self.edit(id="new")
        for change in ({"password": False}, {"smtp_password": None}, {"extra": "synthetic-secret"}):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "^invalid_mailbox$"):
                self.edit(**change)
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(load_accounts(str(self.path)), self.config.accounts)

    def test_write_failure_closes_temporary_file_and_never_activates(self):
        self.config.save(self.record)
        previous = self.path.read_bytes()
        activate = Mock()
        for operation in ("chmod", "fsync", "replace"):
            with self.subTest(operation=operation), patch("mailbox_config.os." + operation, side_effect=OSError):
                with self.assertRaises(OSError):
                    self.config.delete("one", apply=activate)
            self.assertEqual(self.path.read_bytes(), previous)
            self.assertEqual(list(self.path.parent.glob(".mailboxes-*")), [])
            self.assertEqual(load_accounts(str(self.path)), self.config.accounts)
        activate.assert_not_called()

    def test_failed_first_activation_removes_new_file(self):
        activate = Mock(side_effect=RuntimeError("synthetic-secret"))
        with self.assertRaisesRegex(OSError, "^mailbox_activation_failed$"):
            self.config.save(self.record, apply=activate)
        activate.assert_called_once()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.config.list_public(), [])

    def test_failed_activation_restores_exact_existing_file_after_edit_or_delete(self):
        self.path.write_text(json.dumps([self.record]), encoding="utf-8-sig")
        previous = self.path.read_bytes()
        original = load_accounts(str(self.path))
        config = MailboxConfig(str(self.path), original)
        activate = Mock(side_effect=RuntimeError("synthetic-secret"))
        with self.assertRaisesRegex(OSError, "^mailbox_activation_failed$"):
            config.save({"id": "one", "password": "replacement"}, original_id="one", apply=activate)
        self.assertEqual(config.accounts, original)
        self.assertEqual(self.path.read_bytes(), previous)
        with self.assertRaisesRegex(OSError, "^mailbox_activation_failed$"):
            config.delete("one", apply=activate)
        self.assertEqual(config.accounts, original)
        self.assertEqual(self.path.read_bytes(), previous)
        self.assertEqual(list(self.path.parent.glob(".mailboxes-*")), [])

    def test_receiver_database_failure_keeps_previous_mailbox_active(self):
        original = self.config.save(self.record)
        db_path = str(self.path.with_name("state.sqlite"))
        receiver = MailReceiver(db_path, original, Mock())
        self.addCleanup(receiver.close)
        with closing(sqlite3.connect(db_path)) as db:
            db.execute("""CREATE TRIGGER reject_new_stream BEFORE INSERT ON mailbox_state
                          BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with self.assertRaisesRegex(OSError, "^mailbox_activation_failed$"):
            self.config.save({"id": "one", "host": "other.example.test", "password": "new-imap"},
                             original_id="one", apply=receiver.replace_accounts)
        self.assertEqual(receiver.accounts, original)
        self.assertEqual(self.config.accounts, original)
        self.assertEqual(load_accounts(str(self.path)), original)

    def test_concurrent_saves_publish_the_same_order_to_disk_and_receiver(self):
        activated = []

        def save(number):
            record = {**self.record, "id": str(number), "address": f"{number}@example.test"}
            self.config.save(record, apply=activated.append)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(save, range(4)))
        self.assertEqual([len(group) for group in activated], [1, 2, 3, 4])
        self.assertEqual(activated[-1], self.config.accounts)
        self.assertEqual(load_accounts(str(self.path)), self.config.accounts)
