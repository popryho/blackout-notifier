"""Test doubles for the schedule bot: fake config, Telegram, clock and storage.

The tests package installs a fake `config` and blocks network access before
anything else is imported (see tests/__init__.py), so the tests can never
reach the real database or the real Telegram chat.

Run the tests from the repository root:

    python -m unittest discover -s tests -t .

The same scenarios also run against a real PostgreSQL database when
TEST_DB_NAME (which must start with "blackout_test_"), TEST_DB_HOST,
TEST_DB_PORT, TEST_DB_USER and TEST_DB_PASSWORD are set.
"""

import os
import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from unittest import mock

from loguru import logger

from tests import GROUP_ID, KYIV, TEST_TOKEN

# The bot's modules read config when imported; tests/__init__.py has already
# replaced it with a fake one. Stop right here if that ever fails.
import db  # noqa: E402
import schedule  # noqa: E402
import tg  # noqa: E402

if tg.TELEGRAM_BOT_TOKEN != TEST_TOKEN or db.DB_HOST != "db.invalid":
    raise RuntimeError("tests loaded the real config; refusing to run")

# Collect log messages instead of printing them, so tests can assert on them
LOG = []
logger.remove()
logger.add(lambda message: LOG.append(message.record["message"]), level="DEBUG")

SCRATCH_PREFIX = "blackout_test_"
MARKDOWN_V2_SPECIAL = set("_*[]()~`>#+-=|{}.!")


def markdown_v2_problems(text: str) -> list:
    """List what Telegram would reject in a MarkdownV2 message.

    The bot's messages only use *bold*, so any other reserved character must
    be escaped with a backslash.
    """
    problems, bold_open, i = [], False, 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            if i + 1 >= len(text) or text[i + 1] not in MARKDOWN_V2_SPECIAL:
                problems.append(f"stray backslash at {i}")
            i += 2
            continue
        if char == "*":
            bold_open = not bold_open
        elif char in MARKDOWN_V2_SPECIAL:
            problems.append(f"unescaped {char!r} at {i}")
        i += 1
    if bold_open:
        problems.append("unclosed bold")
    return problems


def day(date: str, status: str = "ScheduleApplies", outages=()) -> dict:
    """Build one day the way the API returns it; outages are (start, end) minutes."""
    slots, cursor = [], 0
    for start, end in outages:
        if start > cursor:
            slots.append({"start": cursor, "end": start, "type": "NotPlanned"})
        slots.append({"start": start, "end": end, "type": "Definite"})
        cursor = end
    if cursor < 1440 and status != "EmergencyShutdowns":
        slots.append({"start": cursor, "end": 1440, "type": "NotPlanned"})
    return {"slots": slots, "date": f"{date}T00:00:00+02:00", "status": status}


def emergency(date: str) -> dict:
    """A day under emergency shutdowns: no slots at all."""
    return day(date, "EmergencyShutdowns")


def waiting(date: str) -> dict:
    """A day whose schedule isn't published yet: one placeholder slot."""
    return day(date, "WaitingForSchedule")


def update(updated_on: str, today: dict, tomorrow: dict) -> schedule.ScheduleData:
    return schedule.ScheduleData(today=today, tomorrow=tomorrow, updated_on=updated_on)


@dataclass
class Post:
    text: str
    parse_mode: str
    at: datetime

    @property
    def kind(self) -> str:
        if "✅ Аварійні відключення скасовано" in self.text:
            return "cancelled"
        if "⚠️ Аварійні відключення" in self.text:
            return "emergency"
        return "schedule"


class FakeTelegram:
    """Stands in for the Telegram chat and records what the bot posts."""

    def __init__(self, test):
        self.test = test
        self.posts = []
        self.attempts = 0
        self.fail_sends = False

    def send(self, message, parse_mode=None):
        self.attempts += 1
        if self.fail_sends:
            return False
        self.posts.append(Post(message, parse_mode, self.test.now))
        return True


class MemoryStore:
    def __init__(self):
        self.outages = []  # (time, status)
        self.tracker = []  # updatedOn values the bot accepted
        self.periods = []  # [started_at, ended_at]


class MemoryOutageRepository:
    def __init__(self, store):
        self.store = store

    def initialize_table(self):
        pass

    def clear_schedule_between(self, start_time, end_time):
        self.store.outages = [
            row for row in self.store.outages if not start_time <= row[0] < end_time
        ]

    def insert_schedule_entries(self, schedule_entries):
        self.store.outages.extend((time, status) for status, time in schedule_entries)

    def get_schedule_between(self, start, end):
        return sorted(row for row in self.store.outages if start <= row[0] <= end)


class MemoryTrackerRepository:
    def __init__(self, store):
        self.store = store

    def initialize_table(self):
        pass

    def has_schedule_changed(self, new_datetime_str):
        if not self.store.tracker:
            return True
        return datetime.fromisoformat(new_datetime_str) > self.store.tracker[-1]

    def save_last_updated_time(self, datetime_str):
        self.store.tracker.append(datetime.fromisoformat(datetime_str))


class MemoryEmergencyRepository:
    """Follows EmergencyPeriodRepository, including its one-open-period rule."""

    def __init__(self, store):
        self.store = store

    def initialize_table(self):
        pass

    def _open(self):
        return [period for period in self.store.periods if period[1] is None]

    def has_open_period(self):
        return bool(self._open())

    def open_period(self, started_at):
        if self._open():  # the database's unique index, not the caller's check
            return False
        self.store.periods.append([started_at, None])
        return True

    def close_open_period(self, ended_at):
        for period in self._open():
            period[1] = ended_at
            return True
        return False


class MemoryBackend:
    """Keeps the bot's tables in memory."""

    name = "memory"

    def __init__(self):
        self.store = MemoryStore()

    def reset(self):
        self.store = MemoryStore()

    def database_manager(self):
        return None

    def install(self, manager):
        manager.outage_repo = MemoryOutageRepository(self.store)
        manager.tracker_repo = MemoryTrackerRepository(self.store)
        manager.emergency_repo = MemoryEmergencyRepository(self.store)

    def periods(self):
        """(started_at, ended_at) of every emergency period, oldest first."""
        return [tuple(period) for period in self.store.periods]

    def tracker(self):
        return list(self.store.tracker)

    def seed_open_period(self, started_at):
        self.store.periods.append([started_at, None])


class PostgresBackend:
    """Runs the bot's real repositories against a scratch PostgreSQL database."""

    name = "postgres"
    TABLES = ("outage_schedule", "schedule_update_tracker", "emergency_period")

    def __init__(self):
        name = os.environ["TEST_DB_NAME"]
        if not name.startswith(SCRATCH_PREFIX):
            raise RuntimeError(f"refusing to run tests against database {name!r}")
        self.db = db.DatabaseManager(
            db.DatabaseConfig(
                host=os.environ["TEST_DB_HOST"],
                port=int(os.environ["TEST_DB_PORT"]),
                database=name,
                user=os.environ["TEST_DB_USER"],
                password=os.environ["TEST_DB_PASSWORD"],
            )
        )
        connected_to = self.db.execute_query("SELECT current_database()", fetch=True)
        if connected_to[0][0] != name:
            raise RuntimeError(f"connected to {connected_to[0][0]!r}, not {name!r}")

    @staticmethod
    def available() -> bool:
        return bool(os.environ.get("TEST_DB_NAME"))

    def reset(self):
        for table in self.TABLES:
            self.db.execute_query(f"DROP TABLE IF EXISTS {table}")

    def database_manager(self):
        return self.db

    def install(self, manager):
        # The real startup path: creates the tables if they are missing
        manager.initialize_database()

    def periods(self):
        return self.db.execute_query(
            "SELECT started_at, ended_at FROM emergency_period ORDER BY id",
            fetch=True,
        )

    def tracker(self):
        rows = self.db.execute_query(
            "SELECT last_updated FROM schedule_update_tracker ORDER BY id", fetch=True
        )
        return [row[0] for row in rows]

    def seed_open_period(self, started_at):
        # The statement used at an upgrade while an emergency is already on
        self.db.execute_query(
            "INSERT INTO emergency_period (started_at) VALUES (%s)", (started_at,)
        )


class BotTestCase(unittest.TestCase):
    """Runs a ScheduleManager against a test backend, fake Telegram and fake clock."""

    backend_class = MemoryBackend
    start = datetime(2026, 3, 10, 12, 0, tzinfo=KYIV)

    def setUp(self):
        if self.backend_class is PostgresBackend and not PostgresBackend.available():
            self.skipTest("no scratch PostgreSQL database configured")
        LOG.clear()
        self.now = self.start
        self.backend = self.backend_class()
        self.backend.reset()
        self.telegram = FakeTelegram(self)
        test = self

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return test.now.astimezone(tz)

        for name, replacement in (
            ("datetime", FakeDateTime),
            ("send_telegram_message", self.telegram.send),
            ("get_database_manager", self.backend.database_manager),
        ):
            patcher = mock.patch.object(schedule, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.bot = self.start_bot()

    def start_bot(self):
        """Start the bot as a new process would: empty memory, same database."""
        manager = schedule.ScheduleManager(25, 902, GROUP_ID, 5)
        self.backend.install(manager)
        manager.post_limiter.clock = lambda: self.now.timestamp()
        return manager

    def at(self, minutes: float) -> str:
        """Move the clock to `minutes` after the start; returns it as updatedOn."""
        self.now = self.start + timedelta(minutes=minutes)
        return self.now.astimezone(timezone.utc).isoformat(timespec="seconds")

    def poll(self, response, bot=None) -> list:
        """Let the bot see one API response; returns the posts it made."""
        bot = bot or self.bot
        before = len(self.telegram.posts)
        bot.fetcher.fetch_schedule = lambda: response
        bot.update_and_notify()
        return self.telegram.posts[before:]

    def kinds(self, posts) -> list:
        return [post.kind for post in posts]
