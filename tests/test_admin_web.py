import asyncio
import io
import inspect
import json
import re
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from admin_web import AdminWebServer, create_admin_app


class DirectController:
    def __init__(self, cog):
        self.cog = cog

    @staticmethod
    def dispatch(callback, *args):
        result = callback(*args)
        return asyncio.run(result) if inspect.isawaitable(result) else result


@pytest.fixture
def admin_client(cog):
    cog.admin_authenticate_discord = lambda code: {"id": "42", "name": "Timer Admin"}
    cog.admin_user_has_access = lambda user_id: True
    cog.admin_web_guild_id = 1
    cog.admin_list_guilds = lambda user_id: [{"id": "1", "name": "Test server"}]
    cog.admin_guild_context = lambda user_id, guild_id: cog if guild_id == "1" else None
    app = create_admin_app(
        DirectController(cog),
        "test-client-id",
        "http://localhost:8080/oauth/callback",
        "test-secret",
    )
    app.testing = True
    client = app.test_client()
    client.environ_base["HTTP_X_GUILD_ID"] = "1"
    return client, cog


def login(client):
    authorization = client.get("/login/discord")
    query = parse_qs(urlsplit(authorization.headers["Location"]).query)
    response = client.get(
        "/oauth/callback",
        query_string={
            "code": "test-code",
            "state": query["state"][0],
            "iss": "https://discord.com",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    return re.search(rb'id="csrf-token" type="hidden" value="([^"]+)"', response.data).group(1).decode()


def image_file(cog):
    cog.static_image_dir.mkdir(parents=True, exist_ok=True)
    path = cog.static_image_dir / "event.png"
    Image.new("RGB", (20, 20), color="purple").save(path)
    return path


def test_admin_starts_discord_oauth_and_rejects_invalid_state(admin_client):
    client, _ = admin_client
    assert client.get("/").status_code == 302
    page = client.get("/login")
    assert "Mit Discord anmelden".encode() in page.data
    assert b'type="password"' not in page.data
    authorization = client.get("/login/discord")
    parsed = urlsplit(authorization.headers["Location"])
    query = parse_qs(parsed.query)
    assert parsed.netloc == "discord.com"
    assert query["client_id"] == ["test-client-id"]
    assert query["scope"] == ["identify"]
    response = client.get(
        "/oauth/callback",
        query_string={"code": "test-code", "state": "not-the-session-state", "iss": "https://discord.com"},
    )
    assert response.status_code == 400
    assert client.get("/api/events").status_code == 401


def test_discord_user_not_in_allowlist_is_denied(admin_client):
    client, cog = admin_client
    cog.admin_authenticate_discord = lambda code: None
    authorization = client.get("/login/discord")
    state = parse_qs(urlsplit(authorization.headers["Location"]).query)["state"][0]

    response = client.get(
        "/oauth/callback",
        query_string={"code": "test-code", "state": state, "iss": "https://discord.com"},
    )

    assert response.status_code == 403
    assert "nicht freigeschaltet".encode() in response.data
    assert client.get("/api/events").status_code == 401


def test_allowlist_revocation_expires_the_web_session(admin_client):
    client, cog = admin_client
    login(client)
    cog.admin_user_has_access = lambda user_id: False

    response = client.get("/api/events")

    assert response.status_code == 403
    assert "keine Berechtigung" in response.get_json()["error"]


def test_bot_grants_web_access_only_to_owner_and_allowlisted_user_ids(cog):
    cog.admin_web_user_ids = frozenset({43, 44})

    assert asyncio.run(cog.admin_user_has_access("42")) is True
    assert asyncio.run(cog.admin_user_has_access("43")) is True
    assert asyncio.run(cog.admin_user_has_access("45")) is False
    assert asyncio.run(cog.admin_user_has_access("invalid")) is False


def test_discord_oauth_exchanges_code_and_checks_the_user_allowlist(cog, boss_module, monkeypatch):
    requests = []

    class FakeResponse:
        def __init__(self, status, payload):
            self.status = status
            self.payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def json(self):
            return self.payload

    class FakeHttp:
        def __init__(self, timeout):
            assert timeout.total == 10

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        def post(self, url, data):
            requests.append((url, data))
            return FakeResponse(200, {"access_token": "oauth-access-token"})

        def get(self, url, headers):
            requests.append((url, headers))
            return FakeResponse(200, {"id": "42", "username": "timer-user"})

    cog.admin_web_client_id = "client-id"
    cog.admin_web_client_secret = "client-secret"
    cog.admin_web_redirect_uri = "https://timer.example.com/oauth/callback"
    cog.admin_web_user_ids = frozenset({43})
    monkeypatch.setattr(boss_module.aiohttp, "ClientSession", FakeHttp)

    user = asyncio.run(cog.admin_authenticate_discord("authorization-code"))

    assert user == {"id": "42", "name": "timer-user"}
    assert requests[0][0] == "https://discord.com/api/oauth2/token"
    assert requests[0][1]["code"] == "authorization-code"
    assert requests[0][1]["client_secret"] == "client-secret"
    assert requests[1] == (
        "https://discord.com/api/users/@me",
        {"Authorization": "Bearer oauth-access-token"},
    )


def test_admin_api_requires_login_and_csrf(admin_client):
    client, cog = admin_client
    assert client.get("/api/events").status_code == 401
    assert client.get("/api/roles").status_code == 401
    assert client.get("/api/timezones").status_code == 401
    assert client.get("/api/channels").status_code == 401
    assert client.get("/api/settings").status_code == 401
    assert client.get("/api/access-users").status_code == 401
    assert client.get("/api/backup").status_code == 401
    assert client.post("/api/backup").status_code == 401
    token = login(client)
    response = client.post("/api/events", data={"name": "Blocked"})
    assert response.status_code == 400
    response = client.post("/api/settings", json={"boss_command_channel_id": "123"})
    assert response.status_code == 400
    assert not cog.static_events


def test_only_primary_admin_can_manage_website_access_ids(admin_client):
    client, cog = admin_client
    token = login(client)
    cog.admin_get_web_users = lambda: [{"id": "43", "name": "Allowed user"}]
    saved_users = []
    cog.admin_update_web_users = lambda users: saved_users.extend(users) or users

    assert b'id="access-user-form"' in client.get("/").data
    assert client.get("/api/access-users").get_json() == {
        "users": [{"id": "43", "name": "Allowed user"}]
    }

    assert client.put(
        "/api/access-users",
        json={"users": [{"id": "43", "name": "Allowed user"}]},
    ).status_code == 400
    assert saved_users == []

    response = client.put(
        "/api/access-users",
        headers={"X-CSRF-Token": token},
        json={"users": [
            {"id": "43", "name": "Allowed user"},
            {"id": "44", "name": "Another user"},
        ]},
    )
    assert response.status_code == 200
    assert response.get_json() == {"users": [
        {"id": "43", "name": "Allowed user"},
        {"id": "44", "name": "Another user"},
    ]}
    assert saved_users == [
        {"id": "43", "name": "Allowed user"},
        {"id": "44", "name": "Another user"},
    ]

    with client.session_transaction() as session:
        session["discord_user"] = {"id": "43", "name": "Allowed user"}

    assert b'id="access-user-form"' not in client.get("/").data
    assert client.get("/api/access-users").status_code == 403
    assert client.put(
        "/api/access-users",
        headers={"X-CSRF-Token": token},
        json={"users": [{"id": "45", "name": ""}]},
    ).status_code == 403


def test_admin_settings_api_returns_options_and_saves_with_csrf(admin_client):
    client, cog = admin_client
    token = login(client)
    cog.admin_get_bot_settings = lambda: {
        "boss_command_channel_id": "123",
        "allowed_boss_manager_role_ids": ["456"],
        "bot_language": "en",
    }
    cog.admin_list_text_channels = lambda: [{"id": "123", "name": "boss-chat", "category": "Game"}]
    saved_settings = []

    def save_settings(settings):
        saved_settings.append(settings)
        return settings

    cog.admin_update_bot_settings = save_settings

    assert client.get("/api/settings").get_json() == {
        "boss_command_channel_id": "123",
        "allowed_boss_manager_role_ids": ["456"],
        "bot_language": "en",
    }
    assert client.get("/api/channels").get_json() == [
        {"id": "123", "name": "boss-chat", "category": "Game"}
    ]

    payload = {
        "boss_command_channel_id": "123",
        "allowed_boss_manager_role_ids": ["456"],
        "bot_language": "ru",
    }
    response = client.post(
        "/api/settings",
        headers={"X-CSRF-Token": token},
        json=payload,
    )

    assert response.status_code == 200
    assert response.get_json() == payload
    assert saved_settings == [payload]


def test_admin_api_lists_configured_server_roles(admin_client):
    client, cog = admin_client
    login(client)
    cog.admin_list_roles = lambda: [
        {"id": "123", "name": "Management"},
        {"id": "456", "name": "Raid Team"},
    ]

    response = client.get("/api/roles")

    assert response.status_code == 200
    assert response.get_json() == [
        {"id": "123", "name": "Management"},
        {"id": "456", "name": "Raid Team"},
    ]


def test_admin_api_lists_timezone_autocomplete_options(admin_client):
    client, cog = admin_client
    login(client)
    cog.admin_list_timezones = lambda: ["America/New_York", "Europe/Berlin"]

    response = client.get("/api/timezones")

    assert response.status_code == 200
    assert response.get_json() == ["America/New_York", "Europe/Berlin"]


def test_admin_role_list_omits_everyone_and_sorts_by_role_position(cog):
    class FakeRole:
        def __init__(self, role_id, name, position):
            self.id = role_id
            self.name = name
            self.position = position

    class FakeGuild:
        id = 9001

        async def fetch_roles(self):
            return [
                FakeRole(9001, "@everyone", 0),
                FakeRole(7002, "Raid Team", 2),
                FakeRole(7001, "Management", 5),
            ]

    class FakeBot:
        def get_guild(self, guild_id):
            assert guild_id == 9001
            return FakeGuild()

    cog.admin_web_guild_id = 9001
    cog.bot = FakeBot()

    roles = asyncio.run(cog.admin_list_roles())

    assert roles == [
        {"id": "7001", "name": "Management"},
        {"id": "7002", "name": "Raid Team"},
    ]


def test_admin_creates_and_updates_event_and_live_timer(admin_client):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)

    create = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "name": "Daily Raid",
            "schedule": "daily",
            "time": "20:00",
            "timezone": "UTC",
            "alert_seconds": "600",
            "alert_mention": "@everyone",
            "extra_informations": "Join voice",
            "image": str(image_path).replace("\\", "/"),
        },
    )
    assert create.status_code == 200, create.get_json()
    event = create.get_json()
    event_id = event["id"]
    assert event["name"] == "Daily Raid"
    assert event["alert_enabled"] is True
    assert event["next_timestamp"] > time.time()
    scheduled_timestamp = event["next_timestamp"]
    assert cog.boss_timers[scheduled_timestamp]["static_id"] == event_id

    update = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "id": event_id,
            "name": "Updated Raid",
            "schedule": "daily",
            "time": "21:00",
            "timezone": "UTC",
            "alert_seconds": "300",
            "alert_enabled": "false",
            "alert_mention": "<@&123456789012345678>",
            "extra_informations": "Updated instructions",
            "image": str(image_path).replace("\\", "/"),
        },
    )
    assert update.status_code == 200
    updated = update.get_json()
    assert updated["name"] == "Updated Raid"
    assert updated["alert_mention"] == "<@&123456789012345678>"
    assert updated["alert_enabled"] is False
    assert updated["next_timestamp"] != scheduled_timestamp
    assert scheduled_timestamp not in cog.boss_timers
    assert cog.boss_timers[updated["next_timestamp"]]["name"] == "Updated Raid"
    assert cog.boss_timers[updated["next_timestamp"]]["alert_enabled"] is False
    assert not cog._should_alert_now(
        updated["next_timestamp"],
        cog.boss_timers[updated["next_timestamp"]],
        now=updated["next_timestamp"] - 30,
    )


def test_admin_skips_next_occurrence_of_selected_recurring_event(admin_client, monkeypatch):
    client, cog = admin_client
    token = login(client)
    event_id = "recurring-event"
    cog.static_events[event_id] = {
        "id": event_id,
        "name": "Daily Raid",
        "schedule": "daily",
        "time": "20:00",
        "timezone": "UTC",
        "image": str(image_file(cog)),
    }
    other_event_id = "other-recurring-event"
    cog.static_events[other_event_id] = {
        "id": other_event_id,
        "name": "Daily Raid",
        "schedule": "daily",
        "time": "20:00",
        "timezone": "UTC",
        "image": cog.static_events[event_id]["image"],
    }
    cog.boss_timers = {
        500: {"name": "Daily Raid", "static_id": other_event_id},
        1000: {"name": "Daily Raid", "static_id": event_id},
    }
    monkeypatch.setattr(cog, "_get_next_occurrence", lambda _event, after=None: 2000)

    missing_csrf = client.post(f"/api/events/{event_id}/skip")
    assert missing_csrf.status_code == 400
    assert 1000 in cog.boss_timers

    response = client.post(
        f"/api/events/{event_id}/skip",
        headers={"X-CSRF-Token": token},
    )

    assert response.status_code == 200, response.get_json()
    result = response.get_json()
    assert result["skipped_timestamp"] == 1000
    assert result["next_timestamp"] == 2000
    assert result["event"]["id"] == event_id
    assert result["event"]["next_timestamp"] == 2000
    assert 1000 not in cog.boss_timers
    assert cog.boss_timers[2000]["static_id"] == event_id
    assert cog.boss_timers[500]["static_id"] == other_event_id
    saved_events = json.loads(cog.static_events_file.read_text(encoding="utf-8"))
    assert saved_events[0]["skip_until"] == 1000


def test_admin_does_not_skip_one_time_events(admin_client):
    client, cog = admin_client
    token = login(client)
    event_id = "one-time-event"
    cog.static_events[event_id] = {
        "id": event_id,
        "name": "Launch",
        "is_one_time": True,
    }
    cog.boss_timers = {
        1000: {"name": "Launch", "static_id": event_id},
    }

    response = client.post(
        f"/api/events/{event_id}/skip",
        headers={"X-CSRF-Token": token},
    )

    assert response.status_code == 400
    assert response.get_json()["error"] == "Einmalige Events können nicht übersprungen werden."
    assert event_id in cog.static_events
    assert 1000 in cog.boss_timers


def test_admin_rejects_invalid_schedule_without_changing_event(admin_client):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)
    event_id = "event-one"
    cog.static_events[event_id] = {
        "id": event_id,
        "name": "Existing",
        "schedule": "daily",
        "time": "20:00",
        "timezone": "UTC",
        "image": str(image_path),
        "alert_seconds": 300,
    }
    cog.boss_timers[1234567890] = {"static_id": event_id, "name": "Existing"}

    response = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "id": event_id,
            "name": "Changed",
            "schedule": "not-a-day",
            "time": "21:00",
            "timezone": "UTC",
            "alert_seconds": "300",
            "image": str(image_path),
        },
    )

    assert response.status_code == 400
    assert cog.static_events[event_id]["name"] == "Existing"
    assert cog.boss_timers[1234567890]["name"] == "Existing"


def test_admin_does_not_allow_manual_reordering_and_deletes_events(admin_client):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)
    cog.static_events = {
        event_id: {
            "id": event_id,
            "name": event_id,
            "schedule": "daily",
            "time": "20:00",
            "timezone": "UTC",
            "image": str(image_path),
        }
        for event_id in ("first", "second")
    }
    cog._save_static_events()

    reorder = client.post(
        "/api/events/reorder",
        headers={"X-CSRF-Token": token},
        json={"ids": ["second", "first"]},
    )
    assert reorder.status_code == 405
    assert list(cog.static_events) == ["first", "second"]
    saved_events = json.loads(cog.static_events_file.read_text(encoding="utf-8"))
    assert [event["id"] for event in saved_events] == ["first", "second"]

    cog.boss_timers[1234567890] = {"static_id": "second", "name": "second"}
    deleted = client.delete(
        "/api/events/second",
        headers={"X-CSRF-Token": token},
    )
    assert deleted.status_code == 200
    assert "second" not in cog.static_events
    assert 1234567890 not in cog.boss_timers
    assert list(cog.static_events) == ["first"]


def test_admin_page_includes_language_selector_and_image_viewer(admin_client):
    client, _ = admin_client
    login(client)

    response = client.get("/")

    assert response.status_code == 200
    assert b'data-language-selector' in response.data
    assert b'id="image-dialog"' in response.data
    assert b'id="bot-settings-form"' in response.data
    assert b'id="bot-output-language"' in response.data
    settings_start = response.data.index(b'<dialog id="bot-settings-dialog"')
    settings_end = response.data.index(b'</dialog>', settings_start)
    assert settings_start < response.data.index(b'id="download-backup"') < settings_end
    assert settings_start < response.data.index(b'id="restore-backup"') < settings_end
    assert b'admin-i18n.js' in response.data


def test_admin_backup_download_and_restore_includes_events_settings_and_images(admin_client):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)
    cog.boss_command_channel_id = 222
    cog.allowed_boss_manager_role_ids = frozenset({333})
    cog.admin_web_user_ids = frozenset({444})
    cog.admin_web_user_names = {444: "Allowed User"}
    cog.bot_language = "ru"
    cog.static_events = {
        "backup-event": {
            "id": "backup-event",
            "name": "Daily Raid",
            "schedule": "daily",
            "time": "23:59",
            "timezone": "UTC",
            "alert_seconds": 900,
            "alert_mention": "<@&333>",
            "alert_enabled": False,
            "extra_informations": "Bring supplies",
            "image": str(image_path),
            "is_reused_image": False,
            "is_one_time": False,
        }
    }
    cog.boss_timers = {
        1000: {"static_id": "backup-event", "name": "Daily Raid"},
        1_800_000_001: {"name": "Manual timer"},
    }
    cog._save_static_events()

    download = client.get("/api/backup")

    assert download.status_code == 200
    assert download.mimetype == "application/zip"
    with zipfile.ZipFile(io.BytesIO(download.data)) as archive:
        assert archive.namelist() == ["manifest.json", "images/image-0001.png"]
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["format"] == "discord-raven-timer-backup"
    assert manifest["bot_settings"]["boss_command_channel_id"] == 222
    assert manifest["bot_settings"]["allowed_boss_manager_role_ids"] == [333]
    assert manifest["bot_settings"]["bot_language"] == "ru"
    assert "admin_web_user_ids" not in manifest["bot_settings"]
    assert "admin_web_user_names" not in manifest["bot_settings"]
    assert manifest["events"][0]["image_asset"] == "images/image-0001.png"
    assert manifest["events"][0]["image_name"] == image_path.name
    assert manifest["events"][0]["alert_enabled"] is False
    assert "image" not in manifest["events"][0]

    cog.static_events = {}
    cog.boss_timers = {1_800_000_001: {"name": "Manual timer"}}
    cog.admin_web_user_ids = frozenset({555})
    cog.admin_web_user_names = {555: "Another User"}
    response = client.post(
        "/api/backup",
        headers={"X-CSRF-Token": token},
        data={"backup": (io.BytesIO(download.data), "raven-timer-backup.zip")},
    )

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {"ok": True, "event_count": 1}
    restored = cog.static_events["backup-event"]
    assert restored["name"] == "Daily Raid"
    assert restored["alert_seconds"] == 900
    assert restored["alert_mention"] == "<@&333>"
    assert restored["alert_enabled"] is False
    assert restored["extra_informations"] == "Bring supplies"
    assert cog.admin_resolve_image(restored["image"]).is_file()
    assert Path(restored["image"]).name == f"{image_path.stem} (2){image_path.suffix}"
    assert cog.boss_command_channel_id == 222
    assert cog.allowed_boss_manager_role_ids == frozenset({333})
    assert cog.admin_web_user_ids == frozenset({555})
    assert cog.admin_web_user_names == {555: "Another User"}
    assert cog.bot_language == "ru"
    assert cog.boss_timers[1_800_000_001]["name"] == "Manual timer"
    assert 1000 not in cog.boss_timers
    assert any(timer.get("static_id") == "backup-event" for timer in cog.boss_timers.values())


def test_admin_rejects_invalid_backup_without_replacing_current_events(admin_client):
    client, cog = admin_client
    token = login(client)
    cog.static_events = {"keep": {"id": "keep", "name": "Keep"}}

    response = client.post(
        "/api/backup",
        headers={"X-CSRF-Token": token},
        data={"backup": (io.BytesIO(b"not a zip"), "invalid.zip")},
    )

    assert response.status_code == 400
    assert "ungültig oder beschädigt" in response.get_json()["error"]
    assert list(cog.static_events) == ["keep"]


def test_admin_uploads_valid_image_and_rejects_unsupported_format(admin_client):
    client, cog = admin_client
    token = login(client)
    upload = io.BytesIO()
    Image.new("RGB", (30, 30), color="red").save(upload, format="PNG")

    response = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "name": "Uploaded event",
            "schedule": "daily",
            "time": "20:00",
            "timezone": "UTC",
            "alert_seconds": "300",
            "image_upload": (io.BytesIO(upload.getvalue()), "boss.png"),
        },
    )
    assert response.status_code == 200, response.get_json()
    first_event = response.get_json()
    saved_image = first_event["image"]
    assert saved_image.endswith("boss.png")
    assert cog.admin_resolve_image(saved_image).is_file()

    response = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "name": "Second uploaded event",
            "schedule": "daily",
            "time": "20:00",
            "timezone": "UTC",
            "alert_seconds": "300",
            "image_upload": (io.BytesIO(upload.getvalue()), "boss.png"),
        },
    )
    assert response.status_code == 200, response.get_json()
    second_image = response.get_json()["image"]
    assert second_image.endswith("boss (2).png")

    response = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "name": "Bad upload",
            "schedule": "daily",
            "time": "20:00",
            "timezone": "UTC",
            "alert_seconds": "300",
            "image_upload": (io.BytesIO(b"not an image"), "boss.svg"),
        },
    )
    assert response.status_code == 400
    assert len(cog.static_events) == 2

    deleted = client.delete(
        f"/api/events/{first_event['id']}",
        headers={"X-CSRF-Token": token},
    )
    assert deleted.status_code == 200
    assert not cog.admin_resolve_image(saved_image)
    assert cog.admin_resolve_image(second_image).is_file()


def test_admin_deletes_only_unused_images_in_the_library(admin_client, tmp_path):
    client, cog = admin_client
    image_path = image_file(cog)
    image = str(image_path)
    assert client.delete("/api/images", json={"path": image}).status_code == 401
    token = login(client)
    assert client.delete("/api/images", json={"path": image}).status_code == 400

    cog.static_events = {"event": {"id": "event", "image": image_path.as_posix()}}
    response = client.delete(
        "/api/images", headers={"X-CSRF-Token": token}, json={"path": image}
    )
    assert response.status_code == 400
    assert image_path.exists()

    cog.static_events = {}
    cog.boss_timers = {1000: {"name": "Timer", "image": image_path.as_posix()}}
    response = client.delete(
        "/api/images", headers={"X-CSRF-Token": token}, json={"path": image}
    )
    assert response.status_code == 400
    assert image_path.exists()

    cog.boss_timers = {}
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"keep")
    response = client.delete(
        "/api/images", headers={"X-CSRF-Token": token}, json={"path": str(outside)}
    )
    assert response.status_code == 400
    assert outside.exists()
    nested = cog.static_image_dir / "nested"
    nested.mkdir()
    nested_image = nested / "image.png"
    nested_image.write_bytes(b"keep")
    response = client.delete(
        "/api/images", headers={"X-CSRF-Token": token}, json={"path": str(nested_image)}
    )
    assert response.status_code == 400
    assert nested_image.exists()

    response = client.delete(
        "/api/images", headers={"X-CSRF-Token": token}, json={"path": image}
    )
    assert response.status_code == 200
    assert response.get_json() == {"ok": True}
    assert not image_path.exists()
    assert client.get("/api/images").get_json() == []


def test_admin_creates_one_time_event(admin_client):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)

    response = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "name": "Launch",
            "is_one_time": "on",
            "date": "2099-12-31",
            "time": "20:30",
            "timezone": "Europe/Berlin",
            "alert_seconds": "900",
            "image": str(image_path).replace("\\", "/"),
        },
    )

    assert response.status_code == 200, response.get_json()
    event = response.get_json()
    assert event["is_one_time"] is True
    assert event["date"] == "2099-12-31"
    assert event["next_timestamp"] > time.time()
    assert "schedule" not in cog.static_events[event["id"]]


def test_admin_creates_one_time_event_from_relative_duration(admin_client, boss_module, monkeypatch):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)
    now = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(boss_module, "time", SimpleNamespace(time=lambda: now))

    response = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "name": "Relative launch",
            "is_one_time": "on",
            "date": "in 1 Tag 21 Stunden 5 Minuten",
            "time": "",
            "timezone": "UTC",
            "alert_seconds": "300",
            "image": str(image_path).replace("\\", "/"),
        },
    )

    assert response.status_code == 200, response.get_json()
    event = response.get_json()
    assert event["date"] == "2026-01-03"
    assert event["time"] == "07:05"
    assert event["next_timestamp"] == now + 45 * 3600 + 5 * 60


def test_admin_creates_one_time_event_from_russian_relative_duration(admin_client, boss_module, monkeypatch):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)
    now = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(boss_module, "time", SimpleNamespace(time=lambda: now))

    response = client.post(
        "/api/events",
        headers={"X-CSRF-Token": token},
        data={
            "name": "Russian relative launch",
            "is_one_time": "on",
            "date": "через 1 день 21 час и 5 минут",
            "time": "",
            "timezone": "UTC",
            "alert_seconds": "300",
            "image": str(image_path).replace("\\", "/"),
        },
    )

    assert response.status_code == 200, response.get_json()
    event = response.get_json()
    assert event["date"] == "2026-01-03"
    assert event["time"] == "07:05"
    assert event["next_timestamp"] == now + 45 * 3600 + 5 * 60


def test_admin_event_image_preview_is_authenticated_and_path_limited(admin_client, tmp_path, monkeypatch):
    client, cog = admin_client
    token = login(client)
    image_path = image_file(cog)
    event_id = "preview"
    cog.static_events[event_id] = {
        "id": event_id,
        "name": "Preview",
        "schedule": "daily",
        "time": "20:00",
        "image": str(image_path).replace("\\", "/"),
    }

    image_url = client.get("/api/events").get_json()[0]["image_url"]
    assert client.get(image_url).status_code == 200
    assert client.get("/images/C%3A%2FWindows%2Fsecret.png").status_code == 404
    assert client.get("/images?path=C%3A%2FWindows%2Fsecret.png").status_code == 404

    unix_image_path = "/tmp/static_images/event.png"
    original_resolver = cog.admin_resolve_image
    monkeypatch.setattr(
        cog,
        "admin_resolve_image",
        lambda path: image_path if path == unix_image_path else original_resolver(path),
    )
    cog.static_events[event_id]["image"] = unix_image_path
    unix_image_url = client.get("/api/events").get_json()[0]["image_url"]
    assert unix_image_url == "/images?path=%2Ftmp%2Fstatic_images%2Fevent.png&guild_id=1"
    assert client.get(unix_image_url).status_code == 200

    outside = tmp_path / "secret.png"
    outside.write_bytes(image_path.read_bytes())
    assert cog.admin_resolve_image(str(outside)) is None


def test_loading_event_without_id_preserves_it_and_assigns_id(cog):
    cog.static_events_file.write_text(
        '[{"name":"Legacy event","schedule":"daily","time":"20:00","image":"legacy.png"}]',
        encoding="utf-8",
    )

    cog._load_static_events()

    assert len(cog.static_events) == 1
    event_id, event = next(iter(cog.static_events.items()))
    assert event["id"] == event_id
    assert event["name"] == "Legacy event"


def test_admin_server_starts_serves_login_and_stops(cog):
    server = AdminWebServer(
        cog,
        "test-client-id",
        "http://localhost:8080/oauth/callback",
        "127.0.0.1",
        0,
    )
    asyncio.run(_start_server(server))
    try:
        address = f"http://127.0.0.1:{server.server.server_port}/login"
        with urllib.request.urlopen(address, timeout=5) as response:
            assert response.status == 200
            assert "Boss-Admin" in response.read().decode("utf-8")
    finally:
        server.stop()
    assert server.server is None


async def _start_server(server):
    server.start(asyncio.get_running_loop())
