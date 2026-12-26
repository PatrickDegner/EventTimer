import discord
from discord.ext import commands, tasks
from discord import app_commands
import io
from pathlib import Path
from PIL import Image, ImageGrab
import json
import os
import asyncio
import time
import filecmp
import shutil
import tempfile
import zipfile
import zlib
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal
import re
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones
from urllib.parse import urlsplit
from dotenv import load_dotenv
import aiohttp
from admin_web import AdminWebServer, DiscordOAuthError
from cogs.bot_i18n import BOT_LANGUAGES, DEFAULT_BOT_LANGUAGE, bot_text, translate_command_error

# Load environment variables
load_dotenv()

MAX_TIMER_SECONDS = 24 * 60 * 60
MAX_BACKUP_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_BACKUP_IMAGE_BYTES = 50 * 1024 * 1024
MAX_BACKUP_TOTAL_BYTES = 250 * 1024 * 1024
MAX_BACKUP_MANIFEST_BYTES = 20 * 1024 * 1024
MAX_BACKUP_EVENTS = 5000


ALL_TIMEZONE_NAMES = tuple(sorted(available_timezones()))


def resolve_zone(name: str | None):
    """Returns a ZoneInfo for an IANA name, or None to use the host's local time."""
    if not name or not str(name).strip():
        return None
    try:
        return ZoneInfo(str(name).strip())
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        raise ValueError(
            f"Unknown timezone '{name}'. Use an IANA name like Europe/Berlin or America/New_York."
        )


try:
    DEFAULT_ZONE = resolve_zone(os.getenv('TIMEZONE'))
except ValueError as exc:
    print(f"Invalid TIMEZONE in .env, falling back to server local time: {exc}")
    DEFAULT_ZONE = None

class ConfirmDeleteView(discord.ui.View):
    """Shows what /boss delete would remove before anything is destroyed."""

    def __init__(self, cog: 'BossTimers', boss_name: str, requester_id: int, timeout=60):
        super().__init__(timeout=timeout)
        self.cog = cog
        self.boss_name = boss_name
        self.requester_id = requester_id
        self.message = None
        self.completed = False
        for child in self.children:
            if child.custom_id == "boss-delete-confirm":
                child.label = cog._t("delete_button")
            elif child.custom_id == "boss-delete-cancel":
                child.label = cog._t("cancel_button")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                self.cog._t("delete_other_user"),
                ephemeral=True,
            )
            return False
        return True

    def _disable_all(self):
        for child in self.children:
            child.disabled = True

    @discord.ui.button(
        label="Delete",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="boss-delete-confirm",
    )
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.completed = True
        self._disable_all()
        self.stop()

        async with self.cog.UPDATE_MESSAGE_LOCKED:
            deleted_timers, deleted_events = self.cog._delete_boss_entries(self.boss_name)

        await interaction.response.edit_message(
            content=self.cog._t(
                "delete_complete",
                timers=deleted_timers,
                events=deleted_events,
                name=self.boss_name,
            ),
            view=self,
        )

    @discord.ui.button(
        label="Cancel",
        style=discord.ButtonStyle.secondary,
        emoji="❌",
        custom_id="boss-delete-cancel",
    )
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.completed = True
        self._disable_all()
        self.stop()
        await interaction.response.edit_message(
            content=self.cog._t("delete_cancelled", name=self.boss_name),
            view=self,
        )

    async def on_timeout(self):
        if self.completed or self.message is None:
            return
        self._disable_all()
        try:
            await self.message.edit(
                content=self.cog._t("delete_timeout", name=self.boss_name),
                view=self,
            )
        except discord.HTTPException:
            pass


class BossTimers(commands.Cog):
    def __init__(self, bot, guild_id: int | None = None):
        self.bot = bot
        self.guild_contexts = {} if guild_id is None else None
        self._tasks_started = False
        self.guild_id = guild_id
        self.boss_timers = {}
        self.update_message_id = None
        self.upcoming_message_id = None
        self.last_update_event_key = None
        self.UPDATE_MESSAGE_LOCKED = asyncio.Lock()
        self.data_dir = Path('data') / 'guilds' / str(guild_id) if guild_id else Path('data')
        self.bot_settings_file = self.data_dir / 'bot_settings.json'
        self.static_events_file = self.data_dir / 'events.json'
        self.legacy_static_events_file = self.data_dir / 'static_events.json'
        self.timers_file = self.data_dir / 'timers.json'
        self.static_image_dir = self.data_dir / 'static_images'
        self.legacy_boss_image_dir = self.data_dir / 'boss_images'
        self.boss_command_channel_id = 0
        self.allowed_boss_manager_role_ids = frozenset()
        self.bot_language = DEFAULT_BOT_LANGUAGE
        owner_id_text = os.getenv('ADMIN_WEB_OWNER_ID', '').strip()
        try:
            self.admin_web_owner_id = (
                self._parse_settings_id(owner_id_text, 'ADMIN_WEB_OWNER_ID')
                if owner_id_text
                else None
            )
        except ValueError as exc:
            raise ValueError(
                "ADMIN_WEB_OWNER_ID must be a positive numeric Discord user ID."
            ) from exc
        self.admin_web_user_ids = frozenset()
        self.admin_web_user_names = {}
        self.static_events = {}
        self.admin_web_client_id = os.getenv('DISCORD_OAUTH_CLIENT_ID', '').strip()
        self.admin_web_client_secret = os.getenv('DISCORD_OAUTH_CLIENT_SECRET', '').strip()
        self.admin_web_redirect_uri = os.getenv('DISCORD_OAUTH_REDIRECT_URI', '').strip()
        if self.admin_web_client_id and not self.admin_web_client_id.isdigit():
            raise ValueError("DISCORD_OAUTH_CLIENT_ID must be the numeric Discord Application ID.")
        if self.admin_web_redirect_uri:
            redirect_parts = urlsplit(self.admin_web_redirect_uri)
            if (
                redirect_parts.scheme not in {'http', 'https'}
                or not redirect_parts.hostname
                or redirect_parts.path != '/oauth/callback'
                or redirect_parts.query
                or redirect_parts.fragment
            ):
                raise ValueError(
                    "DISCORD_OAUTH_REDIRECT_URI must be an HTTP(S) URL ending in /oauth/callback."
                )
        self.admin_web_guild_id = guild_id
        self.admin_web_host = os.getenv('ADMIN_WEB_HOST', '127.0.0.1')
        self.admin_web_port = int(os.getenv('ADMIN_WEB_PORT', '8080'))
        if not 1 <= self.admin_web_port <= 65535:
            raise ValueError("ADMIN_WEB_PORT must be between 1 and 65535.")
        public_guild_ids = os.getenv('PUBLIC_TIMER_GUILD_IDS', '').strip()
        self.public_timer_guild_ids = frozenset(
            self._parse_settings_id(value, 'PUBLIC_TIMER_GUILD_IDS')
            for value in public_guild_ids.split(',')
        ) if public_guild_ids else frozenset()
        self.public_timer_enabled = guild_id in self.public_timer_guild_ids
        admin_enabled = bool(
            self.admin_web_client_id
            and self.admin_web_client_secret
            and self.admin_web_redirect_uri
            and self.admin_web_owner_id
        )
        self.admin_web = (
            AdminWebServer(
                self,
                self.admin_web_client_id,
                self.admin_web_redirect_uri,
                self.admin_web_host,
                self.admin_web_port,
                admin_enabled=admin_enabled,
            )
            if guild_id is None and (admin_enabled or self.public_timer_guild_ids)
            else None
        )
        if guild_id is not None:
            self._load_bot_settings()
            self._migrate_legacy_static_events_file()
            self._load_timers()
            self._load_static_events()
            self._migrate_legacy_boss_images()
            self._remove_expired_one_time_events()
            self._schedule_all_static_events()

    @staticmethod
    def _parse_settings_id(value, setting_name: str, allow_zero: bool = False) -> int:
        if isinstance(value, bool):
            raise ValueError(f"{setting_name} must be a numeric Discord ID.")
        text = str(value).strip()
        if not re.fullmatch(r'\d+', text):
            raise ValueError(f"{setting_name} must be a numeric Discord ID.")
        identifier = int(text)
        if identifier < 0 or (identifier == 0 and not allow_zero):
            raise ValueError(f"{setting_name} must be a positive Discord ID.")
        return identifier

    @classmethod
    def _parse_settings_role_ids(cls, values, setting_name: str) -> frozenset[int]:
        if not isinstance(values, list):
            raise ValueError(f"{setting_name} must be a list of Discord role IDs.")
        return frozenset(
            cls._parse_settings_id(value, setting_name)
            for value in values
        )

    @classmethod
    def _parse_settings_user_ids(cls, values, setting_name: str) -> frozenset[int]:
        if not isinstance(values, list):
            raise ValueError("Die Nutzerliste muss gültige Discord-Benutzer-IDs enthalten.")
        try:
            return frozenset(
                cls._parse_settings_id(value, setting_name)
                for value in values
            )
        except ValueError as exc:
            raise ValueError(
                "Die Nutzerliste muss gültige Discord-Benutzer-IDs enthalten."
            ) from exc

    def _load_bot_settings(self):
        self.bot_language = getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE)
        if not self.bot_settings_file.exists():
            return

        try:
            with self.bot_settings_file.open('r', encoding='utf-8') as settings_file:
                settings = json.load(settings_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Unable to load bot settings from {self.bot_settings_file}: {exc}") from exc

        if not isinstance(settings, dict):
            raise ValueError(f"Bot settings in {self.bot_settings_file} must be a JSON object.")

        public_timer_enabled = settings.get(
            'public_timer_enabled', getattr(self, 'public_timer_enabled', False)
        )
        if not isinstance(public_timer_enabled, bool):
            raise ValueError("public_timer_enabled must be a boolean.")
        self.public_timer_enabled = public_timer_enabled

        language = settings.get('bot_language', self.bot_language)
        if not isinstance(language, str) or language not in BOT_LANGUAGES:
            raise ValueError("bot_language must be one of: de, en, ru.")
        self.bot_language = language

        if 'boss_command_channel_id' in settings:
            self.boss_command_channel_id = self._parse_settings_id(
                settings['boss_command_channel_id'],
                'boss_command_channel_id',
                allow_zero=True,
            )
        if 'allowed_boss_manager_role_ids' in settings:
            self.allowed_boss_manager_role_ids = self._parse_settings_role_ids(
                settings['allowed_boss_manager_role_ids'],
                'allowed_boss_manager_role_ids',
            )
        if 'admin_web_user_ids' in settings:
            user_ids = self._parse_settings_user_ids(
                settings['admin_web_user_ids'],
                'admin_web_user_ids',
            )
            self.admin_web_user_ids = user_ids - {self.admin_web_owner_id}
        saved_user_names = settings.get('admin_web_user_names', {})
        if not isinstance(saved_user_names, dict):
            raise ValueError("admin_web_user_names must be an object.")
        self.admin_web_user_names = {}
        for user_id_text, name in saved_user_names.items():
            user_id = self._parse_settings_id(user_id_text, 'admin_web_user_names')
            if user_id not in self.admin_web_user_ids:
                continue
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
                raise ValueError(
                    "admin_web_user_names must contain non-empty names of at most 80 characters."
                )
            self.admin_web_user_names[user_id] = name.strip()

    def _write_bot_settings(
        self,
        channel_id: int,
        role_ids: frozenset[int],
        bot_language: str | None = None,
        admin_web_user_ids: frozenset[int] | None = None,
        admin_web_user_names: dict[int, str] | None = None,
        public_timer_enabled: bool | None = None,
    ):
        self.bot_settings_file.parent.mkdir(parents=True, exist_ok=True)
        user_ids = (
            self.admin_web_user_ids
            if admin_web_user_ids is None
            else admin_web_user_ids
        )
        user_names = (
            self.admin_web_user_names
            if admin_web_user_names is None
            else admin_web_user_names
        )
        payload = {
            'boss_command_channel_id': channel_id,
            'allowed_boss_manager_role_ids': sorted(role_ids),
            'admin_web_user_ids': sorted(user_ids),
            'admin_web_user_names': {
                str(user_id): user_names[user_id]
                for user_id in sorted(user_ids)
                if user_id in user_names and user_names[user_id].strip()
            },
            'bot_language': bot_language or getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
            'public_timer_enabled': (
                getattr(self, 'public_timer_enabled', False)
                if public_timer_enabled is None else public_timer_enabled
            ),
        }
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                dir=self.bot_settings_file.parent,
                prefix=f'.{self.bot_settings_file.name}.',
                suffix='.tmp',
                delete=False,
            ) as settings_file:
                temporary_path = Path(settings_file.name)
                json.dump(payload, settings_file, indent=2)
            os.replace(temporary_path, self.bot_settings_file)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()

    def _t(self, key: str, **values) -> str:
        return bot_text(getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE), key, **values)

    def _command_error(self, error: Exception | str, include_icon: bool = False) -> str:
        message = translate_command_error(
            getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
            error,
        )
        return f"❌ {message}" if include_icon and not message.startswith("❌") else message

    def _localized_zone_label(self, zone) -> str:
        return str(zone) if zone is not None else self._t("server_local_time")

    @staticmethod
    def _naive_to_timestamp(naive_dt: datetime, zone) -> int:
        """Interprets a wall-clock datetime as belonging to the given zone."""
        if zone is None:
            return int(naive_dt.timestamp())
        return int(naive_dt.replace(tzinfo=zone).timestamp())

    @staticmethod
    def _wall_clock_now(zone) -> datetime:
        if zone is None:
            return datetime.now()
        return datetime.now(zone).replace(tzinfo=None)

    @staticmethod
    def _wall_clock_at(timestamp: float, zone) -> datetime:
        if zone is None:
            return datetime.fromtimestamp(timestamp)
        return datetime.fromtimestamp(timestamp, zone).replace(tzinfo=None)

    def _event_zone(self, event: dict):
        """Zone an event was created in; falls back to the configured default."""
        try:
            zone = resolve_zone(event.get('timezone'))
        except ValueError:
            return DEFAULT_ZONE
        return zone if zone is not None else DEFAULT_ZONE

    def _known_event_names(self) -> list[str]:
        """Every name that /boss edit or /boss delete could act on."""
        names = {data['name'] for data in self.boss_timers.values() if data.get('name')}
        names.update(event['name'] for event in self.static_events.values() if event.get('name'))
        return sorted(names, key=str.lower)

    def _known_recurring_static_names(self) -> list[str]:
        names = {
            event['name'] for event in self.static_events.values()
            if event.get('name') and not event.get('is_one_time')
        }
        return sorted(names, key=str.lower)

    async def _boss_name_autocomplete(self, interaction: discord.Interaction, current: str):
        self = self._interaction_context(interaction)
        typed = current.strip().lower()
        matches = [name for name in self._known_event_names() if typed in name.lower()][:25]
        return [app_commands.Choice(name=name, value=name) for name in matches]

    async def _recurring_static_name_autocomplete(self, interaction: discord.Interaction, current: str):
        self = self._interaction_context(interaction)
        typed = current.strip().lower()
        matches = [name for name in self._known_recurring_static_names() if typed in name.lower()][:25]
        return [app_commands.Choice(name=name, value=name) for name in matches]

    def _collect_delete_targets(self, boss_name: str) -> tuple[list[tuple[int, dict]], list[str]]:
        """Returns the timers and static event ids that /boss delete would remove."""
        target = boss_name.strip().lower()
        timers = sorted(
            (timestamp, data) for timestamp, data in self.boss_timers.items()
            if data.get('name', '').strip().lower() == target
        )
        static_ids = [
            event_id for event_id, event in self.static_events.items()
            if event.get('name', '').strip().lower() == target
        ]
        return timers, static_ids

    def _delete_boss_entries(self, boss_name: str) -> tuple[int, int]:
        """Removes matching timers and static events. Returns (timers, static events)."""
        timers, static_ids = self._collect_delete_targets(boss_name)

        for timestamp, _ in timers:
            removed_timer = self.boss_timers.pop(timestamp, None)
            self._cleanup_timer_image(removed_timer)

        for event_id in static_ids:
            event = self.static_events.pop(event_id, None)
            if event and not event.get('is_reused_image'):
                self._delete_file_if_exists(event.get('image'))

        if static_ids:
            self._save_static_events()
        if timers:
            self._save_timers()

        self.last_update_event_key = None
        return len(timers), len(static_ids)

    def _skip_static_occurrence(self, boss_name: str) -> tuple[int, int, dict]:
        """Skips the soonest recurring static occurrence matching boss_name."""
        target = boss_name.strip().lower()
        matches = []
        for timestamp, timer in self.boss_timers.items():
            static_event = self.static_events.get(timer.get('static_id'))
            if (
                timer.get('name', '').strip().lower() == target
                and static_event
                and not static_event.get('is_one_time')
            ):
                matches.append((timestamp, timer, static_event))

        if not matches:
            raise LookupError(f"No recurring static timer found for '{boss_name}'.")

        return self._apply_static_skip(*min(matches, key=lambda item: item[0]))

    def _apply_static_skip(
        self,
        skipped_timestamp: int,
        skipped_timer: dict,
        static_event: dict,
    ) -> tuple[int, int, dict]:
        previous_skip_until = static_event.get('skip_until')
        static_event['skip_until'] = skipped_timestamp
        del self.boss_timers[skipped_timestamp]
        next_timestamp = self._schedule_static_event(static_event, after=skipped_timestamp)
        if next_timestamp is None:
            self.boss_timers[skipped_timestamp] = skipped_timer
            if previous_skip_until is None:
                static_event.pop('skip_until', None)
            else:
                static_event['skip_until'] = previous_skip_until
            raise RuntimeError(f"Could not schedule the next occurrence of '{boss_name}'.")

        self._save_static_events()
        self.last_update_event_key = None
        return skipped_timestamp, next_timestamp, static_event

    @staticmethod
    def _build_delete_preview(
        boss_name: str,
        timers: list,
        static_ids: list,
        language: str = DEFAULT_BOT_LANGUAGE,
    ) -> str:
        lines = [
            bot_text(
                language,
                "delete_preview",
                timer_count=len(timers),
                event_count=len(static_ids),
                name=boss_name,
            )
        ]
        for timestamp, _ in timers[:10]:
            lines.append(bot_text(language, "delete_timer", timestamp=timestamp))
        if len(timers) > 10:
            lines.append(bot_text(language, "delete_more_timers", count=len(timers) - 10))
        if static_ids:
            lines.append(bot_text(language, "delete_event_definition"))
        lines.append(bot_text(language, "delete_prompt"))
        return "\n".join(lines)

    async def _timezone_autocomplete(self, interaction: discord.Interaction, current: str):
        typed = current.strip().lower()
        matches = [name for name in ALL_TIMEZONE_NAMES if typed in name.lower()][:25]
        return [app_commands.Choice(name=name, value=name) for name in matches]

    @staticmethod
    def _parse_alert_time(alert_time: str | None) -> int:
        if alert_time is None:
            return 300

        text = str(alert_time).strip().lower()
        if not text:
            return 300
        if text in {'default', 'normal'}:
            return 300
        if text.isdigit():
            value = int(text)
            if 60 <= value <= 3600:
                return value
            raise ValueError("Alert time must be between 60 and 3600 seconds (1 to 60 minutes).")

        match = re.fullmatch(r'(?:([0-9]+)\s*(s|sec|secs|seconds?|m|min|mins|minutes?|h|hr|hrs|hours?))', text)
        if not match:
            raise ValueError("Invalid alert time. Use values like 5m, 15m, 1m, or 60m.")

        value = int(match.group(1))
        unit = match.group(2)
        if unit in {'s', 'sec', 'secs', 'second', 'seconds'}:
            seconds = value
        elif unit in {'m', 'min', 'mins', 'minute', 'minutes'}:
            seconds = value * 60
        elif unit in {'h', 'hr', 'hrs', 'hour', 'hours'}:
            seconds = value * 3600
        else:
            raise ValueError("Invalid alert time. Use values like 5m, 15m, 1m, or 60m.")

        if 60 <= seconds <= 3600:
            return seconds
        raise ValueError("Alert time must be between 60 and 3600 seconds (1 to 60 minutes).")

    @staticmethod
    def _parse_duration_seconds(text: str | None) -> int:
        """Parses '1h30m', '45m', '90' (minutes) or '2h 5m 10s' into seconds."""
        if text is None:
            raise ValueError("Enter a duration like 1h30m, 45m, or 90.")

        cleaned = str(text).strip().lower().replace(' ', '')
        if not cleaned:
            raise ValueError("Enter a duration like 1h30m, 45m, or 90.")

        if cleaned.isdigit():
            total = int(cleaned) * 60
        else:
            if not re.fullmatch(r'(?:\d+[hms])+', cleaned):
                raise ValueError("Invalid duration. Use values like 1h30m, 45m, or 90.")
            unit_seconds = {'h': 3600, 'm': 60, 's': 1}
            total = sum(
                int(value) * unit_seconds[unit]
                for value, unit in re.findall(r'(\d+)([hms])', cleaned)
            )

        if total <= 0:
            raise ValueError("Duration must be greater than zero.")
        if total > MAX_TIMER_SECONDS:
            raise ValueError(f"Duration must not exceed {MAX_TIMER_SECONDS // 3600} hours.")
        return total

    @staticmethod
    def _parse_relative_event_duration(text: str) -> int | None:
        """Parse a relative one-time-event duration, returning None for absolute dates."""
        cleaned = str(text).strip().casefold().replace('ё', 'е')
        cleaned = re.sub(
            r'^(?:(?:in|after|within|nach|через|спустя)\s+|в\s+течение\s+)?'
            r'(?:(?:about|around|approximately|ca\.?|etwa|ungefähr|примерно|около|приблизительно)\s+)?',
            '',
            cleaned,
        )
        matches = list(re.finditer(r'(\d+(?:[.,]\d+)?)\s*([^\W\d_]+)\.?', cleaned))
        if not matches:
            return None

        unit_seconds = {
            'w': 7 * 86400, 'wk': 7 * 86400, 'wks': 7 * 86400,
            'week': 7 * 86400, 'weeks': 7 * 86400,
            'woche': 7 * 86400, 'wochen': 7 * 86400,
            'н': 7 * 86400, 'нед': 7 * 86400, 'неделя': 7 * 86400,
            'недели': 7 * 86400, 'недель': 7 * 86400, 'неделю': 7 * 86400,
            'd': 86400, 'day': 86400, 'days': 86400,
            'tag': 86400, 'tage': 86400, 'tagen': 86400,
            'д': 86400, 'дн': 86400, 'день': 86400, 'дня': 86400,
            'дней': 86400, 'дни': 86400,
            'h': 3600, 'hr': 3600, 'hrs': 3600, 'hour': 3600,
            'hours': 3600, 'stunde': 3600, 'stunden': 3600, 'std': 3600,
            'ч': 3600, 'час': 3600, 'часа': 3600, 'часов': 3600,
            'часу': 3600, 'часам': 3600,
            'm': 60, 'min': 60, 'mins': 60, 'minute': 60,
            'minutes': 60, 'minuten': 60,
            'м': 60, 'мин': 60, 'минута': 60, 'минуты': 60,
            'минут': 60, 'минуту': 60,
            's': 1, 'sec': 1, 'secs': 1, 'second': 1, 'seconds': 1,
            'sek': 1, 'sekunde': 1, 'sekunden': 1,
            'с': 1, 'сек': 1, 'секунда': 1, 'секунды': 1,
            'секунд': 1, 'секунду': 1,
        }
        total_seconds = 0
        previous_end = 0
        for match in matches:
            separator = cleaned[previous_end:match.start()]
            if not re.fullmatch(r'\s*(?:(?:,|;|and|und|и)\s*)?', separator):
                raise ValueError(
                    "Use a relative duration like '15h 26min', '1 Tag 21 Stunden 5 Minuten', "
                    "or 'через 15 часов 26 минут'."
                )
            unit = match.group(2)
            if unit not in unit_seconds:
                raise ValueError(
                    "Use a relative duration like '15h 26min', '1 Tag 21 Stunden 5 Minuten', "
                    "or 'через 15 часов 26 минут'."
                )
            amount = Decimal(match.group(1).replace(',', '.'))
            total_seconds += int(amount * unit_seconds[unit])
            previous_end = match.end()

        if not re.fullmatch(r'\s*(?:(?:,|;|and|und|и)\s*)?', cleaned[previous_end:]):
            raise ValueError(
                "Use a relative duration like '15h 26min', '1 Tag 21 Stunden 5 Minuten', "
                "or 'через 15 часов 26 минут'."
            )
        if total_seconds <= 0:
            raise ValueError("A relative event duration must be greater than zero.")
        return total_seconds

    def _build_event_message_content(self, boss_name: str, timestamp: int, boss_data: dict | None) -> str:
        if boss_data is None:
            boss_data = {}

        content = self._t("event_announcement", name=boss_name, timestamp=timestamp)

        extra_informations = boss_data.get('extra_informations', boss_data.get('description', ''))
        if extra_informations:
            content += f"\n\n{extra_informations}"

        return content

    def _upcoming_timers(
        self, now: float | None = None, horizon_seconds: int = 24 * 60 * 60,
        timers: dict | None = None,
    ) -> list[tuple[int, dict]]:
        now_ts = now if now is not None else time.time()
        source = timers if timers is not None else self.boss_timers
        return [
            (timestamp, boss_data)
            for timestamp, boss_data in sorted(source.items())
            if now_ts <= timestamp <= now_ts + horizon_seconds
        ]

    def _build_upcoming_events_section(
        self,
        now: float | None = None,
        horizon_seconds: int = 24 * 60 * 60,
        max_items: int = 20,
        timers: dict | None = None,
    ) -> str:
        upcoming = self._upcoming_timers(now, horizon_seconds, timers)

        if not upcoming:
            return self._t("upcoming_empty")

        shown = upcoming[:max_items]
        lines = [self._t("upcoming_header")]
        for timestamp, boss_data in shown:
            boss_name = boss_data.get('name', self._t("upcoming_unknown"))
            lines.append(self._t("upcoming_item", name=boss_name, timestamp=timestamp))

        remaining = len(upcoming) - len(shown)
        if remaining > 0:
            lines.append(self._t("upcoming_more", count=remaining))

        return "\n".join(lines)

    @staticmethod
    def _normalize_alert_mention(mention: str | None) -> str:
        if mention is None:
            return '@here'

        text = str(mention).strip()
        if not text:
            return '@here'

        # Keep Discord role/user mention tokens intact.
        if text.startswith('<@') and text.endswith('>'):
            return text

        # Collapse any accidental repeated leading '@' for plain mentions.
        text_no_at = text.lstrip('@')
        if not text_no_at:
            return '@here'

        lowered = text_no_at.lower()
        if lowered in {'here', '@here'}:
            return '@here'
        if lowered in {'everyone', '@everyone'}:
            return '@everyone'

        return f'@{text_no_at}'

    def _build_alert_message_content(self, boss_name: str, boss_data: dict | None) -> str:
        mention = '@here'
        if boss_data is not None:
            mention = boss_data.get('alert_mention', '@here')
        mention = self._normalize_alert_mention(mention)
        return self._t("alert_message", mention=mention, name=boss_name)

    async def _build_server_alert_message(self, boss_name: str, boss_data: dict, guild: discord.Guild) -> str:
        mention = self._normalize_alert_mention(boss_data.get('alert_mention'))
        role_match = re.fullmatch(r'<@&(\d+)>', mention)
        if role_match:
            role_id = int(role_match.group(1))
            try:
                roles = await guild.fetch_roles()
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                print(f"Could not verify alert role {role_id} in server {guild.id} for {boss_name}: {exc}")
            else:
                if any(role.id == role_id for role in roles):
                    return self._build_alert_message_content(boss_name, boss_data)
                print(f"Alert role {role_id} is unavailable in server {guild.id}; select a new mention for {boss_name}.")
            return self._t("alert_message", mention='', name=boss_name).lstrip()
        return self._build_alert_message_content(boss_name, boss_data)

    def _should_alert_now(self, timestamp: int, boss_data: dict | None, now: float | None = None) -> bool:
        if boss_data is None or not boss_data.get('alert_enabled', True):
            return False

        now_ts = now if now is not None else time.time()
        time_until_spawn = timestamp - now_ts
        alert_seconds = boss_data.get('alert_seconds', 300)
        return 0 < time_until_spawn <= alert_seconds

    @staticmethod
    def _alert_message_delete_after(timestamp: int, now: float | None = None) -> float:
        now_ts = now if now is not None else time.time()
        return max(0, timestamp - now_ts)

    def _get_alert_candidates(self, now: float | None = None, timers: dict | None = None) -> list[tuple[int, dict]]:
        timers = timers if timers is not None else self.boss_timers
        now_ts = now if now is not None else time.time()
        candidates = []
        for timestamp, boss_data in timers.items():
            if self._should_alert_now(timestamp, boss_data, now=now_ts):
                candidates.append((timestamp, boss_data))
        return sorted(candidates, key=lambda item: item[0])

    def _has_management_permission(self, interaction: discord.Interaction) -> bool:
        if not self.allowed_boss_manager_role_ids:
            return False

        roles = getattr(interaction.user, 'roles', None)
        if not roles:
            return False

        guild_id = getattr(getattr(interaction, 'guild', None), 'id', None)
        # Discord uses the guild ID for @everyone; that role must never grant admin access.
        return any(
            role_id != guild_id and role_id in self.allowed_boss_manager_role_ids
            for role_id in (getattr(role, 'id', None) for role in roles)
        )

    def _guild_context(self, guild_id: int):
        if self.guild_contexts is None:
            raise RuntimeError("Only the bot's main cog can manage server contexts.")
        guild = self.bot.get_guild(guild_id)
        if guild is None or guild.unavailable:
            return None
        if guild_id not in self.guild_contexts:
            context = BossTimers(self.bot, guild_id=guild_id)
            self.guild_contexts[guild_id] = context
            if not context.boss_command_channel_id:
                print(f"No bot command channel is configured for Discord server {guild_id}.")
            if self._tasks_started:
                context.manage_boss_timers_task.start()
        return self.guild_contexts[guild_id]

    def _interaction_context(self, interaction: discord.Interaction):
        if getattr(self, 'guild_contexts', None) is None:
            return self
        context = self._guild_context(interaction.guild_id) if interaction.guild_id else None
        if context is None:
            raise app_commands.CheckFailure("The Discord server is unavailable.")
        return context

    @commands.Cog.listener()
    async def on_ready(self):
        print("BossTimers cog loaded.")
        for guild in self.bot.guilds:
            context = self._guild_context(guild.id)
            if context is not None:
                await context.cleanup_temp_images()

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        context = self._guild_context(guild.id)
        if context is not None:
            await context.cleanup_temp_images()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        if not guild.unavailable:
            context = self.guild_contexts.pop(guild.id, None)
            if context is not None:
                context.manage_boss_timers_task.cancel()
        
    async def start_tasks(self):
        self._tasks_started = True
        for guild in self.bot.guilds:
            context = self._guild_context(guild.id)
            if context is not None and not context.manage_boss_timers_task.is_running():
                context.manage_boss_timers_task.start()
        if self.admin_web is not None:
            self.admin_web.start(asyncio.get_running_loop())
        else:
            print(
                "Boss admin website disabled; configure Discord OAuth client credentials, "
                "and ADMIN_WEB_OWNER_ID."
            )

    async def _admin_get_guild(self) -> discord.Guild:
        if not self.admin_web_guild_id:
            raise DiscordOAuthError("The Discord server for the admin website is not configured.")

        guild = self.bot.get_guild(self.admin_web_guild_id)
        if guild is None:
            try:
                guild = await self.bot.fetch_guild(self.admin_web_guild_id)
            except discord.HTTPException as exc:
                raise DiscordOAuthError(
                    "The bot could not access the configured Discord server."
                ) from exc
        return guild

    async def admin_user_has_access(self, user_id: str) -> bool:
        if not isinstance(user_id, str) or not user_id.isdigit():
            return False

        discord_user_id = int(user_id)
        if getattr(self, 'guild_contexts', None) is not None:
            if discord_user_id == self.admin_web_owner_id:
                return True
            return any(
                discord_user_id in context.admin_web_user_ids
                for guild in self.bot.guilds
                if (context := self._guild_context(guild.id)) is not None
            )
        return (
            discord_user_id == self.admin_web_owner_id
            or discord_user_id in self.admin_web_user_ids
        )

    async def admin_list_guilds(self, user_id: str) -> list[dict[str, str]]:
        if not isinstance(user_id, str) or not user_id.isdigit():
            return []
        guilds = []
        for guild in self.bot.guilds:
            context = self._guild_context(guild.id)
            if context is not None and await context.admin_user_has_access(user_id):
                guilds.append({'id': str(guild.id), 'name': guild.name})
        return sorted(guilds, key=lambda guild: guild['name'].casefold())

    async def admin_guild_context(self, user_id: str, guild_id: str):
        if not isinstance(guild_id, str) or not guild_id.isdigit():
            return None
        context = self._guild_context(int(guild_id))
        if context is None or not await context.admin_user_has_access(user_id):
            return None
        return context

    def public_guild_context(self, guild_id: int):
        context = self._guild_context(guild_id)
        if context is None or not context.public_timer_enabled:
            return None
        return context

    def admin_get_public_timer_settings(self) -> dict:
        return {'enabled': self.public_timer_enabled}

    def admin_set_public_timer_enabled(self, enabled: bool) -> dict:
        if not isinstance(enabled, bool):
            raise ValueError("public_timer_enabled must be a boolean.")
        self._write_bot_settings(
            self.boss_command_channel_id,
            self.allowed_boss_manager_role_ids,
            public_timer_enabled=enabled,
        )
        self.public_timer_enabled = enabled
        return self.admin_get_public_timer_settings()

    def public_list_timers(self) -> list[dict]:
        return [
            {
                'name': timer.get('name', self._t("upcoming_unknown")),
                'timestamp': timestamp,
                'description': timer.get('extra_informations', timer.get('description', '')),
                'has_image': bool(timer.get('image') and self.admin_resolve_image(timer['image'])),
            }
            for timestamp, timer in self._upcoming_timers()
        ]

    def public_timer_image(self, timestamp: int) -> Path | None:
        for timer_timestamp, timer in self._upcoming_timers():
            if timer_timestamp == timestamp and timer.get('image'):
                return self.admin_resolve_image(timer['image'])
        return None

    async def admin_list_roles(self) -> list[dict[str, str]]:
        guild = await self._admin_get_guild()
        try:
            roles = await guild.fetch_roles()
        except (discord.Forbidden, discord.HTTPException) as exc:
            raise DiscordOAuthError(
                "The bot could not retrieve roles from the configured Discord server."
            ) from exc

        return [
            {"id": str(role.id), "name": role.name}
            for role in sorted(roles, key=lambda role: (-role.position, role.name.casefold()))
            if role.id != guild.id
        ]

    def admin_list_timezones(self) -> list[str]:
        return list(ALL_TIMEZONE_NAMES)

    async def admin_list_text_channels(self) -> list[dict[str, str]]:
        guild = await self._admin_get_guild()
        try:
            channels = await guild.fetch_channels()
        except discord.InvalidData as exc:
            cached_guild = self.bot.get_guild(guild.id)
            if cached_guild is None or cached_guild.unavailable:
                raise DiscordOAuthError(
                    "Discord returned an unsupported channel type and cached channels are unavailable."
                ) from exc
            print(f"Could not fetch Discord channels ({exc}); using cached text channels.")
            guild = cached_guild
            channels = guild.text_channels
        except (discord.Forbidden, discord.HTTPException) as exc:
            raise DiscordOAuthError(
                "The bot could not retrieve channels from the configured Discord server."
            ) from exc

        bot_member = guild.me
        if bot_member is None:
            bot_user = self.bot.user
            if bot_user is None:
                raise DiscordOAuthError(
                    "The bot is not ready to verify channel permissions."
                )
            try:
                bot_member = await guild.fetch_member(bot_user.id)
            except (discord.Forbidden, discord.HTTPException) as exc:
                raise DiscordOAuthError(
                    "The bot could not verify its access to Discord channels."
                ) from exc

        available = []
        for channel in channels:
            if not isinstance(channel, discord.TextChannel):
                continue
            permissions = channel.permissions_for(bot_member)
            if not (
                permissions.view_channel
                and permissions.send_messages
                and permissions.read_message_history
            ):
                continue
            category = getattr(getattr(channel, 'category', None), 'name', '')
            available.append({
                'id': str(channel.id),
                'name': channel.name,
                'category': category or '',
            })

        return sorted(available, key=lambda channel: (
            channel['category'].casefold(),
            channel['name'].casefold(),
        ))

    def admin_get_bot_settings(self) -> dict:
        return {
            'boss_command_channel_id': (
                str(self.boss_command_channel_id)
                if self.boss_command_channel_id
                else ''
            ),
            'allowed_boss_manager_role_ids': sorted(
                str(role_id) for role_id in self.allowed_boss_manager_role_ids
            ),
            'bot_language': getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
        }

    async def admin_get_web_users(self) -> list[dict[str, str]]:
        updated_user_names = dict(self.admin_web_user_names)
        names_changed = False
        for user_id in sorted(self.admin_web_user_ids):
            if updated_user_names.get(user_id):
                continue
            try:
                user = await self.bot.fetch_user(user_id)
            except discord.NotFound:
                print(f"Could not fetch a Discord profile for allowlisted user {user_id}.")
                continue
            except (discord.Forbidden, discord.HTTPException) as exc:
                print(f"Could not fetch a Discord profile for allowlisted user {user_id}: {exc}")
                continue

            name = str(getattr(user, 'global_name', None) or user.name).strip()
            updated_user_names[user_id] = name or str(user_id)
            names_changed = True

        if names_changed:
            self._write_bot_settings(
                self.boss_command_channel_id,
                self.allowed_boss_manager_role_ids,
                getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
                admin_web_user_ids=self.admin_web_user_ids,
                admin_web_user_names=updated_user_names,
            )
            self.admin_web_user_names = updated_user_names

        return [
            {
                'id': str(user_id),
                'name': updated_user_names.get(user_id, ''),
            }
            for user_id in sorted(self.admin_web_user_ids)
        ]

    async def admin_update_web_users(self, users) -> list[dict[str, str]]:
        if not isinstance(users, list):
            raise ValueError("Die Nutzerliste muss gültige Discord-Benutzer-IDs enthalten.")

        updated_user_ids = set()
        updated_user_names = {}
        for entry in users:
            if not isinstance(entry, dict):
                raise ValueError("Die Nutzerliste muss gültige Discord-Benutzer-IDs enthalten.")
            try:
                user_id = self._parse_settings_id(entry.get('id'), 'admin_web_user_ids')
            except ValueError as exc:
                raise ValueError(
                    "Die Nutzerliste muss gültige Discord-Benutzer-IDs enthalten."
                ) from exc
            if user_id == self.admin_web_owner_id:
                raise ValueError(
                    "Die Hauptadmin-ID ist festgelegt und kann hier nicht hinzugefügt werden."
                )
            if user_id in updated_user_ids:
                raise ValueError("Die Nutzerliste enthält eine Discord-Benutzer-ID mehrfach.")

            name = entry.get('name', '')
            if not isinstance(name, str) or len(name.strip()) > 80:
                raise ValueError(
                    "Die Bezeichnung muss höchstens 80 Zeichen lang sein."
                )
            name = name.strip()
            if not name and user_id in self.admin_web_user_ids:
                name = self.admin_web_user_names.get(user_id) or str(user_id)
            elif not name:
                try:
                    user = await self.bot.fetch_user(user_id)
                except discord.NotFound as exc:
                    raise ValueError(
                        "Discord-Benutzer konnte nicht automatisch geladen werden. "
                        "Gib eine manuelle Bezeichnung ein."
                    ) from exc
                except (discord.Forbidden, discord.HTTPException) as exc:
                    raise ValueError(
                        "Discord-Benutzer konnte nicht automatisch geladen werden. "
                        "Gib eine manuelle Bezeichnung ein."
                    ) from exc
                name = str(getattr(user, 'global_name', None) or user.name).strip()
                if not name:
                    name = str(user_id)

            updated_user_ids.add(user_id)
            updated_user_names[user_id] = name

        updated_user_ids = frozenset(updated_user_ids)
        self._write_bot_settings(
            self.boss_command_channel_id,
            self.allowed_boss_manager_role_ids,
            getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
            admin_web_user_ids=updated_user_ids,
            admin_web_user_names=updated_user_names,
        )
        self.admin_web_user_ids = updated_user_ids
        self.admin_web_user_names = updated_user_names
        return await self.admin_get_web_users()

    async def admin_update_bot_settings(self, settings) -> dict:
        if not isinstance(settings, dict):
            raise ValueError("Bot settings must be an object.")

        channel_id = self._parse_settings_id(
            settings.get('boss_command_channel_id'),
            'boss_command_channel_id',
        )
        role_ids = self._parse_settings_role_ids(
            settings.get('allowed_boss_manager_role_ids'),
            'allowed_boss_manager_role_ids',
        )
        bot_language = settings.get(
            'bot_language',
            getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
        )
        if not isinstance(bot_language, str) or bot_language not in BOT_LANGUAGES:
            raise ValueError("bot_language must be one of: de, en, ru.")

        available_roles, available_channels = await asyncio.gather(
            self.admin_list_roles(),
            self.admin_list_text_channels(),
        )
        valid_role_ids = {int(role['id']) for role in available_roles}
        valid_channel_ids = {int(channel['id']) for channel in available_channels}
        if not role_ids.issubset(valid_role_ids):
            raise ValueError("Select only roles from the configured Discord server.")
        if channel_id not in valid_channel_ids:
            raise ValueError("Select a text channel the bot can access.")

        old_channel_id = self.boss_command_channel_id
        self._write_bot_settings(channel_id, role_ids, bot_language)
        self.boss_command_channel_id = channel_id
        self.allowed_boss_manager_role_ids = role_ids
        self.bot_language = bot_language
        self.last_update_event_key = None
        if old_channel_id != channel_id:
            self.update_message_id = None
            self.upcoming_message_id = None
        return self.admin_get_bot_settings()

    async def admin_authenticate_discord(self, code: str) -> dict | None:
        if not code:
            raise DiscordOAuthError("Discord did not return an authorization code.")

        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as http:
                async with http.post(
                    "https://discord.com/api/oauth2/token",
                    data={
                        "client_id": self.admin_web_client_id,
                        "client_secret": self.admin_web_client_secret,
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.admin_web_redirect_uri,
                    },
                ) as response:
                    if response.status != 200:
                        raise DiscordOAuthError(
                            "Discord rejected the authorization code."
                        )
                    token_data = await response.json()

                if not isinstance(token_data, dict) or not isinstance(
                    token_data.get("access_token"), str
                ):
                    raise DiscordOAuthError(
                        "Discord returned an invalid access token response."
                    )

                async with http.get(
                    "https://discord.com/api/users/@me",
                    headers={
                        "Authorization": f"Bearer {token_data['access_token']}"
                    },
                ) as response:
                    if response.status != 200:
                        raise DiscordOAuthError(
                            "Discord could not identify the signed-in user."
                        )
                    profile = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise DiscordOAuthError(
                "Could not complete the Discord OAuth request."
            ) from exc

        if not isinstance(profile, dict):
            raise DiscordOAuthError("Discord returned an invalid user profile.")
        user_id = profile.get("id")
        if not isinstance(user_id, str) or not user_id.isdigit():
            raise DiscordOAuthError("Discord returned an invalid user identifier.")
        if not await self.admin_user_has_access(user_id):
            return None

        return {
            "id": user_id,
            "name": str(profile.get("global_name") or profile.get("username") or "Discord user"),
        }
        
    async def _cleanup_expired_timers(self):
        now = time.time()
        removed_any = False
        expired_one_time_ids = set()
        for ts in list(self.boss_timers.keys()):
            if ts < now:
                try:
                    expired_timer = self.boss_timers.pop(ts, None)
                    if not expired_timer:
                        continue

                    removed_any = True
                    if expired_timer.get('static_id'):
                        static_event = self.static_events.get(expired_timer['static_id'])
                        if static_event:
                            if static_event.get('is_one_time'):
                                expired_one_time_ids.add(expired_timer['static_id'])
                            else:
                                self._schedule_static_event(static_event, after=now)

                    self._cleanup_timer_image(expired_timer)
                except Exception as e:
                    print(f"Error cleaning up expired timer: {e}")

        self._remove_expired_one_time_events(now, expired_one_time_ids)
        if removed_any:
            self._save_timers()

    def _remove_expired_one_time_events(
        self, now: float | None = None, expired_event_ids: set[str] | None = None
    ):
        now = time.time() if now is None else now
        expired_event_ids = expired_event_ids or set()
        active_event_ids = {
            timer.get('static_id')
            for timestamp, timer in self.boss_timers.items()
            if timestamp > now and timer.get('static_id')
        }
        expired_events = []
        for event_id, event in self.static_events.items():
            if not event.get('is_one_time') or event_id in active_event_ids:
                continue
            if event_id not in expired_event_ids:
                try:
                    resolve_zone(event.get('timezone'))
                    timestamp = self._one_time_timestamp(event)
                except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
                    print(f"Could not check expiry for event {event.get('name', event_id)}: {exc}")
                    continue
                if timestamp > now:
                    continue
            expired_events.append((event_id, event))
        expired_events.sort(key=lambda item: item[1].get('is_reused_image') is not False)
        for event_id, _ in expired_events:
            self.admin_delete_event(event_id)

    def _get_next_timer(self):
        if not self.boss_timers:
            return None, None
        next_timestamp = min(self.boss_timers.keys())
        return next_timestamp, self.boss_timers.get(next_timestamp)

    def _sanitize_filename(self, name: str) -> str:
        cleaned = name.replace(' ', '_').replace('/', '_').replace('\\', '_')
        return ''.join(char for char in cleaned if char.isalnum() or char in ('_', '-'))

    def _normalize_boss_image_key(self, name: str) -> str:
        return self._sanitize_filename(name).lower()

    @staticmethod
    def _normalize_image_path(path_value: str | None) -> str | None:
        if path_value is None:
            return None

        text = str(path_value).strip()
        if not text:
            return text

        # Store portable paths so persisted JSON works on both Windows and Linux.
        return text.replace('\\', '/')

    def _find_static_boss_image(self, boss_name: str) -> str | None:
        """Search the shared image library for a file whose stem matches boss_name."""
        image_dir = getattr(self, 'static_image_dir', Path('data') / 'static_images')
        if not image_dir.exists():
            return None

        target_key = self._normalize_boss_image_key(boss_name)
        allowed_extensions = {'.png', '.jpg', '.jpeg', '.webp'}

        for candidate in image_dir.iterdir():
            if not candidate.is_file() or candidate.suffix.lower() not in allowed_extensions:
                continue
            if self._normalize_boss_image_key(candidate.stem) == target_key:
                return str(candidate)

        return None

    @staticmethod
    def _delete_file_if_exists(file_path: str | None):
        if not file_path:
            return
        try:
            if os.path.exists(file_path):
                os.remove(file_path)
        except Exception as exc:
            print(f"Failed to delete file {file_path}: {exc}")

    def _cleanup_timer_image(self, timer_data: dict | None):
        if not timer_data:
            return

        if timer_data.get('static_id'):
            return

        if timer_data.get('is_custom_image', False):
            return

        self._delete_file_if_exists(timer_data.get('image'))

    def _migrate_legacy_static_events_file(self):
        legacy_path = getattr(
            self,
            'legacy_static_events_file',
            Path('data') / 'static_events.json',
        )
        if not legacy_path.exists():
            return
        if not self.static_events_file.exists():
            os.replace(legacy_path, self.static_events_file)
            return

        try:
            with self.static_events_file.open('r', encoding='utf-8') as event_file:
                current_events = json.load(event_file)
            with legacy_path.open('r', encoding='utf-8') as event_file:
                legacy_events = json.load(event_file)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Unable to merge legacy event data: {exc}") from exc
        if not isinstance(current_events, list) or not isinstance(legacy_events, list):
            raise ValueError("Both events.json and static_events.json must contain event lists.")

        merged_events = []
        seen_events = {}
        for event in current_events + legacy_events:
            if not isinstance(event, dict):
                raise ValueError("An event file contains an invalid event entry.")
            event = dict(event)
            event_id = event.get('id')
            if not isinstance(event_id, str) or not event_id:
                event_id = str(uuid.uuid4())
                event['id'] = event_id
            elif event_id in seen_events:
                if seen_events[event_id] == event:
                    continue
                event_id = str(uuid.uuid4())
                event['id'] = event_id
            seen_events[event_id] = event
            merged_events.append(event)

        old_events = self.static_events
        self.static_events = {event['id']: event for event in merged_events}
        try:
            self._save_static_events()
            legacy_path.unlink()
        except Exception:
            self.static_events = old_events
            raise

    def _migrate_legacy_boss_images(self):
        legacy_dir = getattr(
            self,
            'legacy_boss_image_dir',
            Path('data') / 'boss_images',
        )
        if not legacy_dir.exists():
            return

        sources = [
            path for path in legacy_dir.rglob('*')
            if path.is_file() and not path.is_symlink()
        ]
        if sources:
            self.static_image_dir.mkdir(parents=True, exist_ok=True)
        copied_paths = []
        image_mapping = {}
        try:
            for source in sources:
                source_key = str(source.resolve())
                destination = self.static_image_dir / source.name
                if destination.exists():
                    if filecmp.cmp(source, destination, shallow=False):
                        image_mapping[source_key] = destination
                        continue
                    destination = self.static_image_dir / (
                        f"legacy_{source.stem}_{uuid.uuid4().hex}{source.suffix}"
                    )

                shutil.copy2(source, destination)
                copied_paths.append(destination)
                image_mapping[source_key] = destination
        except OSError:
            for path in copied_paths:
                path.unlink(missing_ok=True)
            raise

        def migrated_image_path(value):
            if not value:
                return value
            source_key = str(Path(self._normalize_image_path(value)).resolve())
            destination = image_mapping.get(source_key)
            return (
                self._normalize_image_path(str(destination))
                if destination is not None
                else value
            )

        old_events = {event_id: dict(event) for event_id, event in self.static_events.items()}
        old_timers = {timestamp: dict(timer) for timestamp, timer in self.boss_timers.items()}
        events_changed = False
        timers_changed = False
        for event in self.static_events.values():
            new_image = migrated_image_path(event.get('image'))
            if new_image != event.get('image'):
                event['image'] = new_image
                events_changed = True
        for timer in self.boss_timers.values():
            new_image = migrated_image_path(timer.get('image'))
            if new_image != timer.get('image'):
                timer['image'] = new_image
                timers_changed = True

        try:
            if events_changed:
                self._save_static_events()
            if timers_changed:
                self._save_timers()
        except Exception:
            self.static_events = old_events
            self.boss_timers = old_timers
            if events_changed:
                self._save_static_events()
            if timers_changed:
                self._save_timers()
            for path in copied_paths:
                path.unlink(missing_ok=True)
            raise

        for source in sources:
            source.unlink(missing_ok=True)
        for directory in sorted(
            (path for path in legacy_dir.rglob('*') if path.is_dir() and not path.is_symlink()),
            key=lambda path: len(path.parts),
            reverse=True,
        ):
            try:
                directory.rmdir()
            except OSError as exc:
                print(f"Could not remove empty legacy image folder {directory}: {exc}")
        try:
            legacy_dir.rmdir()
        except OSError as exc:
            print(f"Could not remove legacy image folder {legacy_dir}: {exc}")

        if sources:
            print(f"Migrated {len(sources)} legacy boss image(s) into {self.static_image_dir}.")

    def _load_static_events(self):
        try:
            if self.static_events_file.exists():
                with self.static_events_file.open('r', encoding='utf-8') as f:
                    events = json.load(f)
                events_changed = False
                seen_ids = set()
                for event in events:
                    event_id = event.get('id')
                    if not isinstance(event_id, str) or not event_id or event_id in seen_ids:
                        event_id = str(uuid.uuid4())
                        event['id'] = event_id
                        events_changed = True
                    seen_ids.add(event_id)

                    normalized_image = self._normalize_image_path(event.get('image'))
                    if event.get('image') != normalized_image:
                        event['image'] = normalized_image
                        events_changed = True

                    normalized_mention = self._normalize_alert_mention(event.get('alert_mention', '@here'))
                    if event.get('alert_mention') != normalized_mention:
                        event['alert_mention'] = normalized_mention
                        events_changed = True

                    alert_enabled = event.get('alert_enabled', True)
                    if not isinstance(alert_enabled, bool):
                        raise ValueError(f"Invalid alert setting for event {event_id}.")
                    if 'alert_enabled' not in event:
                        event['alert_enabled'] = True
                        events_changed = True
                self.static_events = {event['id']: event for event in events}
                if events_changed:
                    self._save_static_events()
            else:
                self.static_events = {}
        except Exception as e:
            print(f"Failed to load static events: {e}")
            self.static_events = {}

    def _save_static_events(self):
        self.static_events_file.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                encoding='utf-8',
                dir=self.static_events_file.parent,
                prefix=f'.{self.static_events_file.name}.',
                suffix='.tmp',
                delete=False,
            ) as f:
                temporary_path = Path(f.name)
                json.dump(list(self.static_events.values()), f, indent=2)
            os.replace(temporary_path, self.static_events_file)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()

    def admin_list_events(self) -> list[dict]:
        events = []
        for event_id, event in self.static_events.items():
            future_timestamps = [
                timestamp
                for timestamp, timer in self.boss_timers.items()
                if timer.get('static_id') == event_id
            ]
            events.append({
                'id': event_id,
                'name': event.get('name', ''),
                'schedule': event.get('schedule', ''),
                'is_one_time': bool(event.get('is_one_time')),
                'date': event.get('date', ''),
                'time': event.get('time', ''),
                'timezone': event.get('timezone', ''),
                'alert_seconds': event.get('alert_seconds', 300),
                'alert_mention': event.get('alert_mention', '@here'),
                'alert_enabled': event.get('alert_enabled', True),
                'extra_informations': event.get('extra_informations', ''),
                'image': self._normalize_image_path(event.get('image')),
                'next_timestamp': min(future_timestamps) if future_timestamps else None,
            })
        return events

    def admin_list_images(self) -> list[dict]:
        allowed_extensions = {'.png', '.jpg', '.jpeg', '.webp'}
        images = []
        if self.static_image_dir.exists():
            for candidate in sorted(
                self.static_image_dir.iterdir(),
                key=lambda path: path.name.lower(),
            ):
                if candidate.is_file() and candidate.suffix.lower() in allowed_extensions:
                    images.append({
                        'path': self._normalize_image_path(str(candidate)),
                        'name': candidate.name,
                    })
        return images

    def admin_resolve_image(self, image_path: str) -> Path | None:
        candidate = Path(image_path).resolve()
        root = self.static_image_dir.resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return None
        if candidate.is_file() and candidate.suffix.lower() in {'.png', '.jpg', '.jpeg', '.webp'}:
            return candidate
        return None

    def admin_delete_image(self, image_path: str):
        if not isinstance(image_path, str) or not image_path or '\x00' in image_path:
            raise ValueError("Das Bild ist nicht verfügbar.")
        if Path(image_path).is_symlink():
            raise ValueError("Das Bild ist nicht verfügbar.")
        candidate = self.admin_resolve_image(image_path)
        if candidate is None or candidate.parent != self.static_image_dir.resolve():
            raise ValueError("Das Bild ist nicht verfügbar.")
        if self._image_is_referenced(candidate):
            raise ValueError("Das Bild wird noch von einem Event oder Timer verwendet.")
        try:
            candidate.unlink()
        except FileNotFoundError as exc:
            raise ValueError("Das Bild ist nicht verfügbar.") from exc

    def _admin_store_upload(
        self,
        upload_bytes: bytes,
        upload_name: str,
        max_size_bytes: int = 10 * 1024 * 1024,
    ) -> str:
        if len(upload_bytes) > max_size_bytes:
            if max_size_bytes == 10 * 1024 * 1024:
                raise ValueError("Das Bild darf höchstens 10 MB groß sein.")
            raise ValueError("Ein Event-Bild im Backup überschreitet 50 MB.")

        try:
            with Image.open(io.BytesIO(upload_bytes)) as image:
                image_format = image.format
                if image_format not in {'JPEG', 'PNG', 'WEBP'}:
                    raise ValueError("Verwende ein JPG-, PNG- oder WebP-Bild.")
                if image.width * image.height > 25_000_000:
                    raise ValueError("Das Bild darf höchstens 25 Megapixel haben.")
                image.verify()
            with Image.open(io.BytesIO(upload_bytes)) as image:
                original_name = str(upload_name or 'image').replace('\\', '/').rsplit('/', 1)[-1]
                original_stem = Path(original_name).stem
                extension = Path(original_name).suffix
                allowed_extensions = {
                    'JPEG': {'.jpg', '.jpeg'},
                    'PNG': {'.png'},
                    'WEBP': {'.webp'},
                }[image_format]
                if extension.lower() not in allowed_extensions:
                    extension = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}[image_format]

                safe_stem = re.sub(r'[\x00-\x1f<>:"/\\|?*]', '_', original_stem).strip(' .')
                if not safe_stem:
                    safe_stem = 'image'
                if safe_stem.upper() in {
                    'CON', 'PRN', 'AUX', 'NUL',
                    *(f'COM{index}' for index in range(1, 10)),
                    *(f'LPT{index}' for index in range(1, 10)),
                }:
                    safe_stem = f'_{safe_stem}'

                upload_path = self.static_image_dir / f'{safe_stem}{extension}'
                self.static_image_dir.mkdir(parents=True, exist_ok=True)
                duplicate_number = 2
                while upload_path.exists():
                    upload_path = self.static_image_dir / (
                        f'{safe_stem} ({duplicate_number}){extension}'
                    )
                    duplicate_number += 1
                image.save(upload_path, format=image_format)
        except (Image.DecompressionBombError, OSError, ValueError) as exc:
            if isinstance(exc, ValueError):
                raise
            raise ValueError(f"Unable to read uploaded image '{upload_name}'.") from exc

        return self._normalize_image_path(str(upload_path))

    def admin_export_backup(self) -> bytes:
        if len(self.static_events) > MAX_BACKUP_EVENTS:
            raise ValueError("Das Backup enthält zu viele Events.")
        assets = {}
        total_asset_bytes = 0
        events = []
        for event in self.static_events.values():
            image_path = event.get('image')
            resolved_image = self.admin_resolve_image(image_path) if image_path else None
            if resolved_image is None:
                raise ValueError(
                    f"Für das Event „{event.get('name', 'Unbekannt')}“ fehlt ein gültiges Bild."
                )

            asset_key = str(resolved_image.resolve())
            if asset_key not in assets:
                if len(assets) >= MAX_BACKUP_EVENTS:
                    raise ValueError("Das Backup enthält zu viele Event-Bilder.")
                image_bytes = resolved_image.read_bytes()
                if len(image_bytes) > MAX_BACKUP_IMAGE_BYTES:
                    raise ValueError("Ein Event-Bild im Backup überschreitet 50 MB.")
                total_asset_bytes += len(image_bytes)
                if total_asset_bytes > MAX_BACKUP_TOTAL_BYTES:
                    raise ValueError("Das Backup enthält zu viele Daten.")
                archive_name = f"images/image-{len(assets) + 1:04d}{resolved_image.suffix.lower()}"
                assets[asset_key] = {
                    'archive_name': archive_name,
                    'image_name': resolved_image.name,
                    'bytes': image_bytes,
                }

            event_copy = dict(event)
            event_copy.pop('image', None)
            event_copy['image_asset'] = assets[asset_key]['archive_name']
            event_copy['image_name'] = assets[asset_key]['image_name']
            events.append(event_copy)

        if len(events) > MAX_BACKUP_EVENTS:
            raise ValueError("Das Backup enthält zu viele Events.")

        manifest = {
            'format': 'discord-raven-timer-backup',
            'version': 1,
            'events': events,
            'bot_settings': {
                'boss_command_channel_id': self.boss_command_channel_id,
                'allowed_boss_manager_role_ids': sorted(self.allowed_boss_manager_role_ids),
                'bot_language': getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
            },
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode('utf-8')
        if len(manifest_bytes) > MAX_BACKUP_MANIFEST_BYTES:
            raise ValueError("Die Event-Daten im Backup sind zu groß.")
        if len(manifest_bytes) + total_asset_bytes > MAX_BACKUP_TOTAL_BYTES:
            raise ValueError("Das Backup enthält zu viele Daten.")

        backup = io.BytesIO()
        with zipfile.ZipFile(backup, mode='w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', manifest_bytes)
            for asset in assets.values():
                archive.writestr(asset['archive_name'], asset['bytes'])

        backup_bytes = backup.getvalue()
        if len(backup_bytes) > MAX_BACKUP_ARCHIVE_BYTES:
            raise ValueError("Das Backup überschreitet 100 MB.")
        return backup_bytes

    @staticmethod
    def _validate_backup_image(image_bytes: bytes, asset_name: str):
        if len(image_bytes) > MAX_BACKUP_IMAGE_BYTES:
            raise ValueError("Ein Event-Bild im Backup überschreitet 50 MB.")
        try:
            with Image.open(io.BytesIO(image_bytes)) as image:
                if image.format not in {'JPEG', 'PNG', 'WEBP'}:
                    raise ValueError("Ein Event-Bild im Backup hat ein nicht unterstütztes Format.")
                if image.width * image.height > 25_000_000:
                    raise ValueError("Ein Event-Bild im Backup überschreitet 25 Megapixel.")
                image.verify()
        except (Image.DecompressionBombError, OSError) as exc:
            raise ValueError(
                f"Das Event-Bild „{asset_name}“ im Backup ist beschädigt."
            ) from exc

    def admin_import_backup(self, backup_bytes: bytes) -> dict:
        if not backup_bytes or len(backup_bytes) > MAX_BACKUP_ARCHIVE_BYTES:
            raise ValueError("Die Backup-Datei ist leer oder überschreitet 100 MB.")

        try:
            archive = zipfile.ZipFile(io.BytesIO(backup_bytes))
        except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError) as exc:
            raise ValueError("Die Backup-Datei ist ungültig oder beschädigt.") from exc

        with archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if (
                len(names) != len(set(names))
                or len(infos) > MAX_BACKUP_EVENTS + 1
                or 'manifest.json' not in names
                or any(
                    info.is_dir()
                    or info.filename.startswith(('/', '\\'))
                    or '\\' in info.filename
                    or '..' in info.filename.split('/')
                    for info in infos
                )
            ):
                raise ValueError("Die Backup-Datei enthält ungültige Einträge.")

            total_uncompressed = sum(info.file_size for info in infos)
            if total_uncompressed > MAX_BACKUP_TOTAL_BYTES:
                raise ValueError("Das Backup enthält zu viele Daten.")
            if any(info.file_size > MAX_BACKUP_IMAGE_BYTES for info in infos if info.filename != 'manifest.json'):
                raise ValueError("Ein Event-Bild im Backup überschreitet 50 MB.")

            manifest_info = archive.getinfo('manifest.json')
            if manifest_info.file_size > MAX_BACKUP_MANIFEST_BYTES:
                raise ValueError("Die Event-Daten im Backup sind zu groß.")
            try:
                manifest = json.loads(archive.read(manifest_info).decode('utf-8'))
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                RuntimeError,
                zipfile.BadZipFile,
                zipfile.LargeZipFile,
                zlib.error,
                EOFError,
                RecursionError,
            ) as exc:
                raise ValueError("Die Backup-Datei ist ungültig oder beschädigt.") from exc

            if (
                not isinstance(manifest, dict)
                or manifest.get('format') != 'discord-raven-timer-backup'
                or type(manifest.get('version')) is not int
                or manifest['version'] != 1
            ):
                raise ValueError("Dieses Backup-Format wird nicht unterstützt.")

            settings = manifest.get('bot_settings')
            if not isinstance(settings, dict):
                raise ValueError("Die Bot-Einstellungen im Backup sind ungültig.")
            channel_id = self._parse_settings_id(
                settings.get('boss_command_channel_id'),
                'boss_command_channel_id',
                allow_zero=True,
            )
            role_ids = self._parse_settings_role_ids(
                settings.get('allowed_boss_manager_role_ids'),
                'allowed_boss_manager_role_ids',
            )
            guild_id = getattr(self, 'guild_id', None)
            if guild_id is not None:
                guild = self.bot.get_guild(guild_id)
                if guild is None or guild.unavailable:
                    raise ValueError("Der Discord-Server ist nicht verfügbar.")
                if channel_id and not isinstance(guild.get_channel(channel_id), discord.TextChannel):
                    raise ValueError("Der Backup-Channel gehört nicht zu diesem Discord-Server.")
                if any(role_id == guild.id or guild.get_role(role_id) is None for role_id in role_ids):
                    raise ValueError("Die Backup-Rollen gehören nicht zu diesem Discord-Server.")
            bot_language = settings.get('bot_language')
            if not isinstance(bot_language, str) or bot_language not in BOT_LANGUAGES:
                raise ValueError("Die Bot-Sprache im Backup ist ungültig.")

            event_records = manifest.get('events')
            if not isinstance(event_records, list) or len(event_records) > MAX_BACKUP_EVENTS:
                raise ValueError("Die Event-Liste im Backup ist ungültig.")

            asset_infos = {
                info.filename: info for info in infos if info.filename != 'manifest.json'
            }
            referenced_assets = set()
            asset_reference_counts = {}
            asset_original_names = {}
            validated_events = []
            seen_event_ids = set()
            schedulable_event_ids = set()

            for record in event_records:
                if not isinstance(record, dict):
                    raise ValueError("Ein Event im Backup hat ein ungültiges Format.")
                event = dict(record)
                event_id = event.get('id')
                if (
                    not isinstance(event_id, str)
                    or not event_id
                    or len(event_id) > 100
                    or '\x00' in event_id
                    or event_id in seen_event_ids
                ):
                    raise ValueError("Die Event-IDs im Backup sind ungültig oder doppelt.")
                seen_event_ids.add(event_id)

                name = event.get('name')
                if not isinstance(name, str) or not name.strip() or len(name) > 100:
                    raise ValueError("Ein Event im Backup hat einen ungültigen Namen.")
                if not isinstance(event.get('is_one_time', False), bool):
                    raise ValueError("Ein Event im Backup hat einen ungültigen Event-Typ.")
                if not isinstance(event.get('time'), str):
                    raise ValueError("Ein Event im Backup hat eine ungültige Uhrzeit.")
                if not isinstance(event.get('timezone', ''), str):
                    raise ValueError("Ein Event im Backup hat eine ungültige Zeitzone.")
                if len(event.get('timezone', '')) > 80:
                    raise ValueError("Ein Event im Backup hat eine ungültige Zeitzone.")
                if event.get('timezone'):
                    resolve_zone(event['timezone'])
                if event.get('is_one_time'):
                    if not isinstance(event.get('date'), str) or len(event['date']) > 100:
                        raise ValueError("Ein einmaliges Event im Backup hat ein ungültiges Datum.")
                elif not isinstance(event.get('schedule'), str) or len(event['schedule']) > 100:
                    raise ValueError("Ein wiederkehrendes Event im Backup hat eine ungültige Wiederholung.")

                alert_seconds = event.get('alert_seconds', 300)
                if (
                    isinstance(alert_seconds, bool)
                    or not isinstance(alert_seconds, int)
                    or not 60 <= alert_seconds <= 3600
                ):
                    raise ValueError("Ein Event im Backup hat eine ungültige Vorwarnung.")
                alert_enabled = event.get('alert_enabled', True)
                if not isinstance(alert_enabled, bool):
                    raise ValueError("Ein Event im Backup hat eine ungültige Vorwarnungseinstellung.")
                event['alert_enabled'] = alert_enabled
                extra_information = event.get('extra_informations', '')
                if not isinstance(extra_information, str) or len(extra_information) > 1500:
                    raise ValueError("Zusatzinformationen im Backup sind ungültig.")
                mention = event.get('alert_mention', '@here')
                if not isinstance(mention, str) or len(mention) > 100:
                    raise ValueError("Eine Discord-Erwähnung im Backup ist ungültig.")
                event['alert_mention'] = self._normalize_alert_mention(mention)

                asset_name = event.pop('image_asset', None)
                if (
                    not isinstance(asset_name, str)
                    or not re.fullmatch(r'images/[A-Za-z0-9_-]+\.(?:png|jpe?g|webp)', asset_name, re.IGNORECASE)
                    or asset_name not in asset_infos
                ):
                    raise ValueError("Für ein Event fehlt ein gültiges Bild im Backup.")
                original_name = event.pop('image_name', Path(asset_name).name)
                if (
                    not isinstance(original_name, str)
                    or not original_name
                    or len(original_name) > 255
                    or '/' in original_name
                    or '\\' in original_name
                    or any(ord(char) < 32 for char in original_name)
                ):
                    raise ValueError("Ein Bildname im Backup ist ungültig.")
                previous_name = asset_original_names.setdefault(asset_name, original_name)
                if previous_name != original_name:
                    raise ValueError("Ein Bild hat im Backup widersprüchliche Dateinamen.")
                referenced_assets.add(asset_name)
                asset_reference_counts[asset_name] = asset_reference_counts.get(asset_name, 0) + 1
                event.pop('image', None)
                if not isinstance(event.get('is_reused_image', False), bool):
                    raise ValueError("Ein Event im Backup hat ungültige Bildoptionen.")

                try:
                    self._get_next_occurrence(event)
                    schedulable_event_ids.add(event_id)
                except ValueError as exc:
                    if not event.get('is_one_time') or 'scheduled in the past' not in str(exc):
                        raise ValueError(f"Ein Event im Backup kann nicht geplant werden: {exc}") from exc

                validated_events.append((event, asset_name))

            if referenced_assets != set(asset_infos):
                raise ValueError("Das Backup enthält fehlende oder nicht verwendete Event-Bilder.")

            asset_bytes = {}
            for asset_name, info in asset_infos.items():
                try:
                    image_bytes = archive.read(info)
                except (RuntimeError, zipfile.BadZipFile, OSError, EOFError, zlib.error) as exc:
                    raise ValueError(f"Das Event-Bild „{asset_name}“ im Backup ist beschädigt.") from exc
                self._validate_backup_image(image_bytes, asset_name)
                asset_bytes[asset_name] = image_bytes

        new_image_paths = {}
        created_image_paths = []
        try:
            for asset_name, image_bytes in asset_bytes.items():
                stored_path = self._admin_store_upload(
                    image_bytes,
                    asset_original_names[asset_name],
                    max_size_bytes=MAX_BACKUP_IMAGE_BYTES,
                )
                new_image_paths[asset_name] = stored_path
                created_image_paths.append(stored_path)

            new_events = {}
            for event, asset_name in validated_events:
                event['image'] = new_image_paths[asset_name]
                event['is_reused_image'] = (
                    event.get('is_reused_image', False)
                    or asset_reference_counts[asset_name] > 1
                )
                new_events[event['id']] = event

            old_events = self.static_events
            old_timers = dict(self.boss_timers)
            old_channel_id = self.boss_command_channel_id
            old_role_ids = self.allowed_boss_manager_role_ids
            old_language = getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE)
            old_update_message_id = self.update_message_id
            old_upcoming_message_id = self.upcoming_message_id
            try:
                self.static_events = new_events
                self.boss_timers = {
                    timestamp: timer
                    for timestamp, timer in self.boss_timers.items()
                    if timer.get('static_id') not in old_events
                }
                self.boss_command_channel_id = channel_id
                self.allowed_boss_manager_role_ids = role_ids
                self.bot_language = bot_language

                if old_channel_id != channel_id:
                    self.update_message_id = None
                    self.upcoming_message_id = None

                self._save_static_events()
                self._write_bot_settings(channel_id, role_ids, bot_language)
                for event_id, event in self.static_events.items():
                    if event_id in schedulable_event_ids and self._schedule_static_event(event) is None:
                        raise ValueError(
                            f"Das Event „{event.get('name', event_id)}“ konnte nicht geplant werden."
                        )
                self._save_static_events()
                self.last_update_event_key = None
            except Exception:
                self.static_events = old_events
                self.boss_timers = old_timers
                self.boss_command_channel_id = old_channel_id
                self.allowed_boss_manager_role_ids = old_role_ids
                self.bot_language = old_language
                self.update_message_id = old_update_message_id
                self.upcoming_message_id = old_upcoming_message_id
                self._save_static_events()
                self._write_bot_settings(old_channel_id, old_role_ids, old_language)
                raise

        except Exception:
            for image_path in created_image_paths:
                self._admin_remove_unused_upload(image_path, is_upload=True)
            raise

        return {'event_count': len(new_events)}

    def _image_is_referenced(self, candidate: Path) -> bool:
        return any(
            event.get('image') and Path(event['image']).resolve() == candidate
            for event in self.static_events.values()
        ) or any(
            timer.get('image') and Path(timer['image']).resolve() == candidate
            for timer in self.boss_timers.values()
        )

    def _admin_remove_unused_upload(self, image_path: str | None, is_upload: bool = False):
        if not image_path or not is_upload:
            return
        candidate = self.admin_resolve_image(image_path)
        if candidate is None:
            data_dir = getattr(self, 'data_dir', None)
            candidate = Path(image_path).resolve()
            if (
                data_dir is None
                or candidate.parent != data_dir.resolve()
                or not candidate.is_file()
                or candidate.suffix.lower() not in {'.png', '.jpg', '.jpeg', '.webp'}
            ):
                return
        if not self._image_is_referenced(candidate):
            candidate.unlink(missing_ok=True)

    def admin_save_event(
        self,
        payload: dict,
        upload_bytes: bytes | None = None,
        upload_name: str | None = None,
    ) -> dict:
        event_id = str(payload.get('id', '')).strip()
        existing = self.static_events.get(event_id) if event_id else None
        if event_id and existing is None:
            raise KeyError("Dieses Event existiert nicht mehr. Aktualisiere die Seite und versuche es erneut.")

        name = str(payload.get('name', '')).strip()
        if not name or len(name) > 100:
            raise ValueError("Der Event-Name muss zwischen 1 und 100 Zeichen lang sein.")

        timezone = str(payload.get('timezone', '')).strip()
        event_zone = resolve_zone(timezone)
        timezone = str(event_zone) if event_zone is not None else ''
        one_time = str(payload.get('is_one_time', '')).lower() in {'true', 'on', '1', 'yes'}
        if 'alert_enabled' in payload:
            alert_enabled_value = payload['alert_enabled']
            if isinstance(alert_enabled_value, bool):
                alert_enabled = alert_enabled_value
            elif str(alert_enabled_value).strip().lower() in {'true', 'on', '1', 'yes'}:
                alert_enabled = True
            elif str(alert_enabled_value).strip().lower() in {'false', 'off', '0', 'no', ''}:
                alert_enabled = False
            else:
                raise ValueError("Die Vorwarnungseinstellung ist ungültig.")
        else:
            alert_enabled = existing.get('alert_enabled', True) if existing else True

        time_text = str(payload.get('time', '')).strip()
        event_date = ''
        duration_seconds = None
        if one_time:
            event_date = str(payload.get('date', '')).strip()
            duration_seconds = self._parse_relative_event_duration(event_date)
            if duration_seconds is not None:
                now_timestamp = time.time()
                target_timestamp = int((now_timestamp + duration_seconds + 30) // 60 * 60)
                target_zone = event_zone or DEFAULT_ZONE
                try:
                    target_datetime = (
                        datetime.fromtimestamp(target_timestamp, target_zone)
                        if target_zone is not None
                        else datetime.fromtimestamp(target_timestamp)
                    )
                except (OverflowError, OSError, ValueError) as exc:
                    raise ValueError("The relative event duration is too far in the future.") from exc
                event_date = target_datetime.date().isoformat()
                time_text = target_datetime.strftime('%H:%M')

        if duration_seconds is None:
            hour, minute = self._parse_time(time_text)
            time_text = f'{hour:02d}:{minute:02d}'

        alert_seconds_text = str(payload.get('alert_seconds', '300')).strip()
        if not alert_seconds_text.isdigit():
            raise ValueError("Die Vorwarnung muss zwischen 60 und 3600 Sekunden liegen.")
        alert_seconds = int(alert_seconds_text)
        if not 60 <= alert_seconds <= 3600:
            raise ValueError("Die Vorwarnung muss zwischen 60 und 3600 Sekunden liegen.")

        mention = str(payload.get('alert_mention', '')).strip()
        if len(mention) > 100:
            raise ValueError("Die Discord-Erwähnung darf höchstens 100 Zeichen lang sein.")
        extra_information = str(payload.get('extra_informations', '')).strip()
        if len(extra_information) > 1500:
            raise ValueError("Zusatzinformationen dürfen höchstens 1500 Zeichen lang sein.")

        candidate = dict(existing or {})
        event_id = event_id or str(uuid.uuid4())
        candidate.update({
            'id': event_id,
            'name': name,
            'time': time_text,
            'timezone': timezone,
            'alert_seconds': alert_seconds,
            'alert_mention': self._normalize_alert_mention(mention),
            'alert_enabled': alert_enabled,
            'extra_informations': extra_information,
            'is_one_time': one_time,
        })

        schedule_days = []
        if one_time:
            if duration_seconds is None:
                year, month, day = self._parse_date(event_date, zone=event_zone)
                event_date = f'{year:04d}-{month:02d}-{day:02d}'
            candidate['date'] = event_date
            candidate.pop('schedule', None)
            candidate.pop('recurrence_anchor', None)
            candidate.pop('skip_until', None)
        else:
            schedule = str(payload.get('schedule', '')).strip()
            if not schedule or len(schedule) > 100:
                raise ValueError("Die Wiederholung muss zwischen 1 und 100 Zeichen lang sein.")
            schedule_days = self._parse_schedule_days(schedule)
            candidate['schedule'] = schedule
            candidate.pop('date', None)
            if existing and existing.get('schedule') != schedule:
                candidate.pop('recurrence_anchor', None)

        old_image = existing.get('image') if existing else None
        new_upload_path = None
        selected_image = str(payload.get('image', '')).strip()
        if upload_bytes:
            new_upload_path = self._admin_store_upload(upload_bytes, upload_name or 'upload')
            candidate['image'] = new_upload_path
            candidate['is_reused_image'] = False
        elif selected_image:
            resolved_image = self.admin_resolve_image(selected_image)
            if resolved_image is None:
                raise ValueError("Wähle ein Bild aus der verfügbaren Bildbibliothek aus.")
            candidate['image'] = self._normalize_image_path(selected_image)
            candidate['is_reused_image'] = True
        elif not candidate.get('image') or self.admin_resolve_image(candidate['image']) is None:
            raise ValueError("Wähle ein vorhandenes Event-Bild aus oder lade eines hoch.")

        try:
            self._get_next_occurrence(candidate)
            if not one_time and len(schedule_days) == 2 and schedule_days[0] == 'biweekly':
                if not candidate.get('recurrence_anchor'):
                    zone = self._event_zone(candidate)
                    next_timestamp = self._get_next_occurrence(candidate)
                    candidate['recurrence_anchor'] = (
                        self._wall_clock_at(next_timestamp, zone).date().isoformat()
                    )

            old_timers = {
                timestamp: dict(timer) for timestamp, timer in self.boss_timers.items()
            }
            old_order = list(self.static_events.items())
            old_schedule = (
                existing.get('is_one_time'),
                existing.get('date'),
                existing.get('schedule'),
                existing.get('time'),
                existing.get('timezone'),
            ) if existing else None
            new_schedule = (
                candidate.get('is_one_time'),
                candidate.get('date'),
                candidate.get('schedule'),
                candidate.get('time'),
                candidate.get('timezone'),
            )

            self.static_events[event_id] = candidate
            try:
                if existing and old_schedule == new_schedule:
                    for timer in self.boss_timers.values():
                        if timer.get('static_id') == event_id:
                            timer.update({
                                'name': candidate['name'],
                                'image': candidate['image'],
                                'extra_informations': candidate['extra_informations'],
                                'alert_seconds': candidate['alert_seconds'],
                                'alert_mention': candidate['alert_mention'],
                                'alert_enabled': candidate['alert_enabled'],
                            })
                else:
                    for timestamp in [
                        timestamp for timestamp, timer in self.boss_timers.items()
                        if timer.get('static_id') == event_id
                    ]:
                        self.boss_timers.pop(timestamp)
                    if self._schedule_static_event(candidate) is None:
                        raise ValueError(
                            "Das Event konnte nicht geplant werden. Prüfe Datum und Zeitplan."
                        )

                self.last_update_event_key = None
                self._save_static_events()
            except Exception:
                self.static_events = dict(old_order)
                self.boss_timers = old_timers
                raise

            if old_image and old_image != candidate['image']:
                self._admin_remove_unused_upload(
                    old_image,
                    is_upload=existing is not None and existing.get('is_reused_image') is False,
                )
        except Exception:
            if new_upload_path:
                self._admin_remove_unused_upload(new_upload_path, is_upload=True)
            raise

        return next(event for event in self.admin_list_events() if event['id'] == event_id)

    def admin_delete_event(self, event_id: str):
        if event_id not in self.static_events:
            raise KeyError("Dieses Event existiert nicht mehr. Aktualisiere die Seite und versuche es erneut.")
        old_order = list(self.static_events.items())
        old_timers = {timestamp: dict(timer) for timestamp, timer in self.boss_timers.items()}
        old_event = self.static_events.pop(event_id)
        old_image = old_event.get('image')
        self.boss_timers = {
            timestamp: timer
            for timestamp, timer in self.boss_timers.items()
            if timer.get('static_id') != event_id
        }
        try:
            self._save_static_events()
        except Exception:
            self.static_events = dict(old_order)
            self.boss_timers = old_timers
            raise
        self.last_update_event_key = None
        self._admin_remove_unused_upload(
            old_image,
            is_upload=old_event.get('is_reused_image') is False,
        )

    def admin_skip_event(self, event_id: str) -> dict:
        event = self.static_events.get(event_id)
        if event is None:
            raise KeyError("Dieses Event existiert nicht mehr. Aktualisiere die Seite und versuche es erneut.")
        if event.get('is_one_time'):
            raise ValueError("Einmalige Events können nicht übersprungen werden.")

        matches = [
            (timestamp, timer)
            for timestamp, timer in self.boss_timers.items()
            if timer.get('static_id') == event_id
        ]
        if not matches:
            raise ValueError("Für dieses Event gibt es keinen kommenden Termin zum Überspringen.")

        skipped_timestamp, timer = min(matches, key=lambda item: item[0])
        try:
            skipped_timestamp, next_timestamp, skipped_event = self._apply_static_skip(
                skipped_timestamp,
                timer,
                event,
            )
        except RuntimeError as exc:
            raise ValueError("Der nächste Termin konnte nicht geplant werden.") from exc

        updated_event = next(
            item for item in self.admin_list_events()
            if item['id'] == skipped_event['id']
        )
        return {
            'event': updated_event,
            'skipped_timestamp': skipped_timestamp,
            'next_timestamp': next_timestamp,
        }

    def _load_timers(self):
        """Restores saved non-static timers across restarts."""
        timers_file = getattr(self, 'timers_file', None)
        if timers_file is None:
            return

        try:
            if not timers_file.exists():
                return
            with timers_file.open('r', encoding='utf-8') as f:
                saved = json.load(f)
        except Exception as e:
            print(f"Failed to load timers: {e}")
            return

        now = time.time()
        entries = saved if isinstance(saved, list) else []
        restored = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                timestamp = int(entry['timestamp'])
            except (KeyError, TypeError, ValueError):
                continue
            # Static occurrences are rebuilt from events.json instead.
            if entry.get('static_id') or timestamp <= now:
                continue

            data = {key: value for key, value in entry.items() if key != 'timestamp'}
            data['image'] = self._normalize_image_path(data.get('image'))
            data.setdefault('sent_alert', False)
            data.setdefault('alert_seconds', 300)
            while timestamp in self.boss_timers:
                timestamp += 1
            self.boss_timers[timestamp] = data
            restored += 1

        if restored:
            print(f"Restored {restored} boss timer(s) from {timers_file}.")

        dropped = len(entries) - restored
        if dropped > 0:
            # Compact on startup so expired rows do not linger until the next write.
            print(f"Dropped {dropped} expired or invalid timer entry/entries from {timers_file}.")
            self._save_timers()

    def _save_timers(self):
        timers_file = getattr(self, 'timers_file', None)
        if timers_file is None:
            return

        try:
            timers_file.parent.mkdir(parents=True, exist_ok=True)
            payload = []
            for timestamp, data in sorted(self.boss_timers.items()):
                if data.get('static_id'):
                    continue
                entry = dict(data)
                entry['image'] = self._normalize_image_path(entry.get('image'))
                entry['timestamp'] = int(timestamp)
                payload.append(entry)
            with timers_file.open('w', encoding='utf-8') as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            print(f"Failed to save timers: {e}")

    def _resolve_new_timestamp(self, text: str, now: float | None = None, zone=None) -> int:
        """Resolves 'HH:MM', 'YYYY-MM-DD HH:MM' or a duration like '1h30m' to a timestamp."""
        now_ts = now if now is not None else time.time()
        cleaned = str(text).strip()

        date_and_time = re.fullmatch(r'(\S+)\s+(\d{1,2}:\d{2})', cleaned)
        if date_and_time:
            year, month, day = self._parse_date(date_and_time.group(1), zone=zone)
            hour, minute = self._parse_time(date_and_time.group(2))
            timestamp = self._naive_to_timestamp(datetime(year, month, day, hour, minute), zone)
            if timestamp <= now_ts:
                raise ValueError(f"'{cleaned}' is already in the past.")
            return timestamp

        if re.fullmatch(r'\d{1,2}:\d{2}', cleaned):
            hour, minute = self._parse_time(cleaned)
            base = self._wall_clock_at(now_ts, zone)
            candidate = datetime(base.year, base.month, base.day, hour, minute)
            if self._naive_to_timestamp(candidate, zone) <= now_ts:
                candidate += timedelta(days=1)
            return self._naive_to_timestamp(candidate, zone)

        return int(now_ts + self._parse_duration_seconds(cleaned))

    def _apply_timer_edit(
        self,
        boss_name: str,
        new_timestamp: int | None = None,
        alert_seconds: int | None = None,
        alert_mention: str | None = None,
        extra_informations: str | None = None,
        now: float | None = None,
    ) -> tuple[int, dict, list[str]]:
        """Edits the soonest timer matching boss_name. Raises LookupError when absent."""
        target_name = boss_name.strip().lower()
        matching = sorted(
            timestamp for timestamp, data in self.boss_timers.items()
            if data.get('name', '').strip().lower() == target_name
        )
        if not matching:
            raise LookupError(f"No scheduled timer found for '{boss_name}'.")

        current_timestamp = matching[0]
        data = self.boss_timers[current_timestamp]
        changes = []

        if alert_seconds is not None:
            data['alert_seconds'] = alert_seconds
            changes.append(f"alert lead time to {alert_seconds}s")

        if alert_mention is not None:
            data['alert_mention'] = self._normalize_alert_mention(alert_mention)
            changes.append(f"mention to {data['alert_mention']}")

        if extra_informations is not None:
            data['extra_informations'] = extra_informations
            changes.append("extra informations")

        if new_timestamp is not None and new_timestamp != current_timestamp:
            del self.boss_timers[current_timestamp]
            while new_timestamp in self.boss_timers:
                new_timestamp += 1
            self.boss_timers[new_timestamp] = data
            current_timestamp = new_timestamp
            changes.append("spawn time")

        # Re-arm the alert whenever the timer moved back outside its alert window.
        if not self._should_alert_now(current_timestamp, data, now=now):
            data['sent_alert'] = False

        self.last_update_event_key = None
        self._save_timers()
        return current_timestamp, data, changes

    @staticmethod
    def _parse_schedule_days(schedule_text: str):
        normalized = schedule_text.strip().lower().replace('and', ',')
        normalized = normalized.replace('-', ' ')
        normalized = re.sub(r'\s+', ' ', normalized).strip()

        if normalized.startswith('every '):
            normalized = normalized[6:].strip()

        monthly_aliases = {
            'monthly',
            'first of month',
            'first day of month',
            '1st of month',
            '1st day of month',
            'first of the month',
            'first day of the month',
            '1st of the month',
            '1st day of the month',
        }
        if normalized in monthly_aliases:
            return ['monthly']

        monthly_day_match = re.fullmatch(r'(\d{1,2})(?:st|nd|rd|th)(?:\s+of(?:\s+the)?\s+month)?', normalized)
        if monthly_day_match:
            day = int(monthly_day_match.group(1))
            if 1 <= day <= 31:
                return ['monthly', day]
            raise ValueError("Monthly schedule day must be between 1 and 31.")

        if normalized in ('daily', 'everyday'):
            return list(range(7))
        if normalized in ('weekdays', 'monday friday', 'monday-friday', 'mon fri', 'mon-fri'):
            return [0, 1, 2, 3, 4]
        if normalized in ('weekends', 'saturday sunday', 'saturday-sunday', 'sat sun', 'sat-sun'):
            return [5, 6]

        mapping = {
            'monday': 0, 'mon': 0,
            'tuesday': 1, 'tue': 1, 'tues': 1,
            'wednesday': 2, 'wed': 2,
            'thursday': 3, 'thu': 3, 'thur': 3, 'thurs': 3,
            'friday': 4, 'fri': 4,
            'saturday': 5, 'sat': 5,
            'sunday': 6, 'sun': 6,
        }

        biweekly_match = re.fullmatch(
            r'(?:2|two) weeks? (?:on )?(monday|mon|tuesday|tue|tues|wednesday|wed|'
            r'thursday|thu|thur|thurs|friday|fri|saturday|sat|sunday|sun)|'
            r'(?:other|biweekly|fortnightly) (?:on )?'
            r'(monday|mon|tuesday|tue|tues|wednesday|wed|thursday|thu|thur|thurs|'
            r'friday|fri|saturday|sat|sunday|sun)',
            normalized,
        )
        if biweekly_match:
            weekday_name = next(group for group in biweekly_match.groups() if group)
            return ['biweekly', mapping[weekday_name]]

        parts = re.split(r'[\s,]+', normalized)
        days = []
        for part in parts:
            if not part:
                continue
            if part in mapping:
                days.append(mapping[part])
            else:
                raise ValueError(f"Invalid schedule day: '{part}'. Use names like Tuesday, 'daily', 'monthly', or a day like '15th'.")

        if not days:
            raise ValueError("Schedule must include at least one weekday, 'daily', 'monthly', or a day like '15th'.")

        return sorted(set(days))

    def _parse_time(self, time_text: str):
        match = re.fullmatch(r'([01]?\d|2[0-3]):([0-5]\d)', time_text.strip())
        if not match:
            raise ValueError("Invalid time format. Use HH:MM in 24-hour time.")
        return int(match.group(1)), int(match.group(2))

    @staticmethod
    def _parse_date(date_text: str, zone=None):
        """Parse a date string into (year, month, day).

        Accepted formats: YYYY-MM-DD, DD.MM.YYYY, DD/MM/YYYY, or
        keywords: today, tomorrow. Relative keywords resolve in `zone`.
        Raises ValueError on unrecognised format or invalid calendar date.
        """
        text = date_text.strip()
        lowered = text.lower()

        if lowered == 'today':
            now = BossTimers._wall_clock_now(zone)
            return now.year, now.month, now.day

        if lowered == 'tomorrow':
            tomorrow = BossTimers._wall_clock_now(zone) + timedelta(days=1)
            return tomorrow.year, tomorrow.month, tomorrow.day

        # YYYY-MM-DD
        m = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})', text)
        if m:
            year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        else:
            # DD.MM.YYYY or DD/MM/YYYY
            m = re.fullmatch(r'(\d{2})[./](\d{2})[./](\d{4})', text)
            if m:
                day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
            else:
                raise ValueError(
                    "Invalid date format. Use YYYY-MM-DD, DD.MM.YYYY, or DD/MM/YYYY."
                )
        try:
            datetime(year, month, day)  # validate calendar date
        except ValueError:
            raise ValueError(f"Invalid date: {date_text!r}. Check day/month values.")
        return year, month, day

    def _one_time_timestamp(self, event: dict) -> int:
        zone = self._event_zone(event)
        year, month, day = self._parse_date(event['date'], zone=zone)
        hour, minute = self._parse_time(event['time'])
        return self._naive_to_timestamp(datetime(year, month, day, hour, minute), zone)

    def _get_next_occurrence(self, event: dict, after: float | None = None):
        after_ts = after if after is not None else time.time()
        # One-time events have a fixed absolute date rather than a recurring schedule.
        if event.get('is_one_time'):
            event_ts = self._one_time_timestamp(event)
            if event_ts <= after_ts:
                raise ValueError(
                    f"One-time event '{event.get('name')}' is scheduled in the past ({event['date']} {event['time']})."
                )
            return event_ts

        zone = self._event_zone(event)
        after_dt = self._wall_clock_at(after_ts, zone)
        hour, minute = self._parse_time(event['time'])
        schedule_days = self._parse_schedule_days(event['schedule'])

        if schedule_days == ['monthly']:
            for month_offset in range(0, 24):
                candidate_month = after_dt.month + month_offset
                candidate_year = after_dt.year + (candidate_month - 1) // 12
                candidate_month = ((candidate_month - 1) % 12) + 1
                candidate_date = datetime(candidate_year, candidate_month, 1).date()
                candidate_dt = datetime(candidate_date.year, candidate_date.month, 1, hour, minute)
                candidate_ts = self._naive_to_timestamp(candidate_dt, zone)
                if candidate_ts > after_ts:
                    return int(candidate_ts)
            raise ValueError("Could not find a next monthly occurrence within the next two years.")

        if len(schedule_days) == 2 and schedule_days[0] == 'monthly':
            month_day = schedule_days[1]
            for month_offset in range(0, 24):
                candidate_month = after_dt.month + month_offset
                candidate_year = after_dt.year + (candidate_month - 1) // 12
                candidate_month = ((candidate_month - 1) % 12) + 1
                last_day = monthrange(candidate_year, candidate_month)[1]
                target_day = min(month_day, last_day)
                candidate_dt = datetime(candidate_year, candidate_month, target_day, hour, minute)
                candidate_ts = self._naive_to_timestamp(candidate_dt, zone)
                if candidate_ts > after_ts:
                    return int(candidate_ts)
            raise ValueError("Could not find a next monthly occurrence within the next two years.")

        if len(schedule_days) == 2 and schedule_days[0] == 'biweekly':
            weekday = schedule_days[1]
            anchor_text = event.get('recurrence_anchor')
            if anchor_text:
                try:
                    anchor_date = date.fromisoformat(anchor_text)
                except (TypeError, ValueError):
                    raise ValueError(
                        f"Invalid two-week recurrence anchor: {anchor_text!r}. Use YYYY-MM-DD."
                    )
                if anchor_date.weekday() != weekday:
                    raise ValueError(
                        "Two-week recurrence anchor must fall on the scheduled weekday."
                    )
            else:
                days_until_weekday = (weekday - after_dt.weekday()) % 7
                anchor_date = after_dt.date() + timedelta(days=days_until_weekday)
                anchor_dt = datetime(
                    anchor_date.year, anchor_date.month, anchor_date.day, hour, minute
                )
                if self._naive_to_timestamp(anchor_dt, zone) <= after_ts:
                    anchor_date += timedelta(days=7)

            days_since_anchor = (after_dt.date() - anchor_date).days
            if days_since_anchor < 0:
                candidate_date = anchor_date
            else:
                candidate_date = anchor_date + timedelta(
                    days=(days_since_anchor // 14) * 14
                )

            while True:
                candidate_dt = datetime(
                    candidate_date.year,
                    candidate_date.month,
                    candidate_date.day,
                    hour,
                    minute,
                )
                candidate_ts = self._naive_to_timestamp(candidate_dt, zone)
                if candidate_ts > after_ts:
                    return int(candidate_ts)
                candidate_date += timedelta(days=14)

        weekdays = schedule_days
        for day_offset in range(0, 14):
            candidate_date = after_dt.date() + timedelta(days=day_offset)
            if candidate_date.weekday() not in weekdays:
                continue
            candidate_dt = datetime(
                candidate_date.year,
                candidate_date.month,
                candidate_date.day,
                hour,
                minute,
            )
            candidate_ts = self._naive_to_timestamp(candidate_dt, zone)
            if candidate_ts > after_ts:
                return int(candidate_ts)

        raise ValueError("Could not find a next occurrence within the next two weeks.")

    def _schedule_static_event(self, event: dict, after: float | None = None):
        try:
            effective_after = after
            skip_until = event.get('skip_until')
            if skip_until is not None:
                skip_until = int(skip_until)
                if effective_after is None or skip_until > effective_after:
                    effective_after = skip_until
            next_timestamp = self._get_next_occurrence(event, after=effective_after)
            if event.get('schedule'):
                schedule_days = self._parse_schedule_days(event['schedule'])
                if (
                    len(schedule_days) == 2
                    and schedule_days[0] == 'biweekly'
                    and not event.get('recurrence_anchor')
                ):
                    zone = self._event_zone(event)
                    event['recurrence_anchor'] = (
                        self._wall_clock_at(next_timestamp, zone).date().isoformat()
                    )
                    self._save_static_events()
        except (TypeError, ValueError) as e:
            print(f"Static event scheduling failed for {event.get('name')}: {e}")
            return None

        while next_timestamp in self.boss_timers:
            next_timestamp += 1

        self.boss_timers[next_timestamp] = {
            'name': event['name'],
            'image': event['image'],
            'sent_alert': False,
            'static_id': event['id'],
            'extra_informations': event.get('extra_informations', event.get('description', '')),
            'alert_seconds': event.get('alert_seconds', 300),
            'alert_mention': self._normalize_alert_mention(event.get('alert_mention', '@here')),
            'alert_enabled': event.get('alert_enabled', True),
        }
        return next_timestamp

    def _schedule_all_static_events(self):
        for event in self.static_events.values():
            self._schedule_static_event(event)

    async def _read_attachment_with_retries(
        self,
        attachment: discord.Attachment,
        max_attempts: int = 3,
        initial_delay: float = 1.0,
    ) -> bytes:
        last_error = None

        for attempt in range(1, max_attempts + 1):
            try:
                return await attachment.read()
            except Exception as exc:
                last_error = exc
                if attempt >= max_attempts:
                    break

                # Backoff retries for transient Discord CDN/network errors.
                delay = initial_delay * (2 ** (attempt - 1))
                await asyncio.sleep(delay)

        raise RuntimeError(f"Cannot read attachment after {max_attempts} attempts: {last_error}")

    async def _get_or_create_update_message(self, update_channel):
        if self.update_message_id:
            try:
                return await update_channel.fetch_message(self.update_message_id)
            except discord.NotFound:
                self.update_message_id = None

        await self.cleanup_old_messages(update_channel, self.bot.user)
        sent_message = await update_channel.send(self._t("fetching_next"))
        self.update_message_id = sent_message.id
        return sent_message

    async def _get_or_create_upcoming_message(self, update_channel):
        if self.upcoming_message_id:
            try:
                return await update_channel.fetch_message(self.upcoming_message_id)
            except discord.NotFound:
                self.upcoming_message_id = None

        sent_message = await update_channel.send(self._t("fetching_upcoming"))
        self.upcoming_message_id = sent_message.id
        return sent_message

    async def _safe_edit_update_message(
        self,
        message,
        content: str,
        image_path: str | None = None,
        preserve_attachments: bool = False,
    ):
        if image_path and os.path.exists(image_path):
            try:
                discord_file = discord.File(image_path, filename=os.path.basename(image_path))
                await message.edit(content=content, attachments=[discord_file])
                return
            except Exception as exc:
                print(f"Attachment-based update failed, retrying without attachment: {exc}")

        if preserve_attachments:
            try:
                await message.edit(content=content)
                return
            except Exception as exc:
                print(f"Preserve-attachment update failed: {exc}")

        try:
            await message.edit(content=content, attachments=[])
        except Exception as exc:
            print(f"Fallback update failed: {exc}")
            try:
                await message.edit(content=content)
            except Exception as fallback_exc:
                print(f"Content-only update failed: {fallback_exc}")

    def cog_unload(self):
        self.manage_boss_timers_task.cancel()
        if self.guild_contexts is not None:
            for context in self.guild_contexts.values():
                context.manage_boss_timers_task.cancel()
        if self.admin_web is not None:
            self.admin_web.stop()

    @staticmethod
    async def cleanup_old_messages(channel, bot_user):
        """Deletes all messages sent by the bot in a specified channel.
        DEPRECATED: No longer used since switching to DM-only updates."""
        if not channel:
            print("Cleanup channel not found.")
            return

        try:
            print(f"Cleaning up old messages in channel {channel.name}...")
            async for message in channel.history(limit=100):
                if message.author == bot_user:
                    await message.delete()
                    await asyncio.sleep(0.5) 
            print("Cleanup complete.")
        except discord.Forbidden:
            print("Bot does not have permissions to delete messages in this channel.")
        except Exception as e:
            print(f"An error occurred during message cleanup: {e}")

    @tasks.loop(seconds=15)
    async def manage_boss_timers_task(self):
        """Manages the single update message, changing content based on time until spawn."""
        await self.bot.wait_until_ready()
        async with self.UPDATE_MESSAGE_LOCKED:
            await self._cleanup_expired_timers()
        if not self.boss_command_channel_id:
            return
        update_channel = self.bot.get_channel(self.boss_command_channel_id)

        if not update_channel:
            print("Update channel not found.")
            return
        if self.guild_id is not None and getattr(getattr(update_channel, 'guild', None), 'id', None) != self.guild_id:
            print(f"Configured channel does not belong to Discord server {self.guild_id}.")
            return

        async with self.UPDATE_MESSAGE_LOCKED:
            try:
                message_to_edit = await self._get_or_create_update_message(update_channel)
                upcoming_message_to_edit = await self._get_or_create_upcoming_message(update_channel)

                if not self.boss_timers:
                    await message_to_edit.edit(
                        content=self._t("no_upcoming_bosses"),
                        attachments=[],
                    )
                    self.last_update_event_key = None
                    await upcoming_message_to_edit.edit(
                        content=self._build_upcoming_events_section(now=time.time()),
                        attachments=[],
                    )
                    return

                next_timestamp, boss_data = self._get_next_timer()
                if not boss_data:
                    return

                next_boss_name = boss_data['name']
                image_path = boss_data['image']
                message_content = self._build_event_message_content(next_boss_name, next_timestamp, boss_data)
                upcoming_content = self._build_upcoming_events_section(now=time.time())
                current_event_key = (next_timestamp, next_boss_name, image_path)
                event_changed = current_event_key != self.last_update_event_key

                if event_changed and image_path and os.path.exists(image_path):
                    await self._safe_edit_update_message(message_to_edit, message_content, image_path=image_path)
                elif event_changed:
                    if image_path:
                        print("Image file not found for next Event, updating without image.")
                    await self._safe_edit_update_message(message_to_edit, message_content)
                else:
                    await self._safe_edit_update_message(
                        message_to_edit,
                        message_content,
                        preserve_attachments=True,
                    )

                self.last_update_event_key = current_event_key

                await self._safe_edit_update_message(upcoming_message_to_edit, upcoming_content)

                alert_candidates = self._get_alert_candidates(now=time.time())
                for alert_timestamp, alert_boss_data in alert_candidates:
                    if alert_boss_data.get('sent_alert', False):
                        continue
                    if alert_timestamp != next_timestamp:
                        continue
                    try:
                        # Keep static timer mention in sync with persisted static event config.
                        static_id = alert_boss_data.get('static_id')
                        if static_id:
                            static_event = self.static_events.get(static_id)
                            if static_event:
                                alert_boss_data['alert_mention'] = self._normalize_alert_mention(
                                    static_event.get('alert_mention', '@here')
                                )

                        alert_boss_data['sent_alert'] = True
                        # Persist immediately so a restart before the spawn does not re-alert.
                        self._save_timers()
                        alert_message_content = await self._build_server_alert_message(
                            alert_boss_data['name'], alert_boss_data, update_channel.guild
                        )
                        delete_after = self._alert_message_delete_after(alert_timestamp)
                        await update_channel.send(alert_message_content, delete_after=delete_after)
                    except Exception as exc:
                        print(f"Error sending temporary alert message: {exc}")

                print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Updated next Event message for {next_boss_name}.")
            except discord.NotFound:
                print("Update message not found. Creating a new one.")
                message_to_edit = await self._get_or_create_update_message(update_channel)
            except Exception as e:
                print(f"Error updating message: {e}")

    # Create a command group for boss management
    boss_group = app_commands.Group(name="boss", description="Manage boss timers.", guild_only=True)
    add_group = app_commands.Group(name="add", description="Add boss timers.")
    boss_group.add_command(add_group)

    @add_group.command(name="static", description="Add a new static boss event.")
    @app_commands.describe(
        name="Name of the static event.",
        schedule="Recurring schedule like 'Tuesday and Thursday', 'every 2 weeks on Saturday', or 'daily'.",
        time="Time of day in 24-hour HH:MM format.",
        image="Image to use for this event. You can also paste or drop it here.",
        alert_time="Optional alert timing like 5m, 15m, 1s, or 90.",
        alert_enabled="Whether to send a pre-event alert. Defaults to enabled.",
        alert_mention="Optional text mention like @role, @everyone, or LW. Defaults to @here.",
        extra_informations="Optional text to show beneath the event message.",
        timezone="Timezone the time is given in, e.g. America/New_York. Defaults to the server timezone.",
    )
    @app_commands.autocomplete(timezone=_timezone_autocomplete)
    async def add_static_boss_command(
        self,
        interaction: discord.Interaction,
        name: str,
        schedule: str,
        time: str,
        image: discord.Attachment | None = None,
        alert_time: str | None = None,
        alert_enabled: bool = True,
        alert_mention: str | None = None,
        extra_informations: str | None = None,
        timezone: str | None = None,
    ):
        """Slash command to add a persistent static event."""
        self = self._interaction_context(interaction)
        if not self._has_management_permission(interaction):
            await interaction.response.send_message(
                self._t("permission_denied"),
                ephemeral=True,
            )
            return

        if not self.boss_command_channel_id:
            await interaction.response.send_message(
                self._t("channel_not_configured"),
                ephemeral=True,
            )
            return

        if interaction.channel_id != self.boss_command_channel_id:
            await interaction.response.send_message(
                self._t("wrong_channel", channel_id=self.boss_command_channel_id),
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        try:
            hours, minutes = self._parse_time(time)
            self._parse_schedule_days(schedule)
            alert_seconds = self._parse_alert_time(alert_time)
            event_zone = resolve_zone(timezone) or DEFAULT_ZONE
        except ValueError as exc:
            await interaction.followup.send(self._command_error(exc), ephemeral=True)
            return

        image_bytes = None
        if image is not None:
            try:
                image_bytes = await self._read_attachment_with_retries(image)
            except Exception as exc:
                await interaction.followup.send(
                    self._t("image_upload_read", error=exc),
                    ephemeral=True,
                )
                return
        else:
            try:
                clipboard_image = ImageGrab.grabclipboard()
                if not clipboard_image:
                    await interaction.followup.send(self._t("clipboard_empty"), ephemeral=True)
                    return
                image_bytes = io.BytesIO()
                clipboard_image.save(image_bytes, format='PNG')
                image_bytes = image_bytes.getvalue()
            except Exception as exc:
                await interaction.followup.send(
                    self._t("clipboard_read", error=exc),
                    ephemeral=True,
                )
                return

        try:
            image = Image.open(io.BytesIO(image_bytes))
            image.verify()
            image = Image.open(io.BytesIO(image_bytes))
        except Exception as exc:
            await interaction.followup.send(
                self._t("image_invalid", error=exc),
                ephemeral=True,
            )
            return

        sanitized_name = self._sanitize_filename(name)
        event_id = str(uuid.uuid4())
        filename = self.static_image_dir / f"static_{sanitized_name}_{event_id}.png"
        self.static_image_dir.mkdir(parents=True, exist_ok=True)
        image.save(filename)

        event = {
            'id': event_id,
            'name': name,
            'schedule': schedule,
            'time': f"{hours:02d}:{minutes:02d}",
            'image': filename.as_posix(),
            'alert_seconds': alert_seconds,
            'alert_mention': self._normalize_alert_mention(alert_mention),
            'alert_enabled': alert_enabled,
            'extra_informations': extra_informations or '',
            'timezone': str(event_zone) if event_zone is not None else '',
        }

        self.static_events[event_id] = event
        self._save_static_events()
        next_timestamp = self._schedule_static_event(event)

        alert_target = event['alert_mention']
        response = self._t(
            "static_added",
            name=name,
            schedule=schedule,
            time=f"{hours:02d}:{minutes:02d}",
            zone=self._localized_zone_label(event_zone),
            alert_summary=(
                f"{alert_seconds}s, {alert_target}"
                if alert_enabled
                else self._t("alert_disabled")
            ),
        )
        if next_timestamp:
            response += "\n" + self._t("next_occurrence", timestamp=next_timestamp)

        await interaction.followup.send(response, ephemeral=True)

    @add_group.command(name="onetime", description="Add a one-time event that fires once and then removes itself.")
    @app_commands.describe(
        name="Name of the event.",
        date="Date in YYYY-MM-DD, DD.MM.YYYY, DD/MM/YYYY, or 'today'/'tomorrow'.",
        time="Time of day in 24-hour HH:MM format.",
        image="Image to use for this event. You can also paste or drop it here.",
        alert_time="Optional alert timing like 5m, 15m, 1s, or 90.",
        alert_enabled="Whether to send a pre-event alert. Defaults to enabled.",
        alert_mention="Optional text mention like @role, @everyone, or LW. Defaults to @here.",
        extra_informations="Optional text to show beneath the event message.",
        timezone="Timezone the date/time is given in, e.g. America/New_York. Defaults to the server timezone.",
    )
    @app_commands.autocomplete(timezone=_timezone_autocomplete)
    async def add_onetime_boss_command(
        self,
        interaction: discord.Interaction,
        name: str,
        date: str,
        time: str,
        image: discord.Attachment | None = None,
        alert_time: str | None = None,
        alert_enabled: bool = True,
        alert_mention: str | None = None,
        extra_informations: str | None = None,
        timezone: str | None = None,
    ):
        """Slash command to add a one-time event that fires once and then auto-removes itself."""
        self = self._interaction_context(interaction)
        if not self._has_management_permission(interaction):
            await interaction.response.send_message(
                self._t("permission_denied"),
                ephemeral=True,
            )
            return

        if not self.boss_command_channel_id:
            await interaction.response.send_message(
                self._t("channel_not_configured"),
                ephemeral=True,
            )
            return

        if interaction.channel_id != self.boss_command_channel_id:
            await interaction.response.send_message(
                self._t("wrong_channel", channel_id=self.boss_command_channel_id),
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        try:
            event_zone = resolve_zone(timezone) or DEFAULT_ZONE
            year, month, day = self._parse_date(date, zone=event_zone)
            hours, minutes = self._parse_time(time)
            alert_seconds = self._parse_alert_time(alert_time)
        except ValueError as exc:
            await interaction.followup.send(self._command_error(exc), ephemeral=True)
            return

        event_timestamp = self._naive_to_timestamp(datetime(year, month, day, hours, minutes), event_zone)
        # `time` is shadowed by the command parameter here, so derive "now" from datetime.
        if event_timestamp <= datetime.now(event_zone).timestamp():
            await interaction.followup.send(
                self._t(
                    "one_time_past",
                    date=f"{year:04d}-{month:02d}-{day:02d}",
                    time=f"{hours:02d}:{minutes:02d}",
                    zone=self._localized_zone_label(event_zone),
                ),
                ephemeral=True,
            )
            return

        event_id = str(uuid.uuid4())

        # Reuse an existing image from the shared image library before using the upload.
        preexisting_image = self._find_static_boss_image(name)

        if preexisting_image:
            selected_image_path = preexisting_image
            is_reused_image = True
        else:
            image_bytes = None
            if image is not None:
                try:
                    image_bytes = await self._read_attachment_with_retries(image)
                except Exception as exc:
                    await interaction.followup.send(
                        self._t("image_upload_read", error=exc),
                        ephemeral=True,
                    )
                    return
            else:
                try:
                    clipboard_image = ImageGrab.grabclipboard()
                    if not clipboard_image:
                        await interaction.followup.send(self._t("clipboard_empty"), ephemeral=True)
                        return
                    image_bytes = io.BytesIO()
                    clipboard_image.save(image_bytes, format='PNG')
                    image_bytes = image_bytes.getvalue()
                except Exception as exc:
                    await interaction.followup.send(
                        self._t("clipboard_read", error=exc),
                        ephemeral=True,
                    )
                    return

            try:
                img = Image.open(io.BytesIO(image_bytes))
                img.verify()
                img = Image.open(io.BytesIO(image_bytes))
            except Exception as exc:
                await interaction.followup.send(
                    self._t("image_invalid", error=exc),
                    ephemeral=True,
                )
                return

            sanitized_name = self._sanitize_filename(name)
            filename = self.static_image_dir / f"onetime_{sanitized_name}_{event_id}.png"
            self.static_image_dir.mkdir(parents=True, exist_ok=True)
            img.save(filename)
            selected_image_path = filename.as_posix()
            is_reused_image = False

        event = {
            'id': event_id,
            'name': name,
            'is_one_time': True,
            'is_reused_image': is_reused_image,
            'date': f"{year:04d}-{month:02d}-{day:02d}",
            'time': f"{hours:02d}:{minutes:02d}",
            'image': selected_image_path,
            'alert_seconds': alert_seconds,
            'alert_mention': self._normalize_alert_mention(alert_mention),
            'alert_enabled': alert_enabled,
            'extra_informations': extra_informations or '',
            'timezone': str(event_zone) if event_zone is not None else '',
        }

        self.static_events[event_id] = event
        self._save_static_events()
        self._schedule_static_event(event)

        alert_target = event['alert_mention']
        await interaction.followup.send(
            self._t(
                "one_time_added",
                name=name,
                date=f"{year:04d}-{month:02d}-{day:02d}",
                time=f"{hours:02d}:{minutes:02d}",
                zone=self._localized_zone_label(event_zone),
                alert_summary=(
                    f"{alert_seconds}s, {alert_target}"
                    if alert_enabled
                    else self._t("alert_disabled")
                ),
                timestamp=event_timestamp,
            ),
            ephemeral=True,
        )

    @boss_group.command(name="list", description="Shows a list of all upcoming boss timers.")
    async def bosslist_command(self, interaction: discord.Interaction):
        """Slash command to show a list of all upcoming boss timers."""
        self = self._interaction_context(interaction)
        await interaction.response.defer(thinking=True, ephemeral=True)

        async with self.UPDATE_MESSAGE_LOCKED:
            if not self.boss_timers:
                message = self._t("list_empty")
                await interaction.followup.send(message, ephemeral=True)
                return

            sorted_bosses = sorted(self.boss_timers.items())
            
            boss_list_message = self._t("list_header")
            for timestamp, data in sorted_bosses:
                boss_name = data['name']
                discord_timestamp = f"<t:{timestamp}:F> which is <t:{timestamp}:R>"
                boss_list_message += self._t(
                    "list_item",
                    name=boss_name,
                    timestamp=discord_timestamp,
                )

            await interaction.followup.send(boss_list_message, ephemeral=True)

    @boss_group.command(name="delete", description="Deletes all timer entries for a specified boss.")
    @app_commands.describe(boss_name="Name of the boss/event to delete.")
    @app_commands.autocomplete(boss_name=_boss_name_autocomplete)
    async def delete_boss_command(self, interaction: discord.Interaction, boss_name: str):
        """Slash command to delete boss timers by name, behind a confirmation."""
        self = self._interaction_context(interaction)
        if not self._has_management_permission(interaction):
            await interaction.response.send_message(
                self._t("permission_denied"),
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        async with self.UPDATE_MESSAGE_LOCKED:
            timers, static_ids = self._collect_delete_targets(boss_name)

        if not timers and not static_ids:
            await interaction.followup.send(
                self._t("delete_not_found", name=boss_name),
                ephemeral=True,
            )
            return

        view = ConfirmDeleteView(self, boss_name, interaction.user.id)
        view.message = await interaction.followup.send(
            content=self._build_delete_preview(
                boss_name,
                timers,
                static_ids,
                language=getattr(self, 'bot_language', DEFAULT_BOT_LANGUAGE),
            ),
            view=view,
            ephemeral=True,
            wait=True,
        )

    @boss_group.command(name="skip", description="Skip the next occurrence of a recurring static timer.")
    @app_commands.describe(name="Name of the recurring static event to skip.")
    @app_commands.autocomplete(name=_recurring_static_name_autocomplete)
    async def skip_boss_command(self, interaction: discord.Interaction, name: str):
        """Slash command to skip one occurrence without deleting its recurring event."""
        self = self._interaction_context(interaction)
        if not self._has_management_permission(interaction):
            await interaction.response.send_message(
                self._t("permission_denied"),
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        async with self.UPDATE_MESSAGE_LOCKED:
            try:
                skipped_timestamp, next_timestamp, event = self._skip_static_occurrence(name)
            except (LookupError, RuntimeError) as exc:
                await interaction.followup.send(
                    self._command_error(exc, include_icon=True),
                    ephemeral=True,
                )
                return

        await interaction.followup.send(
            self._t(
                "skip_complete",
                name=event['name'],
                skipped=skipped_timestamp,
                next=next_timestamp,
            ),
            ephemeral=True,
        )

    @boss_group.command(name="edit", description="Edit the next scheduled timer for a boss.")
    @app_commands.describe(
        boss_name="Name of the boss/event to edit.",
        new_time="New spawn time: duration (1h30m, 45m, 90), HH:MM, or 'YYYY-MM-DD HH:MM'.",
        alert_time="New alert lead time like 5m, 15m, or 600.",
        alert_mention="New mention like @role, @everyone, or LW.",
        extra_informations="Replacement text shown beneath the event message.",
        timezone="Timezone new_time is given in, e.g. America/New_York. Defaults to the server timezone.",
    )
    @app_commands.autocomplete(boss_name=_boss_name_autocomplete, timezone=_timezone_autocomplete)
    async def edit_boss_command(
        self,
        interaction: discord.Interaction,
        boss_name: str,
        new_time: str | None = None,
        alert_time: str | None = None,
        alert_mention: str | None = None,
        extra_informations: str | None = None,
        timezone: str | None = None,
    ):
        """Slash command to adjust the soonest timer for a boss without re-adding it."""
        self = self._interaction_context(interaction)
        if not self._has_management_permission(interaction):
            await interaction.response.send_message(
                self._t("permission_denied"),
                ephemeral=True,
            )
            return

        if new_time is None and alert_time is None and alert_mention is None and extra_informations is None:
            await interaction.response.send_message(
                self._t("edit_needs_change"),
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        try:
            edit_zone = resolve_zone(timezone) or DEFAULT_ZONE
            new_timestamp = self._resolve_new_timestamp(new_time, zone=edit_zone) if new_time is not None else None
            alert_seconds = self._parse_alert_time(alert_time) if alert_time is not None else None
        except ValueError as exc:
            await interaction.followup.send(
                self._command_error(exc, include_icon=True),
                ephemeral=True,
            )
            return

        async with self.UPDATE_MESSAGE_LOCKED:
            try:
                timestamp, data, changes = self._apply_timer_edit(
                    boss_name,
                    new_timestamp=new_timestamp,
                    alert_seconds=alert_seconds,
                    alert_mention=alert_mention,
                    extra_informations=extra_informations,
                )
            except LookupError as exc:
                await interaction.followup.send(
                    self._command_error(exc, include_icon=True),
                    ephemeral=True,
                )
                return

            localized_changes = []
            for change in changes:
                if change.startswith("alert lead time to "):
                    localized_changes.append(
                        self._t(
                            "edit_alert_change",
                            seconds=change[len("alert lead time to "):-1],
                        )
                    )
                elif change.startswith("mention to "):
                    localized_changes.append(
                        self._t("edit_mention_change", mention=change[len("mention to "):])
                    )
                elif change == "extra informations":
                    localized_changes.append(self._t("edit_extra_change"))
                elif change == "spawn time":
                    localized_changes.append(self._t("edit_time_change"))
                else:
                    localized_changes.append(change)
            response = self._t(
                "edit_complete",
                name=data['name'],
                changes=", ".join(localized_changes),
                timestamp=timestamp,
            )
            if data.get('static_id'):
                response += self._t("edit_static_warning")

        await interaction.followup.send(response, ephemeral=True)

    def _referenced_image_paths(self) -> set:
        """Absolute paths of images still needed by restored or scheduled timers."""
        referenced = set()
        for data in (*self.boss_timers.values(), *self.static_events.values()):
            image_path = data.get('image')
            if not image_path:
                continue
            try:
                referenced.add(Path(image_path).resolve())
            except OSError:
                continue
        return referenced

    async def cleanup_temp_images(self):
        """Removes PNG files at the data root that no active timer references."""
        try:
            data_dir = getattr(self, 'data_dir', Path('data'))
            if not data_dir.exists():
                return

            referenced = self._referenced_image_paths()

            print("Cleaning up temporary image files...")
            for candidate in data_dir.iterdir():
                # Only remove PNG files at the data root; subfolders are long-lived.
                if candidate.is_dir() or candidate.suffix.lower() != '.png':
                    continue

                try:
                    if candidate.resolve() in referenced:
                        continue
                    candidate.unlink()
                    print(f"Removed temporary file: {candidate.name}")
                except Exception as e:
                    print(f"Error removing file {candidate.name}: {e}")

            print("Temporary image cleanup complete.")
        except Exception as e:
            print(f"Error during image cleanup: {e}")

async def setup(bot):
    await bot.add_cog(BossTimers(bot))