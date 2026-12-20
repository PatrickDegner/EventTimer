import asyncio

import pytest

from helpers import ROOT, boss_timers_module


@pytest.fixture
def boss_module():
    return boss_timers_module


@pytest.fixture
def repo_root():
    return ROOT


@pytest.fixture
def cog(tmp_path):
    """Bare cog instance with all filesystem state redirected into tmp_path."""
    instance = boss_timers_module.BossTimers.__new__(boss_timers_module.BossTimers)
    instance.bot = None
    instance.boss_timers = {}
    instance.boss_command_channel_id = 0
    instance.allowed_boss_manager_role_ids = frozenset()
    instance.admin_web_owner_id = 42
    instance.admin_web_user_ids = frozenset()
    instance.admin_web_user_names = {}
    instance.static_events = {}
    instance.update_message_id = None
    instance.upcoming_message_id = None
    instance.last_update_event_key = None
    instance.UPDATE_MESSAGE_LOCKED = asyncio.Lock()
    instance.bot_settings_file = tmp_path / "bot_settings.json"
    instance.timers_file = tmp_path / "timers.json"
    instance.static_events_file = tmp_path / "events.json"
    instance.legacy_static_events_file = tmp_path / "static_events.json"
    instance.static_image_dir = tmp_path / "static_images"
    instance.legacy_boss_image_dir = tmp_path / "boss_images"
    instance.static_image_dir.mkdir(parents=True, exist_ok=True)
    return instance
