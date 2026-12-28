"""Message-only label replacement with immutable plans and durable, reversible intents.

Planning and drift checks use Gmail search results. Settings compilation remains in the deployer;
this module never submits system labels, deletes messages, or creates labels.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from itertools import islice
import uuid

import gmail_filter_deployer as d

SCHEMA = "gmail-message-reclassification/v1"
DEFERRED_SCHEMA = "gmail-message-reclassification/v2"
SEARCH_VERSION = "message-search/v1"
RUN_AUTHORIZATION_POLICY = "replace-eligible-user-labels/v1"
EXCLUDED = frozenset({"SENT", "DRAFT", "SPAM", "TRASH", "CHAT"})
STAR_TYPES = {"YELLOW_STAR", "ORANGE_STAR", "RED_STAR", "PURPLE_STAR", "BLUE_STAR", "GREEN_STAR",
              "RED_BANG", "ORANGE_GUILLEMET", "YELLOW_BANG", "GREEN_CHECK", "BLUE_INFO", "PURPLE_QUESTION"}
ORDINARY_SYSTEM = STAR_TYPES | {"STARRED", "UNREAD", "IMPORTANT", "INBOX", "CATEGORY_PERSONAL",
                                "CATEGORY_SOCIAL", "CATEGORY_PROMOTIONS", "CATEGORY_UPDATES", "CATEGORY_FORUMS"}
SYSTEM_IDS = EXCLUDED | ORDINARY_SYSTEM | {"DRAFTS", "ALL"}
PENDING = "messages_pending.json"
FILTER_MATCH_DELAYS_SECONDS = (30, 60)
ATOM = r'[^\s{}()"\\:]+'
QUOTED = r'"[^"\\]*"'


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def file_digest(path):
    """Hash arbitrarily large SQLite snapshots without reading them into memory."""
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def require(value, message):
    d.demand(value, message)


def sync_directory(path):
    fd = os.open(str(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, value):
    d.save_json(path, value)
    sync_directory(Path(path).parent)


@contextmanager
def exclusive_lock(local_dir):
    """All CLI mutations share this lock; unsupported platforms fail closed."""
    import fcntl
    local_dir.mkdir(parents=True, exist_ok=True)
    with (local_dir / "run.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise d.DeploymentError("別の更新コマンドが進行中です") from exc
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def pending(local_dir):
    path = local_dir / PENDING
    if not path.exists():
        return None
    obj = json.loads(path.read_text())
    require(obj.get("mode") in ("apply", "restore"), "メール保留計画のmodeが不正です")
    run_directory(local_dir, obj.get("run_id", ""))
    return obj


def run_directory(local_dir, run_id):
    require(isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{32}", run_id),
            "不正な再分類run-idです")
    path = local_dir / "reclassification" / run_id
    require(not path.is_symlink(), "再分類ディレクトリのsymlinkは使用できません")
    return path


def balanced(value):
    """Check wrappers, not Gmail's search semantics. Never repair an expression."""
    stack, quoted = [], False
    require(isinstance(value, str) and value.strip() and not any(c in value for c in "\r\n\x00\\"),
            "検索条件が空、または未対応の制御文字・エスケープを含みます")
    for c in value:
        if c == '"':
            quoted = not quoted
        elif not quoted:
            if c in "({":
                stack.append(c)
            elif c in ")}":
                require(stack and stack.pop() == {")": "(", "}": "{"}[c],
                        "検索条件の括弧が対応していません")
    require(not stack and not quoted, "検索条件の括弧・引用符が閉じていません")


def native_query(field, value):
    """Accept a deliberately small native-field grammar, preserving each phrase."""
    value = value.strip()
    balanced(value)
    if re.fullmatch(QUOTED, value):
        return field + ":" + value
    require(not re.search(r"(?:^|\s)(?:AND|OR|NOT|AROUND)(?:\s|$)", value),
            f"{field}の未対応論理式です")
    require(re.fullmatch(rf"{ATOM}(?: +{ATOM})*", value), f"{field}の未対応構文です")
    require(not any(t.startswith(("-", "+", "*")) for t in value.split()),
            f"{field}の未対応接頭演算子です")
    # Native subject is a phrase; sender/recipient display names are phrases too.
    return field + ":" + (('"' + value + '"') if " " in value else value)


def search_spec(template):
    """AND of positive OR-groups, minus an unchanged negated-query result set."""
    criteria = template["criteria"]
    require(set(criteria) <= {"from", "to", "subject", "query", "negatedQuery"},
            "再分類で未対応のcriteriaです")
    groups = []
    if criteria.get("from"):
        choices = d.split_or_atoms(criteria["from"]) or [criteria["from"]]
        groups.append([native_query("from", v) for v in choices])
    if criteria.get("to"):
        groups.append([native_query(field, criteria["to"]) for field in ("to", "cc", "bcc")])
    if criteria.get("subject"):
        value = criteria["subject"].strip()
        if value.startswith("{"):
            balanced(value)
            item = rf"(?:{QUOTED}|{ATOM})"
            require(re.fullmatch(rf"\{{\s*{item}(?:\s+{item})*\s*\}}", value),
                    "件名のOR群は平坦な語・引用句だけに対応します")
            words = re.findall(item, value[1:-1])
            groups.append([native_query("subject", word) for word in words])
        else:
            groups.append([native_query("subject", value)])
    if criteria.get("query"):
        balanced(criteria["query"])
        groups.append([criteria["query"]])
    negative = criteria.get("negatedQuery")
    if negative:
        balanced(negative)
    require(groups or negative, "再分類の条件がありません")
    return {"all": groups, "exclude": negative}


def user_rules(templates):
    return [t for t in templates if any(x.startswith("label:") for x in t["action"]["addLabelIds"])]


class MessageTimeLimit(d.DeploymentError):
    """A fixed plan can be resumed after its invocation time budget expires."""


class UnknownMessageLabels(d.DeploymentError):
    """Well-formed metadata with label IDs absent from the saved catalog."""
    def __init__(self, row):
        super().__init__("メッセージにラベル一覧にないIDがあります")
        self.row = row


def transient_metadata_error(exc):
    """Allow observed transient preconditions only for minimal message GETs."""
    if d.transient_api_error(exc):
        return True
    if getattr(getattr(exc, "resp", None), "status", None) != 400:
        return False
    try:
        errors = json.loads(exc.content)["error"]["errors"]
        return bool(errors) and all(row["reason"] == "failedPrecondition" for row in errors)
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


class Gmail:
    """One-attempt writes; bounded read retries, minimal message projections."""
    def __init__(self, client, verbose=False, read_batch_size=1, *, diagnostics_dir=None):
        require(isinstance(read_batch_size, int) and 1 <= read_batch_size <= 50,
                "メール読取りバッチ件数は1〜50です")
        self.client, self.verbose = client, verbose
        self.read_batch_size = read_batch_size
        self.deadline = None
        self.diagnostics_dir = Path(diagnostics_dir) if diagnostics_dir is not None else None

    def read(self, kind, request):
        transient = transient_metadata_error if kind == "messages.get" else None
        return d.read_operation("Gmail " + kind, lambda: request.execute(num_retries=0), self.verbose,
                                transient=transient)

    def labels(self):
        rows = self.read("labels.list", self.client.users().labels().list(userId="me")).get("labels", [])
        result = {}
        names = set()
        for row in rows:
            lid, name, kind = row.get("id"), row.get("name"), str(row.get("type", "")).lower()
            require(isinstance(lid, str) and lid and isinstance(name, str) and name and
                    kind in ("user", "system") and lid not in result and name not in names,
                    "ラベル一覧のID・名前・種別が不正です")
            result[lid] = {"name": name, "type": kind}
            names.add(name)
        require(not any((lid in SYSTEM_IDS or lid.startswith("CATEGORY_")) and row["type"] != "system"
                        for lid, row in result.items()),
                "システムラベルの種別が不正です")
        return result

    def ids(self, query=None, *, label_id=None):
        token, seen = None, set()
        while True:
            args = {"userId": "me", "includeSpamTrash": True, "maxResults": 500,
                    "fields": "messages(id,threadId),nextPageToken"}
            if label_id is not None:
                args["labelIds"] = [label_id]
            if query is not None:
                args["q"] = query
            if token:
                args["pageToken"] = token
            result = self.read("messages.list", self.client.users().messages().list(**args))
            for row in result.get("messages", []):
                require(isinstance(row.get("id"), str) and row["id"], "messages.listのIDが不正です")
                yield row["id"]
            token = result.get("nextPageToken")
            if not token:
                break
            require(token not in seen, "messages.listのページが循環しています")
            seen.add(token)

    def message_request(self, mid):
        return self.client.users().messages().get(
            userId="me", id=mid, format="minimal", fields="id,threadId,labelIds,historyId")

    @staticmethod
    def metadata(mid, row, labels):
        lids = row.get("labelIds", [])
        require(row.get("id") == mid and isinstance(row.get("threadId"), str) and
                isinstance(lids, list) and all(isinstance(x, str) and x for x in lids)
                and len(lids) == len(set(lids)), "メッセージのID・ラベルが不正です")
        if set(lids) - labels.keys():
            raise UnknownMessageLabels(row)
        return {"id": mid, "threadId": row["threadId"], "labelIds": sorted(lids),
                "historyId": row.get("historyId")}

    def message(self, mid, labels):
        return self.metadata(mid, self.read("messages.get", self.message_request(mid)), labels)

    def check_deadline(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise MessageTimeLimit("メール処理の時間上限です。固定済み計画から再開できます")

    def snapshots(self, ids):
        """Fresh minimal GETs only; require every response before yielding a chunk.

        Whole-chunk retries are safe because this path never contains writes.
        Pace reads to four message GETs/second (4,800 units/minute at 20 units/GET).
        """
        remaining = iter(ids)
        while chunk := list(islice(remaining, self.read_batch_size)):
            self.check_deadline()
            if self.read_batch_size == 1:
                started = time.monotonic()
                row = self.read("messages.get", self.message_request(chunk[0]))
                delay = 0.25 - (time.monotonic() - started)
                if delay > 0:
                    time.sleep(delay)
                yield chunk[0], row
                continue
            require(len(set(chunk)) == len(chunk), "メール読取りバッチのIDが重複しています")

            def fetch():
                started = time.monotonic()
                try:
                    rows, failures, seen, invalid = {}, {}, set(), []
                    def observed(mid, row, error):
                        if mid not in chunk or mid in seen:
                            invalid.append(mid)
                            return
                        seen.add(mid)
                        if error is not None:
                            failures[mid] = error
                        else:
                            rows[mid] = row
                    batch = self.client.new_batch_http_request(callback=observed)
                    for mid in chunk:
                        batch.add(self.message_request(mid), request_id=mid)
                    batch.execute()
                    require(not invalid and seen == set(chunk), "メール読取りバッチの応答が不足・重複しています")
                    if failures:
                        # A permanent sibling error must not be hidden by a retryable one.
                        raise next((exc for exc in failures.values() if not transient_metadata_error(exc)),
                                   next(iter(failures.values())))
                    return rows
                finally:
                    delay = len(chunk) / 4 - (time.monotonic() - started)
                    if delay > 0:
                        time.sleep(delay)

            rows = d.read_operation("Gmail messages.get batch", fetch, self.verbose,
                                    transient=transient_metadata_error)
            for mid in chunk:
                yield mid, rows[mid]

    def history_start(self):
        row = self.read("getProfile", self.client.users().getProfile(userId="me"))
        require(isinstance(row.get("historyId"), str) and row["historyId"].isdigit(), "履歴位置が不正です")
        return row["historyId"]

    def changes(self, start, *, minimum_history=None):
        """Return added, changed and explicitly deleted IDs since a history cursor."""
        added, changed, deleted, seen, token = set(), set(), set(), set(), None
        while True:
            if minimum_history is not None:
                self.check_deadline()
            args = {"userId": "me", "startHistoryId": start, "maxResults": 500}
            if token:
                args["pageToken"] = token
            row = self.read("history.list", self.client.users().history().list(**args))
            if minimum_history is not None:
                require(isinstance(row.get("historyId"), str) and row["historyId"].isdigit()
                        and int(row["historyId"]) >= int(minimum_history)
                        and isinstance(row.get("history", []), list), "照合履歴の応答が不正です")
            for event in row.get("history", []):
                if minimum_history is not None:
                    require(isinstance(event, dict) and set(event) <= {
                        "id", "messages", "messagesAdded", "messagesDeleted", "labelsAdded", "labelsRemoved"},
                        "照合履歴のイベントが不正です")
                for kind in ("messagesAdded", "messagesDeleted", "labelsAdded", "labelsRemoved"):
                    if minimum_history is not None:
                        require(isinstance(event.get(kind, []), list), "照合履歴のイベントが不正です")
                    for item in event.get(kind, []):
                        mid = item["message"]["id"]
                        if minimum_history is not None:
                            require(isinstance(mid, str) and mid, "照合履歴のメールIDが不正です")
                        changed.add(mid)
                        if kind == "messagesAdded":
                            added.add(mid)
                        if kind == "messagesDeleted":
                            deleted.add(mid)
                messages = event.get("messages", [])
                if minimum_history is not None:
                    require(isinstance(messages, list) and all(
                        isinstance(x, dict) and isinstance(x.get("id"), str) and x["id"] for x in messages),
                        "照合履歴のメールIDが不正です")
                changed.update(x["id"] for x in messages)
            token = row.get("nextPageToken")
            if minimum_history is not None:
                require(token is None or isinstance(token, str) and token, "照合履歴のページ位置が不正です")
            if not token:
                return added, changed, deleted
            require(token not in seen, "history.listのページが循環しています")
            seen.add(token)

    def _record_filter_mismatch(self, attempts, differences, *, recovered):
        """Keep private rule-level evidence outside the fixed plan and write journal."""
        if self.diagnostics_dir is None:
            return
        try:
            self.diagnostics_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.diagnostics_dir.chmod(0o700)
            path = self.diagnostics_dir / (
                "message_filter_mismatch_"
                + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
                + "_" + uuid.uuid4().hex[:8] + ".json")
            d.save_json(path, {"recovered": recovered, "attempts": attempts,
                               "last_mismatch": differences})
            print(f"[メール照合] フィルタ不一致の診断ログ: {path}", flush=True)
        except OSError as exc:
            # A diagnostic write failure must not bypass the comparison or mask it.
            print(f"[メール照合] フィルタ診断ログを保存できませんでした: {type(exc).__name__}", flush=True)

    def filters_match(self, rules, labels, *, normalization=d.CURRENT_NORMALIZATION):
        """Retry only complete, well-formed filter snapshots with semantic drift."""
        names = {lid: row["name"] for lid, row in labels.items()}
        expected = user_rules(rules)
        expected_counts = d.counter(expected)
        attempts, differences = [], None
        try:
            for attempt in range(len(FILTER_MATCH_DELAYS_SECONDS) + 1):
                self.check_deadline()
                rows = self.read("filters.list", self.client.users().settings().filters().list(userId="me"))
                # Malformed API data and unknown label IDs still stop immediately.
                require(isinstance(rows.get("filter", []), list),
                        "Gmailフィルタ一覧の形式が不正です")
                live = [d.live_as_template(x, names, normalization=normalization)
                        for x in rows.get("filter", [])]
                observed = user_rules(live)
                if d.counter(observed) == expected_counts:
                    if attempts:
                        self._record_filter_mismatch(attempts, differences, recovered=True)
                        print(f"[メール照合] フィルタ再照合{attempt + 1}/{len(FILTER_MATCH_DELAYS_SECONDS) + 1}回目で完全一致を確認", flush=True)
                    return
                missing, unexpected = d.delta(observed, expected)
                differences = {"master_only": missing, "gmail_only": unexpected}
                attempts.append({"attempt": attempt + 1, "gmail_filters": len(live),
                                 "gmail_user_rules": len(observed), "master_user_rules": len(expected),
                                 "master_only": len(missing), "gmail_only": len(unexpected)})
                if attempt < len(FILTER_MATCH_DELAYS_SECONDS):
                    delay = FILTER_MATCH_DELAYS_SECONDS[attempt]
                    print(f"[メール照合] フィルタ不一致（Masterのみ{len(missing)}件 / Gmailのみ{len(unexpected)}件）。"
                          f"{delay}秒待って再取得します（{attempt + 2}/{len(FILTER_MATCH_DELAYS_SECONDS) + 1}回目）", flush=True)
                    time.sleep(delay)
        except BaseException:
            # Preserve observed drift even if the deadline, another read, or
            # interruption ends the retry before the final comparison.
            if attempts:
                self._record_filter_mismatch(attempts, differences, recovered=False)
            raise
        self._record_filter_mismatch(attempts, differences, recovered=False)
        raise d.DeploymentError(
            "ユーザーラベル用フィルタがMasterと一致しません（3回照合しても不一致）。"
            "既存メールの更新を停止しました。診断ログを確認してください")

    def modify(self, ids, add, remove):
        return d.timed_operation("Gmail messages.batchModify", lambda:
            self.client.users().messages().batchModify(userId="me", body={
                "ids": ids, "addLabelIds": add, "removeLabelIds": remove}).execute(num_retries=0),
            self.verbose)


def connect_db(path, *, readonly=False):
    if readonly:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    else:
        db = sqlite3.connect(path)
        path.chmod(0o600)
        db.execute("PRAGMA synchronous=FULL")
    db.row_factory = sqlite3.Row
    return db


def show_progress(phase, done=None, total=None, *, force=False):
    """Progress reflects completed work in this invocation, not API log volume."""
    if total is None:
        print(f"[メール進捗] {phase}: 集計中" +
              (f"（{done}件確認）" if done is not None else ""), flush=True)
    elif force or done == 0 or done == total or done % 500 == 0:
        percent = 100.0 if total == 0 else done * 100 / total
        print(f"[メール進捗] {phase}: {done}/{total} ({percent:.1f}%)", flush=True)


PLANNING = "messages_planning.json"
PLANNING_SCHEMA = "gmail-message-planning-checkpoint/v2"
MAX_RECONCILE_PASSES = 3


def read_planning(path):
    """An existing invalid pointer must never be mistaken for no checkpoint."""
    try:
        checkpoint = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise d.DeploymentError("計画ポインタが破損しています。READMEの隔離復旧手順を確認してください") from exc
    required = {"schema", "run_id", "account", "master_sha256", "labels",
                "skip_unknown_labels", "initial_count", "history_start",
                "compilation_version", "normalization_version"}
    require(isinstance(checkpoint, dict) and required <= checkpoint.keys(),
            "計画ポインタの形式・必須項目が不正です")
    return checkpoint


def require_planning_target(local_dir, master, account, *, target_sha256=None):
    """Never deploy a different Master over an in-progress message snapshot."""
    path = local_dir / PLANNING
    if not path.exists():
        return
    checkpoint = read_planning(path)
    require(checkpoint.get("schema") in (PLANNING_SCHEMA, "gmail-message-planning-checkpoint/v1")
            and checkpoint.get("account") == account
            and checkpoint.get("master_sha256") == (target_sha256 or d.file_hash(master)),
            "未完了のメール計画と配備先のMaster・アカウントが異なります。"
            "配備前に計画を再開するか、明示的に計画を破棄してください")


def reset_planning(args):
    """Explicitly release a read-only, incomplete plan without deleting its audit DB."""
    require(pending(args.local_dir) is None
            and not (args.local_dir / "run_pending.json").exists(),
            "承認済みの変更が未完了です。先にその計画を再開・復元してください")
    path = args.local_dir / PLANNING
    if not path.exists():
        print("破棄対象の未完了メール計画はありません。", flush=True)
        return
    require(not path.is_symlink(), "計画ポインタのsymlinkは使用できません")
    try:
        checkpoint = read_planning(path)
    except d.DeploymentError:
        print(f"対象local-dir: {args.local_dir.resolve()}", flush=True)
        print("計画ポインタが破損しており、アカウント・run-idを検証できません。"
              "local-dirが対象アカウントのものか確認してください。", flush=True)
        print("承認済みの保留ポインタはありません。破損ポインタを隔離保存し、"
              "計画バックアップと進捗はすべて保持します。", flush=True)
        if not d.confirm_interactive("破損ポインタを隔離して新規計画を許可しますか？ [y/N]: "):
            print("隔離を見送りました。", flush=True)
            return
        archived = path.with_name(f"messages_planning.invalid.{uuid.uuid4().hex}.json")
        path.rename(archived)
        sync_directory(args.local_dir)
        print(f"破損ポインタを隔離しました: {archived}", flush=True)
        return
    require(checkpoint.get("schema") in (PLANNING_SCHEMA, "gmail-message-planning-checkpoint/v1")
            and checkpoint.get("account") == args.expected_email,
            "計画の形式・アカウントが一致しません")
    directory = run_directory(args.local_dir, checkpoint.get("run_id"))
    require(directory.is_dir() and not (directory / "manifest.json").exists(),
            "完了済みの計画または破損したチェックポイントです")
    print(f"破棄対象: {directory}", flush=True)
    print("計画の再開ポインタだけを解除します。過去のバックアップは保持し、"
          "Gmailのフィルタ・メールは変更しません。", flush=True)
    if not d.confirm_interactive("未完了の計画を破棄しますか？ [y/N]: "):
        print("破棄を見送りました。", flush=True)
        return
    path.unlink()
    sync_directory(args.local_dir)
    print("未完了の計画ポインタを破棄しました。次回の再分類は最初から計画します。", flush=True)


def _mutable_search(query):
    """Only native address/subject predicates are independent of Gmail label state.

    Everything else, including arbitrary Gmail query expressions, is refreshed
    before finalization, even without history events. Do not interpret queries.
    """
    return not bool(re.fullmatch(r'(?:from|to|cc|bcc|subject):(?:"[^"]*"|[^\s]+)', query))


def _plan_match(db, mid, rules, specs, name_ids):
    """Recalculate one message using Gmail-owned, persisted query result sets."""
    hits = {row[0] for row in db.execute("SELECT query FROM query_hits WHERE message=?", (mid,))}
    db.execute("DELETE FROM matches WHERE message=?", (mid,))
    db.execute("DELETE FROM desired_labels WHERE message=?", (mid,))
    matched = 0
    for number, (rule, spec) in enumerate(zip(rules, specs, strict=True), 1):
        if all(any(q in hits for q in group) for group in spec["all"]) and (
                not spec["exclude"] or spec["exclude"] not in hits):
            matched += 1
            db.execute("INSERT INTO matches VALUES(?,?)", (number, mid))
            db.executemany("INSERT OR IGNORE INTO desired_labels VALUES(?,?)",
                           ((mid, name_ids[x[6:]]) for x in rule["action"]["addLabelIds"]
                            if x.startswith("label:")))
    db.execute("UPDATE messages SET matches=? WHERE id=?", (matched, mid))


def _planning_counts(db, initial_ids, skip_unknown_labels):
    """Every initial ID has exactly one durable disposition."""
    states = dict(db.execute("SELECT id,state FROM initial_ids"))
    targets = {r[0] for r in db.execute("SELECT id FROM messages")}
    held = {r[0] for r in db.execute("SELECT id FROM deferred")} if skip_unknown_labels else set()
    require(states.keys() == initial_ids
            and set(states.values()) <= {"target", "excluded", "deferred", "deleted"}
            and targets == {mid for mid, state in states.items() if state == "target"}
            and held == {mid for mid, state in states.items() if state == "deferred"},
            "計画チェックポイントの対象ID状態が欠損・不整合です")
    return sum(state == "excluded" for state in states.values()), len(held)


def _plan_reconcile(api, db, labels, rules, specs, initial_ids, history_start,
                    skip_unknown_labels):
    """Commit metadata, dispositions, query hits and classifications together.

    Roll back an interrupted/unstable pass. A fresh history interval includes
    enumeration, all searches and the final paced metadata verification.
    """
    name_ids = {row["name"]: lid for lid, row in labels.items() if row["type"] == "user"}
    for attempt in range(MAX_RECONCILE_PASSES):
        cursor = api.history_start()
        show_progress("計画最終照合（メール列挙）")
        second_ids = set()
        for mid in api.ids():
            second_ids.add(mid)
            if len(second_ids) % 500 == 0:
                show_progress("計画最終照合（メール列挙）", len(second_ids))
        show_progress("計画最終照合（メール列挙）", len(second_ids))
        new_ids, changed, deleted = api.changes(history_start)
        missing = initial_ids - second_ids
        require(missing <= deleted, "メール列挙に削除履歴で説明できない欠落があります")
        require(second_ids - new_ids <= initial_ids,
                "メール列挙と変更履歴の新着IDが一致しません")
        old_changes = (changed & initial_ids) | missing
        changed_current = set()
        with db:
            def drop(mid, state):
                db.execute("DELETE FROM messages WHERE id=?", (mid,))
                for table in ("matches", "desired_labels", "query_hits"):
                    db.execute(f"DELETE FROM {table} WHERE message=?", (mid,))
                if skip_unknown_labels:
                    db.execute("DELETE FROM deferred WHERE id=?", (mid,))
                db.execute("UPDATE initial_ids SET state=? WHERE id=?", (state, mid))

            for mid in missing:
                drop(mid, "deleted")
            for mid, raw in api.snapshots(sorted(old_changes & second_ids)):
                saved = db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
                try:
                    now = api.metadata(mid, raw, labels)
                except UnknownMessageLabels as exc:
                    if not skip_unknown_labels:
                        raise
                    require(saved is not None or db.execute(
                        "SELECT 1 FROM deferred WHERE id=?", (mid,)).fetchone(),
                        "対象外メールのラベル状態が不明です。再計画してください")
                    drop(mid, "deferred")
                    db.execute("INSERT INTO deferred VALUES(?,?)", (mid, encode(exc.row)))
                    continue
                if saved is None:
                    require(bool(set(now["labelIds"]) & EXCLUDED),
                            "対象外だった既存メールが計画対象に入りました。新規計画が必要です")
                    drop(mid, "excluded")
                    continue
                require(now["threadId"] == saved["thread_id"], "メッセージのスレッドが変更されています")
                if set(now["labelIds"]) & EXCLUDED:
                    drop(mid, "excluded")
                    continue
                db.execute("UPDATE messages SET before_labels=? WHERE id=?",
                           (encode(now["labelIds"]), mid))
                changed_current.add(mid)
            target_ids = {r[0] for r in db.execute("SELECT id FROM messages")}
            refresh = [row[0] for row in db.execute("SELECT query FROM queries")
                       if _mutable_search(row[0])]
            if refresh:
                print(f"[メール計画] 状態依存の検索を再取得: {len(refresh)}条件", flush=True)
            for query in refresh:
                previous = {r[0] for r in db.execute(
                    "SELECT message FROM query_hits WHERE query=?", (query,))}
                ids = set(api.ids(query)) & target_ids
                changed_current.update(previous ^ ids)
                db.execute("DELETE FROM query_hits WHERE query=?", (query,))
                db.executemany("INSERT INTO query_hits VALUES(?,?)", ((query, mid) for mid in ids))
            for mid in sorted(changed_current):
                _plan_match(db, mid, rules, specs, name_ids)
            if old_changes:
                print(f"[メール計画] 既存メールの差分再照合: {len(old_changes)}件", flush=True)
            stable = True
            for mid, raw in api.snapshots(sorted(old_changes & target_ids)):
                saved = db.execute("SELECT before_labels,thread_id FROM messages WHERE id=?", (mid,)).fetchone()
                now = api.metadata(mid, raw, labels)
                if sorted(json.loads(saved[0])) != now["labelIds"] or saved[1] != now["threadId"]:
                    stable = False
            latest_new, interval_changes, _ = api.changes(cursor)
            if stable and not interval_changes & initial_ids:
                excluded, deferred = _planning_counts(db, initial_ids, skip_unknown_labels)
                return excluded, deferred, len(new_ids | latest_new)
            db.rollback()
        print("[メール計画] 再照合中の変更を検出。差分を破棄して再試行", flush=True)
    require(False, "再照合中も既存メールが変更されています。計画キャッシュを保持して停止")


def create_plan(api, local_dir, master, account, *, skip_unknown_labels=False):
    """Resume durable search work; publish only fully reconciled immutable plans."""
    require(pending(local_dir) is None, "未完了のメール更新があります。先に再開または復元してください")
    require(not (local_dir / "run_pending.json").exists(), "フィルタ配備が未完了です")
    original_hash = d.file_hash(master)
    templates = d.compile_xml(master)
    rules = user_rules(templates)
    specs = [search_spec(t) for t in rules]
    labels = api.labels()
    api.filters_match(rules, labels)
    user_ids = {lid for lid, row in labels.items() if row["type"] == "user"}
    name_ids = {row["name"]: lid for lid, row in labels.items() if row["type"] == "user"}
    for t in rules:
        require(all(x[6:] in name_ids for x in t["action"]["addLabelIds"] if x.startswith("label:")),
                "Masterのユーザーラベルが存在しません")

    checkpoint_path = local_dir / PLANNING
    checkpoint = read_planning(checkpoint_path) if checkpoint_path.exists() else None
    if checkpoint is not None:
        require(checkpoint.get("schema") == PLANNING_SCHEMA
                and checkpoint.get("account") == account
                and checkpoint.get("master_sha256") == original_hash
                and checkpoint.get("skip_unknown_labels") is skip_unknown_labels
                and checkpoint.get("labels") == labels
                and checkpoint.get("compilation_version") == d.CURRENT_COMPILATION
                and checkpoint.get("normalization_version") == d.CURRENT_NORMALIZATION,
                "未完了のメール計画とMaster・アカウント・ラベル・仕様が一致しません。計画を変更せず停止")
        directory = run_directory(local_dir, checkpoint["run_id"])
        copied = directory / "master.xml"
        require(copied.is_file() and not copied.is_symlink() and file_digest(copied) == original_hash,
                "保存済みMasterの整合性がありません")
        if (directory / "manifest.json").exists():
            plan = Plan(directory, account)
            plan.close()
            _finish_planning(local_dir, directory)
            return directory
        db = connect_db(directory / "plan.sqlite")
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok",
                "計画チェックポイントのDBが破損しています")
        initial_ids = {r[0] for r in db.execute("SELECT id FROM initial_ids")}
        require(len(initial_ids) == checkpoint["initial_count"],
                "計画チェックポイントの対象ID件数が一致しません")
        persisted = list(db.execute("SELECT number,template,spec FROM rules ORDER BY number"))
        require(len(persisted) <= len(rules)
                and all(row["number"] == i and row["template"] == encode(rules[i-1])
                        and row["spec"] == encode(specs[i-1])
                        for i, row in enumerate(persisted, 1)),
                "保存済みルールがMasterのprefixと一致しません")
        require(not db.execute("SELECT 1 FROM messages WHERE id NOT IN (SELECT id FROM initial_ids)").fetchone(),
                "計画チェックポイントのメールIDが不正です")
        allowed_queries = {q for spec in specs for group in spec["all"] for q in group}
        allowed_queries.update(spec["exclude"] for spec in specs if spec["exclude"])
        cached_queries = {row[0] for row in db.execute("SELECT query FROM queries")}
        require(cached_queries <= allowed_queries and not db.execute(
                    "SELECT 1 FROM query_hits WHERE query NOT IN (SELECT query FROM queries) "
                    "OR message NOT IN (SELECT id FROM messages)").fetchone()
                and not db.execute(
                    "SELECT 1 FROM matches WHERE rule NOT IN (SELECT number FROM rules) "
                    "OR message NOT IN (SELECT id FROM messages)").fetchone()
                and not db.execute(
                    "SELECT 1 FROM desired_labels WHERE message NOT IN (SELECT id FROM messages)").fetchone()
                and all(row[0] in user_ids for row in db.execute("SELECT DISTINCT label FROM desired_labels")),
                "計画チェックポイントの検索キャッシュ・分類の整合性がありません")
        excluded, deferred = _planning_counts(db, initial_ids, skip_unknown_labels)
        start = checkpoint["history_start"]
        print(f"[メール計画] チェックポイント再開: ルール照合 {len(persisted)}/{len(rules)}"
              "（既存メールの読取り結果を再利用）", flush=True)
    else:
        run_id = uuid.uuid4().hex
        directory = run_directory(local_dir, run_id)
        directory.mkdir(parents=True, mode=0o700)
        directory.chmod(0o700)
        copied = directory / "master.xml"
        with copied.open("xb") as f:
            f.write(master.read_bytes())
            f.flush()
            os.fsync(f.fileno())
        copied.chmod(0o600)
        require(d.file_hash(copied) == original_hash == d.file_hash(master),
                "Masterが計画作成中に変更されました")
        db = connect_db(directory / "plan.sqlite")
        db.executescript("""
            CREATE TABLE initial_ids(id TEXT PRIMARY KEY, state TEXT NOT NULL);
            CREATE TABLE messages(id TEXT PRIMARY KEY, thread_id TEXT NOT NULL,
                before_labels TEXT NOT NULL, desired TEXT NOT NULL, matches INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE rules(number INTEGER PRIMARY KEY, template TEXT NOT NULL, spec TEXT NOT NULL);
            CREATE TABLE queries(query TEXT PRIMARY KEY);
            CREATE TABLE query_hits(query TEXT, message TEXT, PRIMARY KEY(query,message));
            CREATE TABLE matches(rule INTEGER, message TEXT, PRIMARY KEY(rule,message));
            CREATE TABLE desired_labels(message TEXT, label TEXT, PRIMARY KEY(message,label));
        """)
        if skip_unknown_labels:
            db.execute("CREATE TABLE deferred(id TEXT PRIMARY KEY, metadata TEXT NOT NULL)")
        start = api.history_start()
        show_progress("メール列挙")
        first_ids = set()
        for mid in api.ids():
            first_ids.add(mid)
            if len(first_ids) % 500 == 0:
                show_progress("メール列挙", len(first_ids))
        show_progress("メール列挙", len(first_ids))
        added, _, _ = api.changes(start)
        initial_ids = first_ids - added
        db.executemany("INSERT INTO initial_ids VALUES(?,'target')", ((mid,) for mid in initial_ids))
        excluded = deferred = 0
        show_progress("メタデータ取得", 0, len(initial_ids))
        for n, (mid, raw) in enumerate(api.snapshots(sorted(initial_ids)), 1):
            try:
                row = api.metadata(mid, raw, labels)
            except UnknownMessageLabels as exc:
                if not skip_unknown_labels:
                    raise
                db.execute("INSERT INTO deferred VALUES(?,?)", (mid, encode(exc.row)))
                deferred += 1
                db.execute("UPDATE initial_ids SET state='deferred' WHERE id=?", (mid,))
                row = None
            if row is not None and set(row["labelIds"]) & EXCLUDED:
                excluded += 1
                db.execute("UPDATE initial_ids SET state='excluded' WHERE id=?", (mid,))
                row = None
            if row is not None:
                db.execute("INSERT INTO messages VALUES(?,?,?,?,0)",
                           (mid, row["threadId"], encode(row["labelIds"]), "[]"))
            show_progress("メタデータ取得", n, len(initial_ids))
        show_progress("メタデータ取得", len(initial_ids), len(initial_ids), force=True)
        db.commit()
        save(checkpoint_path, {"schema": PLANNING_SCHEMA, "run_id": run_id, "account": account,
             "master_sha256": original_hash, "compilation_version": d.CURRENT_COMPILATION,
             "normalization_version": d.CURRENT_NORMALIZATION, "labels": labels,
             "skip_unknown_labels": skip_unknown_labels, "initial_count": len(initial_ids),
             "history_start": start, "excluded": excluded, "deferred": deferred})
        persisted = []
        print(f"[メール計画] チェックポイント保存: {directory}", flush=True)

    try:
        def search(query):
            if not db.execute("SELECT 1 FROM queries WHERE query=?", (query,)).fetchone():
                for mid in api.ids(query):
                    db.execute("INSERT OR IGNORE INTO query_hits SELECT ?,id FROM messages WHERE id=?",
                               (query, mid))
                db.execute("INSERT INTO queries VALUES(?)", (query,))
                db.commit()
            return {r[0] for r in db.execute("SELECT message FROM query_hits WHERE query=?", (query,))}

        target_ids = {r[0] for r in db.execute("SELECT id FROM messages")}
        show_progress("ルール照合", len(persisted), len(rules), force=True)
        for number in range(len(persisted) + 1, len(rules) + 1):
            rule, spec = rules[number - 1], specs[number - 1]
            matched = set(target_ids)
            for group in spec["all"]:
                hits = set()
                for query in group:
                    hits.update(search(query))
                matched.intersection_update(hits)
            if spec["exclude"]:
                matched.difference_update(search(spec["exclude"]))
            db.execute("INSERT INTO rules VALUES(?,?,?)", (number, encode(rule), encode(spec)))
            ids = [name_ids[x[6:]] for x in rule["action"]["addLabelIds"] if x.startswith("label:")]
            db.executemany("INSERT INTO matches VALUES(?,?)", ((number, mid) for mid in matched))
            db.executemany("UPDATE messages SET matches=matches+1 WHERE id=?", ((mid,) for mid in matched))
            db.executemany("INSERT OR IGNORE INTO desired_labels VALUES(?,?)",
                           ((mid, lid) for mid in matched for lid in ids))
            db.commit()
            if number % 50 == 0 or number == len(rules):
                show_progress("ルール照合", number, len(rules), force=True)
        excluded, deferred, new_count = _plan_reconcile(
            api, db, labels, rules, specs, initial_ids, start, skip_unknown_labels)
        require(api.labels() == labels, "計画中にラベル定義が変更されました")
        api.filters_match(rules, labels)
        for (mid,) in list(db.execute("SELECT id FROM messages")):
            desired = [r[0] for r in db.execute("SELECT label FROM desired_labels WHERE message=? ORDER BY label", (mid,))]
            db.execute("UPDATE messages SET desired=? WHERE id=?", (encode(desired), mid))
        summary = {"target": db.execute("SELECT count(*) FROM messages").fetchone()[0],
                   "changed": 0, "unchanged": 0, "unmatched": 0, "multiple": 0,
                   "excluded": excluded, "new_arrivals": new_count,
                   "skipped_rules": len(templates) - len(rules), "unsupported": 0}
        if skip_unknown_labels:
            summary["deferred_unknown_labels"] = deferred
        additions, removals = Counter(), Counter()
        for row in db.execute("SELECT * FROM messages"):
            before, after = set(json.loads(row["before_labels"])) & user_ids, set(json.loads(row["desired"]))
            summary["changed" if before != after else "unchanged"] += 1
            summary["unmatched"] += row["matches"] == 0
            summary["multiple"] += row["matches"] > 1
            additions.update(after - before)
            removals.update(before - after)
        db.commit()
    finally:
        db.close()
    manifest = {"schema": DEFERRED_SCHEMA if skip_unknown_labels else SCHEMA,
                "search_version": SEARCH_VERSION, "run_id": directory.name,
                "compilation_version": d.CURRENT_COMPILATION,
                "normalization_version": d.CURRENT_NORMALIZATION,
                "account": account, "labels": labels, "history_start": start,
                "files": {"master.xml": file_digest(copied), "plan.sqlite": file_digest(directory / "plan.sqlite")},
                "summary": summary, "additions": dict(additions), "removals": dict(removals)}
    manifest["digest"] = d.json_hash(manifest)
    save(directory / "manifest.json", manifest)
    _finish_planning(local_dir, directory)
    return directory


def _finish_planning(local_dir, directory):
    (directory / "plan.sqlite").chmod(0o400)
    (directory / "master.xml").chmod(0o400)
    (local_dir / PLANNING).unlink()
    sync_directory(local_dir)


class Plan:
    """A verified immutable plan; never recompiles Master during resume/restore."""
    def __init__(self, directory, account):
        self.directory = directory
        path = directory / "manifest.json"
        require(path.is_file(), "完全なメール計画・バックアップがありません")
        self.manifest = json.loads(path.read_text())
        m = self.manifest
        require(m.get("schema") in (SCHEMA, DEFERRED_SCHEMA) and m.get("search_version") == SEARCH_VERSION,
                "未対応のメール計画versionです")
        require(m.get("compilation_version") == "xml-fields-v1" and m.get("normalization_version") == "query-v2",
                "未対応のメール計画コンパイル・正規化versionです")
        require(m.get("account") == account and m.get("run_id") == directory.name,
                "メール計画のアカウント・run-idが一致しません")
        require(m.get("digest") == d.json_hash({k: v for k, v in m.items() if k != "digest"}),
                "メール計画manifestのdigest不一致")
        require(set(m["files"]) == {"master.xml", "plan.sqlite"}, "バックアップ構成が不正です")
        self.verify_files()
        self.db = connect_db(directory / "plan.sqlite", readonly=True)
        try:
            require(self.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "計画DBが破損しています")
            require(self.db.execute("SELECT count(*) FROM messages").fetchone()[0] == m["summary"]["target"],
                    "バックアップ件数不一致")
            self.deferred_count = 0
            if m["schema"] == DEFERRED_SCHEMA:
                for row in self.db.execute("SELECT * FROM deferred"):
                    metadata = json.loads(row["metadata"])
                    lids = metadata.get("labelIds")
                    require(metadata.get("id") == row["id"] and isinstance(metadata.get("threadId"), str)
                            and isinstance(lids, list) and all(isinstance(x, str) and x for x in lids)
                            and len(lids) == len(set(lids)) and set(lids) - m["labels"].keys()
                            and not self.db.execute("SELECT 1 FROM messages WHERE id=?", (row["id"],)).fetchone(),
                            "保留メールの記録が不正です")
                    self.deferred_count += 1
                require(self.deferred_count == m["summary"].get("deferred_unknown_labels"),
                        "保留メールの件数不一致")
            self.labels = m["labels"]
            self.users = {lid for lid, row in self.labels.items() if row["type"] == "user"}
            self.rules = []
            name_ids = {self.labels[lid]["name"]: lid for lid in self.users}
            self.classification_rules = []
            self.query_dependencies = {}
            for saved in self.db.execute("SELECT template,spec FROM rules ORDER BY number"):
                rule, spec = json.loads(saved["template"]), json.loads(saved["spec"])
                self.rules.append(rule)
                targets = {name_ids[x[6:]] for x in rule["action"]["addLabelIds"] if x.startswith("label:")}
                self.classification_rules.append((spec["all"], spec["exclude"], targets))
                queries = [q for group in spec["all"] for q in group] + [spec["exclude"]]
                for query in filter(None, queries):
                    self.query_dependencies[query] = query_dependency(query, name_ids)
            self.check_searches = any(kind != "immutable" for kind in self.query_dependencies.values())
            self.has_opaque_query = "opaque" in self.query_dependencies.values()
            for row in self.rows():
                require(set(json.loads(row["before_labels"])) <= self.labels.keys() and
                        set(json.loads(row["desired"])) <= self.users and not self.before(row) & EXCLUDED,
                        "バックアップに不正なラベル・対象メールがあります")
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def verify_files(self):
        manifest_path = self.directory / "manifest.json"
        require(manifest_path.is_file() and not manifest_path.is_symlink()
                and json.loads(manifest_path.read_text()) == self.manifest,
                "メール計画manifestが変更・削除されました")
        for name, digest in self.manifest["files"].items():
            path = self.directory / name
            require(path.is_file() and not path.is_symlink() and file_digest(path) == digest,
                    "メールバックアップのハッシュ不一致: " + name)

    def rows(self):
        return self.db.execute("SELECT * FROM messages ORDER BY id")

    def row(self, mid):
        row = self.db.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        require(row is not None, "進捗に計画外のメッセージがあります")
        return row

    def before(self, row):
        return set(json.loads(row["before_labels"]))

    def desired(self, row):
        return set(json.loads(row["desired"]))

    def changed(self, row):
        return self.before(row) & self.users != self.desired(row)

    def summary(self):
        print("【既存メールの再分類計画】 " + encode(self.manifest["summary"]), flush=True)
        for lid in sorted(set(self.manifest["additions"]) | set(self.manifest["removals"])):
            print(f"  {self.labels[lid]['name']}: 解除 {self.manifest['removals'].get(lid, 0)} / "
                  f"付与 {self.manifest['additions'].get(lid, 0)}", flush=True)
        print(f"バックアップ: {self.directory}\n計画digest: {self.manifest['digest']}", flush=True)


class Journal:
    """Persist ownership before sending; no observed match can invent ownership."""
    def __init__(self, plan, *, create=False):
        self.plan = plan
        path = plan.directory / "progress.sqlite"
        require(create or path.is_file(), "メール進捗がありません。計画から開始してください")
        self.db = connect_db(path)
        if create:
            require(not self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchone(),
                    "既存のメール進捗を上書きできません")
            self.db.executescript("""
                CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE progress(message TEXT PRIMARY KEY,status TEXT NOT NULL);
                CREATE TABLE intents(seq INTEGER PRIMARY KEY,mode TEXT NOT NULL,ids TEXT NOT NULL,
                    add_labels TEXT NOT NULL,remove_labels TEXT NOT NULL,systems TEXT NOT NULL);
                CREATE TABLE events(seq INTEGER PRIMARY KEY,kind TEXT NOT NULL,detail TEXT NOT NULL);
            """)
            self.db.executemany("INSERT INTO meta VALUES(?,?)", [("digest", plan.manifest["digest"]),
                ("mode", "apply"), ("complete", "false")])
            self.db.executemany("INSERT INTO progress VALUES(?, 'new')",
                               ((row["id"],) for row in plan.rows() if plan.changed(row)))
            self.db.commit()
            sync_directory(plan.directory)
        try:
            self.validate()
        except BaseException:
            self.db.close()
            raise

    def validate(self):
        require(self.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "進捗DBが破損しています")
        require(self.meta("digest") == self.plan.manifest["digest"], "メール進捗の計画digest不一致")
        require(self.meta("mode") in ("apply", "restore"), "メール進捗modeが不正です")
        states = dict(self.db.execute("SELECT message,status FROM progress"))
        require(set(states) == {r["id"] for r in self.plan.rows() if self.plan.changed(r)}, "進捗の対象件数不一致")
        sent, restored = set(), set()
        for intent in self.db.execute("SELECT * FROM intents ORDER BY seq"):
            ids = json.loads(intent["ids"])
            add, remove = set(json.loads(intent["add_labels"])), set(json.loads(intent["remove_labels"]))
            require(intent["mode"] in ("apply", "restore") and ids and len(set(ids)) == len(ids)
                    and set(ids) <= states.keys(), "メールintentが不正です")
            require(not add & remove and add | remove <= self.plan.users, "intentにユーザーラベル以外があります")
            systems = json.loads(intent["systems"])
            require(set(systems) == set(ids), "intentのシステム状態が欠落しています")
            for mid in ids:
                row = self.plan.row(mid)
                old, new = self.plan.before(row) & self.plan.users, self.plan.desired(row)
                require(set(systems[mid]) <= self.plan.labels.keys() - self.plan.users
                        and not set(systems[mid]) & EXCLUDED, "intentのシステム状態が不正です")
                if intent["mode"] == "restore":
                    require(mid in sent, "更新intentなしの復元です")
                    old, new = new, old
                    restored.add(mid)
                else:
                    require(mid not in restored, "復元後に再分類intentがあります")
                    sent.add(mid)
                require(add == new - old and remove == old - new, "intentの差分が計画と一致しません")
        for mid, status in states.items():
            require(status in {"new", "pending", "applied", "restore_pending", "restored"}, "不正なメール進捗です")
            require(status == "new" or mid in sent, "所有権を確認できないメール進捗です")
            require(status not in {"restore_pending", "restored"} or mid in restored, "復元intentがありません")

    def close(self):
        self.db.close()

    def meta(self, key):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        require(row is not None, "メール進捗のmetaが欠落しています")
        return row[0]

    def set_meta(self, key, value):
        self.db.execute("UPDATE meta SET value=? WHERE key=?", (value, key))

    def state(self, mid):
        row = self.db.execute("SELECT status FROM progress WHERE message=?", (mid,)).fetchone()
        return row[0] if row else "unchanged"

    def set_state(self, mid, status):
        self.db.execute("UPDATE progress SET status=? WHERE message=?", (status, mid))

    def event(self, kind, detail):
        self.db.execute("INSERT INTO events(kind,detail) VALUES(?,?)", (kind, encode(detail)))

    def report(self):
        counts = dict(self.db.execute("SELECT status,count(*) FROM progress GROUP BY status"))
        print("[メール進捗] " + encode({"mode": self.meta("mode"), "verified": self.meta("complete") == "true",
              "保留（未知のラベル）": self.plan.deferred_count,
              "適用確認済み": counts.get("applied", 0), "未適用": counts.get("new", 0),
              "不明": counts.get("pending", 0) + counts.get("restore_pending", 0),
              "復元確認済み": counts.get("restored", 0),
              "競合検出累計": self.db.execute("SELECT count(*) FROM events WHERE kind='conflict'").fetchone()[0]}), flush=True)


def query_dependency(query, user_names):
    # Recognize only entire, simple predicates. Gmail evaluates every mutable
    # expression; this distinction controls which evidence we can reuse.
    atom = query[1:-1] if query.startswith("(") and query.endswith(")") else query
    if re.fullmatch(r'(?:from|to|cc|bcc|subject):(?:[\w@.+/-]+|"[^"\\]*")', atom):
        return "immutable"
    # An exact custom-label predicate is independent of system flags. Use its
    # planned Gmail membership even after our own write removes that label.
    if re.fullmatch(r"label:[\w/-]+", atom) and atom[6:] in user_names and "/" in atom[6:]:
        return "immutable"
    if re.fullmatch(r'(?:is:(?:read|unread|starred|important)|in:(?:inbox|archive)|'
                    r'category:(?:primary|social|promotions|updates|forums))', atom) or (
            atom.startswith("has:") and atom[4:] in {s.lower().replace("_", "-") for s in STAR_TYPES}):
        return "system"
    return "opaque"


def verify_classification(api, plan, mid, owned_change, detail, searches):
    def hit(query):
        dependency = plan.query_dependencies[query]
        if dependency == "immutable":
            return plan.db.execute("SELECT 1 FROM query_hits WHERE query=? AND message=?",
                                   (query, mid)).fetchone() is not None
        if owned_change and dependency == "opaque":
            raise d.DeploymentError(detail + " 所有するユーザーラベル更新と検索条件の影響を分離できません")
        if query not in searches:
            searches[query] = set(api.ids(query))
        return mid in searches[query]

    labels = set()
    for groups, negative, targets in plan.classification_rules:
        if all(any(hit(q) for q in group) for group in groups) and not (negative and hit(negative)):
            labels.update(targets)
    require(labels == plan.desired(plan.row(mid)), detail + " Gmail検索による分類結果が固定計画と異なります")


def observe(api, plan, journal, row, mode, *, now=None, phase="照合", searches=None):
    """Resolve only an owned intent; exact new-state observation alone is insufficient."""
    mid = row["id"]
    status = journal.state(mid) if journal else "new"
    if mode == "restore" and status in ("new", "unchanged"):
        return None
    now = now if now is not None else api.message(mid, plan.labels)
    actual = set(now["labelIds"])
    before, desired = plan.before(row), plan.desired(row)
    planned_system, live_system = before - plan.users, actual - plan.users
    delta = planned_system ^ live_system
    detail = (f"{phase} メール {mid} システムラベル差分 "
              f"追加={sorted(live_system - planned_system)} 削除={sorted(planned_system - live_system)}")
    require(now["threadId"] == row["thread_id"] and not actual & EXCLUDED,
            detail + " 対象メールの所属が変更されています")
    old = before & plan.users
    current = actual & plan.users
    if status in ("new", "unchanged", "restored"):
        require(current == old, detail + " 未変更メールのユーザーラベル競合")
    elif status == "applied":
        require(current == desired, detail + " 更新済みメールのユーザーラベル競合")
    elif status in ("pending", "restore_pending"):
        require(current in (old, desired), detail + " 結果不明メールのユーザーラベル競合")
    if mode == "apply" and delta:
        require(delta <= ORDINARY_SYSTEM, detail + " 未対応のシステム状態のため分類への影響が不明です")
        if plan.check_searches:
            verify_classification(api, plan, mid, current != old, detail, searches if searches is not None else {})
        print(detail + " 許容（固定計画の分類と一致）", flush=True)
    if status in ("pending", "restore_pending"):
        if status == "pending":
            journal.set_state(mid, "applied" if current == desired else "new")
        else:
            journal.set_state(mid, "restored" if current == old else "applied")
    return now


def validate_labels(api, plan):
    """Permit unrelated new user definitions, never missing or changed saved labels.

    Message reads deliberately retain the saved catalog: a newly created label
    attached to a target is an external user-label change and must stop recovery.
    Planning itself still requires an exact catalog throughout all searches.
    """
    live = api.labels()
    require(all(live.get(lid) == row for lid, row in plan.labels.items())
            and all(row["type"] == "user" for lid, row in live.items() if lid not in plan.labels),
            "ラベル定義がバックアップと一致しません")


RECONCILIATION = "reconciliation.sqlite"


def reconciliation_identity(plan, journal, mode, stage):
    """A read checkpoint never grants approval or invents write ownership."""
    states = [tuple(row) for row in journal.db.execute(
        "SELECT message,status FROM progress ORDER BY message")] if journal else []
    intents = [tuple(row) for row in journal.db.execute(
        "SELECT * FROM intents ORDER BY seq")] if journal else []
    return hashlib.sha256(encode([2, plan.manifest["digest"], mode, stage, states, intents]).encode()).hexdigest()


class ReconciliationCheckpoint:
    """Disposable read evidence, separate from the fixed plan and write journal."""
    def __init__(self, plan, journal, mode, stage):
        path = plan.directory / RECONCILIATION
        require(not path.is_symlink(), "照合進捗のsymlinkは使用できません")
        self.db = connect_db(path)
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS verified(message TEXT PRIMARY KEY);
            """)
            require(self.db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "照合進捗DBが破損しています")
            identity = reconciliation_identity(plan, journal, mode, stage)
            meta = dict(self.db.execute("SELECT key,value FROM meta"))
            if meta.get("identity") != identity:
                with self.db:
                    self.db.execute("DELETE FROM verified")
                    self.db.execute("DELETE FROM meta")
                    self.db.execute("INSERT INTO meta VALUES('identity', ?)", (identity,))
                self.cursor = None
            else:
                self.cursor = meta.get("cursor")
                require(self.cursor is None or self.cursor.isdigit(), "照合進捗の履歴位置が不正です")
            sync_directory(plan.directory)
        except BaseException:
            self.db.close()
            raise

    def advance(self, cursor, changed=None):
        # Invalidation and cursor advancement must survive a crash together.
        with self.db:
            if changed is None:
                self.db.execute("DELETE FROM verified")
            else:
                self.db.executemany("DELETE FROM verified WHERE message=?", ((mid,) for mid in changed))
            self.db.execute("INSERT OR REPLACE INTO meta VALUES('cursor', ?)", (cursor,))
        self.cursor = cursor

    def close(self):
        self.db.close()


def discard_reconciliation(plan):
    (plan.directory / RECONCILIATION).unlink(missing_ok=True)
    sync_directory(plan.directory)


def reconcile_checkpoint(api, plan, journal, mode, phase, stage):
    """Reuse only unchanged read evidence; establish a quiet interval before return."""
    checkpoint = ReconciliationCheckpoint(plan, journal, mode, stage)
    try:
        ids = {row["id"] for row in plan.rows()}
        total = len(ids)
        for _ in range(3):
            api.check_deadline()
            validate_labels(api, plan)
            if mode == "apply":
                api.filters_match(plan.rules, plan.labels, normalization=plan.manifest["normalization_version"])
            cursor = api.history_start()
            changed = None
            if checkpoint.cursor is not None:
                require(int(checkpoint.cursor) <= int(cursor), "照合進捗の履歴位置が現在より先です")
                try:
                    _, changed, _ = api.changes(checkpoint.cursor, minimum_history=cursor)
                except Exception as exc:
                    if getattr(getattr(exc, "resp", None), "status", None) != 404:
                        raise
                    print(f"[メール進捗] {phase}: 履歴期限切れのため全件を再照合します", flush=True)
            checkpoint.advance(cursor, changed)
            verified = {row[0] for row in checkpoint.db.execute("SELECT message FROM verified")}
            require(verified <= ids, "照合進捗に計画外のメールがあります")
            n = len(verified)
            show_progress(phase, n, total, force=True)
            if n:
                print(f"[メール進捗] {phase}: 履歴確認済み{n}件を再利用、残り{total - n}件", flush=True)
            searches = {}
            try:
                for mid, raw in api.snapshots(row["id"] for row in plan.rows() if row["id"] not in verified):
                    try:
                        row = plan.row(mid)
                        now = api.metadata(mid, raw, plan.labels)
                        observe(api, plan, journal, row, mode, now=now, phase=phase, searches=searches)
                        # An owned pending intent may have been resolved. Persist
                        # that state BEFORE caching the fact that this ID was checked.
                        if journal and journal.db.in_transaction:
                            journal.db.commit()
                    except BaseException as exc:
                        if journal:
                            journal.event("conflict", {"message": mid, "error": str(exc)})
                            journal.db.commit()
                        raise
                    # Arbitrary searches can change with time, without message history.
                    if (mode == "restore" or not plan.has_opaque_query or
                            set(now["labelIds"]) - plan.users == plan.before(row) - plan.users):
                        checkpoint.db.execute("INSERT OR REPLACE INTO verified VALUES(?)", (mid,))
                    n += 1
                    if n % 50 == 0:
                        checkpoint.db.commit()
                    show_progress(phase, n, total)
            finally:
                checkpoint.db.commit()
            # Do not subtract previously observed IDs: a second event for the same
            # message during this interval must invalidate it again.
            api.check_deadline()
            try:
                _, changed, _ = api.changes(cursor, minimum_history=cursor)
            except Exception as exc:
                if getattr(getattr(exc, "resp", None), "status", None) != 404:
                    raise
                checkpoint.advance(cursor)
                checkpoint.cursor = None
                continue
            if changed & ids:
                checkpoint.advance(cursor, changed & ids)
                continue
            validate_labels(api, plan)
            if mode == "apply":
                api.filters_match(plan.rules, plan.labels, normalization=plan.manifest["normalization_version"])
            if journal:
                journal.db.commit()
            with checkpoint.db:
                checkpoint.db.execute("UPDATE meta SET value=? WHERE key='identity'",
                                      (reconciliation_identity(plan, journal, mode, stage),))
            show_progress(phase, total, total, force=True)
            return
        raise d.DeploymentError("照合中の変更または履歴期限切れが継続しています。固定計画から再開してください")
    finally:
        checkpoint.close()


def reconcile(api, plan, journal, mode, *, phase="最終照合", checkpoint=False, stage="prewrite"):
    if checkpoint:
        return reconcile_checkpoint(api, plan, journal, mode, phase, stage)
    total = plan.manifest["summary"]["target"]
    show_progress(phase, 0, total)
    validate_labels(api, plan)
    if mode == "apply":
        api.filters_match(plan.rules, plan.labels, normalization=plan.manifest["normalization_version"])
    for n, (mid, raw) in enumerate(api.snapshots(row["id"] for row in plan.rows()), 1):
        row = plan.row(mid)
        try:
            observe(api, plan, journal, row, mode, now=api.metadata(mid, raw, plan.labels))
        except BaseException as exc:
            if journal:
                journal.event("conflict", {"message": row["id"], "error": str(exc)})
                journal.db.commit()
            raise
        show_progress(phase, n, total)
    show_progress(phase, total, total, force=True)
    if journal:
        journal.db.commit()


def observe_batch(api, plan, journal, ids, mode, phase, *, sent_systems=None):
    """A shared query result belongs to one stable interval on one side of a write."""
    for _ in range(MAX_RECONCILE_PASSES):
        cursor = api.history_start() if mode == "apply" and plan.check_searches else None
        searches, systems = {}, {}
        for mid, raw in api.snapshots(ids):
            now = api.metadata(mid, raw, plan.labels)
            systems[mid] = sorted(set(now["labelIds"]) - plan.users)
            if mode == "restore" and sent_systems is not None:
                require(systems[mid] == sent_systems[mid], "送信中にシステム状態が変更されました: " + mid)
            observe(api, plan, journal, plan.row(mid), mode, now=now, phase=phase, searches=searches)
        if not searches:
            return systems
        _, changed, _ = api.changes(cursor, minimum_history=cursor)
        if changed.isdisjoint(ids):
            return systems
    raise d.DeploymentError(f"{phase}中に対象メールの変更が続き、検索結果を確認できません")


def execute(api, plan, local_dir, *, mode="apply", batch_size=50, max_batches=None, authorization=None, deadline=None):
    """Validate, ask once for this invocation, send durable intents, and read back."""
    require(mode in ("apply", "restore"), "メール更新modeが不正です")
    require(1 <= batch_size <= 1000 and (max_batches is None or max_batches > 0), "メールバッチ上限が不正です")
    active = pending(local_dir)
    require(not active or active["run_id"] == plan.directory.name, "別のメール更新が未完了です")
    require(not active or active.get("digest") == plan.manifest["digest"], "保留メール計画のdigest不一致")
    require(not (local_dir / "run_pending.json").exists(), "フィルタ配備が未完了です")
    journal = Journal(plan) if (plan.directory / "progress.sqlite").exists() else None
    previous_deadline = api.deadline
    api.deadline = deadline
    phase, write_started = "事前照合", False
    try:
        plan.verify_files()
        if authorization is not None:
            require(mode == "apply" and isinstance(authorization, dict)
                    and authorization.get("policy") == RUN_AUTHORIZATION_POLICY
                    and authorization.get("account") == plan.manifest["account"]
                    and authorization.get("master_sha256") == plan.manifest["files"]["master.xml"]
                    and authorization.get("excluded_labels") == sorted(EXCLUDED),
                    "起動時の既存メール承認が固定計画と一致しません")
        require(mode != "restore" or journal is not None, "変更履歴がないため復元できません")
        require(not journal or mode == "restore" or journal.meta("mode") == "apply",
                "復元を開始した計画は再分類へ戻せません")
        if authorization is not None:
            if journal is None:
                journal = Journal(plan, create=True)
            journal.set_meta("mode", mode)
            journal.set_meta("complete", "false")
            journal.db.execute("INSERT OR REPLACE INTO meta VALUES('eligible_verified', 'false')")
            journal.event("approval", {"mode": mode, "digest": plan.manifest["digest"],
                                      "source": "run_upfront", "authorization": authorization})
            journal.db.commit()
            save(local_dir / PENDING, {"run_id": plan.directory.name, "mode": mode,
                                      "digest": plan.manifest["digest"]})
        final_states = {"applied"} if mode == "apply" else {"new", "restored"}
        final_only = journal is not None and all(
            row[0] in final_states for row in journal.db.execute("SELECT DISTINCT status FROM progress"))
        stage = "final" if final_only else "prewrite"
        reconcile(api, plan, journal, mode, phase="事前照合", checkpoint=True, stage=stage)
        plan.summary()
        if journal:
            journal.report()
        if authorization is None and not sys.stdin.isatty():
            print("対話端末がないため、メールを更新しません。", flush=True)
            d.observation_outcome("メール更新見送り（非対話）")
            return False
        question = "バックアップのユーザーラベルへ復元しますか？" if mode == "restore" else "上記の計画で既存メールのユーザーラベルを置き換えますか？"
        if authorization is None and not d.confirm_interactive(question + " [y/N]: "):
            print("メール更新を見送りました。", flush=True)
            d.observation_outcome("メール更新承認辞退")
            return False
        # Only interactive approval introduces a waiting interval after preflight.
        plan.verify_files()
        if authorization is None:
            phase = "承認後照合"
            reconcile(api, plan, journal, mode, phase="承認後照合", checkpoint=True, stage=stage)
        # Remove reusable read evidence before ANY new durable write intent.
        if not final_only:
            discard_reconciliation(plan)
        if journal is None:
            journal = Journal(plan, create=True)
        journal.set_meta("mode", mode)
        journal.set_meta("complete", "false")
        journal.db.execute("INSERT OR REPLACE INTO meta VALUES('eligible_verified', 'false')")
        if authorization is None:
            journal.event("approval", {"mode": mode, "digest": plan.manifest["digest"],
                                      "source": "interactive", "authorization": None})
        journal.db.commit()
        save(local_dir / PENDING, {"run_id": plan.directory.name, "mode": mode,
                                  "digest": plan.manifest["digest"]})
        groups = {}
        for row in plan.rows():
            status = journal.state(row["id"])
            if status != ("new" if mode == "apply" else "applied"):
                continue
            old, new = plan.before(row) & plan.users, plan.desired(row)
            if mode == "restore":
                old, new = new, old
            key = (tuple(sorted(new - old)), tuple(sorted(old - new)))
            groups.setdefault(key, []).append(row["id"])
        counts = dict(journal.db.execute("SELECT status,count(*) FROM progress GROUP BY status"))
        total_changes = (sum(counts.values()) if mode == "apply"
                         else counts.get("applied", 0) + counts.get("restored", 0))
        target_state = "applied" if mode == "apply" else "restored"
        completed_changes = counts.get(target_state, 0)
        show_progress("更新" if mode == "apply" else "復元", completed_changes, total_changes, force=True)
        batches = 0
        phase = "更新直前照合"
        for (add, remove), all_ids in sorted(groups.items()):
            for offset in range(0, len(all_ids), batch_size):
                api.check_deadline()
                if max_batches is not None and batches >= max_batches:
                    print("メールバッチ上限で停止。保留計画から再開できます。", flush=True)
                    d.observation_outcome("メール更新途中終了（保留計画を保持）")
                    return False
                ids = all_ids[offset:offset + batch_size]
                validate_labels(api, plan)
                if mode == "apply":
                    api.filters_match(plan.rules, plan.labels, normalization=plan.manifest["normalization_version"])
                systems = observe_batch(api, plan, journal, ids, mode, phase)
                journal.db.execute("INSERT INTO intents(mode,ids,add_labels,remove_labels,systems) VALUES(?,?,?,?,?)",
                                   (mode, encode(ids), encode(add), encode(remove), encode(systems)))
                for mid in ids:
                    journal.set_state(mid, "pending" if mode == "apply" else "restore_pending")
                journal.db.commit()  # Durable intent BEFORE any HTTP mutation.
                failure = None
                try:
                    phase, write_started = "ラベル書込み", True
                    api.modify(ids, list(add), list(remove))
                except BaseException as exc:
                    failure = exc
                    journal.event("write_failed", d.api_error_details(exc))
                    journal.db.commit()
                # Finish readback of an owned write before observing the time limit.
                api.deadline = None
                phase = "書込み後照合"
                try:
                    # Even a successful empty batch response is not a per-message acknowledgement.
                    observe_batch(api, plan, journal, ids, mode, phase, sent_systems=systems)
                finally:
                    api.deadline = deadline
                journal.db.commit()
                validate_labels(api, plan)
                if failure is not None:
                    raise d.DeploymentError("メール更新の応答が失敗・不明です。読戻しを保存し停止しました。再開で未反映分を確認してください") from failure
                expected = "applied" if mode == "apply" else "restored"
                require(all(journal.state(mid) == expected for mid in ids), "メール更新が一部未反映です。再開してください")
                batches += 1
                completed_changes += len(ids)
                show_progress("更新" if mode == "apply" else "復元",
                              completed_changes, total_changes, force=True)
                phase = "更新直前照合"
        phase = "最終照合"
        reconcile(api, plan, journal, mode, phase=phase, checkpoint=True, stage="final")
        require(all(row[0] in final_states for row in journal.db.execute("SELECT status FROM progress")),
                "メール更新の未確認進捗が残っています")
        complete = mode == "restore" or plan.deferred_count == 0
        journal.set_meta("complete", "true" if complete else "false")
        journal.db.execute("INSERT OR REPLACE INTO meta VALUES('eligible_verified', 'true')")
        journal.event("verified", {"mode": mode, "deferred_unknown_labels": plan.deferred_count})
        journal.db.commit()
        discard_reconciliation(plan)
        (local_dir / PENDING).unlink()
        sync_directory(local_dir)
        if not complete:
            print(f"既知のラベルを持つ対象メールは照合済み。未知のラベルを持つ{plan.deferred_count}通は未変更で保留です。"
                  "保留IDは計画DBのdeferred表に保存しました。解消後は新しい計画で確認してください。", flush=True)
        print("[メール進捗] 全工程完了" if complete else "[メール進捗] 対象照合完了（一部保留）", flush=True)
        d.observation_outcome("メール復元全件照合済み" if mode == "restore" else
                              "メール再分類全件照合済み" if complete else "メール再分類は一部保留（未知のラベル）")
        return complete
    except MessageTimeLimit as exc:
        if journal:
            journal.set_meta("complete", "false")
            journal.db.execute("INSERT OR REPLACE INTO meta VALUES('eligible_verified', 'false')")
            journal.event("time_limit", {"mode": mode})
            journal.db.commit()
        print(str(exc), flush=True)
        d.observation_outcome("メール処理は時間上限で保留（固定計画・進捗を保持）")
        return False
    except BaseException as exc:
        write_state = ("この実行のラベル書込みは開始済みです。保存進捗から反映状況を照合してください"
                       if write_started else "この実行のラベル書込みは未開始です")
        command = ("restore-labels --run-id " if mode == "restore" else "reclassify --resume ") + plan.directory.name
        exc.message_stop_context = (f"{phase}で停止。{write_state}。固定計画・バックアップを保持し、"
                                    f"原因確認後、docker compose run --rm --service-ports deployer {command}（再承認が必要です）")
        if journal:
            journal.set_meta("complete", "false")
            journal.db.execute("INSERT OR REPLACE INTO meta VALUES('eligible_verified', 'false')")
            journal.event("stopped", {"error": str(exc), "type": type(exc).__name__})
            journal.db.commit()
            if mode == "apply" and not journal.db.execute("SELECT 1 FROM intents").fetchone():
                (local_dir / PENDING).unlink(missing_ok=True)
                sync_directory(local_dir)
        raise
    finally:
        api.deadline = previous_deadline
        if journal:
            journal.report()
            journal.close()


def message_client(args):
    cached = getattr(args, "_message_api", None)
    if cached is not None:
        require(getattr(args, "_message_api_account", None) == args.expected_email,
                "起動時認証のアカウントが変わりました")
        return cached
    token = getattr(args, "message_token", None) or args.local_dir / "message_token.json"
    require(token.resolve() != args.token.resolve() and token.resolve() != args.client_secrets.resolve(),
            "メール用トークンは配備用トークン・クライアント秘密情報と別のファイルにしてください")
    client, _ = d.get_client(args.client_secrets, token, allow_auth=sys.stdin.isatty(),
        scopes=d.SCOPES + ["https://www.googleapis.com/auth/gmail.modify"], expected_email=args.expected_email)
    return Gmail(client, getattr(args, "verbose", False), getattr(args, "message_read_batch_size", 1),
                diagnostics_dir=args.local_dir / "logs" / "diagnostics")


def authorize_run(args):
    """Obtain explicit message scope approval and OAuth before a long filter deployment."""
    if not getattr(args, "reclassify_existing", False):
        return True
    require(sys.stdin.isatty(), "既存メールを含む起動時承認には対話端末が必要です")
    target = d.select_master(args.local_dir, args.target)
    for rule in user_rules(d.compile_xml(target)):
        search_spec(rule)
    digest = d.file_hash(target)
    active = pending(args.local_dir)
    if active:
        require(active["mode"] == "apply", "メール復元が未完了です。再分類の自動実行より先に復元を完了してください")
        saved = Plan(run_directory(args.local_dir, active["run_id"]), args.expected_email)
        try:
            require(saved.manifest["files"]["master.xml"] == digest,
                    "未完了のメール計画と対象Masterが異なります。固定済み計画で再開してください")
        finally:
            saved.close()
    print("【フィルタ配備と既存メール再分類の一括実行】", flush=True)
    print(f"アカウント: {args.expected_email} / Master: {target.name}", flush=True)
    print("配備・照合後、受信トレイとアーカイブ済みメールをバックアップし、"
          "手動分を含むユーザーラベルをMasterの分類へ置き換えます。", flush=True)
    print("一致なしはユーザーラベルなし、複数一致はすべて付与します。"
          "送信済み・下書き・迷惑メール・ゴミ箱・チャットとシステムラベルは対象外です。", flush=True)
    if getattr(args, "skip_unknown_message_labels", False):
        print("計画時に未知のラベルIDが付くメールは未変更で保留し、他を進めます。保留ありは終了コード4です。", flush=True)
    if not d.confirm_interactive("このMasterで既存メール再分類まで自動実行することを承認しますか？ [y/N]: "):
        d.observation_outcome("既存メールを含む実行の承認辞退")
        return False
    args._message_authorization = {"policy": RUN_AUTHORIZATION_POLICY, "account": args.expected_email,
        "master_sha256": digest, "excluded_labels": sorted(EXCLUDED),
        "approved_at_utc": datetime.now(timezone.utc).isoformat()}
    args._message_api = message_client(args)
    args._message_api_account = args.expected_email
    return True


def command(args):
    """Called under the common CLI lock."""
    require(not (args.local_dir / "run_pending.json").exists(), "フィルタ配備が未完了です")
    authorization = getattr(args, "_message_authorization", None)
    if not getattr(args, "plan_only", False) and authorization is None and not sys.stdin.isatty():
        print("非対話実行ではメール再分類・復元を開始しません。読取り計画には --plan-only を使用してください。", flush=True)
        d.observation_outcome("メール更新見送り（非対話）")
        return
    mode = "restore" if args.cmd == "restore-labels" else "apply"
    run_id = getattr(args, "run_id", None) or getattr(args, "resume", None)
    active = pending(args.local_dir)
    require(not active or run_id == active["run_id"], "未完了のメール更新があります。保存済みrun-idで再開してください")
    plan = None
    try:
        if run_id:
            plan = Plan(run_directory(args.local_dir, run_id), args.expected_email)  # Before OAuth.
        api = message_client(args)
        if plan is None:
            directory = create_plan(api, args.local_dir, d.select_master(args.local_dir, args.target), args.expected_email,
                                    skip_unknown_labels=getattr(args, "skip_unknown_message_labels", False))
            plan = Plan(directory, args.expected_email)
        if getattr(args, "plan_only", False):
            plan.summary()
            d.observation_outcome("メール計画のみ作成（未適用）")
            return
        complete = execute(api, plan, args.local_dir, mode=mode, batch_size=args.message_batch_size,
                           max_batches=args.max_message_batches, authorization=authorization,
                           deadline=getattr(args, "_message_deadline", None))
        if not complete and (authorization is not None or plan.deferred_count
                             or getattr(args, "max_message_seconds", None) is not None):
            args.exit_code = 4
    finally:
        if plan:
            plan.close()


def offer_after_deploy(args, target_path, current):
    """No extra OAuth or message reads unless the user opts into preparation."""
    d.start_phase("既存メール再分類の案内")
    if not sys.stdin.isatty() and getattr(args, "_message_authorization", None) is None:
        print("非対話実行のため、既存メールの再分類を見送ります。", flush=True)
        return
    master = d.compile_xml(target_path)
    if d.counter(user_rules([r["filter"] for r in current])) != d.counter(user_rules(master)):
        print("ユーザーラベル用フィルタがMasterと一致しないため、既存メールの再分類を見送ります。", flush=True)
        if getattr(args, "reclassify_existing", False):
            args.exit_code = 4
            d.observation_outcome("フィルタが未一致のためメール再分類は未実施")
        return
    if getattr(args, "reclassify_existing", False):
        require(getattr(args, "_message_authorization", None) is not None,
                "既存メールの起動時承認がありません")
        command(args)
    elif d.confirm_interactive("既存メールの再分類を準備しますか？ [y/N]: "):
        command(args)


def resume_before_deploy(args):
    active = pending(args.local_dir)
    if active is None:
        return False
    print(f"未完了のメール更新: {active['run_id']} / {active['mode']}。先に照合・再開します。", flush=True)
    from copy import copy
    resume_args = copy(args)
    resume_args.cmd = "restore-labels" if active["mode"] == "restore" else "reclassify"
    resume_args.run_id = active["run_id"]
    command(resume_args)
    if getattr(resume_args, "exit_code", 0):
        args.exit_code = resume_args.exit_code
    return True
