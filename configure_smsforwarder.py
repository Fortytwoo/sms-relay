from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlsplit


SENDER_NAME = "SMS Relay"
WEBHOOK_TYPE = 3


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _matches_url(setting: str, url: str) -> bool:
    # A SQL LIKE pattern treats '_' and '%' in a URL as wildcards and fails
    # to match equivalent JSON with spaces or escaped slashes.
    try:
        parsed = json.loads(setting)
    except (ValueError, TypeError, RecursionError):
        return False
    return isinstance(parsed, dict) and parsed.get("webServer") == url


def _save_rule(
    db: sqlite3.Connection, columns: set[str], sender_id: int, now_ms: int
) -> tuple[int, str]:
    defaults = {
        "check": "is", "value": "", "sms_template": "", "regex_replace": "",
        "sim_slot": "ALL", "sender_list": str(sender_id), "sender_logic": "ALL",
        "silent_period_start": 0, "silent_period_end": 0, "silent_day_of_week": "",
    }
    # Allow single-sender schemas without sender_list or quiet hours.
    settings = {key: value for key, value in defaults.items() if key in columns}
    existing = None
    # A sender shared with a filtered rule must not be redirected, or gain
    # an additional all-SMS rule just because no all-SMS rule exists yet.
    for row in db.execute("SELECT * FROM Rule"):
        targets = (row["sender_list"] or "") if "sender_list" in columns else ""
        primary = str(row["sender_id"]) == str(sender_id)
        target_ids = [item.strip().strip('"') for item in str(targets).strip(" []").split(",")]
        if not primary and str(sender_id) not in target_ids:
            continue
        if (
            not primary or row["type"] != "sms" or row["filed"] != "transpond_all"
            or any(
                row[key] is not None and str(row[key]) not in ("", str(value))
                for key, value in settings.items()
            )
        ):
            raise RuntimeError("该通道已有自定义转发规则，请在 SmsForwarder 中手动配置")
        if existing is not None:
            raise RuntimeError("同一通道存在多条全部短信转发规则，请先在 SmsForwarder 中确认")
        existing = row["id"]

    # Column names come exclusively from the fixed defaults above.
    if existing is not None:
        updates = ", ".join(f"[{key}] = ?" for key in settings)
        db.execute(
            f"UPDATE Rule SET {updates}, status = 1, time = ? WHERE id = ?",
            (*settings.values(), now_ms, existing),
        )
        return int(existing), "updated"
    fields = ", ".join(f"[{key}]" for key in settings)
    placeholders = ", ".join("?" for _ in settings)
    cursor = db.execute(
        f"INSERT INTO Rule (type, filed, sender_id, status, time, {fields}) "
        f"VALUES ('sms', 'transpond_all', ?, 1, ?, {placeholders})",
        (sender_id, now_ms, *settings.values()),
    )
    return int(cursor.lastrowid), "inserted"


def configure(db_path: Path, api_key: str, webhook_url: str, device_name: str) -> dict[str, object]:
    if len(api_key) != 64 or not all("!" <= char <= "~" for char in api_key):
        raise ValueError("写入密钥须为 64 个可见 ASCII 字符，不能包含空格或换行")
    try:
        url = urlsplit(webhook_url)
        port = url.port
    except ValueError:
        raise ValueError("请检查 Webhook 地址的主机名和端口") from None
    if (
        url.scheme != "https" or not url.hostname or port == 0 or url.username is not None
        or "#" in webhook_url or url.netloc.endswith(":") or "\\" in webhook_url or api_key in webhook_url
        or any(c.isspace() or not c.isprintable() for c in webhook_url)
    ):
        raise ValueError("请填写有效的 HTTPS Webhook 地址，不要在地址中包含账号或写入密钥")
    device_name = device_name.strip()
    if not device_name or len(device_name) > 256:
        raise ValueError("设备名称须为 1 至 256 个字符")
    db_path = Path(db_path)
    if not db_path.is_file():
        raise FileNotFoundError("找不到 SmsForwarder 数据库，请检查文件路径")

    body_template = compact_json(
        {
            "type": "sms",
            "from": "{{FROM}}",
            "content": "{{SMS}}",
            "received_at": "{{RECEIVE_TIME}}",
            "sim_info": "{{CARD_SLOT}}",
            "device_name": device_name,
            "app_version": "{{APP_VERSION}}",
        }
    )
    sender_setting = compact_json(
        {
            "method": "POST",
            "webServer": webhook_url,
            "secret": "",
            "response": '"ok":true',
            "webParams": body_template,
            "headers": {
                "Content-Type": "application/json",
                "X-API-Key": api_key,
            },
            "proxyType": "DIRECT",
            "proxyHost": "",
            "proxyPort": "",
            "proxyAuthenticator": False,
            "proxyUsername": "",
            "proxyPassword": "",
        }
    )

    connection = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    restore_wal = False
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        sender_columns = {row["name"] for row in connection.execute("PRAGMA table_info(Sender)")}
        rule_columns = {row["name"] for row in connection.execute("PRAGMA table_info(Rule)")}
        required = {
            "id", "type", "filed", "check", "value", "sender_id", "sms_template",
            "regex_replace", "sim_slot", "status", "time",
        }
        if (
            not {"id", "type", "name", "json_setting", "status", "time"} <= sender_columns
            or not required <= rule_columns
        ):
            raise RuntimeError("数据库缺少兼容的 Sender 或 Rule 字段，请检查 SmsForwarder 版本")

        # Complete the WAL checkpoint before changing any secrets. If another
        # process is still using the database, fail before committing changes.
        previous_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        journal_mode = connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        if journal_mode != "delete":
            raise RuntimeError("无法切换数据库日志模式，请先停止 SmsForwarder")
        restore_wal = previous_mode == "wal"
        connection.execute("BEGIN IMMEDIATE")
        now_ms = int(time.time() * 1000)
        matching_senders = []
        for row in connection.execute(
            "SELECT id, name, json_setting FROM Sender WHERE type = ?", (WEBHOOK_TYPE,)
        ):
            if _matches_url(row["json_setting"], webhook_url):
                matching_senders.append(row["id"])
            elif row["name"] == SENDER_NAME:
                # A display name cannot establish that a different destination
                # belongs to this integration. Do not redirect an existing rule.
                raise RuntimeError("已有同名通道的地址不匹配，请先在 SmsForwarder 中核对接收地址")
        if len(matching_senders) > 1:
            raise RuntimeError("找到多个匹配的 Webhook 通道，请先在 SmsForwarder 中确认")

        if matching_senders:
            sender_id = int(matching_senders[0])
            connection.execute(
                """
                UPDATE Sender
                SET type = ?, name = ?, json_setting = ?, status = 1, time = ?
                WHERE id = ?
                """,
                (WEBHOOK_TYPE, SENDER_NAME, sender_setting, now_ms, sender_id),
            )
            sender_action = "updated"
        else:
            cursor = connection.execute(
                """
                INSERT INTO Sender (type, name, json_setting, status, time)
                VALUES (?, ?, ?, 1, ?)
                """,
                (WEBHOOK_TYPE, SENDER_NAME, sender_setting, now_ms),
            )
            sender_id = int(cursor.lastrowid)
            sender_action = "inserted"

        rule_id, rule_action = _save_rule(connection, rule_columns, sender_id, now_ms)
        connection.commit()
    except BaseException:
        connection.rollback()
        if restore_wal:
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
        raise
    finally:
        connection.close()

    return {
        "sender_id": sender_id,
        "sender_action": sender_action,
        "rule_id": rule_id,
        "rule_action": rule_action,
        "journal_mode": journal_mode,
        "webhook_url": url._replace(query="").geturl(),
        "api_key_length": len(api_key),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="配置 SmsForwarder，请先停止应用并备份数据库")
    parser.add_argument("db", type=Path, help="已有的 SmsForwarder 数据库路径")
    parser.add_argument("--webhook-url", required=True, help="接收短信的 HTTPS 地址")
    parser.add_argument("--device-name", required=True, help="接收短信的设备名称")
    parser.add_argument("--api-key-env", default="SMS_RELAY_API_KEY",
                        help="存放写入密钥的环境变量名，默认为 SMS_RELAY_API_KEY")
    args = parser.parse_args()

    api_key = os.environ.get(args.api_key_env, "")
    if not api_key:
        parser.error("未找到写入密钥，请检查 --api-key-env 指定的环境变量")
    try:
        summary = configure(args.db, api_key, args.webhook_url, args.device_name)
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error):
        parser.error("无法更新数据库，请确认应用已停止、文件可写且数据库版本兼容")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
