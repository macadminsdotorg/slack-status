"""Tests for analytics aggregation, backfill and dashboard output."""

import importlib.util
import unittest
from pathlib import Path
from unittest import mock

from slack_sdk.errors import SlackApiError

from slack_analytics import AnalyticsClient, shift_date


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), Path(__file__).parent / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


backfill = load("backfill-history")
dashboard = load("generate-dashboard")
DATE = "2026-12-20"


def client_with(responder):
    """Build a client whose API calls are answered by responder(method, params)."""
    client = AnalyticsClient("xoxp-test")
    client.client = mock.Mock()
    client.client.api_call.side_effect = lambda m, params: mock.Mock(data=responder(m, params))
    client._fetch_file = mock.Mock(return_value=None)
    return client


def api_error(code):
    return SlackApiError(code, mock.Mock(get=lambda k, d=None: code, headers={"Retry-After": "0"}))


class AnalyticsTests(unittest.TestCase):
    def test_member_totals_span_pages_and_expose_only_counts(self):
        pages = {
            None: {"members": [
                {"user_id": "U1", "active_day_count": 1, "channel_message_count": 4},
                {"user_id": "U2", "active_day_count": 1, "channel_message_count": 0},
            ], "response_metadata": {"next_cursor": "b"}},
            "b": {"members": [{"user_id": "U3", "active_day_count": 0}]},
        }
        client = client_with(lambda m, p: pages[p.get("cursor")])
        self.assertEqual(client.member_totals(DATE), {"members_active": 2, "members_posted": 1})

    def test_failure_part_way_discards_partial_totals(self):
        def respond(method, params):
            if params.get("cursor"):
                raise api_error("fatal_error")
            return {"members": [{"active_day_count": 1}], "response_metadata": {"next_cursor": "b"}}
        self.assertIsNone(client_with(respond).member_totals(DATE))

    def test_rate_limit_is_retried(self):
        answers = [api_error("ratelimited"), {"members": [{"active_day_count": 1}]}]

        def respond(method, params):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.assertEqual(client_with(respond).member_totals(DATE)["members_active"], 1)

    def test_channels_fall_back_to_file_export(self):
        def respond(method, params):
            raise api_error("missing_scope")
        client = client_with(respond)
        client._fetch_file.return_value = [{"channel_id": "C1", "messages_posted_count": 3}]
        totals = client.channel_totals(DATE)
        self.assertEqual((totals["source"], totals["channel_messages_posted"]), ("public_channel", 3))

    def test_stale_latest_date_is_rejected(self):
        self.assertIsNone(client_with(lambda m, p: {"date": "2020-01-01"}).latest_date())

    def test_rankings_compare_weeks_and_omit_unlisted_channels(self):
        old = 1735689600  # 2025-01-01

        def respond(method, params):
            if method.endswith("metadata"):
                return {"channels": [{"channel_id": c, "date_last_message_posted": old} for c in ("C3", "SECRET")]}
            recent = params["date"] > shift_date(DATE, -7)
            return {"channels": [
                {"channel_id": "C1", "message_count": 10},
                {"channel_id": "C2", "message_count": 5 if recent else 1},
                {"channel_id": "SECRET", "message_count": 999},
            ]}
        result = client_with(respond).channel_rankings(DATE, {"C1": "general", "C2": "jamf", "C3": "old"})
        self.assertEqual([(r["name"], r["messages"]) for r in result["most_active"]], [("general", 70), ("jamf", 35)])
        self.assertEqual([(r["name"], r["change"]) for r in result["fastest_growing"]], [("jamf", 28)])
        self.assertEqual(result["quietest"], [{"name": "old", "last_message": "2025-01-01"}])
        self.assertEqual(result["quiet_count"], 1)


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.Mock()
        self.client.channel_totals.side_effect = lambda d: {"date": d, "channel_messages_posted": 5}
        self.client.member_totals.return_value = {"members_active": 9, "members_posted": 2}

    def test_fills_existing_snapshot_without_activity(self):
        snapshots = [{"date": "2026-10-12", "membership": {"active": 1}}]
        self.assertEqual(backfill.backfill_date(self.client, snapshots, "2026-10-10", False), "added")
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(snapshots[0]["activity"]["date"], "2026-10-10")
        self.assertIn("membership", snapshots[0])
        self.assertEqual(backfill.backfill_date(self.client, snapshots, "2026-10-10", False), "skipped")

    def test_adds_members_without_refetching_channels(self):
        snapshots = [{"date": "2026-10-12", "activity": {"date": "2026-10-10", "channel_messages_posted": 7}}]
        self.assertEqual(backfill.backfill_date(self.client, snapshots, "2026-10-10", True), "added")
        self.assertEqual(snapshots[0]["activity"]["channel_messages_posted"], 7)
        self.assertEqual(snapshots[0]["activity"]["members_active"], 9)
        self.client.channel_totals.assert_not_called()


class DashboardTests(unittest.TestCase):
    def test_missing_differs_from_zero(self):
        self.assertIn("No data", dashboard.format_value(None))
        self.assertEqual(dashboard.format_value(0), "0")

    def test_only_latest_rankings_are_kept(self):
        history = {"snapshots": [{"date": "2026-12-01", "channel_rankings": {}}]}
        dashboard.upsert_snapshot(history, {"date": "2026-12-02", "channel_rankings": {}})
        self.assertEqual(["channel_rankings" in s for s in history["snapshots"]], [False, True])


if __name__ == "__main__":
    unittest.main()
