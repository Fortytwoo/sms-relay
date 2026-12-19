from __future__ import annotations

import imaplib
import json
import smtplib
import sqlite3
import ssl
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from email.message import EmailMessage
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

import mail_receiver
from app import FeishuNotifier, RelayServer, enrich_message, fingerprint, init_db, open_db, parse_message
from mail_receiver import MAX_MAIL_BYTES, MailAccount, MailReceiver, MailboxLoginError, load_accounts, parse_accounts, parse_email, test_receive, test_send
from test_app import FakeCentralAuth


def setUpModule():
    # Guard both TLS and STARTTLS constructors even if a new test forgets a fake.
    network = patch("socket.create_connection", side_effect=AssertionError("external connections disabled"))
    network.start()
    unittest.addModuleCleanup(network.stop)


def raw_mail(content="Your OTP is a7C91d", subject="【测试平台】登录", *, html=False):
    mail = EmailMessage()
    mail["From"] = "Sender <no-reply@example.test>"
    mail["To"] = "hidden-alias@example.test"
    mail["Subject"] = subject
    mail["Date"] = "Tue, 22 Sep 2026 10:00:00 +0800"
    mail.set_content(content, subtype="html" if html else "plain")
    return mail


class FakeIMAP:
    def __init__(self):
        self.messages = {}
        self.validity = 1
        self.searches = []
        self.fetches = []
        self.fail_login = False
        self.fail_fetch = False
        self.closed = False
        self.login_calls = 0
        self.reported_size_delta = 0
        self.truncate_bytes = 0

    def login(self, username, password):
        self.login_calls += 1
        if self.fail_login:
            raise imaplib.IMAP4.error("secret echoed by a provider")
        return "OK", []

    def select(self, folder, readonly=False):
        assert readonly is True
        assert folder == '"INBOX"'
        return "OK", [str(len(self.messages)).encode()]

    def response(self, name):
        value = self.validity if name == "UIDVALIDITY" else max(self.messages, default=0) + 1
        return name, [str(value).encode()]

    def uid(self, command, *args):
        if command == "search":
            minimum, maximum = map(int, args[-1].split(":"))
            assert 1 <= minimum <= maximum < minimum + mail_receiver.UID_WINDOW
            self.searches.append((minimum, maximum))
            uids = [uid for uid in self.messages if minimum <= uid <= maximum]
            return "OK", [b" ".join(str(uid).encode() for uid in uids)]
        assert command == "fetch" and "BODY.PEEK[]" in args[1]
        if self.fail_fetch:
            return "NO", [b"failure"]
        uid = int(args[0])
        self.fetches.append(uid)
        raw = self.messages[uid]
        reported_size = len(raw) + self.reported_size_delta
        fetched = raw[:-self.truncate_bytes] if self.truncate_bytes else raw
        return "OK", [(f"1 (UID {uid} RFC822.SIZE {reported_size} BODY[] {{x}})".encode(),
                       fetched[:MAX_MAIL_BYTES + 1]), b")"]

    def logout(self):
        self.closed = True


class MailConnectionTests(unittest.TestCase):
    def test_exmail_defaults_to_its_tls_smtp_server_only_for_known_imap_host(self):
        base = {"id": "a", "address": "a@example.test", "host": "imap.exmail.qq.com", "password": "secret"}
        self.assertEqual(parse_accounts([base])[0].smtp_host, "smtp.exmail.qq.com")
        self.assertEqual(parse_accounts([{**base, "smtp_host": ""}])[0].smtp_host, "smtp.exmail.qq.com")
        self.assertEqual(parse_accounts([{**base, "host": "imap.other.test"}])[0].smtp_host, "")
        self.assertEqual(parse_accounts([{**base, "smtp_host": "custom.smtp.test"}])[0].smtp_host, "custom.smtp.test")

    def test_receive_redacts_provider_login_rejection(self):
        class Client:
            def login(self, username, password):
                raise imaplib.IMAP4.error("provider echoed secret")
            def logout(self):
                pass
        account = MailAccount("a", "a@example.test", "imap.example.test", "a@example.test", "secret")
        with self.assertRaises(MailboxLoginError) as failure:
            test_receive(account, client_factory=lambda *args, **kwargs: Client())
        self.assertEqual(str(failure.exception), "mailbox_auth_failed")

    def test_receive_checks_latest_header_read_only_without_ingesting(self):
        calls = []
        class Client:
            def login(self, username, password):
                calls.append(("login", username, password))
                return "OK", []
            def select(self, folder, readonly=False):
                calls.append(("select", folder, readonly))
                return "OK", [b"2"]
            def fetch(self, number, query):
                calls.append(("fetch", number, query))
                return "OK", [(b"2 (BODY[HEADER.FIELDS (SUBJECT)] {2}", b"\r\n"), b")"]
            def logout(self):
                calls.append(("logout",))
        account = MailAccount("a", "a@example.test", "imap.example.test", "a@example.test", "secret")
        def factory(host, port, *, ssl_context, timeout):
            self.assertTrue(ssl_context.check_hostname)
            self.assertEqual(ssl_context.verify_mode, ssl.CERT_REQUIRED)
            return Client()
        test_receive(account, client_factory=factory)
        self.assertIn(("select", '"INBOX"', True), calls)
        self.assertIn(("fetch", "2", "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])"), calls)
        self.assertEqual(calls[-1], ("logout",))

    def test_send_uses_tls_and_addresses_mail_to_self(self):
        calls = []
        class Client:
            def login(self, username, password):
                calls.append(("login", username, password))
            def send_message(self, message, *, from_addr, to_addrs):
                calls.append(("send", message["From"], message["To"], from_addr, to_addrs))
                return {}
            def quit(self):
                calls.append(("quit",))
        account = MailAccount("a", "a@example.test", "imap.example.test", "a@example.test", "secret",
                              smtp_host="smtp.example.test", smtp_password="separate-password")
        def factory(host, port, *, context, timeout):
            self.assertEqual((host, port, timeout), ("smtp.example.test", 465, 15))
            self.assertTrue(context.check_hostname)
            return Client()
        test_send(account, ssl_factory=factory)
        self.assertIn(("login", "a@example.test", "separate-password"), calls)
        self.assertIn(("send", account.address, account.address, account.address, [account.address]), calls)
        self.assertEqual(calls[-1], ("quit",))

    def test_receive_requires_a_valid_folder_and_actual_header_response(self):
        account = MailAccount("a", "a@example.test", "imap.example.test", "a@example.test", "secret")
        client = Mock()
        client.login.return_value = "OK", []
        client.select.return_value = "OK", [b"0"]
        factory = Mock(return_value=client)
        test_receive(account, client_factory=factory)
        client.fetch.assert_not_called()
        for count in (None, b"invalid", b"1"):
            with self.subTest(count=count), self.assertRaises(imaplib.IMAP4.error):
                client.select.return_value = "OK", [count]
                client.fetch.return_value = "OK", [None]
                test_receive(account, client_factory=factory)
        self.assertEqual(client.logout.call_count, 4)

    def test_exmail_password_cannot_be_reused_outside_the_exact_identity(self):
        account = MailAccount("a", "a@example.test", "IMAP.exmail.qq.com", "a@example.test", "secret",
                              smtp_host="SMTP.exmail.qq.com")
        factory = Mock()
        for changes in ({"host": "different.test"}, {"port": 1993}, {"smtp_host": "different.test"},
                        {"smtp_port": 587}, {"smtp_security": "starttls"}, {"smtp_username": "other"}):
            with self.subTest(changes=changes), self.assertRaisesRegex(MailboxLoginError, "smtp_password_required"):
                test_send(replace(account, **changes), ssl_factory=factory, starttls_factory=factory)
        factory.assert_not_called()
        client = factory.return_value
        client.send_message.return_value = {}
        test_send(account, ssl_factory=factory, starttls_factory=factory)
        client.login.assert_called_once_with(account.username, account.password)

    def test_starttls_rejection_never_sends_and_redacts_credentials(self):
        account = MailAccount("a", "a@example.test", "imap.example.test", "a@example.test", "secret",
                              smtp_host="smtp.example.test", smtp_security="starttls", smtp_port=587,
                              smtp_username="sender", smtp_password="dedicated")
        client = Mock()
        factory = Mock(return_value=client)
        client.login.side_effect = smtplib.SMTPAuthenticationError(535, b"provider echoed secret")
        with self.assertRaises(MailboxLoginError) as failure:
            test_send(account, ssl_factory=Mock(side_effect=AssertionError), starttls_factory=factory)
        self.assertEqual(str(failure.exception), "mailbox_auth_failed")
        self.assertEqual([c[0] for c in client.method_calls], ["ehlo", "starttls", "ehlo", "login", "quit"])
        self.assertTrue(client.starttls.call_args.kwargs["context"].check_hostname)
        client.login.assert_called_once_with("sender", "dedicated")
        client.reset_mock()
        client.starttls.side_effect = ssl.SSLError("handshake failed")
        with self.assertRaises(ssl.SSLError):
            test_send(account, ssl_factory=Mock(side_effect=AssertionError), starttls_factory=factory)
        client.login.assert_not_called()
        client.send_message.assert_not_called()

    def test_configuration_rejects_non_text_controls_and_recipient_lists(self):
        base = {"id": "a", "address": "a@example.test", "host": "imap.exmail.qq.com", "password": "secret"}
        for field in ("smtp_host", "smtp_username", "smtp_password", "username", "password", "folder", "address"):
            for invalid in (None, False, [], {}, "control\x00", "header\r\n", "surrogate\ud800"):
                with self.subTest(field=field, value=repr(invalid)), self.assertRaisesRegex(ValueError, "invalid mailbox"):
                    parse_accounts([{**base, field: invalid}])
        for invalid in ("a@example.test,b", "a@example.test;copy", "a@example.test(comment)"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                parse_accounts([{**base, "address": invalid}])


class MailReceiverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp.name) / "relay.db")
        self.server = RelayServer(("127.0.0.1", 0), "a" * 64, self.db,
                                  read_api_key="b" * 64, auth_client=FakeCentralAuth())
        self.account = MailAccount("work-a", "a@example.test", "imap.example.test", "a@example.test", "synthetic-secret")
        self.client = FakeIMAP()
        self.connections = []

    def tearDown(self):
        self.server.server_close()
        self.temp.cleanup()

    def factory(self, host, port, *, ssl_context, timeout):
        self.assertTrue(ssl_context.check_hostname)
        self.assertEqual(ssl_context.verify_mode, ssl.CERT_REQUIRED)
        self.assertEqual(timeout, 15)
        self.connections.append(host)
        return self.client

    def receiver(self, accounts=None, ingest=None, factory=None):
        return MailReceiver(self.db, accounts or [self.account], ingest or self.server.ingest_message,
                            client_factory=factory or self.factory)

    def messages(self):
        with open_db(self.db) as connection:
            return [dict(row) for row in connection.execute("SELECT * FROM messages ORDER BY id")]

    def state(self, account=None):
        with open_db(self.db) as connection:
            return dict(connection.execute("SELECT * FROM mailbox_state WHERE state_key=?",
                                           ((account or self.account).state_key,)).fetchone())

    def test_first_connection_skips_history_then_ingests_new_and_resumes(self):
        self.client.messages[5] = raw_mail().as_bytes()
        receiver = self.receiver()
        receiver.poll_account(self.account)
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.client.fetches, [])
        self.client.messages[6] = raw_mail().as_bytes()
        receiver.poll_account(self.account)
        self.receiver().poll_account(self.account)
        messages = self.messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["recipient"], self.account.address)
        self.assertEqual(enrich_message(messages[0])["verification_code"], "a7C91d")
        self.assertEqual(self.client.fetches, [6])
        self.assertTrue(receiver.status()[0]["last_success_at"])
        self.assertTrue(self.client.closed)

    def test_accounts_are_isolated_and_bad_account_does_not_block_next(self):
        bad = self.account
        good = replace(self.account, id="work-b", address="b@example.test", host="good.example.test", start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        broken = FakeIMAP()
        broken.fail_login = True
        receiver = self.receiver([bad, good], factory=lambda host, *a, **k: broken if host == bad.host else self.client)
        with patch.object(receiver.stop, "wait", return_value=False):
            receiver.poll_once()
        self.assertEqual(self.messages()[0]["recipient"], good.address)
        statuses = receiver.status()
        self.assertEqual(statuses[0]["last_error"], "mailbox_auth_failed")
        self.assertTrue(statuses[1]["last_success_at"])
        self.assertNotIn("secret", json.dumps(statuses))

    def test_replay_after_commit_before_checkpoint_notifies_once(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        notifications = []
        class Recorder:
            def send(self, message):
                notifications.append(message)
        self.server.notifier = Recorder()
        def crash_after_commit(payload):
            self.server.ingest_message(payload)
            raise RuntimeError("crash")
        receiver = self.receiver(ingest=crash_after_commit)
        receiver.poll_once()
        self.receiver().poll_account(self.account)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(len(notifications), 1)

    def test_network_failure_does_not_advance_cursor(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        self.client.fail_fetch = True
        receiver = self.receiver()
        receiver.poll_once()
        self.assertEqual(self.messages(), [])
        self.client.fail_fetch = False
        with patch("mail_receiver.time.time", return_value=time.time() + 61):
            receiver.poll_once()
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(receiver.status()[0]["last_error"], "")

    def test_login_failure_backs_off_across_restart_and_recovers(self):
        self.client.fail_login = True
        receiver = self.receiver()
        receiver.poll_once()
        status = receiver.status()[0]
        self.assertEqual(status["last_error"], "mailbox_auth_failed")
        self.assertGreaterEqual(status["next_retry_at"], int(time.time()) + 299)
        self.receiver().poll_once()
        self.assertEqual(self.client.login_calls, 1)
        self.client.fail_login = False
        with patch("mail_receiver.time.time", return_value=status["next_retry_at"] + 1):
            receiver.poll_once()
        self.assertEqual(self.client.login_calls, 2)
        self.assertEqual(receiver.status()[0]["last_error"], "")

    def test_disconnected_login_is_a_transient_failure(self):
        receiver = self.receiver()
        with patch.object(self.client, "login", side_effect=imaplib.IMAP4.abort("private response")):
            receiver.poll_once()
        status = receiver.status()[0]
        self.assertEqual(status["last_error"], "mailbox_sync_failed")
        self.assertLessEqual(status["next_retry_at"], int(time.time()) + 30)
        self.assertNotIn("private", str(status))

    def test_password_change_clears_only_that_streams_auth_backoff(self):
        self.client.fail_login = True
        receiver = self.receiver()
        receiver.poll_once()
        self.assertEqual(receiver.status()[0]["last_error"], "mailbox_auth_failed")
        replacement = replace(self.account, password="new-synthetic-secret")
        receiver.replace_accounts([replacement])
        status = receiver.status()[0]
        self.assertEqual(status["last_error"], "")
        self.assertEqual(status["next_retry_at"], 0)
        self.assertEqual(receiver.status()[0]["next_retry_at"], 0)

    def test_uidvalidity_change_fails_closed_without_replaying(self):
        receiver = self.receiver()
        receiver.poll_account(self.account)
        self.client.validity = 2
        self.client.messages[1] = raw_mail().as_bytes()
        receiver.poll_account(self.account)
        self.assertEqual(self.messages(), [])
        self.assertEqual(receiver.status()[0]["last_error"], "uidvalidity_changed")
        self.client.validity = 1
        replacement = replace(self.account, password="new-password")
        receiver.replace_accounts([replacement])
        receiver.poll_once()
        self.receiver([replacement]).poll_once()
        self.assertEqual(self.client.login_calls, 2)
        self.assertEqual(receiver.status()[0]["last_error"], "uidvalidity_changed")
        self.assertEqual(self.messages(), [])

    def test_sparse_uid_windows_resume_after_confirmed_empty_ranges(self):
        self.account = replace(self.account, start_from="all")
        window = mail_receiver.UID_WINDOW
        uid = window * 2 + 17
        self.client.messages[uid] = raw_mail().as_bytes()
        self.client.fail_fetch = True
        receiver = self.receiver()
        receiver.poll_once()
        self.assertEqual(self.client.searches, [(1, window), (window + 1, 2 * window), (2 * window + 1, uid)])
        self.assertEqual(self.state()["last_uid"], 2 * window)
        self.client.fail_fetch = False
        self.receiver().poll_account(self.account)
        self.assertEqual(self.client.searches[-1], (2 * window + 1, uid))
        self.assertEqual(self.state()["last_uid"], uid)
        self.assertEqual(self.client.fetches, [uid])

    def test_sparse_mailbox_cannot_monopolize_a_round(self):
        self.account = replace(self.account, start_from="all")
        bound = mail_receiver.UID_WINDOW * mail_receiver.SEARCHES_PER_POLL
        self.client.messages[bound + 1] = raw_mail().as_bytes()
        receiver = self.receiver()
        receiver.poll_once()
        self.assertEqual(len(self.client.searches), mail_receiver.SEARCHES_PER_POLL)
        self.assertEqual(self.state()["last_uid"], bound)
        self.assertEqual(self.client.fetches, [])
        receiver.poll_once()
        self.assertEqual(self.client.fetches, [bound + 1])

    def test_batch_limit_never_advances_past_unprocessed_results(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages = dict.fromkeys([9, 3, 4, 1, 5], raw_mail().as_bytes())
        receiver = self.receiver()
        with patch("mail_receiver.BATCH_SIZE", 2), patch("mail_receiver.UID_WINDOW", 6):
            receiver.poll_once()
            self.assertEqual(self.client.fetches, [1, 3])
            self.assertEqual(self.state()["last_uid"], 3)
            receiver.poll_once()
            self.assertEqual(self.client.fetches, [1, 3, 4, 5])
            self.assertEqual(self.state()["last_uid"], 5)
            receiver.poll_once()
        self.assertEqual(self.client.fetches, [1, 3, 4, 5, 9])
        self.assertEqual(len(self.messages()), 5)

    def test_uidnext_snapshot_defers_arrivals_during_search(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        receiver = self.receiver()
        original = self.client.uid
        def arrive(command, *args):
            if command == "search":
                self.client.messages[2] = raw_mail().as_bytes()
            return original(command, *args)
        with patch.object(self.client, "uid", side_effect=arrive):
            receiver.poll_once()
        self.assertEqual(self.client.fetches, [1])
        receiver.poll_once()
        self.assertEqual(self.client.fetches, [1, 2])

    def test_missing_invalid_or_out_of_range_search_cannot_skip_mail(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        receiver = self.receiver()
        for response in ([], [None], [b"bad"], [b"1 2"], [b"0"], [b"1", b""]):
            with self.subTest(response=response), patch.object(self.client, "uid", return_value=("OK", response)):
                with self.assertRaises(imaplib.IMAP4.error):
                    receiver.poll_account(self.account)
                self.assertEqual(self.state()["last_uid"], 0)
        receiver.poll_once()
        self.assertEqual(self.client.fetches, [1])

    def test_fetch_validates_uid_even_when_metadata_follows_literal(self):
        self.account = replace(self.account, start_from="all")
        raw = self.client.messages[12] = raw_mail().as_bytes()
        receiver = self.receiver()
        def fetch(uid):
            return [("OK", [b"12"]),
                    ("OK", [(b"1 (BODY[]<0> {x}", raw), f" UID {uid} RFC822.SIZE {len(raw)})".encode()])]
        with patch.object(self.client, "uid", side_effect=fetch(11)):
            receiver.poll_once()
        self.assertEqual(self.state()["last_uid"], 0)
        self.assertEqual(self.messages(), [])
        with patch.object(self.client, "uid", side_effect=fetch(12)):
            receiver.poll_account(self.account)
        self.assertEqual(self.state()["last_uid"], 12)
        self.assertEqual(len(self.messages()), 1)

    def test_imaplib_parses_empty_search_and_fetch_literal_without_a_socket(self):
        raw = raw_mail().as_bytes()

        class Transcript(imaplib.IMAP4):
            def open(self, *args, **kwargs):
                self.input = BytesIO(b"* OK ready\r\n")

            def read(self, size):
                return self.input.read(size)

            def readline(self):
                return self.input.readline()

            def send(self, data):
                tag, command = data.rstrip(b"\r\n").split(b" ", 1)
                if command == b"CAPABILITY":
                    result = b"* CAPABILITY IMAP4rev1\r\n"
                elif command.startswith(b"LOGIN "):
                    result = b""
                elif command == b'EXAMINE "INBOX"':
                    result = (b"* 1 EXISTS\r\n* OK [UIDVALIDITY 3] valid\r\n"
                              b"* OK [UIDNEXT 6] next\r\n")
                elif command == b"UID SEARCH UID 1:3":
                    result = b"* SEARCH\r\n"
                elif command == b"UID SEARCH UID 4:5":
                    result = b"* SEARCH 5\r\n"
                elif command.startswith(b"UID FETCH 5 (UID RFC822.SIZE BODY.PEEK[]<0."):
                    result = (b"* 1 FETCH (BODY[]<0> {%d}\r\n" % len(raw)
                              + raw + b" UID 5 RFC822.SIZE %d)\r\n" % len(raw))
                elif command == b"LOGOUT":
                    result = b"* BYE closing\r\n"
                else:
                    raise AssertionError("unexpected IMAP command")
                self.input.close()
                self.input = BytesIO(result + tag + b" OK done\r\n")

            def shutdown(self):
                self.input.close()

        self.account = replace(self.account, start_from="all")
        receiver = self.receiver(factory=lambda *a, **kw: Transcript())
        with patch("mail_receiver.UID_WINDOW", 3):
            receiver.poll_account(self.account)
        self.assertEqual(self.state()["last_uid"], 5)
        self.assertEqual(self.messages()[0]["source_message_id"], f"imap:{self.account.state_key}:3:5")

    def test_invalid_or_regressing_uidnext_never_rewinds_cursor(self):
        self.client.messages[5] = raw_mail().as_bytes()
        receiver = self.receiver()
        receiver.poll_account(self.account)
        for next_uid in (0, 5, 2 ** 32):
            def response(name):
                return name, [b"1" if name == "UIDVALIDITY" else str(next_uid).encode()]
            with self.subTest(next_uid=next_uid), patch.object(self.client, "response", side_effect=response):
                with self.assertRaises(imaplib.IMAP4.error):
                    receiver.poll_account(self.account)
                self.assertEqual(self.state()["last_uid"], 5)
                self.assertEqual(self.client.searches, [])

    def test_paused_or_backed_off_accounts_do_not_delay_active_ones(self):
        second = replace(self.account, id="b", address="b@example.test")
        third = replace(self.account, id="c", address="c@example.test")
        receiver = self.receiver([self.account, second, third])
        receiver._update(self.account, last_error="uidvalidity_changed")
        receiver._update(second, next_retry_at=int(time.time()) + 3600)
        with patch.object(receiver.stop, "wait") as pause:
            receiver.poll_once()
            pause.assert_not_called()
        self.assertEqual(self.client.login_calls, 1)
        self.assertTrue(self.state(third)["last_success_at"])

    def test_sqlite_outage_does_not_stop_other_accounts_or_next_round(self):
        second = replace(self.account, id="b", address="b@example.test")
        receiver = self.receiver([self.account, second])
        original = mail_receiver._db
        def fail_first(path):
            nonlocal failed
            if not failed:
                failed = True
                raise sqlite3.OperationalError("private database path")
            return original(path)
        failed = False
        with patch.object(receiver.stop, "wait", return_value=False):
            with patch("mail_receiver._db", side_effect=fail_first), self.assertLogs("mail_receiver", "WARNING") as log:
                receiver.poll_once()
            self.assertNotIn("private", str(log.output))
            self.assertFalse(self.state()["last_success_at"])
            self.assertTrue(self.state(second)["last_success_at"])
            receiver.poll_once()
            self.assertTrue(self.state()["last_success_at"])
            self.client.fail_login = True
            with patch.object(receiver, "_update", side_effect=sqlite3.OperationalError("private status")), \
                    self.assertLogs("mail_receiver", "WARNING") as log:
                receiver.poll_once()
            self.assertEqual(len(log.output), 2)
            self.assertNotIn("private", str(log.output))

    def test_failed_database_commit_does_not_publish_replacement(self):
        receiver = self.receiver()
        replacement = replace(self.account, id="new", address="other@example.test")
        original = mail_receiver._db
        @contextmanager
        def fail_commit(path):
            with original(path) as connection:
                yield connection
                raise sqlite3.OperationalError("commit failed")
        with patch("mail_receiver._db", fail_commit), self.assertRaises(sqlite3.OperationalError):
            receiver.replace_accounts([replacement])
        self.assertEqual(receiver.accounts, [self.account])
        self.assertEqual(receiver.status()[0]["address"], self.account.address)
        with open_db(self.db) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM mailbox_state").fetchone()[0], 1)

    def test_inflight_fetch_does_not_block_status_or_commit_after_reconfiguration(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        receiver = self.receiver()
        original = receiver._fetch
        entered, resume = threading.Event(), threading.Event()
        def blocked_fetch(client, uid):
            entered.set()
            if not resume.wait(10):
                raise TimeoutError("fetch not released")
            return original(client, uid)
        with patch.object(receiver, "_fetch", side_effect=blocked_fetch), ThreadPoolExecutor(max_workers=2) as pool:
            job = pool.submit(receiver.poll_once)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(pool.submit(receiver.status).result(timeout=3)[0]["id"], self.account.id)
                pool.submit(receiver.replace_accounts, []).result(timeout=3)
                # Re-add even the identical account value. The prior poll is obsolete.
                pool.submit(receiver.replace_accounts, [self.account]).result(timeout=3)
            finally:
                resume.set()
            job.result(timeout=5)
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.state()["last_uid"], 0)
        self.assertFalse(self.state()["last_success_at"])
        receiver.poll_once()
        self.assertEqual(len(self.messages()), 1)

    def test_password_rotation_drops_old_login_failure_but_preserves_unrelated_poll(self):
        receiver = self.receiver()
        updated = replace(self.account, password="new-password")
        def rotate(*args):
            receiver.replace_accounts([updated])
            raise imaplib.IMAP4.error("stale login failure")
        with patch.object(self.client, "login", side_effect=rotate):
            receiver.poll_once()
        self.assertEqual(self.state()["last_error"], "")
        self.assertEqual(self.state()["next_retry_at"], 0)
        other = replace(updated, id="b", address="b@example.test")
        original = self.client.login
        def add_other(*args):
            receiver.replace_accounts([replace(updated), other])
            return original(*args)
        with patch.object(self.client, "login", side_effect=add_other):
            receiver.poll_once()
        self.assertTrue(self.state()["last_success_at"])

    def test_close_interrupts_pending_fetch_and_discards_late_response(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        receiver = self.receiver()
        entered, interrupted = threading.Event(), threading.Event()
        self.client.socket = Mock()
        self.client.socket.return_value.shutdown.side_effect = lambda *_: interrupted.set()
        original = receiver._fetch
        def pending(client, uid):
            entered.set()
            interrupted.wait(10)
            return original(client, uid)
        with patch.object(receiver, "_fetch", side_effect=pending):
            receiver.start()
            thread = receiver.thread
            try:
                self.assertTrue(entered.wait(5))
                receiver.start()
                self.assertIs(receiver.thread, thread)
            finally:
                receiver.close()
        self.assertTrue(interrupted.is_set())
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.messages(), [])
        self.assertEqual(self.state()["last_uid"], 0)


    def test_oversized_mail_is_counted_and_does_not_block_codes(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages = {1: b"x" * (MAX_MAIL_BYTES + 5), 2: raw_mail().as_bytes()}
        receiver = self.receiver()
        receiver.poll_account(self.account)
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(receiver.status()[0]["skipped_count"], 1)

    def test_provider_size_underestimate_does_not_block_new_mail(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        # Observed Tencent response: RFC822.SIZE=7761, literal length=7763.
        self.client.reported_size_delta = -2
        receiver = self.receiver()
        receiver.poll_once()
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(enrich_message(self.messages()[0])["verification_code"], "a7C91d")
        self.assertEqual(receiver.status()[0]["last_error"], "")
        self.receiver().poll_account(self.account)
        self.assertEqual(len(self.messages()), 1)

    def test_short_fetch_is_retried_without_advancing_cursor(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages[1] = raw_mail().as_bytes()
        self.client.truncate_bytes = 3
        receiver = self.receiver()
        receiver.poll_once()
        self.assertEqual(self.messages(), [])
        self.assertEqual(receiver.status()[0]["last_error"], "mailbox_sync_failed")
        self.client.truncate_bytes = 0
        receiver.poll_account(self.account)
        self.assertEqual(len(self.messages()), 1)

    def test_plain_html_subject_and_attachments_preserve_case(self):
        html = raw_mail("<head><style>OTP 999999</style></head><p>Your OTP is <b>a7C91d</b></p><script>OTP 111111</script>", html=True)
        html.add_attachment(b"Your OTP is 222222", maintype="text", subtype="plain", filename="attachment.txt")
        payload = parse_email(html.as_bytes(), self.account, "imap:test:1")
        self.assertEqual(payload["content"], "Your OTP is a7C91d")
        self.assertEqual(enrich_message(parse_message(payload))["tag"], "测试平台")
        mail = raw_mail("正文无验证码", subject="Your OTP is b8D123")
        self.assertEqual(enrich_message(parse_message(parse_email(mail.as_bytes(), self.account, "imap:test:2")))["verification_code"], "b8D123")
        alternative = raw_mail("Your OTP is A1b2C3")
        alternative.add_alternative("<p>Your OTP is 999999</p>", subtype="html")
        self.assertIn("A1b2C3", parse_email(alternative.as_bytes(), self.account, "imap:test:3")["content"])

    def test_whitespace_only_subject_does_not_block_the_next_uid(self):
        self.account = replace(self.account, start_from="all")
        self.client.messages = {1: b"Subject: =?utf-8?Q?=20?=\n\n", 2: raw_mail().as_bytes()}
        receiver = self.receiver()
        receiver.poll_once()
        messages = self.messages()
        self.assertEqual([m["content"] for m in messages], ["[无文本正文]", "Your OTP is a7C91d"])
        self.assertEqual(self.state()["last_uid"], 2)

    def test_named_inline_file_and_empty_text_alternative_do_not_shadow_html(self):
        mail = raw_mail("\n")
        mail.add_alternative("<p>Your OTP is a7C91d</p><div>sender &amp", subtype="html")
        mail.make_mixed()
        named = EmailMessage()
        named.set_content("OTP 777777")
        named.add_header("Content-Disposition", "inline", filename="attachment.txt")
        mail.get_payload().insert(0, named)
        parsed = parse_email(mail.as_bytes(), self.account, "imap:body")
        self.assertIn("sender &", parsed["content"])
        self.assertNotIn("777777", parsed["content"])
        self.assertEqual(enrich_message(parse_message(parsed))["verification_code"], "a7C91d")

    def test_body_and_subject_boundaries_cannot_turn_partial_tokens_into_codes(self):
        for field, limit in (("subject", 2048), ("content", 32768)):
            for token, expected in (("aB1234", ""), ("aB12.", "aB12")):
                marker = " OTP: "
                value = ("x" * (limit - len(marker) - 4)) + marker + token
                mail = raw_mail(**{field: value, "subject" if field == "content" else "content": "ordinary"})
                with self.subTest(field=field, token=token):
                    parsed = parse_email(mail.as_bytes(), self.account, "imap:limit")
                    self.assertLessEqual(len(parsed[field]), limit)
                    self.assertEqual(enrich_message(parse_message(parsed))["verification_code"], expected)

    def test_two_mailboxes_same_content_and_concurrent_retries(self):
        payload = parse_email(raw_mail().as_bytes(), self.account, "same-id")
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(self.server.ingest_message, [payload] * 12))
        self.assertEqual(sum(not result["duplicate"] for result in results), 1)
        other = self.server.ingest_message({**payload, "recipient": "b@example.test"})
        new_mail = self.server.ingest_message({**payload, "source_message_id": "new-id"})
        self.assertFalse(other["duplicate"])
        self.assertFalse(new_mail["duplicate"])
        self.assertEqual(len(self.messages()), 3)

    def test_mail_notification_identifies_receiving_account(self):
        calls = []
        class Client:
            def request(self, *args, **kwargs):
                calls.append(kwargs)
        notifier = FeishuNotifier("", "", "test-chat", client=Client())
        notifier.send({"id": 1, "message_type": "email", "verification_code": "a7C91d",
                       "recipient": self.account.address, "sender": "source@example.test"})
        self.assertEqual(calls[0]["payload"]["msg_type"], "interactive")
        text = json.dumps(json.loads(calls[0]["payload"]["content"]), ensure_ascii=False)
        self.assertIn("接收邮箱：a@example.test", text)
        self.assertIn("a7C91d", text)

    def test_configuration_validation_and_secret_redaction(self):
        path = Path(self.temp.name) / "accounts.json"
        record = {"id": "a", "address": "a@example.test", "host": "imap.exmail.qq.com", "password": "private-test-password"}
        path.write_text(json.dumps([record]), encoding="utf-8")
        account = load_accounts(str(path))[0]
        self.assertEqual(account.username, record["address"])
        self.assertNotIn(record["password"], repr(account))
        for records in ([record, record], [{**record, "port": 143, "tls": False}], [{**record, "folder": "INBOX\r\n"}], [{**record, "address": "bad"}], {}):
            path.write_text(json.dumps(records), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid mailbox configuration"):
                load_accounts(str(path))

    def test_legacy_database_migration_preserves_sms_identity(self):
        path = str(Path(self.temp.name) / "old.db")
        message = parse_message({"from": "10086", "content": "OTP 123456"})
        key = fingerprint(message)
        with open_db(path) as connection:
            connection.execute("""CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL,
                message_type TEXT NOT NULL, sender TEXT NOT NULL, content TEXT NOT NULL,
                source_received_at TEXT NOT NULL, sim_info TEXT NOT NULL,
                device_name TEXT NOT NULL, app_version TEXT NOT NULL,
                message_key TEXT NOT NULL UNIQUE, source_ip TEXT NOT NULL)""")
            connection.execute("INSERT INTO messages VALUES (1, '', 'sms', '10086', 'OTP 123456', '', '', '', '', ?, '')", (key,))
        init_db(path)
        init_db(path)
        with open_db(path) as connection:
            row = connection.execute("SELECT id, content, message_key, recipient, subject, source_message_id FROM messages").fetchone()
        self.assertEqual(tuple(row), (1, "OTP 123456", key, "", "", ""))


if __name__ == "__main__":
    unittest.main()
