"""Random sequences of API answers, checked against a simple model of the rules."""

import random
from datetime import datetime, timedelta, timezone

from tests.support import BotTestCase, day, emergency, schedule, update, waiting

OUTAGES = (
    [],
    [(360, 600)],
    [(1080, 1320)],
    [(360, 600), (1080, 1320)],
    [(0, 240), (900, 1200)],
)
SHAPES = (
    "emergency",
    "today",
    "both",
    "emergency today",
    "emergency tomorrow",
    "tomorrow only",
)


class FuzzTest(BotTestCase):
    def run_sequence(self, seed: int, steps: int = 120) -> list:
        """Feed random answers to the bot.

        Returns (new, held, expected, posted) per answer: whether its updatedOn
        was newer than anything the bot had recorded, whether the bot left it
        unprocessed all the same, what the rules say should be posted when
        nothing is held back, and what the bot posted.
        """
        rng = random.Random(seed)
        results, fresh_stamps = [], []
        minutes, day_index, announced, stored = 0, 0, False, {}

        for _ in range(steps):
            minutes += rng.randint(1, 90)
            self.now = self.start + timedelta(minutes=minutes)
            if rng.random() < 0.1:
                day_index += 1
            today = (self.start.date() + timedelta(days=day_index)).isoformat()
            tomorrow = (self.start.date() + timedelta(days=day_index + 1)).isoformat()

            shape = rng.choices(SHAPES, weights=(30, 30, 30, 5, 5, 5))[0]
            if shape == "emergency":
                days = (emergency(today), emergency(tomorrow))
            elif shape == "today":
                days = (day(today, outages=rng.choice(OUTAGES)), waiting(tomorrow))
            elif shape == "both":
                days = (
                    day(today, outages=rng.choice(OUTAGES)),
                    day(tomorrow, outages=rng.choice(OUTAGES)),
                )
            elif shape == "emergency today":
                days = (emergency(today), day(tomorrow, outages=rng.choice(OUTAGES)))
            elif shape == "emergency tomorrow":
                days = (day(today, outages=rng.choice(OUTAGES)), emergency(tomorrow))
            else:
                days = (waiting(today), day(tomorrow, outages=rng.choice(OUTAGES)))

            # A quarter of the answers are stale: an updatedOn seen before
            stale = bool(fresh_stamps) and rng.random() < 0.25
            stamp = rng.choice(fresh_stamps) if stale else minutes
            updated_on = (
                (self.start + timedelta(minutes=stamp))
                .astimezone(timezone.utc)
                .isoformat(timespec="seconds")
            )

            recorded = self.backend.tracker()
            new = not recorded or datetime.fromisoformat(updated_on) > recorded[-1]
            posted = self.kinds(self.poll(update(updated_on, *days)))
            held = new and len(self.backend.tracker()) == len(recorded)

            expected = []
            if not stale:
                fresh_stamps.append(minutes)
                emergency_now = shape.startswith("emergency")
                if emergency_now and not announced:
                    expected.append("emergency")
                elif announced and not emergency_now:
                    expected.append("cancelled")
                changed = False
                for day_data in days:
                    if (
                        day_data["status"] == "WaitingForSchedule"
                        or not day_data["slots"]
                    ):
                        continue
                    entries = [
                        (slot["start"], slot["type"]) for slot in day_data["slots"]
                    ]
                    if stored.get(day_data["date"]) != entries:
                        stored[day_data["date"]] = entries
                        changed = True
                if changed:
                    expected.append("schedule")
                announced = emergency_now
            results.append((new, held, expected, posted))
        return results

    def test_posts_follow_the_rules(self):
        for seed in range(300):
            self.setUp()
            self.bot.post_limiter.per_hour = self.bot.post_limiter.per_day = 10**9
            results = self.run_sequence(seed)
            for step, (new, held, expected, posted) in enumerate(results):
                self.assertEqual(posted, expected, f"seed {seed}, step {step}")
                self.assertFalse(held, f"seed {seed}, step {step}")
            self.doCleanups()

    def test_safety_limit_always_holds(self):
        held_back = 0
        for seed in range(300):
            self.setUp()
            results = self.run_sequence(seed)

            for step, (new, held, _, posted) in enumerate(results):
                if held or not new:
                    self.assertEqual(posted, [], f"seed {seed}, step {step}")
            held_back += sum(held for _, held, _, _ in results)

            # Once the limit has cleared, the next answer is processed in full
            self.now += timedelta(days=2)
            last_day = (self.now + timedelta(days=1)).date().isoformat()
            ends_in_emergency = seed % 2 == 0
            final = emergency(last_day) if ends_in_emergency else day(last_day)
            stamp = self.now.astimezone(timezone.utc).isoformat(timespec="seconds")
            self.poll(update(stamp, final, waiting(last_day)))
            self.assertEqual(
                self.bot.emergency_repo.has_open_period(), ends_in_emergency
            )

            times = [post.at for post in self.telegram.posts]
            for start in times:
                in_hour = sum(
                    1 for t in times if 0 <= (t - start).total_seconds() < 3600
                )
                in_day = sum(
                    1 for t in times if 0 <= (t - start).total_seconds() < 86400
                )
                self.assertLessEqual(
                    in_hour, schedule.MAX_POSTS_PER_HOUR, f"seed {seed}"
                )
                self.assertLessEqual(in_day, schedule.MAX_POSTS_PER_DAY, f"seed {seed}")

            # A warning is never repeated without an end in between, or vice versa
            transitions = [
                kind for kind in self.kinds(self.telegram.posts) if kind != "schedule"
            ]
            expected = (["emergency", "cancelled"] * len(transitions))[
                : len(transitions)
            ]
            self.assertEqual(transitions, expected, f"seed {seed}")
            if transitions:
                self.assertEqual(
                    transitions[-1] == "emergency", ends_in_emergency, f"seed {seed}"
                )
            self.doCleanups()

        # The sequences are busy enough to reach the limit, so it was exercised
        self.assertGreater(held_back, 1000)
