"""Offline audit fixtures and read-only SDK boundary. Never use a real account."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import gmail_filter_deployer as d
import gmail_message_reclassifier as messages
from scripts import weekly_audit as audit
from test_messages import Client


FIXTURES = Path(__file__).parent / "fixtures" / "weekly_audit"


class WeeklyAuditTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.local = self.root / "local"
        self.master = self.local / "masters" / "mailFilters_v1.0.0_master.xml"
        self.master.parent.mkdir(parents=True)
        self.master.write_bytes((FIXTURES / "master.xml").read_bytes())
        self.snapshot = audit.load(FIXTURES / "snapshot.json")
        self.proposals = audit.load(FIXTURES / "proposals.json")
        self.rules = d.compile_xml(self.master)
        self.out = self.root / "audit"

    def report(self):
        return audit.audit(self.snapshot, self.rules, {"Finance"}, [])[0]

    def generate(self):
        d.save_json(self.root / "input.json", self.snapshot)
        d.save_json(self.root / "proposals.json", self.proposals)
        return audit.run(self.master, self.root / "input.json", self.out,
                         {"Finance"}, self.root / "proposals.json")

    def test_independent_sets_include_archive_and_count_overlap_once(self):
        result = self.report()["all"]
        self.assertEqual(result["normal"]["count"], 4)
        self.assertEqual(result["inbox"]["count"], 4)
        self.assertEqual(result["normal_inbox_overlap"], 3)
        self.assertEqual(result["normal"]["type_gaps"], ["a", "c", "h"])
        self.assertEqual(result["unlabeled"]["type_gaps"], ["c", "h"])
        self.assertEqual(result["inbox"]["unlabeled"], ["f", "h"])

    def test_review_and_nested_protected_types_are_independent(self):
        result = self.report()["all"]["normal"]
        self.assertEqual(result["delete_needs_review"], ["b"])
        self.assertEqual(result["delete_protected_type"], ["b"])
        report, _ = audit.audit(self.snapshot, self.rules, set(), [])
        self.assertEqual(report["all"]["normal"]["delete_protected_type"], [])
        self.assertEqual(report["all"]["normal"]["delete_needs_review"], ["b"])

    def test_frozen_periods_are_intersected_independently(self):
        periods = self.report()["periods"]
        self.assertEqual(periods["week"]["normal"]["type_gaps"], ["c"])
        self.assertEqual(periods["month"]["normal"]["type_gaps"], ["a", "c"])
        self.assertEqual(periods["week"]["trash"]["count"], 2)

    def test_independent_sample_limits_survive_union_and_offline_replay(self):
        # Inbox includes older mail outside the first page set for normal mail.
        normal = [f"test-{i}" for i in range(1000)]
        inbox = [f"test-{i}" for i in range(800, 3800)]
        inbox_set = set(inbox)
        self.snapshot["messages"] = [
            {"id": mid, "system": ["INBOX"] if mid in inbox_set else [], "user": []}
            for mid in sorted(set(normal) | inbox_set)
        ]
        self.snapshot["periods"] = {"normal_sample": normal, "inbox_sample": inbox}
        self.snapshot["query_hits"] = {q: [] for q in self.snapshot["query_hits"]}
        path = self.root / "snapshot.json"
        d.save_json(path, self.snapshot)
        report = audit.run(self.master, path, self.out, set())
        self.assertEqual(report["messages"], 3800)
        self.assertEqual(report["periods"]["normal_sample"]["normal"]["count"], 1000)
        self.assertEqual(report["periods"]["normal_sample"]["normal_inbox_overlap"], 200)
        self.assertEqual(report["periods"]["inbox_sample"]["inbox"]["count"], 3000)
        self.assertEqual(report["all"]["normal"]["count"], 3800)
        self.assertFalse((self.out / "candidate.xml").exists())

    def test_delete_fallback_union_exclusion_and_uncovered_trash(self):
        report = self.report()
        self.assertEqual(list(report["delete_matches"].values()), [["b", "c", "d"]])
        self.assertEqual(report["all"]["delete_non_trash"], ["b"])
        self.assertEqual(report["all"]["delete_missing_non_trash"], ["c"])
        self.assertEqual(report["all"]["delete_missing_trash"], ["d"])
        self.assertEqual(report["all"]["uncovered_trash"], ["e"])

    def test_reject_incomplete_search_or_unknown_ids(self):
        for key, value in (("subject:invoice", None), ("from:sale@example.invalid", ["unknown"])):
            with self.subTest(key=key):
                self.snapshot = audit.load(FIXTURES / "snapshot.json")
                if value is None:
                    del self.snapshot["query_hits"][key]
                else:
                    self.snapshot["query_hits"][key] = value
                with self.assertRaises(d.DeploymentError):
                    self.generate()
                self.assertFalse(self.out.exists())

    def test_no_duplicate_ids_or_silent_key_overwrite(self):
        self.snapshot["messages"].append(self.snapshot["messages"][0])
        with self.assertRaises(d.DeploymentError):
            self.report()
        file = self.root / "duplicate.json"
        file.write_text('{"id":"a","id":"b"}')
        with self.assertRaises(d.DeploymentError):
            audit.load(file)

    def test_snapshot_pins_the_exact_master(self):
        self.master.write_bytes(self.master.read_bytes() + b"\n")
        with self.assertRaisesRegex(d.DeploymentError, "Master"):
            self.generate()
        self.assertFalse(self.out.exists())

    def test_only_evidenced_gaps_can_be_proposed(self):
        for ids, evidence in [([], []), (["a"], ["c"]), (["a", "c"], ["a"]),
                              (["d"], ["d"]), (["b"], ["b"])]:
            with self.subTest(ids=ids, evidence=evidence):
                self.snapshot["query_hits"]["from:news@example.invalid"] = ids
                self.proposals[0]["evidence_ids"] = evidence
                with self.assertRaises(d.DeploymentError):
                    self.generate()
                self.assertFalse(self.out.exists())

    def test_reject_delete_trash_and_side_effects(self):
        for change in ({"label": "Action/Delete"}, {"shouldTrash": "true"},
                       {"shouldMarkAsRead": "true"}, {"shouldStar": "true"}):
            with self.subTest(change=change):
                self.proposals = audit.load(FIXTURES / "proposals.json")
                self.proposals[0]["properties"].update(change)
                with self.assertRaises(d.DeploymentError):
                    self.generate()

    def test_candidate_is_deterministic_and_preserves_every_base_rule(self):
        self.snapshot["query_hits"]["subject:receipt"] = ["c"]
        self.proposals.append({"properties": {"label": "Type/Receipt", "subject": "receipt"},
                               "evidence_ids": ["c"]})
        validation = self.generate()["validation"]
        self.assertEqual([validation[k] for k in ("add", "remove", "delete_add", "delete_remove",
                                                   "trash_add", "trash_remove")], [2, 0, 0, 0, 0, 0])
        candidate = self.out / "candidate.xml"
        self.assertEqual(d.compile_xml(candidate)[:len(self.rules)], self.rules)
        self.assertEqual(d.select_master(self.local), self.master)
        self.assertEqual(candidate.stat().st_mode & 0o777, 0o600)
        self.proposals.reverse()
        self.out = self.root / "second"
        self.generate()
        self.assertEqual((self.out / "candidate.xml").read_bytes(), candidate.read_bytes())

    def test_proposed_protected_type_flags_current_delete_without_changing_it(self):
        self.snapshot["messages"][0]["user"].append("Action/Delete")
        self.proposals[0]["properties"]["label"] = "Type/Finance"
        report = self.generate()
        self.assertEqual(next(iter(report["candidate_evidence"].values()))["delete_protected_type"], ["a"])
        self.assertEqual(report["validation"]["delete_remove"], 0)

    def test_existing_rule_duplicate_fails_validation_before_publication(self):
        self.proposals[0]["properties"]["label"] = "Type/News"
        self.generate()
        self.master.write_bytes((self.out / "candidate.xml").read_bytes())
        self.snapshot["master_sha256"] = d.file_hash(self.master)
        self.out = self.root / "retry"
        with self.assertRaisesRegex(d.DeploymentError, "重複"):
            self.generate()
        self.assertFalse(self.out.exists())

    def test_invalid_candidate_is_never_published(self):
        self.proposals *= 2
        with self.assertRaisesRegex(d.DeploymentError, "重複"):
            self.generate()
        self.assertFalse(self.out.exists())

    def test_unrelated_local_ancestor_allows_weekly_audit_output(self):
        checkout = self.root / "work" / "local" / "checkout"
        checkout.mkdir(parents=True)
        self.master = checkout / "master.xml"
        self.master.symlink_to(FIXTURES / "master.xml")
        self.out = checkout / "weekly-audit" / "result"
        with patch.object(audit, "ROOT", checkout):
            self.generate()
        self.assertEqual(audit.load(self.out / "report.json")["messages"], 8)
        self.assertTrue((self.out / "candidate.xml").is_file())

    def test_master_alias_through_local_subdirectory_protects_local(self):
        external = self.root / "external"
        self.master.parent.rename(external)
        (self.local / "l").symlink_to(external)
        alias = self.root / "master.xml"
        alias.symlink_to(Path("local/l") / self.master.name)
        self.master = alias
        self.out = self.local / "new"
        with self.assertRaisesRegex(d.DeploymentError, "監査出力はlocalの外"):
            self.generate()
        self.assertFalse(self.out.exists())

    def test_output_alias_cannot_cross_local_on_the_way_to_a_safe_directory(self):
        checkout = self.root / "workspace" / "local" / "checkout"
        checkout.mkdir(parents=True)
        outbound = self.master.parent / "outbound"
        outbound.symlink_to(checkout)
        alias = self.root / "alias"
        alias.symlink_to(outbound)
        self.out = alias / "new"
        with self.assertRaisesRegex(d.DeploymentError, "監査出力はlocalの外"):
            self.generate()
        self.assertFalse((checkout / "new").exists())
        self.out = checkout / "new"
        self.generate()
        self.assertTrue((self.out / "report.json").is_file())

    def test_repo_local_is_protected_with_a_fixture_master(self):
        repo = self.root / "checkout"
        repo.mkdir()
        state = self.root / "state"
        state.mkdir()
        (repo / "local").symlink_to(state)
        masters = self.root / "external-masters"
        masters.mkdir()
        (state / "masters").symlink_to(masters)
        self.master = FIXTURES / "master.xml"
        with patch.object(audit, "ROOT", repo):
            for parent in (repo / "local", state, state / "masters", masters):
                with self.subTest(parent=parent):
                    self.out = parent / "new"
                    with self.assertRaises(d.DeploymentError):
                        self.generate()
                    self.assertFalse(self.out.exists())

    def test_intermediate_local_before_redirected_masters_is_protected(self):
        masters = self.master.parent
        masters.rename(self.root / "external-masters")
        masters.symlink_to("../external-masters")
        alias = self.root / "master.xml"
        alias.symlink_to(self.master.relative_to(self.root))
        chain = self.root / "chain.xml"
        chain.symlink_to(alias)
        directory = self.root / "directory"
        directory.symlink_to("local/masters")
        for index, source in enumerate((self.master, alias, chain, directory / self.master.name)):
            with self.subTest(source=source):
                self.master = source
                self.out = self.local / f"new-{index}"
                with self.assertRaisesRegex(d.DeploymentError, "監査出力はlocalの外"):
                    self.generate()
                self.assertFalse(self.out.exists())

    def test_master_link_directly_in_local_keeps_its_parent_protected(self):
        self.master = self.local / "target.xml"
        self.master.symlink_to(FIXTURES / "master.xml")
        self.out = self.local / "new"
        with self.assertRaises(d.DeploymentError):
            self.generate()
        self.assertFalse(self.out.exists())

    def test_local_paths_aliases_and_existing_outputs_are_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.master.parent)
        outbound = self.master.parent / "outbound"
        outbound.symlink_to(self.root)
        master_alias = self.root / "master.xml"
        master_alias.symlink_to(self.master)
        self.master = master_alias
        for parent in (self.local, self.local / "masters", alias, outbound, alias / "outbound"):
            with self.subTest(parent=parent):
                self.out = parent / "new"
                with self.assertRaises(d.DeploymentError):
                    self.generate()
                self.assertFalse(self.out.exists())
        self.out = self.root / "broken"
        self.out.symlink_to(self.root / "missing")
        with self.assertRaises(d.DeploymentError):
            self.generate()
        self.assertTrue(self.out.is_symlink())
        self.out = self.root / "prior"
        self.out.mkdir()
        (self.out / "candidate.xml").write_text("prior")
        with self.assertRaises(d.DeploymentError):
            self.generate()
        self.assertEqual((self.out / "candidate.xml").read_text(), "prior")

    def test_empty_proposals_publish_only_the_report(self):
        self.proposals = []
        report = self.generate()
        self.assertEqual(report, audit.load(self.out / "report.json"))
        self.assertNotIn("validation", report)
        self.assertFalse((self.out / "candidate.xml").exists())

    def test_cli_does_not_log_private_conditions_or_paths(self):
        private = "private@example.invalid"
        proposals = self.root / "proposals.json"
        self.proposals[0]["properties"]["from"] = "{" + private + "}"
        d.save_json(proposals, self.proposals)
        command = [sys.executable, str(audit.__file__), "--master", str(self.master),
                   "--snapshot", str(FIXTURES / "snapshot.json"), "--output", str(self.root / private)]
        failed = subprocess.run(command + ["--proposals", str(proposals)], cwd=self.root,
                                capture_output=True, text=True)
        self.assertEqual(failed.returncode, 1)
        self.assertNotIn(private, failed.stdout + failed.stderr)
        self.assertFalse((self.root / private).exists())
        success = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(success.returncode, 0)
        self.assertNotIn(private, success.stdout + success.stderr)
        self.assertTrue((self.root / private / "report.json").exists())

    def test_cli_argument_error_does_not_echo_private_paths(self):
        private = "private@example.invalid"
        proc = subprocess.run([sys.executable, str(audit.__file__), "--master", str(self.master),
                               "--snapshot", str(FIXTURES / "snapshot.json"), "--output", str(self.out),
                               "--proposlas", str(self.root / private / "input.json")],
                              cwd=self.root, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn(private, proc.stdout + proc.stderr)
        self.assertFalse(self.out.exists())

    def test_offline_entry_point_without_proposals(self):
        proc = subprocess.run([sys.executable, str(audit.__file__), "--master", str(self.master),
                               "--snapshot", str(FIXTURES / "snapshot.json"), "--output", str(self.out)],
                              cwd=self.root, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(audit.load(self.out / "report.json")["messages"], 8)
        self.assertFalse((self.out / "candidate.xml").exists())

    @patch.object(messages.time, "sleep")
    def test_capture_uses_minimal_reads_and_handles_pagination(self, _sleep):
        client = Client(self.rules)
        for mid in ("1", "2", "3", "4"):
            client.add(mid)
        client.hits = {"scope": {"1", "2", "3"}, "period": {"1", "4"},
                       "from:ads@example.invalid": {"2", "4"}}
        snapshot = audit.capture(messages.Gmail(client), self.master, "scope", ["period"])
        report, _ = audit.audit(snapshot, self.rules, set(), [])
        self.assertEqual(report["all"]["delete_missing_non_trash"], ["2"])
        self.assertEqual(report["periods"]["period"]["normal"]["count"], 1)
        self.assertEqual(client.calls.count("messages.get"), 3)
        self.assertEqual(set(client.calls), {"getProfile", "labels.list", "messages.list", "messages.get"})
        self.assertFalse(client.writes)

    @patch.object(messages.time, "sleep")
    def test_capture_rejects_drift_during_reads(self, _sleep):
        client = Client(self.rules)
        client.add("1")
        client.hits["scope"] = {"1"}
        client.on_request = lambda kind: client.history_events.append({}) if kind == "messages.get" else None
        with self.assertRaisesRegex(d.DeploymentError, "履歴"):
            audit.capture(messages.Gmail(client), self.master, "scope", [])
        self.assertFalse(client.writes)
