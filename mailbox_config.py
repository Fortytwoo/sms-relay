"""Server-side mailbox configuration with atomic, private file updates."""
from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path

from mail_receiver import MailAccount, parse_accounts


PUBLIC_FIELDS = ("id", "address", "host", "port", "username", "folder",
                 "start_from", "smtp_host", "smtp_port", "smtp_security", "smtp_username")
ApplyAccounts = Callable[[list[MailAccount]], None]


def _hostname(value: str) -> str:
    return value.lower() if value.isascii() else value


def _check_password_reuse(original: MailAccount, updated: MailAccount, payload: dict) -> None:
    """An empty password can only reuse credentials for their previous destination."""
    def imap_login(account: MailAccount) -> tuple[str, int, str]:
        return _hostname(account.host), account.port, account.username

    def smtp_login(account: MailAccount) -> tuple[str, int, str, str]:
        return (_hostname(account.smtp_host), account.smtp_port, account.smtp_security,
                account.smtp_username or account.username)

    if imap_login(original) != imap_login(updated) and not payload.get("password"):
        raise ValueError("mailbox_password_required")
    # Legacy accounts without a separate SMTP secret can still receive mail.
    # The SMTP client independently restricts when IMAP credentials may be used.
    if (updated.smtp_host and original.smtp_password and not payload.get("smtp_password")
            and smtp_login(original) != smtp_login(updated)):
        raise ValueError("smtp_password_required")


class MailboxConfig:
    def __init__(self, path: str, accounts: list[MailAccount]):
        self.path = Path(path)
        self.accounts = list(accounts)
        self.lock = threading.RLock()

    def list_public(self) -> list[dict]:
        with self.lock:
            return [{**{field: getattr(a, field) for field in PUBLIC_FIELDS},
                     "password_set": bool(a.password), "smtp_password_set": bool(a.smtp_password)}
                    for a in self.accounts]

    def get(self, account_id: str) -> MailAccount | None:
        with self.lock:
            return next((a for a in self.accounts if a.id == account_id), None)

    def save(self, payload: object, *, original_id: str | None = None,
             apply: ApplyAccounts | None = None) -> list[MailAccount]:
        if not isinstance(payload, dict):
            raise ValueError("invalid_mailbox")
        if set(payload) - set(MailAccount.__dataclass_fields__):
            raise ValueError("invalid_mailbox")
        with self.lock:
            original = self.get(original_id) if original_id is not None else None
            if original_id is not None and original is None:
                raise KeyError("not_found")
            records = [asdict(a) for a in self.accounts]
            if original:
                if payload.get("id") != original.id:
                    raise ValueError("mailbox_id_cannot_change")
                # Keep account order and settings omitted by older clients.
                index = self.accounts.index(original)
                values = records[index]
                values.update(payload)
                if "username" not in payload and original.username == original.address:
                    values["username"] = values["address"]
                for secret in ("password", "smtp_password"):
                    if values[secret] == "":
                        values[secret] = getattr(original, secret)
            else:
                index = len(records)
                records.append(dict(payload))
            try:
                accounts = parse_accounts(records)
            except ValueError:
                raise ValueError("invalid_mailbox") from None
            if original:
                _check_password_reuse(original, accounts[index], payload)
                # state_key includes the literal hostname. A case-only edit must
                # keep the old cursor to avoid skipping or replaying messages.
                host = accounts[index].host
                if host != original.host and _hostname(host) == _hostname(original.host):
                    accounts[index] = replace(accounts[index], host=original.host)
            if not accounts[index].smtp_host and accounts[index].smtp_password:
                accounts[index] = replace(accounts[index], smtp_password="")
            return self._commit(accounts, apply)

    def delete(self, account_id: str, *, apply: ApplyAccounts | None = None) -> list[MailAccount]:
        with self.lock:
            if not self.get(account_id):
                raise KeyError("not_found")
            accounts = [a for a in self.accounts if a.id != account_id]
            return self._commit(accounts, apply)

    def _commit(self, accounts: list[MailAccount], apply: ApplyAccounts | None) -> list[MailAccount]:
        """Called under lock. The receiver keeps its previous list if activation fails."""
        previous = None
        if apply is not None:
            try:
                previous = self.path.read_bytes()
            except FileNotFoundError:
                pass
        self._write(accounts)
        if apply is not None:
            try:
                apply(list(accounts))
            except Exception:
                # Restore the exact file, including manual formatting or omitted defaults.
                if previous is None:
                    self.path.unlink(missing_ok=True)
                else:
                    self._replace(previous)
                raise OSError("mailbox_activation_failed") from None
        self.accounts = accounts
        return list(accounts)

    def _write(self, accounts: list[MailAccount]) -> None:
        data = json.dumps([asdict(a) for a in accounts], ensure_ascii=False, indent=2)
        self._replace((data + "\n").encode("utf-8"))

    def _replace(self, data: bytes) -> None:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile("wb", prefix=".mailboxes-", dir=self.path.parent,
                                             delete=False) as file:
                temp_path = Path(file.name)
                os.chmod(temp_path, 0o600)
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)


def default_config_path(db_path: str) -> str:
    return str(Path(db_path).with_name("mailboxes.json"))
