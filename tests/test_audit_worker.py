"""Everything here is synthetic, including the HTTP listener on loopback."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import tempfile
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from scripts import audit_proposals as proposals, audit_schedule as schedule, audit_worker as worker
from scripts import live_weekly_audit as live
from test_deployer import write_xml

MONDAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 7, tzinfo=schedule.JST)
CONFIG = dict(expected_email="test@example.invalid", first_monday=str(MONDAY),
              retry_seconds=80, min_occurrences=2, domains=["test.invalid"],
              patterns=[{"terms": ["weekly", "digest"], "label": "Action/Delete"},
                        {"terms": ["order"], "label": "Type/Shopping"}])


class ReportTests(unittest.TestCase):
    def test_report_prioritizes_action_and_separates_counts(self):
        group = {"count": 4, "type_gaps": 2, "unlabeled": 1}
        counts = {
            "normal": group, "inbox": group,
            "inbox_periods": [group, group], "sample_overlap": 3,
            "trash": {"count": 8}, "uncovered_trash": 5,
            "trash_missing_delete": 2, "delete_matches": 11, "delete_label": 6,
            "delete_missing_non_trash": 0,
            "delete_conflicts": {"delete_needs_review": 0},
        }
        text = worker.report(MONDAY, NOW, counts, [])
        self.assertIn("*結論：今回の変更提案なし*", text)
        self.assertLess(text.index("追加候補 0件"), text.index("*未分類メール*"))
        self.assertIn("既存条件で未カバー 5件", text)
        self.assertIn("条件一致・ラベルなし 2件", text)
        counts["delete_missing_non_trash"] = 1
        self.assertIn("*結論：確認対象あり*", worker.report(MONDAY, NOW, counts, []))
        candidate = Mock(delete=True, domain_number=1, pattern_number=2, sample=3, total=9)
        text = worker.report(MONDAY, NOW, counts, [candidate])
        self.assertLess(text.index("D1 P2 Action/Delete"), text.index("*未分類メール*"))


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.audit = Mock(return_value="transient")
        self.send = Mock(return_value=None)
        self.now = NOW

    def run_tick(self):
        return schedule.tick(self.state, CONFIG, self.audit, self.send, lambda: self.now)

    def test_no_activation_without_explicit_opt_in_or_time(self):
        with patch.dict(os.environ, {"AUDIT_ENABLED": "false"}), patch.object(worker, "cycle") as call:
            self.assertEqual(worker.main([]), 0)
            call.assert_not_called()
        for value in ("", "25:00", "9:30"):
            with self.assertRaises(ValueError):
                schedule.due(NOW, dict(CONFIG, time_jst=value))

    def test_jst_monday_boundary_and_late_start(self):
        self.now = NOW - timedelta(seconds=1)
        self.assertEqual(self.run_tick(), "pending")
        self.assertEqual(schedule.due(NOW, CONFIG), MONDAY)
        self.now += timedelta(days=4)
        self.assertEqual(self.run_tick(), "sent")
        self.now += timedelta(days=2)
        self.assertEqual(self.run_tick(), "sent")
        self.audit.assert_called_once()
        self.send.assert_called_once()
        self.assertNotIn("transient", (self.state / f"{MONDAY}.json").read_text())

    def test_sunday_utc_and_us_monday_tokyo_one_week(self):
        # These clocks show the same instant across the date boundary.
        for instant in ("2026-12-27T22:00:00+00:00", "2026-12-27T14:00:00-08:00",
                        "2026-12-28T07:00:00+09:00", "2026-12-28T11:00:00+13:00"):
            self.now = datetime.fromisoformat(instant)
            self.assertIsNone(schedule.due(self.now - timedelta(microseconds=1), CONFIG))
            self.assertEqual(self.run_tick(), "sent")
        self.audit.assert_called_once_with(MONDAY, NOW)
        self.assertIs(self.audit.call_args.args[1].tzinfo, schedule.JST)
        self.send.assert_called_once()
        self.now = (NOW + timedelta(days=7)).astimezone(timezone.utc)
        self.assertEqual(self.run_tick(), "sent")
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.audit.call_args.args[0], date(2027, 1, 4))

    def test_compose_time_precedence_and_channel_guard(self):
        path = self.state / "schedule.json"
        live.d.save_json(path, dict(CONFIG, time_jst="09:30"))
        with patch.dict(os.environ, AUDIT_TIME_JST="07:00", AUDIT_SLACK_CHANNEL=schedule.CHANNEL):
            self.assertEqual(schedule.due(NOW, worker.settings(path)), MONDAY)
            os.environ["AUDIT_TIME_JST"] = "08:00"
            self.assertIsNone(schedule.due(NOW, worker.settings(path)))
            os.environ["AUDIT_SLACK_CHANNEL"] = "unexpected"
            with patch.multiple(worker, STATE=self.state, SETTINGS=self.state), \
                    patch.object(worker, "run_audit") as run, patch.object(schedule, "deliver") as send:
                with self.assertRaises(live.d.DeploymentError):
                    worker.cycle(lambda: NOW)
                run.assert_not_called()
                send.assert_not_called()

    def test_migration_and_multiple_missed_weeks_only_one_fresh_snapshot(self):
        self.run_tick()
        self.state = Path(shutil.copytree(self.state, str(self.state) + "-moved"))
        self.addCleanup(shutil.rmtree, self.state)
        self.run_tick()
        self.send.assert_called_once()
        self.now += timedelta(weeks=3)
        self.run_tick()
        self.assertEqual(self.send.call_count, 2)
        self.assertEqual(self.audit.call_args.args[0], MONDAY + timedelta(weeks=3))

    def test_contention_and_crash_before_publish(self):
        with schedule.exclusive(self.state):
            self.assertEqual(self.run_tick(), "busy")
        self.audit.assert_not_called()
        schedule.record(self.state, MONDAY, schedule.Status("auditing"))
        self.assertEqual(self.run_tick(), "sent")
        self.send.assert_called_once()

    def test_rate_limit_and_retry_after_restart(self):
        self.send.side_effect = [180, None]
        self.assertEqual(self.run_tick(), "retry")
        self.now += timedelta(seconds=120)
        self.assertEqual(self.run_tick(), "retry")
        self.send.assert_called_once()
        self.now += timedelta(seconds=60)
        self.assertEqual(self.run_tick(), "sent")
        self.assertEqual(self.send.call_count, 2)

    def test_retry_read_failure_and_suppress_stale_result(self):
        self.audit.side_effect = [RuntimeError("private"), "ok"]
        self.assertEqual(self.run_tick(), "retry")
        self.assertEqual(self.run_tick(), "retry")
        self.send.assert_not_called()
        self.now += timedelta(seconds=81)
        self.assertEqual(self.run_tick(), "sent")
        self.send.assert_called_once()
        self.assertTrue(self.send.call_args.args[0].startswith("ok\n"))
        clock = Mock(side_effect=[self.now + timedelta(weeks=i) for i in (1, 2)])
        self.assertEqual(schedule.tick(self.state, CONFIG, lambda *_: "old", self.send, clock), "expired")
        self.send.assert_called_once()

    def test_uncertain_send_never_repeats_without_reconciliation(self):
        self.send.side_effect = TimeoutError()
        self.assertEqual(self.run_tick(), "sending")
        self.assertEqual(self.run_tick(), "sending")
        self.send.assert_called_once()
        state = schedule.status(self.state, MONDAY)
        schedule.reconcile(self.state, MONDAY, state.audit_id, state.attempt_id, True)
        self.assertEqual(self.run_tick(), "sent")
        with self.assertRaises(ValueError):
            schedule.reconcile(self.state, MONDAY, state.audit_id, state.attempt_id, False)
        self.send.assert_called_once()

    def test_stale_confirmation_cannot_release_or_confirm_later_attempt(self):
        self.send.side_effect = TimeoutError()
        self.assertEqual(self.run_tick(), "sending")
        first = schedule.status(self.state, MONDAY)
        args = ["--reconcile", str(MONDAY), first.audit_id, first.attempt_id]
        with patch.object(worker, "STATE", self.state):
            self.assertEqual(worker.main([*args, "retry"]), 0)
            self.assertEqual(self.run_tick(), "sending")
            second = schedule.status(self.state, MONDAY)
            self.assertEqual(second.audit_id, first.audit_id)
            self.assertNotEqual(second.attempt_id, first.attempt_id)
            for action in ("sent", "retry"):
                with self.assertRaises(ValueError):
                    worker.main([*args, action])
                self.assertEqual(schedule.status(self.state, MONDAY), second)
            self.assertEqual(self.run_tick(), "sending")
            self.assertEqual(self.send.call_count, 2)
            self.assertEqual(worker.main([*args[:3], second.attempt_id, "sent"]), 0)
        self.assertEqual(self.run_tick(), "sent")
        self.assertEqual(self.send.call_count, 2)

    def test_same_report_and_shared_channel_have_distinct_receipts(self):
        self.send.side_effect = TimeoutError()
        self.assertEqual(self.run_tick(), "sending")
        first = schedule.status(self.state, MONDAY)
        second_root = self.state / "other"
        second_root.mkdir()
        config = dict(CONFIG, expected_email="other@example.invalid")
        self.assertEqual(schedule.tick(second_root, config, self.audit, self.send, lambda: NOW), "sending")
        second = schedule.status(second_root, MONDAY)
        self.assertNotEqual(first.audit_id, second.audit_id)
        self.assertNotEqual(first.attempt_id, second.attempt_id)
        for call, state in zip(self.send.call_args_list, (first, second)):
            self.assertEqual(call.args[0], f"transient\n\n監査ID {state.audit_id} ／ 試行ID {state.attempt_id}")
        for attempt in (first.attempt_id, second.attempt_id):
            with self.assertRaises(ValueError):
                schedule.reconcile(second_root, MONDAY, first.audit_id, attempt, True)
        self.assertEqual(schedule.status(second_root, MONDAY), second)

    def test_legacy_sent_and_uncertain_records_never_automatically_repeat(self):
        for phase in ("sent", "sending"):
            old = dict(week=str(MONDAY), phase=phase, retry_at=0)
            path = self.state / f"{MONDAY}.json"
            path.write_text(json.dumps(old))
            self.assertEqual(self.run_tick(), phase)
            with self.assertRaises(ValueError):
                schedule.reconcile(self.state, MONDAY, None, None, False)
            self.assertEqual(json.loads(path.read_text()), old)
        self.send.assert_not_called()

    def test_corrupt_history_is_not_treated_as_fresh(self):
        (self.state / f"{MONDAY}.json").write_text("{}")
        with self.assertRaises(KeyError):
            self.run_tick()
        self.send.assert_not_called()


class FakeGmail:
    def __init__(self):
        self.criteria = {"from": "ads@example.invalid"}
        self.data = {
            (None, "INBOX"): ["n1", "n2"], (None, "TRASH"): ["d1", "d2", "old"],
            (None, "type"): ["d1", "d2"], (None, "existing"): [],
            (None, "STARRED"): [], (None, "review"): [],
            ("from:@test.invalid", None): ["d1", "d2", "old", "n1", "n2"],
            ("subject:weekly", None): ["d1", "d2", "old", "extra"],
            ("subject:digest", None): ["d1", "d2", "old"],
            ("subject:order", None): ["n1", "n2"],
            ("from:@test.invalid subject:weekly subject:digest", None): ["d1", "d2", "old"],
            ("from:@test.invalid subject:order", None): ["n1", "n2"],
        }
        self.client = Mock()
        self.requests = []
        self.client.users.return_value.messages.return_value.list.side_effect = self.request
        self.client.new_batch_http_request.side_effect = self.new_batch

    def labels(self):
        return {"type": {"type": "user", "name": "Type/Social"},
                "existing": {"type": "user", "name": "Action/Delete"},
                "review": {"type": "user", "name": "Action/NeedsReview"},
                **{k: {"type": "system", "name": k} for k in ("INBOX", "TRASH", "STARRED")}}

    def ids(self, query=None, *, label_id=None):
        if query and query.startswith("-in:"):
            return iter(["n1", "n2"])
        if query and query.startswith("after:"):
            return iter(["d1", "d2"] if label_id == "TRASH" else ["n1"])
        return iter(self.data.get((query, label_id), []))

    def read(self, kind, request):
        if kind == "getProfile":
            return {"historyId": "123", "emailAddress": CONFIG["expected_email"]}
        assert kind == "filters.list"
        return {"filter": [{"criteria": self.criteria,
                            "action": {"addLabelIds": ["existing"]}}]}

    def history_start(self):
        return "123"

    def request(self, **args):
        self.requests.append(args)
        assert args["fields"] == "messages(id),nextPageToken" and args["includeSpamTrash"]
        return Mock(method="GET", options=args)

    def new_batch(self, callback):
        calls = []
        def execute():
            for req, index in reversed(calls):
                args = req.options
                key = args.get("q"), args.get("labelIds", [None])[0]
                ids = self.data.get(key, [])
                start = int(args.get("pageToken", "0"))
                page = {"messages": [{"id": mid} for mid in ids[start:start + 2]]}
                if len(ids) > start + 2:
                    page["nextPageToken"] = str(start + 2)
                callback(index, page, None)
        return Mock(add=lambda req, request_id: calls.append((req, request_id)), execute=execute)


class ProposalTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeGmail()
        self.snapshot, _ = live.capture_samples(self.api, self.api.labels(), [], "after:1", [])

    def generate(self, rules=(), config=CONFIG):
        return proposals.generate(self.api, self.snapshot, rules, config)

    def test_typed_trash_and_unlabeled_normal_preserve_all_existing_actions(self):
        self.assertEqual(self.generate(), [proposals.Proposal(1, 1, True, 2, 3),
                                           proposals.Proposal(1, 2, False, 2, 2)])

    def test_outside_match_star_or_review_prevents_proposal(self):
        for label in ("STARRED", "review"):
            self.api.data[None, label] = ["old"]
            self.assertFalse(any(p.delete for p in self.generate()))
            self.api.data[None, label] = []
        self.api.data[None, "TRASH"].remove("old")
        self.assertFalse(any(p.delete for p in self.generate()))

    def test_existing_criteria_overlap_and_type_conflicts(self):
        rule = live.d.canonical_template(live.d.build_template(
            {"from": "@test.invalid", "subject": "order", "label": "Type/Another"}))
        self.assertEqual(len(self.generate([rule])), 1)
        config = dict(CONFIG, patterns=CONFIG["patterns"] + [{"terms": ["order"], "label": "Type/A"}])
        self.assertEqual(len(self.generate(config=config)), 1)
        for row in self.snapshot["messages"]:
            if row["id"] == "n2":
                row["user"] = ["Type/Chosen"]
        self.assertEqual(len(self.generate()), 1)

    def test_unsafe_criteria_and_actions_rejected(self):
        for pattern in ({"terms": ["word OR *"], "label": "Action/Delete"},
                        {"terms": ["weekly"], "label": "TRASH"},
                        {"terms": ["weekly"], "label": "Action/Delete", "shouldTrash": "true"}):
            with self.assertRaises(live.d.DeploymentError):
                self.generate(config=dict(CONFIG, patterns=[pattern]))

    def test_missing_batch_response_and_repeated_page(self):
        with patch("time.sleep"):
            self.api.client.new_batch_http_request.side_effect = lambda callback: Mock()
            with self.assertRaises(live.d.DeploymentError):
                worker.read_sets(self.api, [(None, "TRASH")])
            self.api = FakeGmail()
            self.api.data[None, "TRASH"] = ["a", "b", "a"]
            with self.assertRaises(live.d.DeploymentError):
                worker.read_sets(self.api, [(None, "TRASH")])


@contextmanager
def mock_slack():
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            posts.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "channel": schedule.CHANNEL, "ts": "1"}).encode())

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        import requests
        real_post = requests.Session.post

        def loopback(session, url, **kwargs):
            assert url == "https://slack.com/api/chat.postMessage"
            assert not kwargs["allow_redirects"]
            return real_post(session, f"http://127.0.0.1:{server.server_port}/mock", **kwargs)

        try:
            with patch.object(requests.Session, "post", loopback):
                yield posts
        finally:
            server.shutdown()
            thread.join()


class TokenTests(unittest.TestCase):
    def test_only_private_regular_owned_bot_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "slack_bot_token"
            path.write_text("xoxb-synthetic\n")
            for mode in (0o400, 0o600):
                path.chmod(mode)
                self.assertTrue(worker.read_bot_token(path))
            with patch("os.geteuid", return_value=os.geteuid() + 1):
                with self.assertRaises(live.d.DeploymentError):
                    worker.read_bot_token(path)
            link = path.with_name("symlink")
            link.symlink_to(path)
            with self.assertRaises(OSError):
                worker.read_bot_token(link)
            for mode in (0o640, 0o644, 0o777):
                path.chmod(mode)
                with self.assertRaises(live.d.DeploymentError):
                    worker.read_bot_token(path)
            path.chmod(0o600)
            for bad in ("xoxp-synthetic", "xoxb-one\nxoxb-two", ""):
                path.write_text(bad)
                with self.assertRaises(live.d.DeploymentError):
                    worker.read_bot_token(path)


class IntegratedTests(unittest.TestCase):
    def test_batched_search_drift_discards_report_and_candidates_before_cache_or_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            master = root / "master.xml"
            write_xml(master, [{"hasTheWord": "older_than:7d", "label": "Action/Delete"}])
            live.d.save_json(root / "run_plan.json", {"account": CONFIG["expected_email"],
                                                     "target_sha256": live.d.file_hash(master)})
            live.d.save_json(root / "schedule.json", CONFIG)
            api = FakeGmail()
            query = "(older_than:7d)"
            api.criteria = {"query": query}
            cache = {}
            generate = proposals.generate

            def drift(*args):
                result = generate(*args)
                api.data[query, None] = ["d1", "d2"]
                return result

            with patch.multiple(worker, STATE=root, INPUT=root, SETTINGS=root), \
                    patch.object(worker, "read_bot_token", return_value="synthetic"), \
                    patch.object(live, "reader", return_value=api), patch("time.sleep"), \
                    patch.object(proposals, "generate", side_effect=drift), \
                    patch.object(worker, "report", wraps=worker.report) as report, \
                    patch.object(schedule, "deliver") as send:
                stops = []
                self.assertEqual(worker.cycle(lambda: NOW, cache=cache, on_stop=stops.append), "retry")
                self.assertEqual(stops, ["DELETE_RESULTS_CHANGED"])
                self.assertEqual(report.call_args.args[2]["delete_matches"], 0)
                self.assertEqual(len(report.call_args.args[3]), 2)
                self.assertEqual(sum(r.get("q") == query for r in api.requests), 2)
                send.assert_not_called()
                self.assertEqual(cache, {})
                self.assertIsNone(schedule.status(root, MONDAY).attempt_id)

    def test_daemon_reports_only_fixed_codes_once_per_failed_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live.d.save_json(root / "schedule.json", CONFIG)
            times = iter([NOW, NOW, NOW, NOW + timedelta(seconds=100)])
            out, err = StringIO(), StringIO()
            original = worker.cycle

            def cycle(**kwargs):
                now = next(times)
                return original(lambda: now, **kwargs)

            def change(*args):
                print("synthetic-private-output")
                raise live.ConsistencyError(live.Check.HISTORY)

            with patch.multiple(worker, STATE=root, SETTINGS=root), \
                    patch.dict(os.environ, AUDIT_ENABLED="true"), \
                    patch.object(worker, "read_bot_token", return_value="synthetic"), \
                    patch.object(worker, "run_audit", side_effect=change) as audit, \
                    patch.object(worker, "cycle", side_effect=cycle), \
                    patch.object(schedule, "deliver") as send, \
                    patch("time.sleep", side_effect=[None, None, None, StopIteration]), \
                    patch("logging.disable"), patch("os.umask"), redirect_stdout(out), redirect_stderr(err):
                with self.assertRaises(StopIteration):
                    worker.main([])
            self.assertEqual(audit.call_count, 2)
            self.assertEqual(err.getvalue().splitlines(), ["weekly audit stopped HISTORY_CHANGED"] * 2)
            self.assertNotIn("synthetic", out.getvalue())
            self.assertNotIn("HISTORY", (root / f"{MONDAY}.json").read_text())
            send.assert_not_called()

    def test_settings_changed_before_cache_or_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stops, cache = [], {}
            with patch.multiple(worker, STATE=root, SETTINGS=root), \
                    patch.object(worker, "settings", side_effect=[CONFIG, dict(CONFIG, min_occurrences=3)]), \
                    patch.object(worker, "read_bot_token", return_value="synthetic"), \
                    patch.object(worker, "run_audit", return_value="aggregate"), \
                    patch.object(schedule, "deliver") as send:
                self.assertEqual(worker.cycle(lambda: NOW, cache=cache, on_stop=stops.append), "retry")
            self.assertEqual(stops, ["SETTINGS_CHANGED"])
            self.assertEqual(cache, {})
            send.assert_not_called()

    def test_missing_secret_never_uses_old_settings_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live.d.save_json(root / "schedule.json", CONFIG)
            (root / "slack_bot_token").write_text("xoxb-legacy")
            (root / "slack_bot_token").chmod(0o600)
            with patch.multiple(worker, STATE=root, SETTINGS=root, BOT_TOKEN=root / "absent"), \
                    patch.object(worker, "run_audit") as generate, patch.object(schedule, "deliver") as send:
                self.assertEqual(worker.cycle(lambda: NOW), "retry")
                generate.assert_not_called()
                send.assert_not_called()

    def test_retry_reuses_only_in_memory_aggregate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live.d.save_json(root / "schedule.json", CONFIG)
            token = root / "shared-secret"
            token.write_text("xoxb-synthetic")
            token.chmod(0o600)
            cache = {}
            with patch.multiple(worker, STATE=root, SETTINGS=root, BOT_TOKEN=token), \
                    patch.object(worker, "run_audit", return_value="aggregate") as generate, \
                    patch.object(schedule, "deliver", side_effect=[90, None]) as send:
                self.assertEqual(worker.cycle(lambda: NOW, cache=cache), "retry")
                self.assertNotIn("aggregate", (root / f"{MONDAY}.json").read_text())
                self.assertEqual(worker.cycle(lambda: NOW + timedelta(seconds=100), cache=cache), "sent")
                generate.assert_called_once()
                self.assertEqual(send.call_count, 2)
                first, second = [call.args[1] for call in send.call_args_list]
                self.assertEqual(first.split("試行ID")[0], second.split("試行ID")[0])
                self.assertNotEqual(first, second)
                self.assertEqual(cache, {})

    def test_weekly_flow(self):
        with tempfile.TemporaryDirectory() as tmp, mock_slack() as posts:
            root = Path(tmp)
            master = root / "master.xml"
            write_xml(master, [{"from": "ads@example.invalid", "label": "Action/Delete"}])
            live.d.save_json(root / "run_plan.json", {"account": CONFIG["expected_email"],
                                                     "target_sha256": live.d.file_hash(master)})
            live.d.save_json(root / "schedule.json", CONFIG)
            token = root / "shared-secret"
            token.write_text("xoxb-synthetic")
            token.chmod(0o600)
            api = FakeGmail()
            with patch.multiple(worker, STATE=root, INPUT=root, SETTINGS=root, BOT_TOKEN=token), \
                    patch.object(live, "reader", return_value=api), patch("time.sleep"):
                self.assertEqual(worker.cycle(lambda: NOW), "sent")
                self.assertEqual(worker.cycle(lambda: NOW), "sent")
            self.assertEqual(len(posts), 1)
            self.assertEqual(posts[0]["channel"], "C0CME3RHG2D")
            state = schedule.status(root, MONDAY)
            self.assertRegex(state.audit_id, "^[0-9A-F]{32}$")
            self.assertRegex(state.attempt_id, "^[0-9A-F]{32}$")
            self.assertIn(f"監査ID {state.audit_id} ／ 試行ID {state.attempt_id}", posts[0]["text"])
            self.assertLess(posts[0]["text"].index("*結論"), posts[0]["text"].index("監査ID"))
            self.assertIn("D1 P1 Action/Delete（標本 2件、全期間 3件）", posts[0]["text"])
            self.assertIn("D1 P2 Type（標本 2件、全期間 2件）", posts[0]["text"])
            for private in ["test.invalid", "xoxb", "weekly", "n1", "d2", "Social", "Shopping"]:
                self.assertNotIn(private, posts[0]["text"])
            self.assertTrue(any("pageToken" in r for r in api.requests))
            api.client.users.return_value.messages.return_value.get.assert_not_called()


class DeliveryTests(unittest.TestCase):
    def response(self):
        return schedule.deliver("xoxb-synthetic", "aggregate")

    @patch("requests.Session.post")
    def test_only_definite_rejections_can_retry(self, post):
        for error in ("internal_error", "fatal_error", "unknown_error"):
            post.return_value = Mock(status_code=200, json=lambda: {"ok": False, "error": error})
            with self.assertRaises(RuntimeError):
                self.response()
        post.return_value = Mock(status_code=200, json=lambda: {"ok": False, "error": "invalid_auth"})
        self.assertEqual(self.response(), 0)
        post.return_value = Mock(status_code=429, headers={"Retry-After": "123"})
        self.assertEqual(self.response(), 123)
        for status in (301, 500, 503):
            post.return_value = Mock(status_code=status)
            with self.assertRaises(RuntimeError):
                self.response()

    @patch("requests.Session.post")
    def test_connect_failure_versus_interrupted_post(self, post):
        import requests
        from urllib3.exceptions import MaxRetryError, NewConnectionError
        post.side_effect = requests.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "offline")))
        self.assertEqual(self.response(), 0)
        post.side_effect = requests.ConnectTimeout()
        self.assertEqual(self.response(), 0)
        for failure in (requests.ReadTimeout(), requests.ConnectionError("reset")):
            post.side_effect = failure
            with self.assertRaises(type(failure)):
                self.response()

    @patch("requests.Session.post")
    def test_internal_error_stays_pending_even_after_restart(self, post):
        post.return_value = Mock(status_code=200, json=lambda: {"ok": False, "error": "internal_error"})
        with tempfile.TemporaryDirectory() as tmp:
            for instant in (NOW, NOW + timedelta(days=1)):
                self.assertEqual(schedule.tick(Path(tmp), CONFIG, lambda *_: "aggregate",
                                               lambda _: self.response(), lambda: instant), "sending")
            post.assert_called_once()
            state = schedule.status(Path(tmp), MONDAY)
            schedule.reconcile(Path(tmp), MONDAY, state.audit_id, state.attempt_id, False)
            self.assertEqual(schedule.status(Path(tmp), MONDAY).phase, "retry")
