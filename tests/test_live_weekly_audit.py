"""Synthetic Gmail index and filter catalog. Never use credentials here."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import live_weekly_audit as live
from test_deployer import write_xml

d = live.d
ACCOUNT = "sample@example.invalid"


class LiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.master = Path(tmp.name) / "master.xml"
        self.plan = Path(tmp.name) / "plan.json"
        write_xml(self.master, [{"hasTheWord": "promo", "doesNotHaveTheWord": "keep",
                                 "label": "Action/Delete"}])
        d.save_json(self.plan, {"account": ACCOUNT, "target_sha256": d.file_hash(self.master)})
        self.api = Mock()
        self.live = {"filter": [{"criteria": {"query": "(promo)", "negatedQuery": "keep"},
                                 "action": {"addLabelIds": ["delete"]}}]}
        self.profile = {"historyId": "42", "emailAddress": ACCOUNT}
        self.api.read.side_effect = lambda kind, request: self.profile if kind == "getProfile" else self.live
        self.api.history_start.return_value = "42"
        self.api.labels.return_value = {
            **{name: {"type": "system", "name": name} for name in live.messages.EXCLUDED | {"INBOX"}},
            "delete": {"name": "Action/Delete", "type": "user"},
            "review": {"name": "Action/NeedsReview", "type": "user"},
            "type": {"name": "Type/Finance/Child", "type": "user"},
        }
        self.normal = [f"private-{i}" for i in range(1001)]
        self.inbox = [self.normal[999]] + [f"other-{i}" for i in range(3000)]
        self.hits = {
            (None, "INBOX"): self.inbox, (None, "TRASH"): ["trash", "covered", "old"],
            (None, "delete"): [self.normal[0], "label-only"],
            (None, "review"): [self.normal[0], "label-only"], (None, "type"): [self.normal[0], "label-only"],
            ("(promo)", None): ["covered", "old", "outside", "excluded"],
            ("keep", None): ["excluded"],
            ("after:1 before:2", "TRASH"): ["trash", "covered"],
            ("after:2 before:3", "INBOX"): [self.inbox[0], self.inbox[-1]],
        }

        def ids(query=None, *, label_id=None):
            if query and query.startswith("-in:"):
                return iter(self.normal)
            return iter(self.hits.get((query, label_id), []))

        self.api.ids.side_effect = ids
        self.args = ["--master", str(self.master), "--plan", str(self.plan), "--token", "unused",
                     "--trash-window", "1", "2", "--inbox-window", "2", "3"]

    def collect(self):
        return live.collect(self.api, self.master, self.plan, ACCOUNT,
                            "after:1 before:2", ["after:2 before:3"])

    def test_caps_before_union_period_intersection_and_mailbox_delete_sets(self):
        snapshot, rules = self.collect()
        result = live.counts(snapshot, rules, {"Finance"})
        self.assertEqual(result["sample_overlap"], 1)
        self.assertEqual(result["normal"], {"count": 1000, "type_gaps": 999, "unlabeled": 999,
                                            "delete_needs_review": 1, "delete_protected_type": 1})
        self.assertEqual(result["inbox"]["count"], 3000)
        self.assertEqual(result["inbox_periods"][0]["count"], 1)
        self.assertEqual(result["trash"]["count"], 2)
        self.assertEqual(result["trash_missing_delete"], 1)
        self.assertEqual(result["uncovered_trash"], 1)
        self.assertEqual(result["delete_conflicts"], {"delete_needs_review": 2, "delete_protected_type": 2})
        self.assertEqual(result["delete_non_trash"], 2)
        self.assertEqual(result["delete_missing_non_trash"], 1)
        self.assertEqual(result["delete_missing_trash"], 2)
        self.assertEqual(result["delete_matches"], 3)
        self.assertNotIn("excluded", {m["id"] for m in snapshot["messages"]})
        self.api.snapshots.assert_not_called()

    def test_search_drift_outside_original_sample_even_with_stable_history(self):
        search = self.api.ids.side_effect
        responses = iter([["outside"], ["outside", "new-hit"]])

        def drift(query=None, *, label_id=None):
            if query == "(promo)":
                return iter(next(responses))
            return search(query, label_id=label_id)

        self.api.ids.side_effect = drift
        code, out, err = self.run_cli()
        self.assertEqual((code, out, err.strip()), (1, "", "監査停止 DELETE_RESULTS_CHANGED"))
        self.api.history_start.assert_not_called()

    def test_negative_only_rule_uses_all_mail(self):
        self.hits[None, None] = ["archive", "excluded"]
        rule = d.canonical_template(d.build_template({"doesNotHaveTheWord": "keep", "label": "Action/Delete"}))
        result, _ = live.capture_samples(self.api, self.api.labels(), [rule], "after:1 before:2", [])
        self.assertEqual(result["periods"]["delete_matches"], ["archive"])

    def test_relative_hits_rechecked_after_analysis_including_outside_sample(self):
        write_xml(self.master, [{"hasTheWord": "older_than:7d", "label": "Action/Delete"}])
        d.save_json(self.plan, {"account": ACCOUNT, "target_sha256": d.file_hash(self.master)})
        query = "(older_than:7d)"
        self.live["filter"][0]["criteria"] = {"query": query}

        def collect(changed):
            self.hits[query, None] = []

            def analyze(snapshot, rules):
                self.assertEqual(snapshot["periods"]["delete_matches"], [])
                self.hits[query, None] = changed
                return "aggregate and proposals"

            return live.collect(self.api, self.master, self.plan, ACCOUNT,
                                "after:1 before:2", [], analyze=analyze)

        self.assertEqual(collect([]), "aggregate and proposals")
        for changed in (["trash", "covered"], ["outside-sample"]):
            with self.subTest(changed=changed), self.assertRaisesRegex(d.DeploymentError, "検索結果"):
                collect(changed)

    def test_filter_drift_or_wrong_profile_precedes_search(self):
        with self.assertRaises(d.DeploymentError):
            self.profile["emailAddress"] = "wrong@example.invalid"
            self.collect()
        self.profile["emailAddress"] = ACCOUNT
        self.live["filter"] *= 2
        with self.assertRaises(d.DeploymentError):
            self.collect()
        self.api.ids.assert_not_called()

    def test_deployment_digest_mismatch(self):
        self.master.write_bytes(self.master.read_bytes() + b" ")
        with self.assertRaises(d.DeploymentError):
            self.collect()
        self.api.read.assert_not_called()

    def test_discard_changed_history_labels_rules_or_files(self):
        labels = self.api.labels.return_value
        for change, expected in (("history", "HISTORY_CHANGED"), ("labels", "LABELS_CHANGED"),
                                 ("filter", "FILTERS_CHANGED"), ("plan", "PLAN_CHANGED"),
                                 ("master", "MASTER_CHANGED")):
            with self.subTest(change=change):
                def alter(*args, **kwargs):
                    if change == "history":
                        self.api.history_start.return_value = "43"
                    if change == "labels":
                        self.api.labels.return_value = {}
                    if change == "filter":
                        self.live["filter"].clear()
                    if change in ("master", "plan"):
                        with getattr(self, change).open("ab") as f:
                            f.write(b" ")
                    return {}, {}

                with patch.object(live, "capture_samples", side_effect=alter), \
                        patch.object(self, "live", deepcopy(self.live)):
                    code, out, err = self.run_cli()
                    self.assertEqual((code, out, err.strip()), (1, "", "監査停止 " + expected))
                self.api.labels.return_value = labels
                self.api.history_start.return_value = "42"

    def run_cli(self):
        out, err = StringIO(), StringIO()
        with patch.dict("os.environ", GMAIL_EXPECTED_EMAIL=ACCOUNT), \
                patch.object(live, "reader", return_value=self.api), redirect_stdout(out), redirect_stderr(err):
            code = live.main(self.args)
        return code, out.getvalue(), err.getvalue()

    def test_arrival_and_other_history_changes_are_indistinguishable(self):
        # The existing profile read supplies only a cursor, never the event type.
        for arrival in (False, True):
            with self.subTest(arrival=arrival):
                def advance():
                    if arrival:
                        self.normal.insert(0, "synthetic-new-message")
                    return "43"

                self.api.history_start.side_effect = advance
                code, out, err = self.run_cli()
                self.assertEqual((code, out, err.strip()), (1, "", "監査停止 HISTORY_CHANGED"))
                self.api.changes.assert_not_called()
                self.api.history_start.assert_called_once_with()
                self.api.history_start.reset_mock()

    def test_failed_check_is_not_a_change_and_never_echoes_exception(self):
        self.api.history_start.side_effect = d.DeploymentError("secret HISTORY_CHANGED")
        code, out, err = self.run_cli()
        self.assertEqual((code, out, err.strip()), (1, "", "監査停止 HISTORY_CHECK_FAILED"))

    def test_unknown_label_in_final_filter_is_not_logged(self):
        changed = deepcopy(self.live)
        changed["filter"][0]["action"]["addLabelIds"] = ["private-label"]
        self.api.read.side_effect = [self.profile, self.live, changed]
        code, out, err = self.run_cli()
        self.assertEqual((code, out, err.strip()), (1, "", "監査停止 FILTERS_CHECK_FAILED"))
        self.api.history_start.assert_not_called()

    def test_label_drift_stops_before_history_read(self):
        self.api.labels.side_effect = [self.api.labels.return_value, {}]
        code, out, err = self.run_cli()
        self.assertEqual((code, out, err.strip()), (1, "", "監査停止 LABELS_CHANGED"))
        self.api.history_start.assert_not_called()

    def test_sample_label_mismatch_stops_before_output(self):
        self.hits[None, "SPAM"] = [self.normal[0]]
        with self.assertRaisesRegex(d.DeploymentError, "標本"):
            self.collect()

    def test_invalid_period_precedes_reads(self):
        self.args[-2:] = ["3", "3"]
        code, out, _ = self.run_cli()
        self.assertEqual((code, out), (1, ""))
        self.api.read.assert_not_called()

    def test_cli_only_prints_counts(self):
        code, out, err = self.run_cli()
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn("private", out)
        self.assertNotIn("promo", out)
        self.assertNotIn("delete_protected_type", json.loads(out)["normal"])

    def test_cli_suppresses_sensitive_diagnostics_and_partial_results(self):
        def fail(*args, **kwargs):
            logging.warning("sensitive")
            print("sensitive")
            raise ValueError("sensitive")
        self.api.ids.side_effect = fail
        code, out, err = self.run_cli()
        self.assertEqual((code, out), (1, ""))
        self.assertNotIn("sensitive", err)

    def test_label_and_query_on_every_page(self):
        client = Mock()
        request = client.users.return_value.messages.return_value.list
        request.return_value.execute.side_effect = [{"messages": [{"id": "one"}], "nextPageToken": "next"},
                                                    {"messages": [{"id": "two"}]}]
        self.assertEqual(list(live.messages.Gmail(client).ids("period", label_id="TRASH")), ["one", "two"])
        for call in request.call_args_list:
            self.assertEqual(call.kwargs["labelIds"], ["TRASH"])
            self.assertEqual(call.kwargs["q"], "period")
            self.assertTrue(call.kwargs["includeSpamTrash"])
            self.assertEqual(call.kwargs["fields"], "messages(id,threadId),nextPageToken")


class HostAuditTests(unittest.TestCase):
    def test_host_replacement_and_docker_failure_suppress_results(self):
        import os
        import subprocess

        script = Path(__file__).resolve().parents[1] / "scripts" / "run_weekly_audit.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "local").mkdir()
            plan = root / "local/run_plan.json"
            master = root / "master.xml"
            invoke = """
docker() {
echo '{"count":1}'
case "$MODE" in
  plan) echo changed > new && mv new local/run_plan.json ;;
  master) echo changed > new && mv new "$MASTER" ;;
  fail) exit 1 ;;
esac
}
source "$1"
"""
            for mode in ("ok", "plan", "master", "fail"):
                with self.subTest(mode=mode):
                    plan.write_text("original")
                    master.write_text("original")
                    result = subprocess.run(["bash", "-c", invoke, "audit", str(script)], cwd=root, capture_output=True, text=True,
                                            env={**os.environ, "MODE": mode, "MASTER": str(master)})
                    self.assertEqual(result.returncode == 0, mode == "ok", result.stderr)
                    self.assertEqual(result.stdout.strip(), '{"count":1}' if mode == "ok" else "")
