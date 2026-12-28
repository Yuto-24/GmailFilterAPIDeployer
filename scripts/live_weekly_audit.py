"""One read-only Gmail audit. Keep all search results and identifiers in memory."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from itertools import islice
import json
import logging
import os
from pathlib import Path
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gmail_filter_deployer as d
import gmail_message_reclassifier as messages
from scripts import weekly_audit as audit


def reader(token):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    # The deployer's interactive client persists refreshed credentials. This one
    # refreshes in memory only and never requests additional grants.
    credentials = Credentials.from_authorized_user_file(str(token))
    return messages.Gmail(build("gmail", "v1", credentials=credentials, cache_discovery=False))


def verify(api, labels, rules):
    request = api.client.users().settings().filters().list(userId="me")
    live = api.read("filters.list", request).get("filter", [])
    names = {lid: row["name"] for lid, row in labels.items() if row["type"] == "user"}
    d.demand(d.counter([d.live_as_template(row, names) for row in live]) == d.counter(rules),
             "現行フィルタとMasterが一致しません")


def preflight(api, master, plan, account):
    digest = d.file_hash(master)
    deployed = audit.load(plan)
    d.demand(account and deployed["account"].lower() == account.lower()
             and digest == deployed["target_sha256"], "配備記録が一致しません")
    rules = d.compile_xml(master)
    profile = api.read("getProfile", api.client.users().getProfile(userId="me"))
    d.demand(profile["emailAddress"].lower() == account.lower() and profile["historyId"].isdigit(),
             "アカウントまたは履歴が不正です")
    labels = api.labels()
    verify(api, labels, rules)
    return digest, rules, profile["historyId"], labels


def indexed(api, keys, read_sets):
    if read_sets is not None:
        return read_sets(api, keys)
    return {(q, lid): audit.strings(list(api.ids(q, label_id=lid))) for q, lid in keys}


def capture_samples(api, labels, rules, trash_window, inbox_windows, *, read_sets=None):
    """Return the bounded snapshot and separate, complete mutable search results."""
    def search(query=None, *, label=None, limit=None):
        return audit.strings(list(islice(api.ids(query, label_id=label), limit)))

    normal = search("-in:sent -in:drafts -in:spam -in:trash -in:chats", limit=1000)
    inbox = search(label="INBOX", limit=3000)
    trash = search(trash_window, label="TRASH")
    periods = {"normal_sample": normal, "inbox_sample": inbox, "trash_sample": trash}
    for index, window in enumerate(inbox_windows):
        periods[f"inbox_period_{index}"] = inbox & search(window, label="INBOX")

    deletes = [rule for rule in rules if d.is_delete(rule)]
    queries = sorted(set(audit.query_names(deletes)))
    results = indexed(api, [(q, None) for q in queries], read_sets)
    hits = {q: results[q, None] for q in queries}
    # A negative-only condition needs the whole mailbox as its universe.
    universe = (search() if any(not messages.search_spec(r)["all"] for r in deletes)
                else set().union(*hits.values()))
    matched = set().union(*(audit.match(rule, universe, hits) for rule in deletes))
    periods["delete_matches"] = matched

    delete_labels = [lid for lid, row in labels.items()
                     if row == {"type": "user", "name": audit.DELETE}]
    labelled = search(label=delete_labels[0]) if delete_labels else set()
    periods["delete_label"] = labelled
    ids = normal | inbox | trash | matched | labelled
    rows = {mid: {"id": mid, "system": [], "user": []} for mid in sorted(ids)}
    # Invert label membership via paged ID lists. Avoid reading individual
    # messages or projecting any headers, snippets or payloads.
    selected = [lid for lid, row in sorted(labels.items())
                if row["type"] == "user" or lid in messages.EXCLUDED | {"INBOX"}]
    memberships = indexed(api, [(None, lid) for lid in selected if lid not in delete_labels], read_sets)
    for lid in selected:
        row = labels[lid]
        kind = row["type"]
        members = labelled if lid in delete_labels else memberships.pop((None, lid))
        for mid in ids & members:
            rows[mid][kind].append(lid if kind == "system" else row["name"])
    d.demand(all(not messages.EXCLUDED.intersection(rows[mid]["system"]) for mid in normal)
             and all("INBOX" in rows[mid]["system"] for mid in inbox)
             and all("TRASH" in rows[mid]["system"] for mid in trash),
             "標本とラベルの対応が一致しません")
    mutable = {(q, None): frozenset(hits[q]) for q in queries if messages._mutable_search(q)}
    snapshot = {"messages": list(rows.values()),
                "periods": {key: sorted(group) for key, group in periods.items()},
                "query_hits": {q: sorted(group & ids) for q, group in hits.items()}}
    return snapshot, mutable


def collect(api, master, plan, account, trash_window, inbox_windows, *, analyze=None, read_sets=None):
    plan_hash = d.file_hash(plan)
    digest, rules, start, labels = preflight(api, master, plan, account)
    snapshot, mutable = capture_samples(api, labels, rules, trash_window, inbox_windows,
                                        read_sets=read_sets)
    snapshot["master_sha256"] = digest
    result = analyze(snapshot, rules) if analyze else (snapshot, rules)
    verify(api, labels, rules)
    # Relative dates can drift during proposal searches without a history event.
    # Compare the full sets, including matches outside the snapshot.
    if mutable:
        d.demand(indexed(api, list(mutable), read_sets) == mutable,
                 "取得中にDelete条件の検索結果が変わりました")
    d.demand(api.labels() == labels and api.history_start() == start
             and d.file_hash(master) == digest and d.file_hash(plan) == plan_hash,
             "取得中にラベル定義・履歴・Master・配備記録が変わりました")
    return result


def counts(snapshot, rules, protected):
    report, _ = audit.audit(snapshot, rules, protected, [])
    groups = report["periods"]

    def findings(group):
        return {key: len(value) if isinstance(value, list) else value
                for key, value in group.items() if protected or key != "delete_protected_type"}

    trash = groups["trash_sample"]
    matches = groups["delete_matches"]
    labelled = snapshot["periods"]["delete_label"]
    label_ids = set(labelled)
    users = {row["id"]: set(row["user"]) for row in snapshot["messages"] if row["id"] in label_ids}
    conflicts = findings(audit.findings(label_ids, users, label_ids, protected))
    return {
        "delete_conflicts": {k: v for k, v in conflicts.items() if k.startswith("delete_")},
        "normal": findings(groups["normal_sample"]["normal"]),
        "inbox": findings(groups["inbox_sample"]["inbox"]),
        "sample_overlap": len(set(snapshot["periods"]["normal_sample"])
                              & set(snapshot["periods"]["inbox_sample"])),
        "inbox_periods": [findings(value["inbox"]) for name, value in groups.items()
                          if name.startswith("inbox_period_")],
        "trash": findings(trash["trash"]),
        "trash_missing_delete": len(trash["delete_missing_trash"]),
        "uncovered_trash": len(trash["uncovered_trash"]),
        "delete_label": len(label_ids),
        "delete_non_trash": len(groups["delete_label"]["delete_non_trash"]),
        "delete_matches": len(snapshot["periods"]["delete_matches"]),
        "delete_missing_non_trash": len(matches["delete_missing_non_trash"]),
        "delete_missing_trash": len(matches["delete_missing_trash"]),
    }


def window(start, end):
    d.demand(0 < start < end, "期間が不正です")
    return f"after:{start} before:{end}"


def main(argv=None):
    parser = argparse.ArgumentParser(description="実Gmailの読取専用監査（件数のみ）")
    for name in ("master", "plan", "token"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--trash-window", nargs=2, type=int, required=True, metavar=("AFTER", "BEFORE"))
    parser.add_argument("--inbox-window", nargs=2, type=int, required=True, action="append",
                        metavar=("AFTER", "BEFORE"))
    parser.add_argument("--protected-type", action="append", default=[])
    args = parser.parse_args(argv)
    # SDK diagnostics and exception text can contain identifiers or search terms.
    previous = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with open(os.devnull, "w") as sink, redirect_stderr(sink), redirect_stdout(sink):
            account = os.environ["GMAIL_EXPECTED_EMAIL"]
            protected = audit.strings(args.protected_type)
            trash = window(*args.trash_window)
            periods = [window(*pair) for pair in args.inbox_window]
            snapshot, rules = collect(reader(args.token), args.master, args.plan, account, trash, periods)
            result = counts(snapshot, rules, protected)
    except Exception:
        print("監査を停止しました。入力・認証・現行フィルタ・取得中の変更を確認してください。", file=sys.stderr)
        return 1
    finally:
        logging.disable(previous)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
