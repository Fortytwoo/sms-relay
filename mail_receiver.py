"""Read-only IMAP ingestion; credentials stay in a server-side configuration file."""
from __future__ import annotations

import hashlib
import imaplib
import json
import logging
import re
import smtplib
import socket
import sqlite3
import ssl
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from email import policy
from email.errors import MessageError
from email.message import EmailMessage
from email.parser import BytesHeaderParser, BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Callable


MAX_MAIL_BYTES = 2 * 1024 * 1024
BATCH_SIZE = 50
# Even ten-digit UIDs and separators fit well below imaplib's response line limit.
UID_WINDOW = 50_000
SEARCHES_PER_POLL = 8
_INVALID_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_LOG = logging.getLogger(__name__)


class MailboxLoginError(Exception):
    """Provider rejected login; do not retain its response."""


def normalize_address(value: str) -> str:
    if (not isinstance(value, str) or len(value) > 320 or _INVALID_TEXT.search(value)
            or not re.fullmatch(r'[^\s@<>,;:"\\()]+@[^\s@<>,;:"\\()]+', value)):
        raise ValueError("recipient must be a single email address")
    local, domain = value.rsplit("@", 1)
    return local + "@" + domain.lower()


@dataclass(frozen=True)
class MailAccount:
    id: str
    address: str
    host: str
    username: str
    password: str = field(repr=False)
    port: int = 993
    folder: str = "INBOX"
    start_from: str = "latest"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: str = "ssl"
    smtp_username: str = ""
    smtp_password: str = field(default="", repr=False)

    @property
    def state_key(self) -> str:
        # A changed server/folder/login is a new stream, even when its label is reused.
        identity = [self.id, self.address, self.host, self.port, self.username, self.folder]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def load_accounts(path: str) -> list[MailAccount]:
    if not path:
        return []
    try:
        file = Path(path)
        if not file.exists():
            return []
        records = json.loads(file.read_text(encoding="utf-8-sig"))
        return parse_accounts(records)
    except (ValueError, TypeError, OSError):
        raise ValueError("invalid mailbox configuration; see docs/EMAIL.md") from None


def parse_accounts(records: object) -> list[MailAccount]:
    try:
        if not isinstance(records, list) or len(records) > 100:
            raise ValueError
        accounts = []
        for record in records:
            if not isinstance(record, dict):
                raise ValueError
            if set(record) - set(MailAccount.__dataclass_fields__):
                raise ValueError
            values = dict(record)
            for name, value in values.items():
                if name not in {"port", "smtp_port"} and (
                        not isinstance(value, str) or _INVALID_TEXT.search(value)):
                    raise ValueError
            values["username"] = values.get("username") or values.get("address")
            if (isinstance(values.get("host"), str)
                    and values["host"].lower() == "imap.exmail.qq.com"
                    and not values.get("smtp_host")):
                values["smtp_host"] = "smtp.exmail.qq.com"
            account = MailAccount(**values)
            if any(not isinstance(getattr(account, name), str) or not getattr(account, name)
                   for name in ("id", "address", "host", "username", "password", "folder")):
                raise ValueError
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account.id):
                raise ValueError
            if type(account.port) is not int or not 1 <= account.port <= 65535:
                raise ValueError
            if type(account.smtp_port) is not int or not 1 <= account.smtp_port <= 65535:
                raise ValueError
            if account.smtp_security not in {"ssl", "starttls"}:
                raise ValueError
            if account.start_from not in {"latest", "all"}:
                raise ValueError
            # Use ASCII IMAP folder names (modified UTF-7 for non-ASCII folders).
            if not account.folder.isascii() or any(c in account.folder for c in '\r\n"\\'):
                raise ValueError
            if re.search(r"[\s/@\\?#]", account.host + account.smtp_host):
                raise ValueError
            values["address"] = normalize_address(account.address)
            accounts.append(MailAccount(**values))
        if len({a.id for a in accounts}) != len(accounts):
            raise ValueError
        if len({a.address for a in accounts}) != len(accounts):
            raise ValueError
        return accounts
    except (ValueError, TypeError):
        # Do not include JSON decoder excerpts or paths containing credentials.
        raise ValueError("invalid mailbox configuration; see docs/EMAIL.md") from None


def _select_readonly(client, account: MailAccount) -> int:
    try:
        kind, _ = client.login(account.username, account.password)
    except imaplib.IMAP4.abort:
        # A dropped connection is not evidence that the password was rejected.
        raise imaplib.IMAP4.error("login_interrupted") from None
    except imaplib.IMAP4.error:
        raise MailboxLoginError("mailbox_auth_failed") from None
    if kind != "OK":
        raise MailboxLoginError("mailbox_auth_failed")
    kind, data = client.select('"' + account.folder + '"', readonly=True)
    if kind != "OK" or not data or not isinstance(data[0], bytes) or not data[0].isdigit():
        raise imaplib.IMAP4.error("select_failed")
    return int(data[0])


def test_receive(account: MailAccount, *, client_factory=imaplib.IMAP4_SSL) -> None:
    client = client_factory(account.host, account.port,
                            ssl_context=ssl.create_default_context(), timeout=15)
    try:
        count = _select_readonly(client, account)
        if count:
            kind, data = client.fetch(str(count), "(BODY.PEEK[HEADER.FIELDS (SUBJECT)])")
            if kind != "OK" or not any(isinstance(part, tuple) and len(part) == 2 and isinstance(part[1], bytes)
                                       for part in data or ()):
                raise imaplib.IMAP4.error("fetch_failed")
    finally:
        try:
            client.logout()
        except Exception:
            pass


def smtp_can_reuse_password(account: MailAccount) -> bool:
    """Only the matching, implicit-TLS Exmail pair shares credentials by default."""
    return (account.host.isascii() and account.smtp_host.isascii()
            and account.host.lower() == "imap.exmail.qq.com" and account.port == 993
            and account.smtp_host.lower() == "smtp.exmail.qq.com"
            and account.smtp_port == 465 and account.smtp_security == "ssl"
            and (account.smtp_username or account.username) == account.username)


def test_send(account: MailAccount, *, ssl_factory=smtplib.SMTP_SSL,
              starttls_factory=smtplib.SMTP) -> None:
    if not account.smtp_host or account.smtp_security not in {"ssl", "starttls"}:
        raise ValueError("smtp_not_configured")
    if not account.smtp_password and not smtp_can_reuse_password(account):
        raise MailboxLoginError("smtp_password_required")
    address = normalize_address(account.address)
    context = ssl.create_default_context()
    if account.smtp_security == "ssl":
        client = ssl_factory(account.smtp_host, account.smtp_port, context=context, timeout=15)
    else:
        client = starttls_factory(account.smtp_host, account.smtp_port, timeout=15)
    try:
        if account.smtp_security == "starttls":
            client.ehlo()
            client.starttls(context=context)
            client.ehlo()
        try:
            client.login(account.smtp_username or account.username,
                         account.smtp_password or account.password)
        except smtplib.SMTPAuthenticationError as exc:
            if 400 <= exc.smtp_code < 500:
                raise smtplib.SMTPException("login_interrupted") from None
            raise MailboxLoginError("mailbox_auth_failed") from None
        mail = EmailMessage()
        mail["From"] = address
        mail["To"] = address
        mail["Subject"] = "SMS Relay mailbox connection test"
        mail.set_content("This is a connection test sent from SMS Relay.")
        refused = client.send_message(mail, from_addr=address, to_addrs=[address])
        if refused:
            raise smtplib.SMTPException("send_refused")
    finally:
        try:
            client.quit()
        except Exception:
            pass


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "head"}:
            self.hidden += 1
        if tag in {"br", "p", "div", "tr", "li", "h1", "h2"} and not self.hidden:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "head"} and self.hidden:
            self.hidden -= 1
        if tag in {"p", "div", "tr", "li", "h1", "h2"} and not self.hidden:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


class _IncomingMessage(EmailMessage):
    def is_attachment(self) -> bool:
        # Forwarders sometimes label a named file "inline" or omit its disposition.
        return super().is_attachment() or self.get_filename() is not None


def _truncate(text: str, limit: int) -> str:
    # Cutting through a token could turn a partial code into a different valid code.
    if len(text) > limit and text[limit].isascii() and text[limit].isalnum():
        partial = re.search(r"(?<![A-Za-z0-9])[A-Za-z0-9]{1,32}\Z", text[:limit])
        if partial:
            limit = partial.start()
    return text[:limit].rstrip()


def _body_text(mail: EmailMessage) -> str:
    for subtype in ("plain", "html"):
        part = mail.get_body(preferencelist=(subtype,))
        if part is None:
            continue
        try:
            content = part.get_content()
        except (LookupError, ValueError):
            content = (part.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
        if subtype == "html":
            parser = _HTMLText()
            parser.feed(content)
            parser.close()
            content = "".join(parser.parts)
        content = _truncate(content.strip(), 32768)
        if content:
            return content
    return ""


def _header(mail: EmailMessage, name: str) -> str:
    try:
        return str(mail.get(name, "")).strip()
    except (MessageError, ValueError, LookupError, RecursionError):
        return ""


def parse_email(raw: bytes, account: MailAccount, source_id: str) -> dict[str, str]:
    if len(raw) > MAX_MAIL_BYTES:
        raise ValueError("mail_too_large")
    try:
        mail = BytesParser(_class=_IncomingMessage, policy=policy.default).parsebytes(raw)
        content = _body_text(mail)
    except (MessageError, ValueError, LookupError, RecursionError):
        # A malformed MIME tree must not hold later UIDs behind the same message.
        mail = BytesHeaderParser(policy=policy.default).parsebytes(raw)
        content = ""
    subject = _truncate(_header(mail, "Subject"), 2048)
    timestamp = ""
    try:
        timestamp = parsedate_to_datetime(_header(mail, "Date")).isoformat()
    except (TypeError, ValueError, OverflowError):
        pass
    # Keep original code case. Attachments and HTML are never persisted/rendered.
    return {"type": "email", "from": _header(mail, "From")[:512],
            "recipient": account.address, "subject": subject,
            "content": content or ("[无文本正文]" if not subject else ""),
            "received_at": timestamp, "source_message_id": source_id}


@contextmanager
def _db(path: str):
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


class MailReceiver:
    def __init__(self, db_path: str, accounts: list[MailAccount], ingest: Callable,
                 *, client_factory=imaplib.IMAP4_SSL):
        self.db_path, self.accounts, self.ingest = db_path, list(accounts), ingest
        self.client_factory = client_factory
        self.accounts_lock = threading.RLock()
        self.stop = threading.Event()
        self._changed = threading.Event()
        self._client = None
        self.thread: threading.Thread | None = None
        with _db(db_path) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS mailbox_state (
                state_key TEXT PRIMARY KEY, uidvalidity TEXT NOT NULL DEFAULT '',
                last_uid INTEGER NOT NULL DEFAULT 0,
                last_success_at TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '', skipped_count INTEGER NOT NULL DEFAULT 0,
                next_retry_at INTEGER NOT NULL DEFAULT 0,
                consecutive_failures INTEGER NOT NULL DEFAULT 0
            )""")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(mailbox_state)")}
            for name in ("next_retry_at", "consecutive_failures"):
                if name not in columns:
                    connection.execute(f"ALTER TABLE mailbox_state ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0")
            for account in accounts:
                connection.execute("INSERT OR IGNORE INTO mailbox_state(state_key) VALUES (?)",
                                   (account.state_key,))

    def status(self) -> list[dict]:
        with self.accounts_lock, _db(self.db_path) as connection:
            return [{"id": a.id, "address": a.address,
                     **dict(connection.execute(
                         "SELECT last_success_at, last_error, skipped_count, next_retry_at FROM mailbox_state WHERE state_key = ?",
                         (a.state_key,)).fetchone())} for a in self.accounts]

    def _active(self, account: MailAccount) -> bool:
        # Each immutable account object identifies one uninterrupted configuration.
        with self.accounts_lock:
            return not self.stop.is_set() and any(a is account for a in self.accounts)

    def _update(self, account: MailAccount, **values):
        with self.accounts_lock:
            if not self._active(account):
                return
            with _db(self.db_path) as connection:
                connection.execute("UPDATE mailbox_state SET " +
                                   ", ".join(name + " = ?" for name in values) + " WHERE state_key = ?",
                                   [*values.values(), account.state_key])

    @staticmethod
    def _ok(response):
        kind, data = response
        if kind != "OK":
            raise imaplib.IMAP4.error("imap_request_failed")
        return data

    @staticmethod
    def _number(client, name):
        _, values = client.response(name)
        if (not values or not values[0] or not values[0].isdigit()
                or not 1 <= int(values[0]) <= 0xffffffff):
            raise imaplib.IMAP4.error("missing_mailbox_identity")
        return int(values[0])

    def _search(self, client, first: int, last: int) -> list[int]:
        result = self._ok(client.uid("search", None, "UID", f"{first}:{last}"))
        # Only an explicit empty SEARCH result confirms a gap. Do not checkpoint
        # an absent, malformed, or out-of-window server response.
        if not result or len(result) != 1 or not isinstance(result[0], bytes):
            raise imaplib.IMAP4.error("mail_search_missing")
        tokens = result[0].split()
        if any(not uid.isdigit() or not first <= int(uid) <= last for uid in tokens):
            raise imaplib.IMAP4.error("mail_search_invalid")
        return sorted({int(uid) for uid in tokens})

    def _fetch(self, client, uid: int) -> bytes | None:
        response = self._ok(client.uid("fetch", str(uid),
            f"(UID RFC822.SIZE BODY.PEEK[]<0.{MAX_MAIL_BYTES + 1}>)"))
        parts = [(index, part) for index, part in enumerate(response) if isinstance(part, tuple)]
        if len(parts) != 1:
            # Expunged between SEARCH and FETCH, or an ambiguous response. Retry safely.
            raise imaplib.IMAP4.error("mail_missing")
        index, (metadata, raw) = parts[0]
        if not isinstance(metadata, bytes) or not isinstance(raw, bytes):
            raise imaplib.IMAP4.error("mail_literal_invalid")
        # IMAP servers can put UID or SIZE after the body literal.
        if index + 1 < len(response) and isinstance(response[index + 1], bytes):
            metadata += b" " + response[index + 1]
        identity = re.findall(rb"\bUID\s+(\d+)\b", metadata, re.IGNORECASE)
        size = re.search(rb"\bRFC822\.SIZE\s+(\d+)\b", metadata, re.IGNORECASE)
        origin = re.search(rb"\bBODY\[\]<(\d+)>", metadata, re.IGNORECASE)
        if (len(identity) != 1 or int(identity[0]) != uid or size is None
                or (origin and int(origin[1]) != 0)):
            raise imaplib.IMAP4.error("mail_metadata_invalid")
        if int(size[1]) > MAX_MAIL_BYTES or len(raw) > MAX_MAIL_BYTES:
            return None
        # Tencent may understate RFC822.SIZE (e.g. 7761 vs 7763 bytes).
        # Both sizes are bounded above. Only a shorter literal indicates truncation.
        if len(raw) < int(size[1]):
            raise imaplib.IMAP4.error("mail_truncated")
        return raw

    def poll_account(self, account: MailAccount):
        with self.accounts_lock:
            # Resolve equivalent caller values to the current immutable snapshot.
            account = next((a for a in self.accounts if a == account), None)
            if account is None or self.stop.is_set():
                return
        with _db(self.db_path) as connection:
            state = connection.execute("SELECT * FROM mailbox_state WHERE state_key = ?",
                                       (account.state_key,)).fetchone()
        if state["last_error"] == "uidvalidity_changed":
            return
        client = self.client_factory(account.host, account.port,
                                     ssl_context=ssl.create_default_context(), timeout=15)
        try:
            with self.accounts_lock:
                if not self._active(account):
                    return
                self._client = client
            _select_readonly(client, account)
            validity = str(self._number(client, "UIDVALIDITY"))
            if state["uidvalidity"] and state["uidvalidity"] != validity:
                # Do not silently replay historical codes after a mailbox rebuild.
                self._update(account, last_error="uidvalidity_changed", next_retry_at=0)
                return
            next_uid = self._number(client, "UIDNEXT")
            last_uid = state["last_uid"]
            if next_uid <= last_uid:
                raise imaplib.IMAP4.error("mailbox_uidnext_regressed")
            if not state["uidvalidity"]:
                last_uid = next_uid - 1 if account.start_from == "latest" else 0
                self._update(account, uidvalidity=validity, last_uid=last_uid)
            skipped = state["skipped_count"]
            remaining = BATCH_SIZE
            # UIDNEXT is a fixed exclusive bound for this SELECT. Arrivals after
            # that snapshot belong to the next poll, including a newly empty folder.
            for _ in range(SEARCHES_PER_POLL):
                if last_uid >= next_uid - 1 or not remaining:
                    break
                if not self._active(account):
                    return
                end = min(last_uid + UID_WINDOW, next_uid - 1)
                uids = self._search(client, last_uid + 1, end)
                batch = uids[:remaining]
                for uid in batch:
                    if not self._active(account):
                        return
                    raw = self._fetch(client, uid)
                    if raw is None:
                        skipped += 1
                        self._update(account, last_uid=uid, skipped_count=skipped)
                    else:
                        source_id = f"imap:{account.state_key}:{validity}:{uid}"
                        payload = parse_email(raw, account, source_id)
                        with self.accounts_lock:
                            if not self._active(account):
                                return
                            self.ingest(payload)
                            # Crash before checkpoint is safe: ingestion deduplicates.
                            self._update(account, last_uid=uid)
                    last_uid = uid
                remaining -= len(batch)
                if len(batch) < len(uids):
                    break
                if last_uid < end:
                    # Every UID returned for this window was handled, including
                    # the case where SEARCH explicitly confirmed an empty range.
                    self._update(account, last_uid=end)
                    last_uid = end
            self._update(account, last_success_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                         last_error="", next_retry_at=0, consecutive_failures=0)
        finally:
            try:
                client.logout()
            except Exception:
                pass
            with self.accounts_lock:
                if self._client is client:
                    self._client = None

    def poll_once(self):
        with self.accounts_lock:
            accounts = tuple(self.accounts)
        for index, account in enumerate(accounts):
            if self.stop.is_set():
                return
            if not self._active(account):
                continue
            try:
                if not self._poll_one(account):
                    continue
            except sqlite3.Error:
                # Storage failures can also occur before the poll or while
                # recording a retry. Keep other accounts and future rounds alive.
                _LOG.warning("mailbox_state_unavailable")
            if index + 1 < len(accounts):
                self.stop.wait(5)

    def _poll_one(self, account: MailAccount) -> bool:
        with _db(self.db_path) as connection:
            retry = connection.execute(
                "SELECT next_retry_at, consecutive_failures, last_error FROM mailbox_state WHERE state_key = ?",
                (account.state_key,),
            ).fetchone()
        if retry is None:
            raise sqlite3.DatabaseError("mailbox_state_missing")
        if retry["next_retry_at"] > time.time() or retry["last_error"] == "uidvalidity_changed":
            return False
        try:
            self.poll_account(account)
        except Exception as exc:
            # Never expose provider exceptions: these may echo credentials or mail.
            auth_failure = isinstance(exc, MailboxLoginError)
            delay = min((300 if auth_failure else 30) * 2 ** min(retry["consecutive_failures"], 7), 3600)
            self._update(account, last_error="mailbox_auth_failed" if auth_failure else "mailbox_sync_failed",
                         next_retry_at=int(time.time()) + delay,
                         consecutive_failures=retry["consecutive_failures"] + 1)
        return True

    def replace_accounts(self, accounts: list[MailAccount]):
        with self.accounts_lock:
            previous = {account.state_key: account for account in self.accounts}
            updated = []
            with _db(self.db_path) as connection:
                for account in accounts:
                    connection.execute("INSERT OR IGNORE INTO mailbox_state(state_key) VALUES (?)",
                                       (account.state_key,))
                    old = previous.get(account.state_key)
                    if old and old.password != account.password:
                        connection.execute("""UPDATE mailbox_state
                            SET last_error = '', next_retry_at = 0, consecutive_failures = 0
                            WHERE state_key = ? AND last_error != 'uidvalidity_changed'""", (account.state_key,))
                    updated.append(old if old == account else replace(account))
            # Publish only after COMMIT, preserving in-flight work on unaffected
            # accounts and invalidating even a deletion followed by a re-add.
            if updated != self.accounts:
                self.accounts = updated
                self._changed.set()

    def _loop(self):
        while not self.stop.is_set():
            self._changed.clear()
            self.poll_once()
            if self.stop.is_set():
                return
            completed = time.monotonic()
            if self._changed.wait(30):
                self.stop.wait(max(0, 5 - (time.monotonic() - completed)))

    def start(self):
        with self.accounts_lock:
            if self.stop.is_set() or (self.thread and self.thread.is_alive()):
                return
            self.thread = threading.Thread(target=self._loop, name="mailbox-receiver", daemon=True)
            self.thread.start()

    def close(self):
        self.stop.set()
        self._changed.set()
        with self.accounts_lock:
            client = self._client
        if client is not None:
            try:
                client.socket().shutdown(socket.SHUT_RDWR)
            except (AttributeError, OSError):
                pass
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=20)
