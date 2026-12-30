"""Compose-only Monday audit. No interactive authentication or mailbox writes."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
import logging
import os
from pathlib import Path
import re
import signal
import stat
import sys
import time

import gmail_filter_deployer as d
from scripts import audit_proposals, audit_schedule as schedule, live_weekly_audit as live
from scripts import weekly_audit as audit

INPUT = Path("/input")
SETTINGS = Path("/settings")
STATE = Path("/state")
BOT_TOKEN = Path("/run/secrets/slack_bot_token")


def read_sets(api, keys):
    """Batch only messages.list GETs. Check pages and all subresponses."""
    output = {key: set() for key in keys}
    pending = [(key, None) for key in output]
    seen = set()
    while pending:
        chunk, pending = pending[:15], pending[15:]
        replies = {}

        def receive(index, data, error):
            if error:
                raise error
            d.demand(index not in replies, "重複した応答です")
            replies[index] = data

        batch = api.client.new_batch_http_request(callback=receive)
        for index, (key, token) in enumerate(chunk):
            d.demand((key, token) not in seen, "ページが循環しています")
            seen.add((key, token))
            query, label = key
            args = dict(userId="me", includeSpamTrash=True, maxResults=500,
                        fields="messages(id),nextPageToken")
            if query is not None:
                args["q"] = query
            if label is not None:
                args["labelIds"] = [label]
            if token:
                args["pageToken"] = token
            request = api.client.users().messages().list(**args)
            d.demand(request.method == "GET", "読取専用です")
            batch.add(request, request_id=str(index))
        started = time.monotonic()
        batch.execute()
        time.sleep(max(0, 0.8 - (time.monotonic() - started)))
        d.demand(len(replies) == len(chunk), "応答不足です")
        for index, (key, _) in enumerate(chunk):
            page = replies[str(index)]
            ids = audit.strings([row["id"] for row in page.get("messages", [])])
            d.demand(not ids & output[key], "ページ間で重複しています")
            output[key].update(ids)
            if page.get("nextPageToken"):
                pending.append((key, page["nextPageToken"]))
    return output


def report(week, now, counts, proposals):
    def line(title, group):
        return (f"• {title}：{group['count']:,}件"
                f"（Typeなし {group['type_gaps']:,}件、未ラベル {group['unlabeled']:,}件）")

    month, year = counts["inbox_periods"]
    missing = counts["delete_missing_non_trash"]
    conflicts = counts["delete_conflicts"]["delete_needs_review"]
    conclusion = "確認対象あり" if proposals or missing or conflicts else "今回の変更提案なし"
    lines = [
        f"*Gmail 週次監査｜{week}*",
        f"取得：{now:%Y-%m-%d %H:%M} JST",
        "",
        f"*結論：{conclusion}*",
        f"• 追加候補 {len(proposals)}件",
        f"• ゴミ箱外のDeleteラベル適用漏れ {missing:,}件",
        f"• NeedsReviewとの競合 {conflicts:,}件",
        "フィルタ・メールは変更していません。",
    ]
    if proposals:
        lines.extend(("", "*追加候補*"))
        for item in proposals:
            kind = "Action/Delete" if item.delete else "Type"
            lines.append(f"• D{item.domain_number} P{item.pattern_number} {kind}"
                         f"（標本 {item.sample:,}件、全期間 {item.total:,}件）")
    lines.extend((
        "",
        "*未分類メール*",
        line("通常受信", counts["normal"]),
        line("Inbox", counts["inbox"]),
        line("Inbox 直近30日", month),
        line("Inbox 年初以降", year),
        "",
        "*Delete関連*",
        f"• Trash直近7日：{counts['trash']['count']:,}件",
        f"  - 既存条件で未カバー {counts['uncovered_trash']:,}件",
        f"  - 条件一致・ラベルなし {counts['trash_missing_delete']:,}件",
        f"• Delete条件一致 {counts['delete_matches']:,}件"
        f"（ラベルあり {counts['delete_label']:,}件）",
        "",
        f"通常受信とInboxの標本重複：{counts['sample_overlap']:,}件",
    ))
    return "\n".join(lines)


def run_audit(config, week, now):
    audit_proposals.dictionaries(config)
    master = INPUT / "master.xml"
    plan = INPUT / "run_plan.json"
    api = live.reader(INPUT / "message_token.json")
    end = int(now.timestamp())

    def window(start):
        return live.window(int(start.timestamp()), end)

    def analyze(snapshot, rules):
        proposals = audit_proposals.generate(api, snapshot, rules, config)
        return report(week, now, live.counts(snapshot, rules, set()), proposals)

    return live.collect(api, master, plan, config["expected_email"],
                        window(now - timedelta(days=7)),
                        [window(now - timedelta(days=30)), window(now.replace(
                            month=1, day=1, hour=0, minute=0, second=0, microsecond=0))],
                        analyze=analyze, read_sets=read_sets)


def read_bot_token(path):
    # Check the opened file, not the path, to avoid following a swapped link.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="ascii") as source:
        info = os.fstat(source.fileno())
        d.demand(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                 and stat.S_IMODE(info.st_mode) in (0o400, 0o600), "Bot 認証ファイルの権限が不正です")
        value = source.read().removesuffix("\n")
    d.demand(re.fullmatch(r"xoxb-[a-zA-Z0-9-]+", value), "Bot 認証が必要です")
    return value


def settings(path):
    config = audit.load(path)
    d.demand(os.environ.get("AUDIT_SLACK_CHANNEL", schedule.CHANNEL) == schedule.CHANNEL,
             "指定の通知先以外は使えません")
    if "AUDIT_TIME_JST" in os.environ:
        config["time_jst"] = os.environ["AUDIT_TIME_JST"]
    return config


def cycle(clock=lambda: datetime.now(schedule.JST), *, cache=None, on_stop=None):
    path = SETTINGS / "schedule.json"
    config = settings(path)
    if cache is None:
        cache = {}

    def audit_once(week, now):
        nonlocal token
        token = read_bot_token(BOT_TOKEN)
        if cache.get("week") != week or cache.get("config") != config:
            cache.clear()
            try:
                text = run_audit(config, week, now)
                live.recheck(live.Check.SETTINGS, lambda: settings(path) == config)
            except live.ConsistencyError as exc:
                if on_stop is not None:
                    on_stop(exc.code)
                raise
            cache.update(week=week, config=config, text=text)
        return cache["text"]

    token = None
    phase = schedule.tick(STATE, config, audit_once, lambda text: schedule.deliver(token, text), clock)
    if phase not in ("retry", "busy"):
        cache.clear()
    return phase


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--daemon", action="store_true")
    parser.add_argument("--reconcile", nargs=4, metavar=("MONDAY", "AUDIT_ID", "ATTEMPT_ID", "sent|retry"))
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    if args.reconcile:
        day, audit_id, attempt_id, action = args.reconcile
        if action not in ("sent", "retry"):
            return 2
        schedule.reconcile(STATE, schedule.monday(day), audit_id, attempt_id, action == "sent")
        return 0
    if os.environ.get("AUDIT_ENABLED") != "true":
        print("weekly audit disabled")
        if args.daemon:
            signal.pause()
        return 0
    previous = None
    cache = {}
    while True:
        stops = []
        try:
            with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
                phase = cycle(cache=cache, on_stop=stops.append)
        except Exception:
            phase = "settings-or-state-error"
        for code in stops:
            print("weekly audit stopped", code, file=sys.stderr, flush=True)
        if phase != previous:
            print("weekly audit", phase, flush=True)
            previous = phase
        time.sleep(30)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        sys.exit("週次監査の設定または履歴を確認してください")
