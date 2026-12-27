"""Replays every schedule update the production bot saw between 1 November and
27 December 2026, and compares what this version posts with what the previous
version actually posted.

Each line of fixtures/yasno_updates.jsonl is one update the bot accepted: when
it saw it, the API's answer for its group, and what it posted ("sent").
"""

import json
from collections import Counter
from datetime import datetime
from pathlib import Path

from tests import KYIV
from tests.support import (
    LOG,
    BotTestCase,
    PostgresBackend,
    markdown_v2_problems,
    schedule,
    tg,
    update,
)

FIXTURE = Path(__file__).parent / "fixtures" / "yasno_updates.jsonl"


def load_updates() -> list:
    with open(FIXTURE, encoding="utf-8") as fixture:
        return [json.loads(line) for line in fixture]


def is_emergency(record: dict) -> bool:
    statuses = (record["today"]["status"], record["tomorrow"]["status"])
    return "EmergencyShutdowns" in statuses


def busiest(times: list, seconds: int) -> int:
    """The most posts that fall into any window of the given length."""
    return max(
        sum(1 for time in times if 0 <= (time - start).total_seconds() < seconds)
        for start in times
    )


def updated_line(stamp: datetime) -> str:
    """The header line a post shows for an update published at `stamp`."""
    shown = stamp.astimezone(KYIV).strftime("%d.%m.%Y %H:%M")
    return f"🔄 Оновлено: {tg.escape_markdown_v2(shown)}"


class ReplayScenarios:
    def replay(self) -> list:
        """Feed the recorded updates to the bot; returns what it posted for each."""
        results = []
        for record in load_updates():
            self.now = datetime.fromisoformat(record["seen_at"])
            response = update(record["updated_on"], record["today"], record["tomorrow"])
            results.append((record, self.kinds(self.poll(response))))
        return results

    def test_posts_differ_from_the_previous_version_only_in_emergency_notices(self):
        in_emergency = False
        for record, posted in self.replay():
            emergency_now = is_emergency(record)
            # Schedules are posted exactly when the previous version posted them
            expected = [kind for kind in record["sent"] if kind == "schedule"]
            if emergency_now and not in_emergency:
                expected.insert(0, "emergency")
            elif in_emergency and not emergency_now:
                # The previous version said nothing here
                expected.insert(0, "cancelled")
            # While an emergency went on, the previous version repeated the
            # warning whenever the dates moved on; this one stays quiet
            with self.subTest(seen_at=record["seen_at"]):
                self.assertEqual(posted, expected)
            in_emergency = emergency_now

    def test_totals(self):
        results = self.replay()

        before = Counter(kind for record, _ in results for kind in record["sent"])
        after = Counter(kind for _, posted in results for kind in posted)

        self.assertEqual(len(results), 134)
        self.assertEqual(dict(before), {"emergency": 26, "schedule": 76})
        self.assertEqual(
            dict(after), {"emergency": 23, "cancelled": 23, "schedule": 76}
        )

    def test_every_emergency_is_announced_once_and_cancelled_once(self):
        self.replay()

        periods = self.backend.periods()
        notices = [post for post in self.telegram.posts if post.kind != "schedule"]

        self.assertEqual(len(periods), 23)
        self.assertEqual(self.kinds(notices), ["emergency", "cancelled"] * len(periods))
        # Each notice shows the update time that was saved in the database
        stamps = [stamp for period in periods for stamp in period]
        for notice, stamp in zip(notices, stamps):
            self.assertEqual(notice.text.splitlines()[1], updated_line(stamp))
        self.assertLessEqual(set(stamps), set(self.backend.tracker()))
        self.assertEqual(len(self.backend.tracker()), 134)

    def test_safety_limit_is_never_reached(self):
        self.replay()

        times = [post.at for post in self.telegram.posts]
        per_day = Counter(time.date() for time in times)

        self.assertFalse([line for line in LOG if "Post limit reached" in line])
        self.assertEqual(busiest(times, 3600), 4)
        self.assertEqual(busiest(times, 86400), 10)
        self.assertEqual(max(per_day.values()), 10)
        # The limits allow twice the busiest hour and day on record
        self.assertGreaterEqual(schedule.MAX_POSTS_PER_HOUR, 2 * 4)
        self.assertGreaterEqual(schedule.MAX_POSTS_PER_DAY, 2 * 10)

    def test_every_text_is_valid_markdown(self):
        self.replay()

        for post in self.telegram.posts:
            self.assertEqual(markdown_v2_problems(post.text), [], post.text)


class MemoryReplay(ReplayScenarios, BotTestCase):
    pass


class PostgresReplay(ReplayScenarios, BotTestCase):
    backend_class = PostgresBackend
