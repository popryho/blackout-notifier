"""Sending Telegram messages."""

import unittest
from datetime import datetime
from unittest import mock

import requests

from tests import KYIV, TEST_TOKEN
from tests.support import LOG, tg

API = f"https://api.telegram.org/bot{TEST_TOKEN}"


class FakeResponse:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text

    def raise_for_status(self):
        if self.status_code >= 400:
            # requests puts the full URL, token included, into the error text
            raise requests.HTTPError(
                f"{self.status_code} Client Error for url: {API}/sendMessage",
                response=self,
            )


class TelegramTest(unittest.TestCase):
    def setUp(self):
        LOG.clear()
        self.calls = []
        self.response = FakeResponse()
        self.hour = 12

        def fake_post(url, data=None, timeout=None, **kwargs):
            self.calls.append((url, data, timeout))
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

        test = self

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 3, 10, test.hour, 30, tzinfo=KYIV)

        for target, name, replacement in (
            (tg.requests, "post", fake_post),
            (tg, "datetime", FakeDateTime),
        ):
            patcher = mock.patch.object(target, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_token_not_logged(self):
        self.assertFalse([line for line in LOG if TEST_TOKEN in line], LOG)

    def test_send_posts_the_message(self):
        self.assertTrue(tg.send_telegram_message("text", parse_mode="MarkdownV2"))

        self.assertEqual(
            self.calls,
            [
                (
                    f"{API}/sendMessage",
                    {"chat_id": "0", "text": "text", "parse_mode": "MarkdownV2"},
                    tg.TELEGRAM_TIMEOUT,
                )
            ],
        )
        self.assertEqual(LOG, ["Telegram message sent successfully."])

    def test_send_is_silent_at_night_only(self):
        for hour, silent in ((6, True), (7, False), (22, False), (23, True)):
            self.hour = hour
            tg.send_telegram_message("text")
            self.assertEqual("disable_notification" in self.calls[-1][1], silent, hour)

    def test_rejected_message_returns_false_and_logs_the_reason(self):
        reason = '{"ok":false,"error_code":400,"description":"Bad Request: can\'t parse entities"}'
        self.response = FakeResponse(400, text=reason)

        self.assertFalse(tg.send_telegram_message("bad.", parse_mode="MarkdownV2"))

        self.assertEqual(LOG, [f"Failed to send Telegram message: HTTP 400: {reason}"])
        self.assert_token_not_logged()

    def test_network_error_returns_false_without_logging_the_token(self):
        self.response = requests.ConnectionError(
            f"Max retries exceeded with url: /bot{TEST_TOKEN}/sendMessage"
        )

        self.assertFalse(tg.send_telegram_message("text"))

        self.assertEqual(
            LOG,
            [
                "Failed to send Telegram message: "
                "Max retries exceeded with url: /bot<token>/sendMessage"
            ],
        )
        self.assert_token_not_logged()

    def test_timeout_returns_false(self):
        self.response = requests.ReadTimeout("Read timed out.")
        self.assertFalse(tg.send_telegram_message("text"))

    def test_escape_markdown_v2(self):
        self.assertEqual(
            tg.escape_markdown_v2("▪️ 18:00 - 22:00  [4 год.]"),
            "▪️ 18:00 \\- 22:00  \\[4 год\\.\\]",
        )


if __name__ == "__main__":
    unittest.main()
