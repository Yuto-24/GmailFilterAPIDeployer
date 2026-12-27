"""Generate label-only proposals from local domain/term dictionaries and Gmail ID sets."""
from __future__ import annotations

from dataclasses import dataclass
import re

import gmail_filter_deployer as d
from scripts import weekly_audit as audit


@dataclass(frozen=True)
class Proposal:
    domain_number: int
    pattern_number: int
    delete: bool
    sample: int
    total: int


def dictionaries(config):
    domains = config["domains"]
    patterns = config["patterns"]
    minimum = config["min_occurrences"]
    d.demand(type(minimum) is int and minimum >= 2, "繰り返し件数が不正です")
    d.demand(audit.strings(domains) and all(
        re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}", domain) for domain in domains),
        "ドメイン一覧が不正です")
    d.demand(isinstance(patterns, list) and patterns, "件名辞書が必要です")
    for item in patterns:
        d.demand(set(item) == {"terms", "label"} and audit.strings(item["terms"])
                 and all(re.fullmatch(r"[\w-]+", word) for word in item["terms"])
                 and (item["label"] == audit.DELETE or re.fullmatch(r"Type/[\w-]+", item["label"])),
                 "件名辞書が不正です")
    return domains, patterns, minimum


def generate(api, snapshot, rules, config):
    """Cross domain and term lists. Validate the Gmail result outside the sample too."""
    domains, patterns, minimum = dictionaries(config)
    groups = snapshot["periods"]
    labelled = set(groups["delete_label"])
    matches = set(groups["delete_matches"])
    trash = set(groups["trash_sample"]) - labelled - matches
    gaps = set(groups["normal_sample"]) - labelled - matches
    for row in snapshot["messages"]:
        if any(name.startswith("Type/") for name in row["user"]):
            gaps.discard(row["id"])

    # Only intersect with the cohort after obtaining all hits. No message GETs.
    def search(query, label=None):
        return audit.strings(list(api.ids(query, label_id=label)))

    terms = {}
    for word in sorted({w for item in patterns for w in item["terms"]}):
        terms[word] = search("subject:" + word)
    prospects = []
    for index, item in enumerate(patterns, 1):
        delete = item["label"] == audit.DELETE
        hits = set.intersection(*(terms[word] for word in item["terms"]))
        if len(hits & (trash if delete else gaps)) >= minimum:
            prospects.append((index, item, delete, hits))
    if not prospects:
        return []
    blocked = labelled | matches | search(None, "STARRED")
    for lid, row in api.labels().items():
        if row["type"] == "user" and row["name"] == "Action/NeedsReview":
            blocked.update(search(None, lid))
    all_trash = search(None, "TRASH")
    existing = {d.json_hash(rule["criteria"]) for rule in rules}
    proposed = []
    for number, domain in enumerate(domains, 1):
        sender = "@" + domain
        sender_hits = search("from:" + sender)
        for index, item, delete, subject_hits in prospects:
            ids = sender_hits & subject_hits
            target = trash if delete else gaps
            sample = ids & target
            if len(sample) < minimum or ids & blocked or not ids <= (all_trash if delete else gaps):
                continue
            props = {"from": sender, "label": item["label"]}
            words = item["terms"]
            subjects = " ".join("subject:" + word for word in words)
            if len(words) == 1:
                props["subject"] = words[0]
            else:
                props["hasTheWord"] = subjects
            rule = d.canonical_template(d.build_template(props))
            d.validate_delete_label_only([rule])
            if d.json_hash(rule["criteria"]) in existing:
                continue
            if search(f"from:{sender} {subjects}") != ids:
                continue
            proposed.append((Proposal(number, index, delete, len(sample), len(ids)), ids))
    # Do not select a winner between overlapping user classifications.
    return [proposal for proposal, ids in proposed
            if all(not ids & other for p, other in proposed if p is not proposal)]
