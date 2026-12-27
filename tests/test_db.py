"""The emergency period table, against a real PostgreSQL database.

These tests only run when a scratch database is configured (see support.py).
"""

import unittest
from datetime import datetime, timedelta, timezone

import psycopg

from tests.support import PostgresBackend, db

STARTED = datetime(2026, 3, 10, 10, 30, tzinfo=timezone.utc)
ENDED = STARTED + timedelta(hours=5)


@unittest.skipUnless(
    PostgresBackend.available(), "no scratch PostgreSQL database configured"
)
class EmergencyPeriodRepositoryTest(unittest.TestCase):
    def setUp(self):
        self.backend = PostgresBackend()
        self.backend.reset()
        self.repo = db.EmergencyPeriodRepository(self.backend.db)
        self.repo.initialize_table()

    def test_no_period_is_open_at_first(self):
        self.assertFalse(self.repo.has_open_period())

    def test_open_period_is_saved(self):
        self.assertTrue(self.repo.open_period(STARTED))

        # A new repository reads through a new connection: the row was committed
        self.assertTrue(db.EmergencyPeriodRepository(self.backend.db).has_open_period())
        self.assertEqual(self.backend.periods(), [(STARTED, None)])

    def test_only_one_period_can_be_open(self):
        self.assertTrue(self.repo.open_period(STARTED))

        self.assertFalse(self.repo.open_period(STARTED + timedelta(minutes=5)))
        self.assertEqual(self.backend.periods(), [(STARTED, None)])

    def test_database_rejects_a_second_open_period(self):
        self.repo.open_period(STARTED)

        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.backend.seed_open_period(STARTED + timedelta(minutes=5))

    def test_close_ends_the_period_and_allows_a_new_one(self):
        self.repo.open_period(STARTED)

        self.assertTrue(self.repo.close_open_period(ENDED))

        self.assertFalse(
            db.EmergencyPeriodRepository(self.backend.db).has_open_period()
        )
        self.assertEqual(self.backend.periods(), [(STARTED, ENDED)])
        self.assertTrue(self.repo.open_period(ENDED + timedelta(hours=1)))
        self.assertTrue(self.repo.has_open_period())
        self.assertEqual(len(self.backend.periods()), 2)

    def test_close_without_an_open_period_changes_nothing(self):
        self.assertFalse(self.repo.close_open_period(ENDED))

        self.repo.open_period(STARTED)
        self.repo.close_open_period(ENDED)
        self.assertFalse(self.repo.close_open_period(ENDED + timedelta(hours=1)))
        self.assertEqual(self.backend.periods(), [(STARTED, ENDED)])

    def test_times_keep_their_instant_whatever_the_offset(self):
        kyiv_time = datetime.fromisoformat("2026-03-10T12:30:00+02:00")

        self.repo.open_period(kyiv_time)

        self.assertEqual(self.backend.periods(), [(STARTED, None)])

    def test_initializing_again_keeps_existing_rows(self):
        manager_tables = (
            db.OutageScheduleRepository(self.backend.db),
            db.ScheduleUpdateTrackerRepository(self.backend.db),
        )
        for repository in manager_tables:
            repository.initialize_table()
        manager_tables[1].save_last_updated_time("2026-03-10T10:30:00+00:00")
        self.repo.open_period(STARTED)

        for _ in range(2):
            for repository in (*manager_tables, self.repo):
                repository.initialize_table()

        self.assertEqual(self.backend.periods(), [(STARTED, None)])
        self.assertEqual(self.backend.tracker(), [STARTED])

    def test_execute_returning_commits(self):
        rows = self.backend.db.execute_returning(
            "INSERT INTO emergency_period (started_at) VALUES (%s) RETURNING id",
            (STARTED,),
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(len(self.backend.periods()), 1)

    def test_stale_check_uses_the_latest_saved_time(self):
        tracker = db.ScheduleUpdateTrackerRepository(self.backend.db)
        tracker.initialize_table()
        self.assertTrue(tracker.has_schedule_changed("2026-03-10T10:30:00+00:00"))
        tracker.save_last_updated_time("2026-03-10T10:30:00+00:00")

        self.assertFalse(tracker.has_schedule_changed("2026-03-10T10:30:00+00:00"))
        self.assertFalse(tracker.has_schedule_changed("2026-03-10T09:00:00+00:00"))
        self.assertTrue(tracker.has_schedule_changed("2026-03-10T10:30:01+00:00"))


if __name__ == "__main__":
    unittest.main()
