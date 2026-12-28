"""Monday JST scheduling and crash-safe delivery history. No Gmail data on disk."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from uuid import uuid4

JST = timezone(timedelta(hours=9))
CHANNEL = "C0CME3RHG2D"


def monday(value):
    parsed = date.fromisoformat(value)
    if parsed.weekday() or parsed.isoformat() != value:
        raise ValueError("月曜日を指定してください")
    return parsed


def due(now, config):
    first = monday(config["first_monday"])
    at = config.get("time_jst", "07:00")
    if not re.fullmatch(r"[0-2]\d:[0-5]\d", at):
        raise ValueError("実行時刻が必要です")
    local = now.astimezone(JST)
    day = local.date() - timedelta(days=local.weekday())
    if local < datetime.combine(day, time.fromisoformat(at), JST):
        day -= timedelta(days=7)
    return day if day >= first else None


@contextmanager
def exclusive(root):
    with (root / "weekly.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


@dataclass(frozen=True)
class Status:
    phase: str
    retry_at: float = 0
    audit_id: str | None = None
    attempt_id: str | None = None


def record(root, week, state):
    # fsync both the contents and the rename, especially before the remote call.
    with NamedTemporaryFile(dir=root, mode="w", delete=False) as tmp:
        json.dump({"week": week.isoformat(), **asdict(state)}, tmp)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, root / f"{week}.json")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def status(root, week):
    path = root / f"{week}.json"
    if not path.exists():
        return Status("pending")
    row = json.loads(path.read_text())
    if row["week"] != week.isoformat() or row["phase"] not in {"sent", "sending", "retry", "auditing"}:
        raise ValueError("週次履歴が不正です")
    # Legacy sent/sending records still suppress delivery. Never invent an ID
    # for a post which has already left the process.
    state = Status(row["phase"], row["retry_at"], row.get("audit_id"), row.get("attempt_id"))
    for value in (state.audit_id, state.attempt_id):
        if value is not None and not re.fullmatch(r"[0-9A-F]{32}", value):
            raise ValueError("週次履歴のIDが不正です")
    return state


def reconcile(root, week, audit_id, attempt_id, delivered):
    with exclusive(root) as locked:
        if not locked:
            raise ValueError("別の処理が履歴を使用中です")
        state = status(root, week)
        if (state.phase != "sending" or not audit_id or not attempt_id
                or state.audit_id != audit_id or state.attempt_id != attempt_id):
            raise ValueError("未確定の送信試行と一致しません")
        record(root, week, replace(state, phase="sent" if delivered else "retry"))


def deliver(token, text):
    """Return None for success, a minimum retry delay for known rejection.

    Never redirect credentials. Exceptions after a possible send leave 'sending'
    in place so a timeout or a crash cannot silently duplicate the notification.
    """
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.post("https://slack.com/api/chat.postMessage",
                                    headers={"Authorization": "Bearer " + token},
                                    json={"channel": CHANNEL, "text": text, "mrkdwn": False,
                                          "unfurl_links": False, "unfurl_media": False},
                                    timeout=(10, 30), allow_redirects=False)
        except requests.ConnectTimeout:
            return 0
        except requests.ConnectionError as exc:
            # DNS/refused connections precede the HTTP request. A reset may
            # instead mean that only the acknowledgement was lost.
            failure = exc.args[0] if exc.args else None
            if isinstance(failure, MaxRetryError) and isinstance(failure.reason, NewConnectionError):
                return 0
            raise
    if response.status_code == 429:
        return max(0, int(response.headers.get("Retry-After", "0")))
    if response.status_code in (400, 401, 403, 404):
        return 0
    if response.status_code == 200:
        result = response.json()
        if result.get("ok") is False and result.get("error") in {
                "invalid_auth", "not_authed", "token_revoked", "token_expired", "missing_scope",
                "not_in_channel", "channel_not_found", "is_archived", "ratelimited"}:
            return 0
        if result.get("ok") is True and result.get("channel") == CHANNEL and result.get("ts"):
            return None
    raise RuntimeError("Slack 送信結果が未確定です")


def tick(root: Path, config, audit, send, clock):
    delay = config["retry_seconds"]
    if type(delay) is not int or delay <= 0:
        raise ValueError("再試行間隔が必要です")
    with exclusive(root) as locked:
        if not locked:
            return "busy"
        now = clock().astimezone(JST)
        week = due(now, config)
        if week is None:
            return "pending"
        state = status(root, week)
        if state.phase in ("sent", "sending") or state.retry_at > now.timestamp():
            return state.phase
        # Each account has its own state directory. Keep one random audit ID
        # per week through retries, independent of the mailbox and its contents.
        state = Status("auditing", audit_id=state.audit_id or uuid4().hex.upper())
        record(root, week, state)
        try:
            text = audit(week, now)
            if due(clock(), config) != week:
                return "expired"
        except Exception:
            record(root, week, replace(state, phase="retry", retry_at=clock().timestamp() + delay))
            return "retry"
        state = replace(state, phase="sending", attempt_id=uuid4().hex.upper())
        record(root, week, state)
        try:
            wait = send(f"{text}\n\n監査ID {state.audit_id} ／ 試行ID {state.attempt_id}")
        except Exception:
            return "sending"
        if wait is None:
            record(root, week, replace(state, phase="sent"))
            return "sent"
        record(root, week, replace(state, phase="retry", retry_at=clock().timestamp() + max(delay, wait)))
        return "retry"
