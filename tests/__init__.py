"""Tests for the bot. Run from the repository root:

    python -m unittest discover -s tests -t .

This file runs before any test module is imported. It replaces `config` with
a fake one and blocks network access, so the tests can never reach the real
database or the real Telegram chat, even where a real config.py exists.
"""

import sys
import types
from zoneinfo import ZoneInfo

import requests

KYIV = ZoneInfo("Europe/Kyiv")
GROUP_ID = "1.1"
TEST_TOKEN = "0:TEST-TOKEN"


def _install_fake_config() -> None:
    config = types.ModuleType("config")
    config.KYIV_TIMEZONE = KYIV
    config.CHECK_INTERVAL = 5
    config.REGION_ID, config.DSO_ID, config.GROUP_ID = 25, 902, GROUP_ID
    config.DB_HOST, config.DB_PORT = "db.invalid", 5432
    config.DB_NAME, config.DB_USER, config.DB_PASSWORD = "none", "none", "none"
    config.TELEGRAM_BOT_TOKEN, config.TELEGRAM_CHAT_ID = TEST_TOKEN, "0"
    sys.modules["config"] = config


def _network_blocked(*args, **kwargs):
    raise AssertionError("tests must not use the network")


_install_fake_config()
requests.sessions.Session.request = _network_blocked
