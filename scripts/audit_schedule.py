"""Monday JST scheduling and crash-safe delivery history. No Gmail data on disk."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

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


def record(root, week, phase, retry_at=0):
    # fsync both the contents and the rename, especially before the remote call.
    with NamedTemporaryFile(dir=root, mode="w", delete=False) as tmp:
        json.dump({"week": week.isoformat(), "phase": phase, "retry_at": retry_at}, tmp)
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
        return "pending", 0
    row = json.loads(path.read_text())
    if row["week"] != week.isoformat() or row["phase"] not in {"sent", "sending", "retry", "auditing"}:
        raise ValueError("週次履歴が不正です")
    return row["phase"], row["retry_at"]


def reconcile(root, week, delivered):
    with exclusive(root) as locked:
        if not locked or status(root, week)[0] != "sending":
            raise ValueError("送信結果が未確定の週のみ指定できます")
        record(root, week, "sent" if delivered else "retry")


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
        phase, retry_at = status(root, week)
        if phase in ("sent", "sending") or retry_at > now.timestamp():
            return phase
        record(root, week, "auditing")
        try:
            text = audit(week, now)
            if due(clock(), config) != week:
                return "expired"
        except Exception:
            record(root, week, "retry", clock().timestamp() + delay)
            return "retry"
        record(root, week, "sending")
        try:
            wait = send(text)
        except Exception:
            return "sending"
        if wait is None:
            record(root, week, "sent")
            return "sent"
        record(root, week, "retry", clock().timestamp() + max(delay, wait))
        return "retry"
