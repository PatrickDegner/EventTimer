import asyncio
import json
import time
from datetime import datetime as _datetime, timedelta as _timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from helpers import boss_timers_module as module


def test_alert_state_tracking_and_default_timer():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.boss_timers = {
        1000: {"name": "Test Boss", "sent_alert": False},
        2000: {"name": "Another Boss", "sent_alert": True},
    }

    next_ts, next_data = cog._get_next_timer()
    assert next_ts == 1000
    assert next_data["name"] == "Test Boss"

    assert module.BossTimers._parse_alert_time(None) == 300
    assert module.BossTimers._parse_alert_time("5m") == 300
    assert module.BossTimers._parse_alert_time("1m") == 60


def test_alert_candidates_include_custom_static_alert_windows():
    cog = module.BossTimers.__new__(module.BossTimers)
    timers = {
        1300: {"name": "Normal Boss", "alert_seconds": 300, "sent_alert": False},
        1350: {"name": "Disabled Alert", "alert_seconds": 600, "alert_enabled": False},
        1400: {"name": "Static Boss", "alert_seconds": 600, "sent_alert": False},
        2000: {"name": "Far Boss", "alert_seconds": 600, "sent_alert": False},
    }

    candidates = cog._get_alert_candidates(1000, timers)
    assert [data["name"] for _, data in candidates] == ["Normal Boss", "Static Boss"]


def test_alert_message_stays_until_event_start():
    assert module.BossTimers._alert_message_delete_after(1600, now=1000) == 600
    assert module.BossTimers._alert_message_delete_after(1600, now=1590) == 10


def test_build_upcoming_events_section_lists_only_next_24h_sorted():
    cog = module.BossTimers.__new__(module.BossTimers)
    timers = {
        900: {"name": "Already Expired"},
        1100: {"name": "Soon"},
        1200: {"name": "Later"},
        1100 + (24 * 60 * 60) + 5: {"name": "Beyond 24h"},
    }

    section = cog._build_upcoming_events_section(now=1000, timers=timers)

    assert "Soon" in section
    assert "Later" in section
    assert "Already Expired" not in section
    assert "Beyond 24h" not in section
    assert section.index("Soon") < section.index("Later")


def test_build_upcoming_events_section_handles_empty_window():
    cog = module.BossTimers.__new__(module.BossTimers)
    section = cog._build_upcoming_events_section(now=1000, timers={900: {"name": "Past"}})
    assert "No upcoming events in the next 24 hours." in section


def test_scheduled_event_and_alert_use_configured_bot_language():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.bot_language = "ru"

    announcement = cog._build_event_message_content("Abyss", 123, {})
    alert = cog._build_alert_message_content("Abyss", {"alert_mention": "@here"})

    assert "Следующее событие" in announcement
    assert "<t:123:F>" in announcement
    assert "@here Скоро начнётся событие" in alert


def test_delete_confirmation_buttons_use_configured_bot_language():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.bot_language = "ru"
    view = module.ConfirmDeleteView(cog, "Abyss", 123)
    labels = {button.custom_id: button.label for button in view.children}

    assert labels["boss-delete-confirm"] == "Удалить"
    assert labels["boss-delete-cancel"] == "Отмена"


def test_timer_loop_interval_is_stable_at_15_seconds():
    cog = module.BossTimers.__new__(module.BossTimers)
    assert cog.manage_boss_timers_task.seconds == 15


def test_expired_non_static_timer_deletes_cropped_image(tmp_path):
    cog = module.BossTimers.__new__(module.BossTimers)
    image_path = tmp_path / "expired_timer.png"
    image_path.write_bytes(b"test")

    expired_timestamp = int(time.time()) - 5
    cog.boss_timers = {
        expired_timestamp: {
            "name": "Temporary Boss",
            "image": str(image_path),
            "sent_alert": False,
        }
    }
    cog.static_events = {}
    cog._schedule_static_event = lambda event, after=None: None

    asyncio.run(cog._cleanup_expired_timers())

    assert expired_timestamp not in cog.boss_timers
    assert not image_path.exists()


def test_expired_static_timer_keeps_image_and_reschedules(tmp_path):
    cog = module.BossTimers.__new__(module.BossTimers)
    image_path = tmp_path / "static_event.png"
    image_path.write_bytes(b"test")

    event_id = "event-1"
    event = {
        "id": event_id,
        "name": "Static Event",
        "schedule": "daily",
        "time": "20:00",
        "image": str(image_path),
    }

    expired_timestamp = int(time.time()) - 5
    cog.boss_timers = {
        expired_timestamp: {
            "name": "Static Event",
            "image": str(image_path),
            "sent_alert": False,
            "static_id": event_id,
        }
    }
    cog.static_events = {event_id: event}

    reschedule_calls = []

    def _record_reschedule(event_data, after=None):
        reschedule_calls.append((event_data.get("id"), after))

    cog._schedule_static_event = _record_reschedule

    asyncio.run(cog._cleanup_expired_timers())

    assert expired_timestamp not in cog.boss_timers
    assert image_path.exists()
    assert len(reschedule_calls) == 1
    assert reschedule_calls[0][0] == event_id


def test_find_static_boss_image_matches_sanitized_name(tmp_path):
    cog = module.BossTimers.__new__(module.BossTimers)
    image_dir = tmp_path / "static_images"
    image_dir.mkdir()
    expected_image = image_dir / "chaos_priest.jpg"
    expected_image.write_bytes(b"test")
    cog.static_image_dir = image_dir

    found = cog._find_static_boss_image("Chaos Priest")
    assert found == str(expected_image)


def test_legacy_boss_images_are_moved_into_shared_image_library(cog):
    cog.legacy_boss_image_dir.mkdir()
    old_image = cog.legacy_boss_image_dir / "chaos_priest.jpg"
    old_image.write_bytes(b"test")
    cog.static_events = {
        "raid": {"id": "raid", "name": "Raid", "image": str(old_image)}
    }
    cog.boss_timers = {1000: {"name": "Raid", "image": str(old_image)}}

    cog._migrate_legacy_boss_images()

    new_image = cog.static_image_dir / "chaos_priest.jpg"
    assert new_image.read_bytes() == b"test"
    assert not old_image.exists()
    assert not cog.legacy_boss_image_dir.exists()
    assert cog.static_events["raid"]["image"] == str(new_image).replace("\\", "/")
    assert cog.boss_timers[1000]["image"] == str(new_image).replace("\\", "/")


def test_static_events_json_is_migrated_to_events_json(cog):
    cog.legacy_static_events_file.write_text(
        '[{"id": "legacy", "name": "Legacy Event"}]',
        encoding="utf-8",
    )

    cog._migrate_legacy_static_events_file()
    cog._load_static_events()

    assert cog.static_events_file.name == "events.json"
    assert cog.static_events_file.exists()
    assert not cog.legacy_static_events_file.exists()
    assert "legacy" in cog.static_events


def test_cleanup_timer_image_keeps_custom_library_image(tmp_path):
    cog = module.BossTimers.__new__(module.BossTimers)
    image_path = tmp_path / "bjorn.jpg"
    image_path.write_bytes(b"test")

    timer_data = {
        "name": "Bjorn",
        "image": str(image_path),
        "is_custom_image": True,
    }

    cog._cleanup_timer_image(timer_data)
    assert image_path.exists()


def test_cleanup_existing_timer_does_not_delete_library_image_when_replaced(tmp_path):
    cog = module.BossTimers.__new__(module.BossTimers)
    library_image = tmp_path / "chaos_priest.jpg"
    library_image.write_bytes(b"test")

    existing_timer = {
        "name": "Chaos Priest",
        "image": str(library_image),
        "is_custom_image": True,
    }

    cog._cleanup_timer_image(existing_timer)
    assert library_image.exists()


def test_build_alert_message_uses_custom_alert_mention():
    cog = module.BossTimers.__new__(module.BossTimers)
    content = cog._build_alert_message_content(
        "Static Boss",
        {"alert_mention": "<@&1234567890>"},
    )
    assert content.startswith("<@&1234567890> ")


def test_build_alert_message_defaults_to_here():
    cog = module.BossTimers.__new__(module.BossTimers)
    content = cog._build_alert_message_content("One-time Boss", {"alert_seconds": 300})
    assert content.startswith("@here ")


def test_alert_role_mentions_are_checked_against_the_current_server(capsys):
    cog = module.BossTimers.__new__(module.BossTimers)
    guild = SimpleNamespace(id=1, fetch_roles=AsyncMock(return_value=[SimpleNamespace(id=123)]))

    valid = asyncio.run(cog._build_server_alert_message("Boss", {"alert_mention": "<@&123>"}, guild))
    missing = asyncio.run(cog._build_server_alert_message("Boss", {"alert_mention": "<@&456>"}, guild))
    everyone = asyncio.run(cog._build_server_alert_message("Boss", {"alert_mention": "@everyone"}, guild))

    assert valid.startswith("<@&123> ")
    assert "<@&456>" not in missing and "Boss" in missing
    assert "456" in capsys.readouterr().out
    assert everyone.startswith("@everyone ")
    assert guild.fetch_roles.await_count == 2


def test_alert_still_sends_without_mention_if_roles_cannot_be_fetched(capsys):
    cog = module.BossTimers.__new__(module.BossTimers)
    response = SimpleNamespace(status=403, reason="Forbidden")
    guild = SimpleNamespace(id=1, fetch_roles=AsyncMock(side_effect=module.discord.Forbidden(response, "No access")))

    message = asyncio.run(cog._build_server_alert_message("Boss", {"alert_mention": "<@&123>"}, guild))

    assert "<@&123>" not in message and "Boss" in message
    assert "123" in capsys.readouterr().out


def test_timer_sends_alert_without_a_missing_server_role(cog, capsys):
    guild = SimpleNamespace(id=1, fetch_roles=AsyncMock(return_value=[]))
    channel = SimpleNamespace(guild=guild, send=AsyncMock())
    cog.guild_id = 1
    cog.boss_command_channel_id = 2
    cog.bot = SimpleNamespace(wait_until_ready=AsyncMock(), get_channel=lambda _: channel)
    cog.boss_timers = {
        int(time.time()) + 120: {
            "name": "Boss", "image": None, "alert_mention": "<@&456>", "sent_alert": False
        }
    }
    cog._get_or_create_update_message = AsyncMock(return_value=SimpleNamespace())
    cog._get_or_create_upcoming_message = AsyncMock(return_value=SimpleNamespace())
    cog._safe_edit_update_message = AsyncMock()

    asyncio.run(cog.manage_boss_timers_task.coro(cog))

    channel.send.assert_awaited_once()
    content = channel.send.await_args.args[0]
    assert "Boss" in content and "<@&456>" not in content
    assert next(iter(cog.boss_timers.values()))["sent_alert"]
    assert "456" in capsys.readouterr().out


def test_build_alert_message_normalizes_double_at_everyone():
    cog = module.BossTimers.__new__(module.BossTimers)
    content = cog._build_alert_message_content("Tester", {"alert_mention": "@@everyone"})
    assert content.startswith("@everyone ")


def test_normalize_alert_mention_supports_plain_role_names():
    normalized = module.BossTimers._normalize_alert_mention("LW2")
    assert normalized == "@LW2"


def test_normalize_alert_mention_collapses_repeated_ats_for_roles():
    normalized = module.BossTimers._normalize_alert_mention("@@@LW")
    assert normalized == "@LW"


def test_schedule_static_event_normalizes_alert_mention():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.boss_timers = {}
    cog._get_next_occurrence = lambda event, after=None: 2000

    event = {
        "id": "event-1",
        "name": "Static Boss",
        "image": "data/static_images/test.png",
        "schedule": "daily",
        "time": "20:00",
        "alert_mention": "@@everyone",
    }

    cog._schedule_static_event(event)
    timer = cog.boss_timers[2000]
    assert timer["alert_mention"] == "@everyone"


def test_normalize_alert_mention_collapses_repeated_ats_for_everyone():
    normalized = module.BossTimers._normalize_alert_mention("@@@everyone")
    assert normalized == "@everyone"


def test_normalize_image_path_converts_backslashes_to_forward_slashes():
    normalized = module.BossTimers._normalize_image_path(r"data\static_images\test.png")
    assert normalized == "data/static_images/test.png"


def test_read_attachment_with_retries_succeeds_after_transient_failure():
    class _AttachmentStub:
        def __init__(self):
            self.calls = 0

        async def read(self):
            self.calls += 1
            if self.calls < 2:
                raise OSError("temporary network issue")
            return b"ok"

    cog = module.BossTimers.__new__(module.BossTimers)
    payload = asyncio.run(cog._read_attachment_with_retries(_AttachmentStub(), max_attempts=3, initial_delay=0))
    assert payload == b"ok"


def test_read_attachment_with_retries_raises_after_max_attempts():
    class _AttachmentStub:
        async def read(self):
            raise OSError("cdn unavailable")

    cog = module.BossTimers.__new__(module.BossTimers)

    try:
        asyncio.run(cog._read_attachment_with_retries(_AttachmentStub(), max_attempts=2, initial_delay=0))
    except RuntimeError as exc:
        assert "after 2 attempts" in str(exc)
    else:
        raise AssertionError("Expected RuntimeError after retry exhaustion")


def test_safe_edit_update_message_preserves_existing_attachments_without_reupload():
    class _MessageStub:
        def __init__(self):
            self.calls = []

        async def edit(self, **kwargs):
            self.calls.append(kwargs)

    cog = module.BossTimers.__new__(module.BossTimers)
    message = _MessageStub()

    asyncio.run(
        cog._safe_edit_update_message(
            message,
            "Updated timer text only",
            preserve_attachments=True,
        )
    )

    assert len(message.calls) == 1
    assert message.calls[0] == {"content": "Updated timer text only"}


def test_has_management_permission_returns_true_for_allowed_role():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.allowed_boss_manager_role_ids = frozenset({1522906832492822688})
    interaction = SimpleNamespace(
        user=SimpleNamespace(roles=[SimpleNamespace(id=111), SimpleNamespace(id=1522906832492822688)])
    )
    assert cog._has_management_permission(interaction) is True


def test_has_management_permission_accepts_any_configured_role():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.allowed_boss_manager_role_ids = frozenset({111, 222})
    interaction = SimpleNamespace(user=SimpleNamespace(roles=[SimpleNamespace(id=222)]))
    assert cog._has_management_permission(interaction) is True


def test_has_management_permission_returns_false_without_allowed_role():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.allowed_boss_manager_role_ids = frozenset({1522906832492822688})
    interaction = SimpleNamespace(
        user=SimpleNamespace(roles=[SimpleNamespace(id=111), SimpleNamespace(id=222)])
    )
    assert cog._has_management_permission(interaction) is False


def test_has_management_permission_returns_false_when_role_id_not_configured():
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.allowed_boss_manager_role_ids = frozenset()
    interaction = SimpleNamespace(
        user=SimpleNamespace(roles=[SimpleNamespace(id=1522906832492822688)])
    )
    assert cog._has_management_permission(interaction) is False


def test_has_management_permission_never_accepts_everyone_role():
    guild_id = 9001
    cog = module.BossTimers.__new__(module.BossTimers)
    cog.allowed_boss_manager_role_ids = frozenset({guild_id})
    interaction = SimpleNamespace(
        guild=SimpleNamespace(id=guild_id),
        user=SimpleNamespace(roles=[SimpleNamespace(id=guild_id)]),
    )

    assert cog._has_management_permission(interaction) is False


# --- One-time event tests ---

def test_parse_date_accepts_iso_format():
    assert module.BossTimers._parse_date("2026-12-25") == (2026, 12, 25)


def test_parse_date_accepts_dot_format():
    assert module.BossTimers._parse_date("25.12.2026") == (2026, 12, 25)


def test_parse_date_accepts_slash_format():
    assert module.BossTimers._parse_date("25/12/2026") == (2026, 12, 25)


def test_parse_date_accepts_today_keyword(monkeypatch):
    fixed_now = _datetime(2026, 7, 12, 10, 30)

    class _FakeDatetime(_datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(module, "datetime", _FakeDatetime)
    assert module.BossTimers._parse_date("today") == (2026, 7, 12)


def test_parse_date_accepts_tomorrow_keyword(monkeypatch):
    fixed_now = _datetime(2026, 7, 12, 10, 30)

    class _FakeDatetime(_datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(module, "datetime", _FakeDatetime)
    expected = fixed_now + _timedelta(days=1)
    assert module.BossTimers._parse_date("tomorrow") == (expected.year, expected.month, expected.day)


def test_parse_date_rejects_invalid_format():
    try:
        module.BossTimers._parse_date("25-12-2026")
    except ValueError as exc:
        assert "Invalid date format" in str(exc)
    else:
        raise AssertionError("Expected ValueError for unrecognised date format")


def test_parse_date_rejects_invalid_calendar_date():
    try:
        module.BossTimers._parse_date("2026-13-01")
    except ValueError as exc:
        assert "Invalid date" in str(exc)
    else:
        raise AssertionError("Expected ValueError for invalid calendar date")


def test_parse_schedule_days_accepts_monthly_first_of_month_aliases():
    assert module.BossTimers._parse_schedule_days('monthly') == ['monthly']
    assert module.BossTimers._parse_schedule_days('first of month') == ['monthly']
    assert module.BossTimers._parse_schedule_days('1st of month') == ['monthly']


def test_parse_schedule_days_accepts_specific_day_of_month():
    assert module.BossTimers._parse_schedule_days('every 15th') == ['monthly', 15]
    assert module.BossTimers._parse_schedule_days('15th of month') == ['monthly', 15]


def test_parse_schedule_days_accepts_biweekly_weekday_schedules():
    assert module.BossTimers._parse_schedule_days('every 2 weeks on Saturday') == ['biweekly', 5]
    assert module.BossTimers._parse_schedule_days('every other Saturday') == ['biweekly', 5]
    assert module.BossTimers._parse_schedule_days('fortnightly Saturday') == ['biweekly', 5]


def test_get_next_occurrence_keeps_biweekly_schedule_on_anchored_saturdays():
    cog = module.BossTimers.__new__(module.BossTimers)
    event = {
        'id': 'biweekly-1',
        'name': 'Biweekly Test',
        'schedule': 'every 2 weeks on Saturday',
        'time': '22:30',
        'timezone': 'UTC',
        'recurrence_anchor': '2026-01-03',
    }
    after_first = int(_datetime(2026, 1, 10, 12, 0, tzinfo=module.ZoneInfo('UTC')).timestamp())
    after_occurrence = int(_datetime(2026, 1, 17, 22, 30, tzinfo=module.ZoneInfo('UTC')).timestamp())

    next_first_cycle = int(_datetime(2026, 1, 17, 22, 30, tzinfo=module.ZoneInfo('UTC')).timestamp())
    next_second_cycle = int(_datetime(2026, 1, 31, 22, 30, tzinfo=module.ZoneInfo('UTC')).timestamp())
    assert cog._get_next_occurrence(event, after=after_first) == next_first_cycle
    assert cog._get_next_occurrence(event, after=after_occurrence) == next_second_cycle


def test_schedule_static_event_persists_biweekly_anchor(cog):
    event = {
        'id': 'biweekly-1',
        'name': 'Biweekly Test',
        'schedule': 'every 2 weeks on Saturday',
        'time': '22:30',
        'timezone': 'UTC',
        'image': '',
    }
    cog.static_events[event['id']] = event
    friday_before = int(_datetime(2026, 1, 2, 12, 0, tzinfo=module.ZoneInfo('UTC')).timestamp())

    first_timestamp = cog._schedule_static_event(event, after=friday_before)

    assert first_timestamp == int(
        _datetime(2026, 1, 3, 22, 30, tzinfo=module.ZoneInfo('UTC')).timestamp()
    )
    assert event['recurrence_anchor'] == '2026-01-03'
    assert json.loads(cog.static_events_file.read_text(encoding='utf-8'))[0][
        'recurrence_anchor'
    ] == '2026-01-03'


def test_get_next_occurrence_returns_correct_timestamp_for_monthly_first_of_month_event():
    cog = module.BossTimers.__new__(module.BossTimers)
    event = {
        'id': 'monthly-1',
        'name': 'Monthly Test',
        'schedule': 'first of month',
        'time': '20:00',
        'timezone': 'UTC',
    }
    after = int(_datetime(2026, 1, 1, 21, 0, tzinfo=module.ZoneInfo('UTC')).timestamp())
    expected_ts = int(_datetime(2026, 2, 1, 20, 0, tzinfo=module.ZoneInfo('UTC')).timestamp())
    assert cog._get_next_occurrence(event, after=after) == expected_ts


def test_get_next_occurrence_returns_correct_timestamp_for_specific_day_of_month_event():
    cog = module.BossTimers.__new__(module.BossTimers)
    event = {
        'id': 'monthly-15',
        'name': 'Fifteenth Test',
        'schedule': 'every 15th',
        'time': '20:00',
        'timezone': 'UTC',
    }
    after = int(_datetime(2026, 1, 10, 21, 0, tzinfo=module.ZoneInfo('UTC')).timestamp())
    expected_ts = int(_datetime(2026, 1, 15, 20, 0, tzinfo=module.ZoneInfo('UTC')).timestamp())
    assert cog._get_next_occurrence(event, after=after) == expected_ts


def test_get_next_occurrence_returns_correct_timestamp_for_onetime_event():
    cog = module.BossTimers.__new__(module.BossTimers)
    # Pin the zone so the expectation does not depend on the host's clock settings.
    event = {
        'id': 'ot-1',
        'name': 'One-Time Test',
        'is_one_time': True,
        'date': '2099-06-15',
        'time': '20:00',
        'timezone': 'Europe/Berlin',
    }
    from datetime import datetime
    from zoneinfo import ZoneInfo
    expected_ts = int(datetime(2099, 6, 15, 20, 0, tzinfo=ZoneInfo('Europe/Berlin')).timestamp())
    assert cog._get_next_occurrence(event) == expected_ts


def test_get_next_occurrence_raises_for_past_onetime_event():
    cog = module.BossTimers.__new__(module.BossTimers)
    event = {
        'id': 'ot-past',
        'name': 'Past One-Time',
        'is_one_time': True,
        'date': '2000-01-01',
        'time': '00:00',
    }
    try:
        cog._get_next_occurrence(event)
    except ValueError as exc:
        assert "past" in str(exc).lower()
    else:
        raise AssertionError("Expected ValueError for past one-time event")


def test_cleanup_expired_timers_removes_onetime_event_and_deletes_image(tmp_path):
    cog = module.BossTimers.__new__(module.BossTimers)
    image_path = tmp_path / "onetime_event.png"
    image_path.write_bytes(b"test")

    event_id = "ot-cleanup"
    event = {
        'id': event_id,
        'name': 'One-Time Event',
        'is_one_time': True,
        'is_reused_image': False,
        'date': '2026-07-06',
        'time': '10:00',
        'image': str(image_path),
    }

    expired_timestamp = int(time.time()) - 5
    cog.boss_timers = {
        expired_timestamp: {
            'name': 'One-Time Event',
            'image': str(image_path),
            'sent_alert': False,
            'static_id': event_id,
        }
    }
    cog.static_events = {event_id: event}
    cog.static_image_dir = tmp_path

    saved = []
    cog._save_static_events = lambda: saved.append(True)
    cog._schedule_static_event = lambda event, after=None: None  # should not be called

    asyncio.run(cog._cleanup_expired_timers())

    assert expired_timestamp not in cog.boss_timers
    assert event_id not in cog.static_events
    assert not image_path.exists()
    assert saved, "_save_static_events should have been called"
