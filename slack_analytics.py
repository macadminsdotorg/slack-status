"""Slack analytics client shared by the daily collector and the backfill script.

Uses the paginated ``admin.analytics.channels.*`` and ``admin.analytics.members.*``
methods, which need an organisation-level user token with ``admin.analytics:read``.
Channel totals fall back to the older ``admin.analytics.getFile`` export.

Everything returned from here is published. Member rows are reduced to totals in
memory and never returned, and only channels on the caller's list of public
channels are ever named.
"""

import gzip
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

PAGE_SIZE = 500
MAX_RATE_LIMIT_RETRIES = 5

# Analytics usually publish 2 days after the activity. Anything older than the
# maximum is treated as missing rather than shown as current.
MIN_LAG_DAYS = 2
MAX_LAG_DAYS = 7

RANKING_WINDOW_DAYS = 7
RANKING_SIZE = 10
QUIET_AFTER_DAYS = 90


def log(msg: str):
    """Print diagnostic messages to stderr so stdout stays clean for data."""
    print(msg, file=sys.stderr, flush=True)


def shift_date(date: str, days: int) -> str:
    """Return a YYYY-MM-DD date moved by a number of days."""
    return (datetime.strptime(date, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


class AnalyticsClient:
    """Fetches channel and member analytics as publishable aggregates."""

    def __init__(self, user_token: str, team_id: str = None):
        self.user_token = user_token
        self.team_id = team_id
        self.client = WebClient(token=user_token)
        self.file_error = None

    # -- Transport ---------------------------------------------------------

    def _call(self, method: str, **params) -> dict:
        """Call a Web API method, waiting out rate limits."""
        if self.team_id:
            params["team_id"] = self.team_id
        retries = 0
        while True:
            try:
                return self.client.api_call(method, params=params).data
            except SlackApiError as e:
                retries += 1
                if e.response.get("error") != "ratelimited" or retries > MAX_RATE_LIMIT_RETRIES:
                    raise
                retry_after = int(e.response.headers.get("Retry-After", 10))
                log(f"  Rate limited, waiting {retry_after}s (attempt {retries}/{MAX_RATE_LIMIT_RETRIES})...")
                time.sleep(retry_after)

    def _pages(self, method: str, key: str, **params):
        """Yield every record from a paginated method."""
        cursor = None
        while True:
            page = dict(params, limit=PAGE_SIZE)
            if cursor:
                page["cursor"] = cursor
            data = self._call(method, **page)
            yield from data.get(key) or []
            next_cursor = (data.get("response_metadata") or {}).get("next_cursor")
            if not next_cursor:
                return
            if next_cursor == cursor:
                raise RuntimeError(f"{method} returned the same cursor twice")
            cursor = next_cursor

    def _attempt(self, method: str, fetch):
        """Run a fetch, returning None on failure so partial totals are never used."""
        try:
            return fetch()
        except SlackApiError as e:
            log(f"  [!] {method} error: {e.response.get('error', 'unknown')}")
        except (OSError, RuntimeError) as e:
            log(f"  [!] {method} failed: {e}")
        return None

    def _fetch_file(self, date: str) -> list:
        """Fetch the public channel export for a date, or None if unavailable."""
        self.file_error = None
        url = "https://slack.com/api/admin.analytics.getFile?" + urlencode({
            "type": "public_channel",
            "date": date,
        })
        try:
            with urlopen(Request(url, headers={"Authorization": f"Bearer {self.user_token}"})) as resp:
                raw = resp.read()
        except OSError as e:
            log(f"  [!] admin.analytics.getFile failed: {e}")
            return None

        try:
            body = gzip.decompress(raw).decode("utf-8")
        except (gzip.BadGzipFile, OSError):
            body = raw.decode("utf-8")

        records = [json.loads(line) for line in body.splitlines() if line.strip()]
        if records and records[0].get("ok") is False:
            self.file_error = records[0].get("error", "unknown")
            log(f"  [!] admin.analytics.getFile error for {date}: {self.file_error}")
            return None
        return records or None

    # -- Channels ----------------------------------------------------------

    def fetch_channels(self, date: str) -> tuple:
        """Fetch one day of public channel activity.

        Returns:
            Tuple of (source, records), with records normalised across both
            sources, or (None, None) if neither has data for the date.
        """
        method = "admin.analytics.channels.activity"
        records = self._attempt(method, lambda: [
            {
                "id": r.get("channel_id"),
                "messages": r.get("message_count") or 0,
                "reactions": r.get("reaction_count") or 0,
                "viewers": r.get("members_who_viewed_count") or 0,
                "posters": r.get("members_who_posted_count") or 0,
            }
            for r in self._pages(method, "channels", date=date, privacy="public")
        ])
        if records:
            return "channels.activity", records

        records = self._fetch_file(date)
        if records:
            return "public_channel", [
                {
                    "id": r.get("channel_id"),
                    "messages": r.get("messages_posted_count") or 0,
                    "reactions": r.get("reactions_added_count") or 0,
                    "viewers": r.get("members_who_viewed_count") or 0,
                    "posters": r.get("members_who_posted_count") or 0,
                }
                for r in records
            ]
        return None, None

    def channel_totals(self, date: str) -> dict:
        """Aggregate one day of public channel activity, or None."""
        source, records = self.fetch_channels(date)
        if not records:
            return None
        return {
            "date": date,
            "source": source,
            "channels_in_analytics": len(records),
            "channel_messages_posted": sum(r["messages"] for r in records),
            "channel_reactions": sum(r["reactions"] for r in records),
            # Per-channel counts added together, so one person counts once per
            # channel. The key names are kept to match the stored history.
            "channel_unique_viewers": sum(r["viewers"] for r in records),
            "channel_unique_posters": sum(r["posters"] for r in records),
        }

    def latest_date(self) -> str:
        """Find the most recent date with channel analytics, or None."""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        method = "admin.analytics.channels.activity"
        data = self._attempt(method, lambda: self._call(method, limit=1, privacy="public"))
        if data and data.get("date"):
            if data["date"] >= shift_date(today, -MAX_LAG_DAYS):
                return data["date"]
            log(f"  [!] Latest analytics are from {data['date']}, too old to use.")

        # Step back only while Slack says the export is still pending; any
        # other error would recur for every date.
        for lag in range(MIN_LAG_DAYS, MAX_LAG_DAYS + 1):
            date = shift_date(today, -lag)
            if self._fetch_file(date):
                return date
            if self.file_error != "file_not_yet_available":
                break
            time.sleep(1.5)
        return None

    # -- Members -----------------------------------------------------------

    def member_totals(self, date: str) -> dict:
        """Count the distinct members active on a date, or None.

        Unlike the channel figures, each person is counted once.
        """
        method = "admin.analytics.members.activity"

        def count():
            active = posted = 0
            for r in self._pages(method, "members", date=date):
                active += (r.get("active_day_count") or 0) > 0
                posted += (r.get("channel_message_count") or 0) > 0
            return {"members_active": active, "members_posted": posted}

        totals = self._attempt(method, count)
        # Nobody active means the day has not been processed, not a quiet day.
        return totals if totals and totals["members_active"] else None

    # -- Rankings ----------------------------------------------------------

    def channel_rankings(self, date: str, public_channels: dict) -> dict:
        """Rank public channels over the week ending on a date.

        Args:
            date: Last day of the window.
            public_channels: Names keyed by ID for current public channels.
                Anything not listed here is left out.

        Returns:
            Rankings, or None if any day in the comparison is unavailable.
        """
        weeks = []
        for week in range(2):
            totals = {}
            for day in range(RANKING_WINDOW_DAYS):
                _, records = self.fetch_channels(shift_date(date, -(week * RANKING_WINDOW_DAYS + day)))
                if not records:
                    log("  [!] Incomplete window, skipping channel rankings.")
                    return None
                for r in records:
                    if r["id"] in public_channels:
                        totals[r["id"]] = totals.get(r["id"], 0) + r["messages"]
            weeks.append(totals)
        current, previous = weeks

        rows = [
            {
                "name": public_channels[cid],
                "messages": count,
                "change": count - previous.get(cid, 0),
            }
            for cid, count in current.items()
        ]
        rankings = {
            "from": shift_date(date, 1 - RANKING_WINDOW_DAYS),
            "to": date,
            "most_active": sorted(
                (r for r in rows if r["messages"] > 0),
                key=lambda r: (-r["messages"], r["name"]),
            )[:RANKING_SIZE],
            "fastest_growing": sorted(
                (r for r in rows if r["change"] > 0),
                key=lambda r: (-r["change"], r["name"]),
            )[:RANKING_SIZE],
        }
        rankings.update(self._quiet_channels(date, public_channels) or {})
        return rankings

    def _quiet_channels(self, date: str, public_channels: dict) -> dict:
        """Find public channels with no message in the last QUIET_AFTER_DAYS."""
        method = "admin.analytics.channels.metadata"
        records = self._attempt(method, lambda: list(self._pages(method, "channels", privacy="public")))
        if not records:
            return None

        cutoff = shift_date(date, -QUIET_AFTER_DAYS)
        quiet = {}
        for r in records:
            cid, posted = r.get("channel_id"), r.get("date_last_message_posted")
            if cid not in public_channels or not posted:
                continue
            last = datetime.fromtimestamp(posted, timezone.utc).strftime("%Y-%m-%d")
            if last < cutoff:
                quiet[cid] = {"name": public_channels[cid], "last_message": last}
        return {
            "quiet_count": len(quiet),
            "quietest": sorted(
                quiet.values(), key=lambda r: (r["last_message"], r["name"])
            )[:RANKING_SIZE],
        }
