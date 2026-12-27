"""How the bot announces emergency shutdowns starting and ending."""

import unittest
from datetime import datetime, timezone
from unittest import mock

from tests.support import (
    LOG,
    BotTestCase,
    PostgresBackend,
    day,
    emergency,
    markdown_v2_problems,
    schedule,
    update,
    waiting,
)

D1, D2, D3, D4 = "2026-03-10", "2026-03-11", "2026-03-12", "2026-03-13"
MORNING = [(360, 600)]  # 06:00-10:00, already over when the tests start at 12:00
EVENING = [(1080, 1320)]  # 18:00-22:00
AFTERNOON = [(900, 1200)]  # 15:00-20:00
HEADER = "🗓️ Графік відключень, 1\\.1 група\n🔄 Оновлено: 10\\.03\\.2026 "
STARTED = "\n\n⚠️ Аварійні відключення\n▪️ Графік тимчасово не діє"
CANCELLED = "\n\n✅ Аварійні відключення скасовано\n▪️ Графік знову діє"
ON_HOLD = "Post limit reached, updates are on hold until it clears."


def utc(hour, minute):
    return datetime(2026, 3, 10, hour, minute, tzinfo=timezone.utc)


class EmergencyScenarios:
    """Scenarios shared by the in-memory and the PostgreSQL runs."""

    def scheduled(self, minutes, today_outages=EVENING, tomorrow=None):
        """The API publishes a normal schedule `minutes` after the start."""
        return update(
            self.at(minutes), day(D1, outages=today_outages), tomorrow or waiting(D2)
        )

    def in_emergency(self, minutes, first_day=D1, second_day=D2):
        """The API reports emergency shutdowns `minutes` after the start."""
        return update(self.at(minutes), emergency(first_day), emergency(second_day))

    # --- starting -----------------------------------------------------------

    def test_emergency_is_announced_when_it_starts(self):
        self.assertEqual(self.kinds(self.poll(self.scheduled(0))), ["schedule"])

        posts = self.poll(self.in_emergency(30))

        self.assertEqual(self.kinds(posts), ["emergency"])
        self.assertEqual(posts[0].text, HEADER + "12:30" + STARTED)
        self.assertEqual(posts[0].parse_mode, "MarkdownV2")
        self.assertEqual(self.backend.periods(), [(utc(10, 30), None)])

    def test_continuing_emergency_is_not_announced_again(self):
        self.poll(self.in_emergency(0))

        # Republished the same day, then on each following day: the previous
        # version of the bot repeated the warning every time the dates moved on
        self.assertEqual(self.poll(self.in_emergency(60)), [])
        self.assertEqual(self.poll(self.in_emergency(24 * 60, D2, D3)), [])
        self.assertEqual(self.poll(self.in_emergency(48 * 60, D3, D4)), [])

        self.assertEqual(self.kinds(self.telegram.posts), ["emergency"])
        self.assertEqual(self.backend.periods(), [(utc(10, 0), None)])

    def test_dates_rolling_over_without_an_update_post_nothing(self):
        first = self.in_emergency(0)
        self.poll(first)

        self.at(13 * 60)  # past midnight; the API moves the dates, not updatedOn
        rolled_over = update(first.updated_on, emergency(D2), emergency(D3))

        self.assertEqual(self.poll(rolled_over), [])

    def test_emergency_today_with_a_schedule_for_tomorrow(self):
        posts = self.poll(update(self.at(0), emergency(D1), day(D2, outages=EVENING)))
        self.assertEqual(self.kinds(posts), ["emergency", "schedule"])

        # The emergency day passes; the schedule posted earlier applies again
        posts = self.poll(
            update(self.at(13 * 60), day(D2, outages=EVENING), waiting(D3))
        )
        self.assertEqual(self.kinds(posts), ["cancelled"])

    def test_emergency_for_tomorrow_only(self):
        posts = self.poll(update(self.at(0), day(D1, outages=EVENING), emergency(D2)))
        self.assertEqual(self.kinds(posts), ["emergency", "schedule"])

        # Tomorrow gets a schedule after all
        posts = self.poll(
            update(self.at(60), day(D1, outages=EVENING), day(D2, outages=MORNING))
        )
        self.assertEqual(self.kinds(posts), ["cancelled", "schedule"])

    # --- ending -------------------------------------------------------------

    def test_end_is_announced_even_if_the_schedule_is_unchanged(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))

        # The very same schedule is back: the previous version posted nothing
        posts = self.poll(self.scheduled(90))

        self.assertEqual(self.kinds(posts), ["cancelled"])
        self.assertEqual(posts[0].text, HEADER + "13:30" + CANCELLED)
        self.assertEqual(posts[0].parse_mode, "MarkdownV2")

    def test_end_with_a_new_schedule_posts_the_notice_and_then_the_schedule(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))

        posts = self.poll(self.scheduled(90, today_outages=AFTERNOON))

        self.assertEqual(self.kinds(posts), ["cancelled", "schedule"])
        self.assertEqual(posts[0].text, HEADER + "13:30" + CANCELLED)
        self.assertEqual(
            posts[1].text,
            HEADER + "13:30\n\nна *10\\.03\\.2026*\n▪️ 15:00 \\- 20:00  \\[5 год\\.\\]",
        )

    def test_end_notice_carries_the_update_time_saved_in_the_database(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))
        ended = self.scheduled(90)
        self.at(97)  # the bot sees the update seven minutes after it was published

        (post,) = self.poll(ended)

        self.assertEqual(post.text, HEADER + "13:30" + CANCELLED)
        self.assertEqual(self.backend.tracker()[-1], utc(11, 30))
        self.assertEqual(self.backend.periods(), [(utc(10, 30), utc(11, 30))])

    def test_emergency_can_start_again_after_it_ended(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))
        self.poll(self.scheduled(60))

        posts = self.poll(self.in_emergency(120))

        self.assertEqual(self.kinds(posts), ["emergency"])
        self.assertEqual(self.kinds(self.poll(self.scheduled(180))), ["cancelled"])
        self.assertEqual(
            self.kinds(self.telegram.posts),
            ["schedule", "emergency", "cancelled", "emergency", "cancelled"],
        )
        self.assertEqual(
            self.backend.periods(),
            [(utc(10, 30), utc(11, 0)), (utc(12, 0), utc(13, 0))],
        )

    # --- restarts and upgrades ----------------------------------------------

    def test_restart_during_emergency_stays_quiet(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))

        self.bot = self.start_bot()

        self.assertEqual(self.poll(self.in_emergency(60)), [])
        self.assertEqual(self.kinds(self.poll(self.scheduled(120))), ["cancelled"])

    def test_restart_after_the_end_stays_quiet(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))
        ended = self.scheduled(60)
        self.poll(ended)

        self.bot = self.start_bot()

        self.assertEqual(self.poll(ended), [])
        self.assertEqual(self.poll(self.scheduled(90)), [])

    def test_emergency_announced_by_the_previous_version(self):
        # At the upgrade an emergency is already on and the chat was told by the
        # old version, so the period is recorded by hand
        self.backend.seed_open_period(
            datetime(2026, 3, 8, 21, 41, 49, tzinfo=timezone.utc)
        )

        self.assertEqual(self.poll(self.in_emergency(0)), [])
        self.assertEqual(self.poll(self.in_emergency(600, D1, D2)), [])

        posts = self.poll(self.scheduled(700))
        self.assertEqual(self.kinds(posts), ["cancelled", "schedule"])
        self.assertEqual(self.backend.periods()[0][1], utc(21, 40))

    # --- things that must never cause repeats -------------------------------

    def test_polling_the_same_response_posts_nothing(self):
        started = self.in_emergency(0)
        self.poll(started)
        for _ in range(100):
            self.poll(started)
        self.assertEqual(self.kinds(self.telegram.posts), ["emergency"])

        ended = self.scheduled(60)
        self.poll(ended)
        for _ in range(100):
            self.poll(ended)
        self.assertEqual(
            self.kinds(self.telegram.posts), ["emergency", "cancelled", "schedule"]
        )

    def test_stale_responses_change_nothing(self):
        before, during, after = (
            self.scheduled(0),
            self.in_emergency(60),
            self.scheduled(120),
        )
        self.assertEqual(self.kinds(self.poll(before)), ["schedule"])
        self.assertEqual(self.kinds(self.poll(during)), ["emergency"])

        # The API alternates between an old cached answer and the current one
        for _ in range(100):
            self.assertEqual(self.poll(before), [])
            self.assertEqual(self.poll(during), [])
        self.assertEqual(self.backend.periods(), [(utc(11, 0), None)])

        self.assertEqual(self.kinds(self.poll(after)), ["cancelled"])
        for _ in range(100):
            self.assertEqual(self.poll(during), [])
            self.assertEqual(self.poll(after), [])

        self.assertEqual(self.telegram.attempts, 3)
        self.assertEqual(self.backend.periods(), [(utc(11, 0), utc(12, 0))])

    def test_no_response_posts_nothing(self):
        self.assertEqual(self.poll(None), [])
        self.assertIn("No schedule data available.", LOG)

    def test_failed_emergency_post_is_not_retried(self):
        self.telegram.fail_sends = True
        self.assertEqual(self.poll(self.in_emergency(0)), [])
        self.telegram.fail_sends = False

        for minutes in (5, 10, 15):
            self.assertEqual(self.poll(self.in_emergency(minutes)), [])
        self.assertEqual(self.telegram.attempts, 1)

        # The end is still announced
        posts = self.poll(self.scheduled(60))
        self.assertEqual(self.kinds(posts), ["cancelled", "schedule"])

    def test_failed_end_post_is_not_retried(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))
        self.telegram.fail_sends = True
        ended = self.scheduled(60)
        self.assertEqual(self.poll(ended), [])
        self.telegram.fail_sends = False

        self.assertEqual(self.poll(ended), [])
        self.assertEqual(self.poll(self.scheduled(90)), [])

        self.assertEqual(self.telegram.attempts, 3)
        self.assertEqual(self.backend.periods(), [(utc(10, 30), utc(11, 0))])

    def test_nothing_is_posted_if_the_start_cannot_be_recorded(self):
        with mock.patch.object(
            self.bot.emergency_repo, "open_period", side_effect=RuntimeError("db down")
        ):
            self.assertEqual(self.poll(self.in_emergency(0)), [])
        self.assertEqual(self.telegram.attempts, 0)
        self.assertIn("Error in update_and_notify: db down", LOG)

        # Once the database works again the next update is announced
        self.assertEqual(self.kinds(self.poll(self.in_emergency(10))), ["emergency"])

    def test_nothing_is_posted_if_the_end_cannot_be_recorded(self):
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(30))
        with mock.patch.object(
            self.bot.emergency_repo,
            "close_open_period",
            side_effect=RuntimeError("db down"),
        ):
            failed = self.poll(self.scheduled(60, today_outages=AFTERNOON))
        self.assertEqual(failed, [])
        self.assertEqual(self.telegram.attempts, 2)

        # The next update announces the end, and the schedule the failed one brought
        posts = self.poll(self.scheduled(70, today_outages=AFTERNOON))
        self.assertEqual(self.kinds(posts), ["cancelled", "schedule"])

    def test_second_bot_on_the_same_database_does_not_repeat_posts(self):
        first, second = self.bot, self.start_bot()

        # Both bots see the update before either has recorded anything
        started = self.in_emergency(0)
        self.assertEqual(self.kinds(self.poll(started, first)), ["emergency"])
        with (
            mock.patch.object(
                second.tracker_repo, "has_schedule_changed", return_value=True
            ),
            mock.patch.object(
                second.emergency_repo, "has_open_period", return_value=False
            ),
        ):
            self.assertEqual(self.poll(started, second), [])
        self.assertEqual(len(self.backend.periods()), 1)

        ended = self.scheduled(60)
        self.assertEqual(self.kinds(self.poll(ended, first)), ["cancelled", "schedule"])
        with (
            mock.patch.object(
                second.tracker_repo, "has_schedule_changed", return_value=True
            ),
            mock.patch.object(
                second.emergency_repo, "has_open_period", return_value=True
            ),
        ):
            self.assertEqual(self.poll(ended, second), [])
        self.assertEqual(
            self.kinds(self.telegram.posts), ["emergency", "cancelled", "schedule"]
        )

    # --- ordinary schedule posts --------------------------------------------

    def test_schedule_posts_work_as_before(self):
        self.assertEqual(self.kinds(self.poll(self.scheduled(0))), ["schedule"])
        self.assertEqual(self.poll(self.scheduled(10)), [])  # republished unchanged
        changed = self.scheduled(20, today_outages=AFTERNOON)
        self.assertEqual(self.kinds(self.poll(changed)), ["schedule"])
        with_tomorrow = self.scheduled(
            30, today_outages=AFTERNOON, tomorrow=day(D2, outages=MORNING)
        )
        posts = self.poll(with_tomorrow)
        self.assertEqual(self.kinds(posts), ["schedule"])
        self.assertEqual(
            posts[0].text,
            HEADER
            + "12:30\n\nна *10\\.03\\.2026*\n▪️ 15:00 \\- 20:00  \\[5 год\\.\\]\n"
            + "\nна *11\\.03\\.2026*\n▪️ 06:00 \\- 10:00  \\[4 год\\.\\]",
        )
        self.assertEqual(self.backend.periods(), [])

    # --- the safety limit ---------------------------------------------------

    def test_post_limit_puts_updates_on_hold_and_then_catches_up(self):
        self.bot.post_limiter.per_hour = 6
        self.poll(self.scheduled(0))
        # The API flips between emergency and schedule every minute
        for minute in range(1, 40):
            flipped = minute % 2 == 1
            latest = self.in_emergency(minute) if flipped else self.scheduled(minute)
            self.poll(latest)

        # Processing stopped while one more update's posts still fitted the limit
        self.assertEqual(
            self.kinds(self.telegram.posts),
            ["schedule", "emergency", "cancelled", "emergency", "cancelled"],
        )
        self.assertEqual(LOG.count(ON_HOLD), 1)
        # Updates on hold leave no trace, so they are still new later
        self.assertEqual(len(self.backend.tracker()), 5)

        # The chat was last told the schedule applies, but the emergency is on.
        # Once the limit clears, the very same answer is announced.
        self.at(61)
        self.assertEqual(self.kinds(self.poll(latest)), ["emergency"])
        self.assertEqual(self.poll(latest), [])

    def test_post_limit_holds_back_an_update_as_a_whole(self):
        self.bot.post_limiter.per_hour = 3
        self.poll(self.scheduled(0))
        self.poll(self.in_emergency(10))

        # Ending the emergency takes two posts here and only one fits the limit
        ended = self.scheduled(20, today_outages=AFTERNOON)
        self.assertEqual(self.poll(ended), [])
        self.assertIn(ON_HOLD, LOG)
        self.assertEqual(self.backend.periods(), [(utc(10, 10), None)])

        # An hour after the first post both go out
        self.at(60)
        self.assertEqual(self.kinds(self.poll(ended)), ["cancelled", "schedule"])
        self.assertEqual(self.backend.periods(), [(utc(10, 10), utc(10, 20))])


class MemoryEmergencyScenarios(EmergencyScenarios, BotTestCase):
    pass


class PostgresEmergencyScenarios(EmergencyScenarios, BotTestCase):
    backend_class = PostgresBackend


class MessageFormatTest(BotTestCase):
    """Every text the bot can post must be valid Telegram MarkdownV2."""

    def test_all_posts_are_valid_markdown(self):
        for group_id in ("1.1", "40.2", "3-2", "A_1!"):
            with self.subTest(group_id=group_id):
                self.setUp()
                self.bot.message_builder.group_id = group_id
                self.poll(update(self.at(0), day(D1, outages=EVENING), waiting(D2)))
                self.poll(update(self.at(60), emergency(D1), emergency(D2)))
                self.poll(
                    update(self.at(120), day(D1), day(D2, outages=MORNING + EVENING))
                )
                self.poll(update(self.at(180), emergency(D1), emergency(D2)))
                self.poll(update(self.at(240), day(D1), waiting(D2)))

                self.assertEqual(
                    self.kinds(self.telegram.posts),
                    [
                        "schedule",
                        "emergency",
                        "cancelled",
                        "schedule",
                        "emergency",
                        "cancelled",
                    ],
                )
                for post in self.telegram.posts:
                    self.assertEqual(markdown_v2_problems(post.text), [], post.text)
                self.doCleanups()


class HardStopTest(BotTestCase):
    def test_no_post_gets_past_the_limit(self):
        limiter = self.bot.post_limiter
        self.assertEqual(
            (limiter.per_hour, limiter.per_day),
            (schedule.MAX_POSTS_PER_HOUR, schedule.MAX_POSTS_PER_DAY),
        )

        for _ in range(schedule.MAX_POSTS_PER_HOUR + 3):
            self.bot._post("text")

        self.assertEqual(len(self.telegram.posts), schedule.MAX_POSTS_PER_HOUR)
        self.assertEqual(LOG.count("Post limit reached, message not sent."), 3)


class PostLimiterTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.limiter = schedule.PostLimiter(3, 5, clock=lambda: self.now)

    def post(self, at):
        self.now = at
        allowed = self.limiter.can_post()
        if allowed:
            self.limiter.record()
        return allowed

    def test_hourly_limit_is_a_rolling_window(self):
        self.assertEqual(
            [self.post(at) for at in (0, 600, 1200, 1800)], [True, True, True, False]
        )
        self.assertFalse(self.post(3599))
        self.assertTrue(self.post(3600))  # the first post is now an hour old
        self.assertFalse(self.post(3601))
        self.assertTrue(self.post(4200))

    def test_daily_limit_is_a_rolling_window(self):
        hours = [self.post(hour * 3600) for hour in range(7)]
        self.assertEqual(hours, [True] * 5 + [False] * 2)
        self.assertFalse(self.post(86399))
        self.assertTrue(self.post(86400))  # the first post is now a day old

    def test_blocked_attempts_are_not_counted(self):
        for at in range(3):
            self.post(at)
        for at in range(3, 1000):
            self.assertFalse(self.post(at))
        self.assertTrue(self.post(3600))

    def test_room_for_several_posts(self):
        self.assertTrue(self.limiter.can_post(3))
        self.assertFalse(self.limiter.can_post(4))
        self.post(0)
        self.assertTrue(self.limiter.can_post(2))
        self.assertFalse(self.limiter.can_post(3))

        for hour in (2, 4, 6):
            self.post(hour * 3600)
        self.now = 8 * 3600  # four posts in the last day, none in the last hour
        self.assertTrue(self.limiter.can_post(1))
        self.assertFalse(self.limiter.can_post(2))


if __name__ == "__main__":
    unittest.main()
