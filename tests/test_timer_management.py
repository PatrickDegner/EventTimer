"""Tests for timer persistence, editing, and event scheduling."""
import asyncio
import json
import time
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

BERLIN = ZoneInfo("Europe/Berlin")
NEW_YORK = ZoneInfo("America/New_York")


# --- timezone handling ---

def test_resolve_zone_returns_none_for_blank_names(boss_module):
    assert boss_module.resolve_zone(None) is None
    assert boss_module.resolve_zone("   ") is None


def test_resolve_zone_rejects_unknown_names(boss_module):
    with pytest.raises(ValueError, match="Unknown timezone"):
        boss_module.resolve_zone("Mars/Olympus_Mons")


def test_naive_to_timestamp_interprets_wall_clock_in_the_given_zone(boss_module):
    wall_clock = datetime(2026, 6, 15, 20, 0)
    berlin = boss_module.BossTimers._naive_to_timestamp(wall_clock, BERLIN)
    new_york = boss_module.BossTimers._naive_to_timestamp(wall_clock, NEW_YORK)

    # In June, Berlin is UTC+2 and New York is UTC-4.
    assert new_york - berlin == 6 * 3600


def test_wall_clock_at_converts_back_into_the_zone(boss_module):
    timestamp = datetime(2026, 6, 15, 20, 0, tzinfo=BERLIN).timestamp()
    assert boss_module.BossTimers._wall_clock_at(timestamp, BERLIN) == datetime(2026, 6, 15, 20, 0)
    assert boss_module.BossTimers._wall_clock_at(timestamp, NEW_YORK) == datetime(2026, 6, 15, 14, 0)


def test_parse_date_today_depends_on_the_zone(boss_module):
    # Kiritimati (UTC+14) and Midway (UTC-11) are 25 hours apart, so their
    # local calendar dates can never be the same.
    east = boss_module.BossTimers._parse_date("today", zone=ZoneInfo("Pacific/Kiritimati"))
    west = boss_module.BossTimers._parse_date("today", zone=ZoneInfo("Pacific/Midway"))
    assert east != west


def test_onetime_occurrence_honours_the_stored_event_timezone(cog):
    berlin_event = {"id": "a", "name": "E", "is_one_time": True, "date": "2099-06-15",
                    "time": "20:00", "timezone": "Europe/Berlin"}
    ny_event = dict(berlin_event, id="b", timezone="America/New_York")

    assert cog._get_next_occurrence(ny_event) - cog._get_next_occurrence(berlin_event) == 6 * 3600


def test_recurring_occurrence_honours_the_stored_event_timezone(cog):
    # Midday UTC, so "today at 20:00 local" is still ahead in both zones.
    after = datetime(2026, 6, 15, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    berlin_event = {"id": "a", "name": "E", "schedule": "daily", "time": "20:00",
                    "timezone": "Europe/Berlin"}
    ny_event = dict(berlin_event, id="b", timezone="America/New_York")

    berlin_ts = cog._get_next_occurrence(berlin_event, after=after)
    ny_ts = cog._get_next_occurrence(ny_event, after=after)

    assert cog._wall_clock_at(berlin_ts, BERLIN) == datetime(2026, 6, 15, 20, 0)
    assert cog._wall_clock_at(ny_ts, NEW_YORK) == datetime(2026, 6, 15, 20, 0)
    assert ny_ts - berlin_ts == 6 * 3600


def test_event_zone_falls_back_to_default_for_invalid_values(cog, boss_module):
    assert cog._event_zone({"timezone": "Nope/Nope"}) is boss_module.DEFAULT_ZONE
    assert cog._event_zone({}) is boss_module.DEFAULT_ZONE


def test_resolve_new_timestamp_uses_the_supplied_zone(cog):
    now = datetime(2026, 6, 15, 6, 0, tzinfo=BERLIN).timestamp()

    berlin_ts = cog._resolve_new_timestamp("20:00", now=now, zone=BERLIN)
    ny_ts = cog._resolve_new_timestamp("20:00", now=now, zone=NEW_YORK)

    assert cog._wall_clock_at(berlin_ts, BERLIN) == datetime(2026, 6, 15, 20, 0)
    assert cog._wall_clock_at(ny_ts, NEW_YORK) == datetime(2026, 6, 15, 20, 0)


def test_resolve_new_timestamp_duration_is_timezone_independent(cog):
    now = datetime(2026, 6, 15, 6, 0, tzinfo=BERLIN).timestamp()
    assert (
        cog._resolve_new_timestamp("1h30m", now=now, zone=BERLIN)
        == cog._resolve_new_timestamp("1h30m", now=now, zone=NEW_YORK)
    )


# --- duration parsing (used by /boss edit and the correction modal) ---

@pytest.mark.parametrize("text,expected", [
    ("90", 5400),
    ("45m", 2700),
    ("1h30m", 5400),
    ("1h 30m", 5400),
    ("2h5m10s", 7510),
    ("30s", 30),
    ("  1H30M  ", 5400),
])
def test_parse_duration_seconds_accepts_common_formats(boss_module, text, expected):
    assert boss_module.BossTimers._parse_duration_seconds(text) == expected


@pytest.mark.parametrize("text", ["", None, "abc", "1x", "1h30", "-5m", "0m", "25h"])
def test_parse_duration_seconds_rejects_invalid_input(boss_module, text):
    with pytest.raises(ValueError):
        boss_module.BossTimers._parse_duration_seconds(text)


@pytest.mark.parametrize("text,expected", [
    ("15h 26min", 15 * 3600 + 26 * 60),
    ("in 15 hours 26 minutes", 15 * 3600 + 26 * 60),
    ("1 Tag 21 Stunden 5 Minuten", 45 * 3600 + 5 * 60),
    ("in 1d21h5m", 45 * 3600 + 5 * 60),
    ("2 Wochen", 14 * 86400),
    ("через 15 часов 26 минут", 15 * 3600 + 26 * 60),
    ("через 1 день 21 час и 5 минут", 45 * 3600 + 5 * 60),
    ("через 1 д. 21 ч. 5 мин.", 45 * 3600 + 5 * 60),
    ("через 1д 21ч 5м", 45 * 3600 + 5 * 60),
    ("спустя 2 недели и 3 дня", 17 * 86400),
    ("через 1 час, 30 минут", 90 * 60),
    ("в течение 1,5 часа", 90 * 60),
    ("через примерно 15 минут", 15 * 60),
    ("approximately 1.5 hours", 90 * 60),
])
def test_parse_relative_event_duration_accepts_common_formats(boss_module, text, expected):
    assert boss_module.BossTimers._parse_relative_event_duration(text) == expected


@pytest.mark.parametrize("text", ["1 month", "15h 26", "0m", "-5h"])
def test_parse_relative_event_duration_rejects_invalid_input(boss_module, text):
    with pytest.raises(ValueError):
        boss_module.BossTimers._parse_relative_event_duration(text)


def test_parse_relative_event_duration_leaves_absolute_dates_unchanged(boss_module):
    assert boss_module.BossTimers._parse_relative_event_duration("2027-01-15") is None
    assert boss_module.BossTimers._parse_relative_event_duration("tomorrow") is None


# --- new time resolution (improvement 13) ---

def test_resolve_new_timestamp_handles_duration(cog):
    now = 1_700_000_000
    assert cog._resolve_new_timestamp("1h30m", now=now) == now + 5400


def test_resolve_new_timestamp_handles_clock_time_later_today(cog):
    from datetime import datetime
    now_dt = datetime(2026, 7, 12, 10, 0)
    resolved = cog._resolve_new_timestamp("20:00", now=now_dt.timestamp())
    assert resolved == int(datetime(2026, 7, 12, 20, 0).timestamp())


def test_resolve_new_timestamp_rolls_clock_time_to_tomorrow(cog):
    from datetime import datetime
    now_dt = datetime(2026, 7, 12, 22, 0)
    resolved = cog._resolve_new_timestamp("06:00", now=now_dt.timestamp())
    assert resolved == int(datetime(2026, 7, 13, 6, 0).timestamp())


def test_resolve_new_timestamp_handles_absolute_date_and_time(cog):
    from datetime import datetime
    resolved = cog._resolve_new_timestamp("2099-06-15 20:00", now=1_700_000_000)
    assert resolved == int(datetime(2099, 6, 15, 20, 0).timestamp())


def test_resolve_new_timestamp_rejects_past_absolute_date(cog):
    with pytest.raises(ValueError, match="past"):
        cog._resolve_new_timestamp("2000-01-01 20:00", now=time.time())


# --- timer editing (improvement 13) ---

def test_apply_timer_edit_moves_timer_to_new_timestamp(cog):
    cog.boss_timers = {1000: {"name": "Bellar", "sent_alert": True, "alert_seconds": 300}}

    timestamp, data, changes = cog._apply_timer_edit("bellar", new_timestamp=5000, now=1000)

    assert timestamp == 5000
    assert 1000 not in cog.boss_timers
    assert cog.boss_timers[5000] is data
    assert "spawn time" in changes


def test_apply_timer_edit_rearms_alert_when_moved_out_of_window(cog):
    cog.boss_timers = {1100: {"name": "Bellar", "sent_alert": True, "alert_seconds": 300}}

    _, data, _ = cog._apply_timer_edit("Bellar", new_timestamp=9000, now=1000)

    assert data["sent_alert"] is False


def test_apply_timer_edit_keeps_alert_flag_inside_window(cog):
    cog.boss_timers = {1100: {"name": "Bellar", "sent_alert": True, "alert_seconds": 300}}

    _, data, _ = cog._apply_timer_edit("Bellar", extra_informations="bring potions", now=1000)

    assert data["sent_alert"] is True
    assert data["extra_informations"] == "bring potions"


def test_apply_timer_edit_updates_alert_settings(cog):
    cog.boss_timers = {5000: {"name": "Bellar", "sent_alert": False, "alert_seconds": 300}}

    _, data, changes = cog._apply_timer_edit(
        "Bellar", alert_seconds=900, alert_mention="@@LW", now=1000
    )

    assert data["alert_seconds"] == 900
    assert data["alert_mention"] == "@LW"
    assert len(changes) == 2


def test_apply_timer_edit_targets_the_soonest_matching_timer(cog):
    cog.boss_timers = {
        9000: {"name": "Bellar", "sent_alert": False, "alert_seconds": 300},
        3000: {"name": "Bellar", "sent_alert": False, "alert_seconds": 300},
    }

    timestamp, _, _ = cog._apply_timer_edit("Bellar", alert_seconds=600, now=1000)

    assert timestamp == 3000
    assert cog.boss_timers[9000]["alert_seconds"] == 300


def test_apply_timer_edit_avoids_timestamp_collision(cog):
    cog.boss_timers = {
        1000: {"name": "Bellar", "sent_alert": False, "alert_seconds": 300},
        5000: {"name": "Other", "sent_alert": False, "alert_seconds": 300},
    }

    timestamp, _, _ = cog._apply_timer_edit("Bellar", new_timestamp=5000, now=1000)

    assert timestamp == 5001
    assert cog.boss_timers[5000]["name"] == "Other"


def test_apply_timer_edit_raises_for_unknown_boss(cog):
    cog.boss_timers = {1000: {"name": "Bellar", "sent_alert": False}}

    with pytest.raises(LookupError):
        cog._apply_timer_edit("Nobody", alert_seconds=600)


def test_apply_timer_edit_invalidates_update_message_cache(cog):
    cog.boss_timers = {1000: {"name": "Bellar", "sent_alert": False, "alert_seconds": 300}}
    cog.last_update_event_key = (1000, "Bellar", None)

    cog._apply_timer_edit("Bellar", alert_seconds=600, now=1)

    assert cog.last_update_event_key is None


def test_skip_static_occurrence_replaces_only_the_soonest_recurring_timer(cog, monkeypatch):
    event = {
        "id": "static-a",
        "name": "Megir",
        "schedule": "daily",
        "time": "20:00",
        "image": "data/static_images/megir.png",
    }
    one_time = {"id": "once", "name": "Megir", "is_one_time": True}
    cog.static_events = {"static-a": event, "once": one_time}
    cog.boss_timers = {
        1000: {"name": "Megir", "static_id": "static-a"},
        1500: {"name": "Megir", "static_id": "once"},
        2000: {"name": "Megir"},
        3000: {"name": "Megir", "static_id": "static-a"},
    }
    monkeypatch.setattr(cog, "_schedule_static_event", lambda static_event, after=None: 4000)

    skipped, following, selected_event = cog._skip_static_occurrence("  megir ")

    assert (skipped, following, selected_event) == (1000, 4000, event)
    assert 1000 not in cog.boss_timers
    assert {1500, 2000, 3000}.issubset(cog.boss_timers)
    assert event["skip_until"] == 1000
    saved = json.loads(cog.static_events_file.read_text(encoding="utf-8"))
    assert saved[0]["skip_until"] == 1000


def test_schedule_static_event_honours_persisted_skip_after_restart(cog, monkeypatch):
    event = {"id": "a", "name": "Megir", "image": "megir.png", "skip_until": 1000}
    seen_after = []

    def next_occurrence(static_event, after=None):
        seen_after.append(after)
        return 2000

    monkeypatch.setattr(cog, "_get_next_occurrence", next_occurrence)

    timestamp = cog._schedule_static_event(event)

    assert timestamp == 2000
    assert seen_after == [1000]
    assert cog.boss_timers[2000]["static_id"] == "a"


def test_skip_static_occurrence_rejects_normal_and_one_time_timers(cog):
    cog.static_events = {"once": {"id": "once", "name": "Megir", "is_one_time": True}}
    cog.boss_timers = {
        1000: {"name": "Megir"},
        2000: {"name": "Megir", "static_id": "once"},
    }

    with pytest.raises(LookupError, match="No recurring static timer"):
        cog._skip_static_occurrence("Megir")

    assert set(cog.boss_timers) == {1000, 2000}


def test_known_recurring_static_names_excludes_one_time_events(cog):
    cog.static_events = {
        "b": {"name": "Weekly Raid"},
        "a": {"name": "Daily Raid"},
        "once": {"name": "Launch", "is_one_time": True},
    }

    assert cog._known_recurring_static_names() == ["Daily Raid", "Weekly Raid"]


# --- persistence (improvement 7) ---

def test_save_and_load_timers_roundtrip(cog):
    future = int(time.time()) + 3600
    cog.boss_timers = {
        future: {
            "name": "Bellar",
            "image": "data/legacy_timer_image.png",
            "sent_alert": False,
            "alert_seconds": 600,
        }
    }
    cog._save_timers()

    cog.boss_timers = {}
    cog._load_timers()

    assert future in cog.boss_timers
    assert cog.boss_timers[future]["name"] == "Bellar"
    assert cog.boss_timers[future]["alert_seconds"] == 600


def test_load_timer_without_alert_uses_five_minute_default(cog):
    future = int(time.time()) + 3600
    cog.timers_file.write_text(
        json.dumps([{"timestamp": future, "name": "Legacy Boss"}]),
        encoding="utf-8",
    )

    cog._load_timers()

    assert cog.boss_timers[future]["alert_seconds"] == 300


def test_sent_alert_survives_a_restart(cog):
    """A timer alerted before a restart must not alert again afterwards."""
    future = int(time.time()) + 300
    cog.boss_timers = {future: {"name": "Bellar", "sent_alert": True, "alert_seconds": 600}}
    cog._save_timers()

    cog.boss_timers = {}
    cog._load_timers()

    restored = cog.boss_timers[future]
    # Still inside the alert window, so only the persisted flag stops a second ping.
    assert cog._should_alert_now(future, restored) is True
    assert restored["sent_alert"] is True


def test_save_timers_excludes_static_occurrences(cog):
    future = int(time.time()) + 3600
    cog.boss_timers = {
        future: {"name": "Static", "static_id": "abc", "sent_alert": False},
        future + 10: {"name": "Manual timer", "sent_alert": False},
    }
    cog._save_timers()

    with cog.timers_file.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    assert [entry["name"] for entry in payload] == ["Manual timer"]


def test_load_timers_skips_expired_entries(cog):
    past = int(time.time()) - 60
    future = int(time.time()) + 60
    cog.boss_timers = {past: {"name": "Old", "sent_alert": False}, future: {"name": "New", "sent_alert": False}}
    cog._save_timers()

    cog.boss_timers = {}
    cog._load_timers()

    assert [data["name"] for data in cog.boss_timers.values()] == ["New"]


def test_load_timers_compacts_expired_entries_on_disk(cog):
    past = int(time.time()) - 60
    future = int(time.time()) + 60
    cog.timers_file.write_text(
        json.dumps([
            {"timestamp": past, "name": "Old"},
            {"timestamp": future, "name": "New"},
            {"timestamp": future + 10, "name": "Static", "static_id": "abc"},
            {"name": "Malformed"},
        ]),
        encoding="utf-8",
    )

    cog._load_timers()

    with cog.timers_file.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    assert [entry["name"] for entry in payload] == ["New"]


def test_load_timers_leaves_a_clean_file_untouched(cog):
    future = int(time.time()) + 60
    raw = json.dumps([{"timestamp": future, "name": "New", "image": "data/a.png"}])
    cog.timers_file.write_text(raw, encoding="utf-8")

    cog._load_timers()

    # Unchanged formatting proves no rewrite happened.
    assert cog.timers_file.read_text(encoding="utf-8") == raw


def test_load_timers_normalizes_windows_paths(cog):
    future = int(time.time()) + 3600
    cog.timers_file.write_text(
        json.dumps([{"timestamp": future, "name": "Bellar", "image": r"data\shot.png"}]),
        encoding="utf-8",
    )

    cog._load_timers()

    assert cog.boss_timers[future]["image"] == "data/shot.png"


def test_load_timers_tolerates_corrupt_file(cog):
    cog.timers_file.write_text("{not json", encoding="utf-8")

    cog._load_timers()

    assert cog.boss_timers == {}


def test_delete_and_expiry_persist_remaining_timers(cog):
    future = int(time.time()) + 3600
    expired = int(time.time()) - 5
    cog.boss_timers = {
        future: {"name": "Keep", "sent_alert": False},
        expired: {"name": "Gone", "sent_alert": False},
    }

    asyncio.run(cog._cleanup_expired_timers())

    with cog.timers_file.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    assert [entry["name"] for entry in payload] == ["Keep"]


def test_save_timers_is_a_noop_without_a_configured_file(boss_module):
    instance = boss_module.BossTimers.__new__(boss_module.BossTimers)
    instance.boss_timers = {1000: {"name": "Bellar"}}
    instance._save_timers()  # must not raise


def test_bot_settings_loads_saved_web_user_ids_and_ignores_legacy_role_access(cog):
    cog.boss_command_channel_id = 100
    cog.allowed_boss_manager_role_ids = frozenset({200})
    cog.bot_settings_file.write_text(
        json.dumps({
            "boss_command_channel_id": 300,
            "allowed_boss_manager_role_ids": [400, 500],
            "admin_web_role_ids": [600],
            "admin_web_user_ids": [42, 600],
            "admin_web_user_names": {"42": "Owner", "600": "Other Admin"},
            "bot_language": "ru",
        }),
        encoding="utf-8",
    )

    cog._load_bot_settings()

    assert cog.boss_command_channel_id == 300
    assert cog.allowed_boss_manager_role_ids == frozenset({400, 500})
    assert cog.admin_web_user_ids == frozenset({600})
    assert cog.admin_web_user_names == {600: "Other Admin"}
    assert cog.bot_language == "ru"


def test_bot_settings_without_language_keep_english_default(cog):
    cog.bot_settings_file.write_text(
        json.dumps({
            "boss_command_channel_id": 300,
            "allowed_boss_manager_role_ids": [400],
        }),
        encoding="utf-8",
    )

    cog._load_bot_settings()

    assert cog.bot_language == "en"


def test_admin_update_bot_settings_persists_and_applies_valid_choices(cog):
    async def list_roles():
        return [{"id": "400", "name": "Management"}]

    async def list_channels():
        return [{"id": "300", "name": "bot-chat", "category": ""}]

    cog.admin_list_roles = list_roles
    cog.admin_list_text_channels = list_channels
    cog.boss_command_channel_id = 200
    cog.allowed_boss_manager_role_ids = frozenset({500})
    cog.admin_web_user_ids = frozenset({700})
    cog.admin_web_user_names = {700: "Saved User"}
    cog.update_message_id = 700
    cog.upcoming_message_id = 800

    result = asyncio.run(cog.admin_update_bot_settings({
        "boss_command_channel_id": "300",
        "allowed_boss_manager_role_ids": ["400"],
        "bot_language": "ru",
    }))

    assert result == {
        "boss_command_channel_id": "300",
        "allowed_boss_manager_role_ids": ["400"],
        "bot_language": "ru",
    }
    assert cog.boss_command_channel_id == 300
    assert cog.allowed_boss_manager_role_ids == frozenset({400})
    assert cog.bot_language == "ru"
    assert cog.admin_web_user_ids == frozenset({700})
    assert cog.admin_web_user_names == {700: "Saved User"}
    assert cog.update_message_id is None
    assert cog.upcoming_message_id is None
    saved = json.loads(cog.bot_settings_file.read_text(encoding="utf-8"))
    assert saved == {
        "boss_command_channel_id": 300,
        "allowed_boss_manager_role_ids": [400],
        "admin_web_user_ids": [700],
        "admin_web_user_names": {"700": "Saved User"},
        "bot_language": "ru",
        "public_timer_enabled": False,
    }


def test_admin_update_bot_settings_rejects_unsupported_language(cog):
    with pytest.raises(ValueError, match="bot_language"):
        asyncio.run(cog.admin_update_bot_settings({
            "boss_command_channel_id": "300",
            "allowed_boss_manager_role_ids": [],
            "bot_language": "fr",
        }))

    assert not cog.bot_settings_file.exists()


def test_admin_update_web_users_fetches_names_and_persists_manual_labels(cog):
    class FakeBot:
        async def fetch_user(self, user_id):
            assert user_id == 44
            return SimpleNamespace(global_name="Fetched Name", name="discord-name")

    cog.bot = FakeBot()
    updated = asyncio.run(cog.admin_update_web_users([
        {"id": "44", "name": ""},
        {"id": "45", "name": "Manual Label"},
    ]))

    assert updated == [
        {"id": "44", "name": "Fetched Name"},
        {"id": "45", "name": "Manual Label"},
    ]
    assert cog.admin_web_user_ids == frozenset({44, 45})
    assert cog.admin_web_user_names == {44: "Fetched Name", 45: "Manual Label"}
    saved = json.loads(cog.bot_settings_file.read_text(encoding="utf-8"))
    assert saved["admin_web_user_ids"] == [44, 45]
    assert saved["admin_web_user_names"] == {
        "44": "Fetched Name",
        "45": "Manual Label",
    }


def test_admin_get_web_users_fetches_missing_existing_names(cog):
    class FakeBot:
        async def fetch_user(self, user_id):
            assert user_id == 44
            return SimpleNamespace(global_name="Existing User", name="discord-name")

    cog.bot = FakeBot()
    cog.admin_web_user_ids = frozenset({44})
    users = asyncio.run(cog.admin_get_web_users())

    assert users == [{"id": "44", "name": "Existing User"}]
    assert cog.admin_web_user_names == {44: "Existing User"}
    saved = json.loads(cog.bot_settings_file.read_text(encoding="utf-8"))
    assert saved["admin_web_user_names"] == {"44": "Existing User"}


def test_admin_update_web_users_falls_back_to_manual_label_when_lookup_fails(cog, boss_module):
    class FakeBot:
        async def fetch_user(self, user_id):
            raise boss_module.discord.NotFound(
                SimpleNamespace(status=404, reason="Not Found"),
                "Unknown user",
            )

    cog.bot = FakeBot()
    with pytest.raises(ValueError, match="manuelle Bezeichnung"):
        asyncio.run(cog.admin_update_web_users([{"id": "45", "name": ""}]))

    updated = asyncio.run(cog.admin_update_web_users([
        {"id": "45", "name": "Manual Label"},
    ]))

    assert updated == [{"id": "45", "name": "Manual Label"}]


@pytest.mark.parametrize("users", [
    [{"id": "not-an-id", "name": ""}],
    [{"id": "0", "name": ""}],
    [{"id": "42", "name": ""}],
    "43",
])
def test_admin_update_web_users_rejects_invalid_or_owner_ids(cog, users):
    with pytest.raises(ValueError):
        asyncio.run(cog.admin_update_web_users(users))

    assert cog.admin_web_user_ids == frozenset()
    assert not cog.bot_settings_file.exists()


def test_admin_update_bot_settings_rejects_roles_outside_server(cog):
    async def list_roles():
        return [{"id": "400", "name": "Management"}]

    async def list_channels():
        return [{"id": "300", "name": "bot-chat", "category": ""}]

    cog.admin_list_roles = list_roles
    cog.admin_list_text_channels = list_channels
    cog.boss_command_channel_id = 200
    cog.allowed_boss_manager_role_ids = frozenset({500})

    with pytest.raises(ValueError, match="roles from the configured Discord server"):
        asyncio.run(cog.admin_update_bot_settings({
            "boss_command_channel_id": "300",
            "allowed_boss_manager_role_ids": ["900"],
        }))

    assert cog.boss_command_channel_id == 200
    assert cog.allowed_boss_manager_role_ids == frozenset({500})
    assert not cog.bot_settings_file.exists()


@pytest.mark.parametrize("unknown_channel_type", [False, True])
def test_admin_list_text_channels_requires_verified_bot_permissions(
    cog, boss_module, monkeypatch, capsys, unknown_channel_type
):
    from types import SimpleNamespace

    bot_member = object()

    class FakeTextChannel:
        def __init__(self, channel_id, name, category, can_send):
            self.id = channel_id
            self.name = name
            self.category = SimpleNamespace(name=category) if category else None
            self.can_send = can_send

        def permissions_for(self, member):
            assert member is bot_member
            return SimpleNamespace(
                view_channel=True,
                send_messages=self.can_send,
                read_message_history=True,
            )

    monkeypatch.setattr(boss_module.discord, "TextChannel", FakeTextChannel)
    channels = [
        FakeTextChannel(2, "blocked", "Events", False),
        FakeTextChannel(1, "available", "Events", True),
        object(),
    ]

    class FakeGuild:
        id = 123
        me = None
        unavailable = False
        text_channels = channels

        async def fetch_member(self, user_id):
            assert user_id == 99
            return bot_member

        async def fetch_channels(self):
            if unknown_channel_type:
                raise boss_module.discord.InvalidData(
                    "Unknown channel type 20 for channel ID 1234."
                )
            return channels

    guild = FakeGuild()

    async def get_guild():
        return guild

    cog.bot = SimpleNamespace(user=SimpleNamespace(id=99), get_guild=lambda guild_id: guild)
    cog._admin_get_guild = get_guild

    assert asyncio.run(cog.admin_list_text_channels()) == [
        {"id": "1", "name": "available", "category": "Events"}
    ]
    if unknown_channel_type:
        assert "Unknown channel type 20" in capsys.readouterr().out


@pytest.mark.parametrize("cached_guild", [None, "unavailable"])
def test_admin_list_text_channels_rejects_missing_or_unavailable_cache(
    cog, boss_module, cached_guild
):
    from types import SimpleNamespace

    class FakeGuild:
        id = 123

        async def fetch_channels(self):
            raise boss_module.discord.InvalidData("Unknown channel type 20 for channel ID 1234.")

    async def get_guild():
        return FakeGuild()

    cached = SimpleNamespace(unavailable=True) if cached_guild else None
    cog.bot = SimpleNamespace(get_guild=lambda guild_id: cached)
    cog._admin_get_guild = get_guild

    with pytest.raises(boss_module.DiscordOAuthError, match="cached"):
        asyncio.run(cog.admin_list_text_channels())


# --- startup cleanup must not delete restored timer images ---

def test_cleanup_temp_images_keeps_images_referenced_by_timers(cog, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    referenced = data_dir / "referenced_timer.png"
    orphan = data_dir / "orphan_timer.png"
    referenced.write_bytes(b"x")
    orphan.write_bytes(b"x")

    cog.boss_timers = {int(time.time()) + 60: {"name": "Bellar", "image": "data/referenced_timer.png"}}

    asyncio.run(cog.cleanup_temp_images())

    assert referenced.exists()
    assert not orphan.exists()


def test_cleanup_temp_images_leaves_subfolders_untouched(cog, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    library = tmp_path / "data" / "static_images"
    library.mkdir(parents=True)
    library_image = library / "bellar.png"
    library_image.write_bytes(b"x")

    asyncio.run(cog.cleanup_temp_images())

    assert library_image.exists()


# --- name autocomplete and guarded delete ---

def test_known_event_names_merges_timers_and_static_events(cog):
    cog.boss_timers = {1000: {"name": "Megir"}, 2000: {"name": "Bellar"}, 3000: {"name": "Megir"}}
    cog.static_events = {"a": {"name": "Weekly Raid"}}

    assert cog._known_event_names() == ["Bellar", "Megir", "Weekly Raid"]


def test_collect_delete_targets_matches_case_insensitively(cog):
    cog.boss_timers = {1000: {"name": "Megir"}, 2000: {"name": "Other"}}
    cog.static_events = {"a": {"name": "megir"}, "b": {"name": "Other"}}

    timers, static_ids = cog._collect_delete_targets("  MEGIR ")

    assert [ts for ts, _ in timers] == [1000]
    assert static_ids == ["a"]


def test_collect_delete_targets_is_read_only(cog):
    cog.boss_timers = {1000: {"name": "Megir"}}
    cog.static_events = {"a": {"name": "Megir"}}

    cog._collect_delete_targets("Megir")

    assert cog.boss_timers and cog.static_events


def test_delete_boss_entries_removes_timers_static_events_and_images(cog, tmp_path):
    timer_image = tmp_path / "timer.png"
    event_image = tmp_path / "event.png"
    timer_image.write_bytes(b"x")
    event_image.write_bytes(b"x")

    cog.boss_timers = {1000: {"name": "Megir", "image": str(timer_image)}}
    cog.static_events = {"a": {"name": "Megir", "image": str(event_image)}}

    deleted_timers, deleted_events = cog._delete_boss_entries("Megir")

    assert (deleted_timers, deleted_events) == (1, 1)
    assert cog.boss_timers == {}
    assert cog.static_events == {}
    assert not timer_image.exists()
    assert not event_image.exists()


def test_delete_boss_entries_keeps_reused_static_images(cog, tmp_path):
    shared_image = tmp_path / "shared.png"
    shared_image.write_bytes(b"x")
    cog.boss_timers = {}
    cog.static_events = {"a": {"name": "Megir", "image": str(shared_image), "is_reused_image": True}}

    cog._delete_boss_entries("Megir")

    assert shared_image.exists()


def test_delete_boss_entries_reports_zero_for_unknown_names(cog):
    cog.boss_timers = {1000: {"name": "Megir"}}
    assert cog._delete_boss_entries("Nobody") == (0, 0)
    assert 1000 in cog.boss_timers


def test_build_delete_preview_lists_counts_and_warns(boss_module):
    timers = [(1700000000, {"name": "Megir"}), (1700000600, {"name": "Megir"})]
    preview = boss_module.BossTimers._build_delete_preview("Megir", timers, ["a"])

    assert "**2** timer(s)" in preview
    assert "**1** static/one-time event(s)" in preview
    assert "<t:1700000000:F>" in preview
    assert "stop recurring" in preview
    assert "cannot be undone" in preview


def test_build_delete_preview_truncates_long_timer_lists(boss_module):
    timers = [(1700000000 + index, {"name": "Megir"}) for index in range(15)]
    preview = boss_module.BossTimers._build_delete_preview("Megir", timers, [])

    assert "and 5 more timer(s)" in preview
