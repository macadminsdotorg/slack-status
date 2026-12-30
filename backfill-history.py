#!/usr/bin/env python3
"""Backfill historical analytics into history.json.

Fetches channel analytics for a range of activity dates and merges them into
the existing history, filling snapshots that were stored without activity data.
Since users.list only returns current state, membership is not backfilled.

Member totals need around 170 requests per day of data, so they are only
fetched with --members.

Usage:
    python backfill-history.py --from 2026-10-10 --to 2026-12-27
    python generate-dashboard.py
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

from slack_analytics import AnalyticsClient, log, shift_date

load_dotenv()

BASE_DIR = Path(__file__).parent
HISTORY_FILE = BASE_DIR / "data" / "history.json"

# Daily snapshots normally hold the activity from two days earlier.
SNAPSHOT_LAG_DAYS = 2


def find_slot(snapshots: list, date: str) -> dict:
    """Find or create the snapshot that should hold activity for a date.

    Returns None if every suitable snapshot already holds another date's data.
    """
    by_date = {s["date"]: s for s in snapshots}
    for lag in (SNAPSHOT_LAG_DAYS, 1, 0):
        snapshot_date = shift_date(date, lag)
        snapshot = by_date.get(snapshot_date)
        if snapshot is None:
            snapshot = {"date": snapshot_date, "generated": f"{snapshot_date}T10:00:00"}
            snapshots.append(snapshot)
            return snapshot
        if not snapshot.get("activity"):
            return snapshot
    return None


def backfill_date(client: AnalyticsClient, snapshots: list, date: str, members: bool) -> str:
    """Backfill one activity date, returning 'added', 'skipped' or 'failed'."""
    existing = next(
        (s["activity"] for s in snapshots if (s.get("activity") or {}).get("date") == date), None
    )
    needs_channels = "channel_messages_posted" not in (existing or {})
    needs_members = members and "members_active" not in (existing or {})
    if not needs_channels and not needs_members:
        return "skipped"

    found = {}
    if needs_channels:
        found.update(client.channel_totals(date) or {})
    if needs_members:
        found.update(client.member_totals(date) or {})
    if not found:
        return "failed"
    found["date"] = date

    if existing is not None:
        existing.update(found)
        return "added"

    slot = find_slot(snapshots, date)
    if slot is None:
        log(f"  {date}: no free snapshot to hold this date")
        return "failed"
    slot["activity"] = found
    return "added"


def main():
    parser = argparse.ArgumentParser(description="Backfill historical analytics")
    parser.add_argument("--from", dest="from_date", required=True, help="First activity date (YYYY-MM-DD)")
    parser.add_argument("--to", dest="to_date", required=True, help="Last activity date (YYYY-MM-DD)")
    parser.add_argument("--members", action="store_true", help="Also fetch daily active members (slow)")
    parser.add_argument("--delay", type=float, default=1.5, help="Seconds between dates (default: 1.5)")
    args = parser.parse_args()

    token = os.getenv("SLACK_USER_TOKEN")
    if not token:
        log("Error: SLACK_USER_TOKEN required.")
        sys.exit(1)

    history = {"workspace": "macadmins", "snapshots": []}
    if HISTORY_FILE.exists():
        with open(HISTORY_FILE) as f:
            history = json.load(f)
    snapshots = history["snapshots"]

    client = AnalyticsClient(token, os.getenv("SLACK_TEAM_ID") or None)
    counts = {"added": 0, "skipped": 0, "failed": 0}

    log(f"Backfilling {args.from_date} to {args.to_date}")
    try:
        date = args.from_date
        while date <= args.to_date:
            outcome = backfill_date(client, snapshots, date, args.members)
            counts[outcome] += 1
            log(f"  {date}: {outcome}")
            if outcome != "skipped":
                time.sleep(args.delay)
            date = shift_date(date, 1)
    finally:
        # Keep completed dates if a long run is interrupted
        snapshots.sort(key=lambda s: s.get("date", ""))
        with open(HISTORY_FILE, "w") as f:
            json.dump(history, f, indent=2)

    log(f"Done: {counts['added']} added, {counts['skipped']} skipped, {counts['failed']} failed")


if __name__ == "__main__":
    main()
