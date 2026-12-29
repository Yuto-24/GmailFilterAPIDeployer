"""Offline weekly Gmail filter audit. No authentication, scheduling or deployment."""
from __future__ import annotations

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import gmail_filter_deployer as d
import gmail_message_reclassifier as messages

DELETE = "Action/Delete"


def strings(values):
    d.demand(isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values)
             and len(set(values)) == len(values), "文字列リストの欠落・空欄・重複があります")
    return set(values)


def query_names(rules):
    for rule in rules:
        spec = messages.search_spec(rule)
        for group in spec["all"]:
            yield from group
        if spec["exclude"]:
            yield spec["exclude"]


def capture(api, master, scope, period_queries, extra_queries=()):
    """Read minimal metadata from an injected reader. No client or tokens in the CLI."""
    d.demand(isinstance(scope, str) and scope.strip(), "監査範囲が必要です")
    digest = d.file_hash(master)
    deletes = [rule for rule in d.compile_xml(master) if d.is_delete(rule)]
    period_queries = set(period_queries)
    queries = set(query_names(deletes)) | set(extra_queries)
    start = api.history_start()
    labels = api.labels()
    ids = strings(list(api.ids(scope)))
    rows = []
    for mid, raw in api.snapshots(sorted(ids)):
        record = messages.Gmail.metadata(mid, raw, labels)
        names = [labels[lid] for lid in record["labelIds"]]
        rows.append({"id": mid,
                     "system": sorted(lid for lid in record["labelIds"] if labels[lid]["type"] == "system"),
                     "user": sorted(row["name"] for row in names if row["type"] == "user")})
    d.demand(strings([row["id"] for row in rows]) == ids, "監査対象の取得が不完全です")
    hits = {q: sorted(ids & strings(list(api.ids(q)))) for q in sorted(queries | period_queries)}
    d.demand(api.labels() == labels and api.history_start() == start and d.file_hash(master) == digest,
             "取得中にラベル定義・履歴・Masterが変わりました")
    return {"master_sha256": digest, "messages": rows, "scope": scope,
            "periods": {q: hits[q] for q in sorted(period_queries)},
            "query_hits": {q: hits[q] for q in sorted(queries)}}


def match(rule, ids, hits):
    """Use the same intersection of OR groups and negation as message planning."""
    spec = messages.search_spec(rule)
    required = {q for group in spec["all"] for q in group}
    if spec["exclude"]:
        required.add(spec["exclude"])
    d.demand(required <= hits.keys(), "必要な検索結果がありません")
    result = set(ids)
    for group in spec["all"]:
        result.intersection_update(set().union(*(hits[q] for q in group)))
    if spec["exclude"]:
        result.difference_update(hits[spec["exclude"]])
    return result


def findings(group, user, delete, protected):
    gaps, conflicts, held = [], [], []
    for mid in sorted(group):
        labels = user[mid]
        types = {name.split("/")[1] for name in labels if name.startswith("Type/")}
        if not types:
            gaps.append(mid)
        if mid in delete:
            if "Action/NeedsReview" in labels:
                conflicts.append(mid)
            if types & protected:
                held.append(mid)
    return {"count": len(group), "type_gaps": gaps, "delete_needs_review": conflicts,
            "delete_protected_type": held, "unlabeled": sorted(mid for mid in group if not user[mid])}


def audit(snapshot, rules, protected, proposals):
    rows = snapshot["messages"]
    d.demand(isinstance(rows, list), "messagesが不正です")
    ids = strings([row["id"] for row in rows])
    user = {row["id"]: strings(row["user"]) for row in rows}
    system = {row["id"]: strings(row["system"]) for row in rows}

    def subsets(groups):
        d.demand(isinstance(groups, dict), "検索結果が不正です")
        result = {}
        for name, values in groups.items():
            members = strings(values)
            d.demand(name.strip() and members <= ids, "検索名が空、または監査範囲外のIDです")
            result[name] = members
        return result

    hits = subsets(snapshot["query_hits"])
    periods = subsets(snapshot["periods"])
    normal = {mid for mid in ids if not system[mid] & messages.EXCLUDED}
    inbox = {mid for mid in ids if "INBOX" in system[mid]}
    unlabeled = {mid for mid in normal if not user[mid]}
    trash = {mid for mid in ids if "TRASH" in system[mid]}
    delete = {mid for mid in ids if DELETE in user[mid]}
    by_rule = {d.json_hash(rule): sorted(match(rule, ids, hits)) for rule in rules if d.is_delete(rule)}
    matched = {mid for members in by_rule.values() for mid in members}
    missing = matched - delete

    def summarize(scope):
        groups = {"normal": normal, "inbox": inbox, "unlabeled": unlabeled, "trash": trash}
        return {**{name: findings(group & scope, user, delete, protected) for name, group in groups.items()},
                "normal_inbox_overlap": len(normal & inbox & scope),
                "delete_non_trash": sorted((delete - trash) & scope),
                "delete_missing_trash": sorted(missing & trash & scope),
                "delete_missing_non_trash": sorted((missing - trash) & scope),
                "uncovered_trash": sorted((trash - delete - matched) & scope)}

    report = {"master_sha256": snapshot["master_sha256"], "messages": len(ids),
              "protected_types": sorted(protected), "all": summarize(ids),
              "periods": {k: summarize(v) for k, v in periods.items()}, "delete_matches": by_rule}
    if "scope" in snapshot:
        report["scope"] = snapshot["scope"]
    gaps = set(report["all"]["normal"]["type_gaps"])
    additions, evidence = check_proposals(proposals, ids, hits, gaps, delete, protected)
    if additions:
        report["candidate_evidence"] = evidence
    return report, additions


def check_proposals(proposals, ids, hits, gaps, delete, protected):
    records = {}
    additions = []
    d.demand(isinstance(proposals, list), "候補一覧が不正です")
    for proposal in proposals:
        props = proposal["properties"]
        evidence = strings(proposal["evidence_ids"])
        d.demand(isinstance(props, dict) and all(isinstance(v, str) and v.strip() for v in props.values())
                 and set(props) <= {"from", "to", "subject", "hasTheWord", "doesNotHaveTheWord", "label"}
                 and props.get("label", "").startswith("Type/") and props["label"][5:].strip(),
                 "候補は条件とTypeラベルだけを指定してください")
        rule = d.canonical_template(d.build_template(props))
        d.demand(evidence and evidence == match(rule, ids, hits) and evidence <= gaps,
                 "Type候補の根拠と対象集合が一致しません")
        key = d.json_hash(rule)
        d.demand(key not in records, "候補が重複しています")
        records[key] = {"label": props["label"], "ids": sorted(evidence),
                        "delete_protected_type": sorted(evidence & delete)
                        if props["label"].split("/")[1] in protected else []}
        additions.append(dict(sorted(props.items())))
    return sorted(additions, key=d.json_hash), records


def write_candidate(master, candidate, rules, additions):
    tree = ET.parse(master)
    for props in additions:
        entry = ET.SubElement(tree.getroot(), f"{{{d.ATOM}}}entry")
        for key, value in props.items():
            ET.SubElement(entry, f"{{{d.APPS}}}property", name=key, value=value)
    tree.write(candidate, encoding="utf-8", xml_declaration=True)
    added, removed = d.delta(rules, d.compile_xml(candidate))
    expected = [d.canonical_template(d.build_template(p)) for p in additions]
    d.demand(not removed and d.counter(added) == d.counter(expected)
             and not any(d.is_delete(r) or d.is_trash(r) for r in added),
             "候補に意図しない意味差があります")
    output = StringIO()
    with redirect_stdout(output):
        d.cmd_validate(SimpleNamespace(target=candidate, base=master, local_dir=None, out=None))
    validation = json.loads(output.getvalue())
    return {k: v for k, v in validation.items() if k not in {"target", "base"}}


def load(path):
    def unique(items):
        result = dict(items)
        d.demand(len(result) == len(items), "JSONキーが重複しています")
        return result
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def path_locations(path):
    # Keep the remaining suffix at each hop, including links to directories.
    path = path.absolute()
    yield path
    current = Path(path.anchor)
    pending = list(reversed(path.parts[1:]))
    links = 0
    while pending:
        part = pending.pop()
        if part == "..":
            current = current.parent
            yield current.joinpath(*reversed(pending))
            continue
        entry = current / part
        if entry.is_symlink():
            links += 1
            # Bound traversal even if a link changes after reading the Master.
            d.demand(links <= 40, "パスのリンクが多すぎます")
            target = current / entry.readlink()
            yield target.joinpath(*reversed(pending))
            current = Path(target.anchor)
            pending.extend(reversed(target.parts[1:]))
        else:
            current = entry
    yield path.resolve()


def check_output(master, output):
    """Protect the deployer's local tree and both Master locations used by select_master."""
    local_dirs = {ROOT / "local"}
    previous = None
    for path in path_locations(master):
        # A link below local can leave it before the Master is reached.
        # An outer local containing the checkout is not its deployment tree.
        if previous is not None:
            for ancestor in previous.parents:
                if ancestor.name != "local" or ROOT.is_relative_to(ancestor):
                    continue
                if not path.is_relative_to(ancestor):
                    local_dirs.add(ancestor)
        previous = path
        parent = path.parent
        if parent.name == "masters":
            parent = parent.parent
        if parent.name == "local":
            local_dirs.add(parent)
    roots = local_dirs | {path.resolve() for local in local_dirs for path in (local, local / "masters")}

    def inside_local(path):
        return any(path.is_relative_to(root) for root in roots)

    # An alias can enter local before a later link takes the output back outside.
    d.demand(not output.is_symlink() and not any(inside_local(p) for p in path_locations(output)),
             "監査出力はlocalの外に置いてください")
    d.demand(not output.exists(), "出力先は新規ディレクトリを指定してください")


def run(master, snapshot_path, output, protected, proposal_path=None):
    snapshot = load(snapshot_path)
    d.demand(isinstance(snapshot, dict), "スナップショットが不正です")
    digest = d.file_hash(master)
    d.demand(snapshot["master_sha256"] == digest, "スナップショットとMasterが一致しません")
    rules = d.compile_xml(master)
    proposals = load(proposal_path) if proposal_path else []
    report, additions = audit(snapshot, rules, protected, proposals)
    check_output(master, output)
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        candidate = Path(tmp) / "candidate.xml"
        if additions:
            report["validation"] = write_candidate(master, candidate, rules, additions)
        d.demand(d.file_hash(master) == digest, "検証中にMasterが変わりました")
        d.save_json(Path(tmp) / "report.json", report)
        output.mkdir(mode=0o700)
        (Path(tmp) / "report.json").rename(output / "report.json")
        if additions:
            candidate.chmod(0o600)
            candidate.rename(output / candidate.name)
    return report


class AuditParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse includes unrecognized arguments verbatim, even private paths.
        super().error("引数を確認してください。")


def main(argv=None):
    parser = AuditParser(prog="weekly_audit.py", description="週次監査（オフライン専用）")
    parser.add_argument("--master", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path, help="local外の新規ディレクトリ")
    parser.add_argument("--protected-type", action="append", default=[], help="Type直下の名前（複数指定可）")
    parser.add_argument("--proposals", type=Path, help="根拠付きType追加候補のJSON")
    args = parser.parse_args(argv)
    try:
        report = run(args.master, args.snapshot, args.output, strings(args.protected_type), args.proposals)
    except Exception:
        # Compiler errors can include raw search conditions and file paths.
        print("監査を停止しました。入力と出力先を確認してください。", file=sys.stderr)
        return 1
    print(f"監査完了 {report['messages']}件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
