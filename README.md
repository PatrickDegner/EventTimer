# Discord Raven Timer Bot

A Discord bot for manually managing recurring static events and fully configured one-time events, with real-time countdown timers.

## Features

- Static recurring events with custom schedule, image, and alert settings
- One-time manual events with custom date, time, image, and alert settings
- Web settings for the bot message channel and command-manager roles
- Editing of scheduled timers without deleting and re-adding them
- Discord OAuth-protected multilingual web admin for creating, editing, and deleting scheduled events
- Active timers survive a bot restart
- Real-time timer management and intelligent update frequency
- Automatic cleanup

## Installation

1. Install Python dependencies:

```bash
pip install -r requirements.txt
```

2. Copy `.env.example` to `.env` and set your bot token. Configure the bot channel and command-manager roles in the admin website.

To enable the admin website, create or select the bot's application in the [Discord Developer Portal](https://discord.com/developers/applications). Copy its Application ID and Client Secret into `.env`, then add the exact `DISCORD_OAUTH_REDIRECT_URI` value under OAuth2 Redirects. Set `ADMIN_WEB_GUILD_ID` to the bot's server ID and `ADMIN_WEB_OWNER_ID` to the primary administrator's Discord user ID. The owner ID is required for the first login and remains the primary admin. The owner can add and remove other permitted Discord user IDs in the website settings; this access list is stored in `data/bot_settings.json`.

The website's **Bot settings** section lets website admins choose the bot message channel, the roles allowed to run management `/boss` commands, and the language used by Discord bot messages (German, English, or Russian). Changes take effect immediately and persist in `data/bot_settings.json`; that file takes precedence over the optional initial values in `.env`. Website access roles and OAuth credentials remain separate.

Website access is based on exact Discord user IDs, independently of the roles used to authorize `/boss` management commands. Do not select the server's `@everyone` role for command management; Discord gives it the same ID as the server.

Keep `DISCORD_OAUTH_CLIENT_SECRET` private and never commit it. The OAuth flow only requests the `identify` scope. On each request, the website checks the signed-in Discord user ID against the primary admin ID and the owner-managed access list.

The admin website starts with the bot and is disabled until OAuth settings, a server ID, and `ADMIN_WEB_OWNER_ID` are configured. Open it at the host and port configured by `ADMIN_WEB_HOST` and `ADMIN_WEB_PORT`. It binds to `127.0.0.1:8080` by default; for LAN access, bind to a private interface and allow the port only from your trusted network. Use HTTPS (for example, through a reverse proxy) or a VPN for network access; do not expose the unencrypted site directly to the public internet. The OAuth redirect URL must match the one registered in the Discord Developer Portal exactly.

`TIMEZONE` is the IANA name of your guild's timezone and defines what `20:00` means in `/boss add static`, `/boss add onetime`, and `/boss edit`. If it is omitted the bot falls back to the host machine's local time, which means moving the bot to a different server would silently shift every event. Setting it explicitly is recommended.

Startup retry settings are optional. If omitted, the defaults are:

```env
STARTUP_RETRY_DELAY_SECONDS=2
MAX_STARTUP_RETRIES=10
```

3. Run the bot:

```bash
python main.py
```

## Usage

Use the `/boss` slash commands to add, list, edit, skip, and delete events.

The web admin provides the same event management without Discord commands and supports German, English, and Russian. Choose a language from the selector; the preference is saved in your browser. Sign in with Discord; only the primary admin ID from `.env` and user IDs explicitly added by that admin can access the website. Only the primary admin can edit this access list. The site can create, edit, and delete recurring and one-time event definitions, update upcoming scheduled timers immediately, and upload, select, or paste event images with `Ctrl+V` while the event editor is open. New uploads keep their original filename (with a numbered suffix when that name already exists); existing files are not renamed automatically, so upload them again if you want to change their stored names. Click an event image to view it full screen. Use **Duplicate** to open a copy in the editor with its event settings and image prefilled; it is only created when saved. Download a ZIP backup from **Settings** to preserve event definitions, bot channel and command-role settings, output language, and referenced images. Restoring a backup replaces the current event definitions and those bot settings. OAuth credentials, `.env` values, the website user allowlist, and active manual timers are not included. For one-time events, enter an absolute date or a relative duration such as `15h 26min`, `1 Tag 21 Stunden 5 Minuten`, or Russian `через 15 часов 26 минут`; the bot calculates the date and time automatically. Relative durations accept abbreviations and decimal values as well. For alert mentions, choose `@here`, `@everyone`, or a role from the configured server. Role selections are stored as Discord role mentions by ID. Events are automatically listed by their next scheduled occurrence; manually reordering them is not available and does not change the bot's timer sequence. Event images are kept in `data/static_images/`.

Create recurring events with `/boss add static`, or create a fully configured event that runs once with `/boss add onetime`.

### Commands
- `/boss add static <name> <schedule> <time> [image] [alert_time] [alert_mention] [extra_informations]` - create a recurring event
- `/boss add onetime <name> <date> <time> [image] [alert_time] [alert_mention] [extra_informations]` - create a fixed one-time event
- `/boss list` — show upcoming timers
- `/boss edit <boss_name> [new_time] [alert_time] [alert_mention] [extra_informations] [timezone]` — change the next scheduled timer for a boss
- `/boss skip <name>` — skip the next occurrence of a recurring static event
- `/boss delete <boss_name>` — delete timers by name, after a confirmation prompt

Boss/event names have autocomplete on `/boss edit`, `/boss skip`, and `/boss delete`, so there is no need to type long names by hand. `/boss skip` suggests recurring static events only.

### Command permissions
- `/boss list` can be used by everyone.
- `/boss add static`, `/boss add onetime`, `/boss edit`, `/boss skip`, and `/boss delete` require one of the command-manager roles selected in the admin website.
- Any one selected role is enough. Manage command-manager roles in the admin website.
- Do not add the `@everyone` role; Discord uses the server ID as that role's ID, and it must not grant management access.
- If no command-manager roles are selected, add/edit/delete commands are blocked for everyone.

### Editing a timer

`/boss edit` changes the **soonest** scheduled timer whose name matches. Provide at least one field to change:

- `new_time`: a duration from now (`1h30m`, `45m`, `90` = 90 minutes), a clock time (`20:00`, rolls to tomorrow if it already passed today), or an absolute `YYYY-MM-DD HH:MM`
- `alert_time`: new alert lead time between 60 and 3600 seconds (`5m`, `15m`, `600`)
- `alert_mention`: new mention such as `@role`, `@everyone`, or `LW`
- `extra_informations`: replacement text shown under the event message
- `timezone`: optional IANA timezone `new_time` is given in. Defaults to `TIMEZONE` from `.env`

If the timer is moved back outside its alert window, the alert is re-armed and will fire again. Editing an occurrence of a static event only affects that occurrence; the next one follows the saved schedule again.

### Skipping a static occurrence

`/boss skip <name>` removes the soonest scheduled occurrence of a recurring static event and immediately schedules its following occurrence. The recurring event definition and image are kept, and the skip survives a bot restart. One-time events cannot be skipped with this command.

### Deleting a timer

`/boss delete` does not delete anything immediately. It first shows what would be removed — how many timers and how many saved static/one-time events, with the spawn time of each timer — and waits for you to press **Delete** or **Cancel**. The prompt expires after 60 seconds without deleting anything.

Deleting a static or one-time event removes its saved definition, so it stops recurring. Reusable images in `data/static_images/` are retained.

### Shared image library
- Put reusable images in `data/static_images/`.
- Name files after the boss, for example: `bjorn.jpg`, `chaos_priest.jpg`.
- For one-time events, the bot reuses a matching image from `data/static_images/` before using an uploaded image.
- Image names are matched case-insensitively and support `.png`, `.jpg`, `.jpeg`, and `.webp`.

### Timezones

All absolute times (`/boss add static`, `/boss add onetime`, and `/boss edit` with a clock time or date) are interpreted in the timezone set by `TIMEZONE` in `.env`. Durations like `1h30m` are relative, so they are unaffected.

Someone in a different timezone can enter their **own** local time by passing the optional `timezone` option, which has autocomplete over all IANA zone names:

```
/boss add onetime name: Raid date: tomorrow time: 20:00 timezone: America/New_York
```

With `TIMEZONE=Europe/Berlin`, that schedules 20:00 New York time, which is 02:00 the following day in Berlin. Without the option it would have scheduled 20:00 Berlin time, i.e. 14:00 in New York.

The `timezone` option also controls what `today` and `tomorrow` mean, so a US user entering `today` at 19:00 their time gets their own date rather than the German one.

Every confirmation reply names the timezone used and includes a Discord timestamp, which each member sees rendered in their own local time:

```
✅ One-time event 'Raid' added for 2026-08-29 at 20:00 (America/New_York) with alert timing 300s and mention @here.
Starts <t:1788048000:F> which is <t:1788048000:R>.
```

For recurring static events the chosen timezone is stored with the event, so every future occurrence follows that zone's clock, including its daylight saving changes.

### Static event format
- `name`: a human-friendly event name, e.g. `Dragon Spawn`
- `schedule`: recurring days, for example:
  - `daily`
  - `weekdays`
  - `weekends`
  - `monthly`
  - `first of month`
  - `every 15th`
  - `15th of month`
  - `Tuesday and Thursday`
  - `Sunday`
- `time`: 24-hour time in `HH:MM` format, e.g. `19:30`
- `image`: optional uploaded image; if omitted, clipboard image is used
- `alert_time`: optional alert timing between 60 and 3600 seconds (examples: `5m`, `15m`, `60`)
- `alert_mention`: optional text mention for alerts like `@role`, `@everyone`, or `LW`
- `extra_informations`: optional text shown under the event message
- `timezone`: optional IANA timezone the `time` is given in, e.g. `America/New_York`. Defaults to `TIMEZONE` from `.env`

### One-time event format
- `name`: a human-friendly event name, e.g. `Castle Push`
- `date`: one of these formats:
  - `today`
  - `tomorrow`
  - `YYYY-MM-DD` for example `2026-07-12`
  - `DD.MM.YYYY` for example `12.07.2026`
  - `DD/MM/YYYY` for example `12/07/2026`
- `time`: 24-hour time in `HH:MM` format, e.g. `19:30`
- `image`: optional uploaded image; if omitted, clipboard image is used
- `alert_time`: optional alert timing between 60 and 3600 seconds (examples: `5m`, `15m`, `60`)
- `alert_mention`: optional text mention for alerts like `@role`, `@everyone`, or `LW`
- `extra_informations`: optional text shown under the event message
- `timezone`: optional IANA timezone the `date` and `time` are given in, e.g. `America/New_York`. Defaults to `TIMEZONE` from `.env`
- The command rejects dates/times that are already in the past.

### Examples
- `/boss add static Dragon Saturday 20:00`
- `/boss add static Dragon Saturday 20:00` + `alert_mention: @everyone`
- `/boss add static Dragon Saturday 20:00` + `alert_mention: @LW`
- `/boss add static Dragon Saturday 20:00` + `alert_mention: LW`
- `/boss add static MonthlyRaid monthly 20:00`
- `/boss add static MonthlyRaid "first of month" 20:00`
- `/boss add static MonthlyRaid "every 15th" 20:00 timezone: Europe/Berlin`
- `/boss add static ArenaBoss "Tuesday and Thursday" 18:15`
- `/boss add static WeekendRaid "every 2 weeks on Saturday" 22:30` — starts on the next upcoming Saturday and repeats every 14 days
- `/boss add static WeekendRaid weekends 12:00` + image + `alert_time: 15m`
- `/boss add onetime CastlePush 2026-07-12 20:00`
- `/boss add onetime CastlePush today 20:00`
- `/boss add onetime CastlePush tomorrow 20:00`
- `/boss add onetime CastlePush 12.07.2026 20:00` + `alert_mention: @everyone`
- `/boss add onetime CastlePush 12/07/2026 20:00` + image + `alert_time: 10m`
- `/boss add onetime CastlePush tomorrow 20:00` + `timezone: America/New_York`
- `/boss edit Megir` + `new_time: 1h30m`
- `/boss edit Megir` + `new_time: 20:00` + `alert_time: 15m`
- `/boss edit Megir` + `new_time: 2026-07-12 20:00`
- `/boss edit Megir` + `alert_mention: @everyone`

## Testing

Run the unit tests:

```bash
python -m pytest
```

On Windows, use the virtual environment interpreter directly:

```powershell
.\venv\Scripts\python.exe -m pytest
```

## Notes
- Saved non-static timers in `data/timers.json` are restored on startup for compatibility with existing timer data. Static event occurrences are rebuilt from `data/events.json`. Existing `static_events.json` files are migrated automatically.
- Bot channel, command-manager roles, and Discord output language (`de`, `en`, or `ru`) are stored in `data/bot_settings.json`.
- Static event images are stored in `data/static_images/`.
- One-time event images are stored in `data/static_images/` and are deleted automatically after the event fires or if the event is deleted.
- Existing images in `data/boss_images/` are migrated into `data/static_images/` at startup.
- On startup, the bot removes leftover temporary PNG files from `data/`, except those still referenced by a restored timer.

## Project Structure

```
DiscordRavenTimer/
├── main.py
├── requirements.txt
├── pytest.ini
├── .env
├── cogs/
│   └── boss_timers.py
├── data/
│   ├── events.json
│   ├── timers.json
│   ├── static_images/
├── tests/
│   ├── conftest.py
│   ├── helpers.py
│   ├── test_boss_timers.py
│   ├── test_timer_management.py
│   └── images/            (git-ignored local screenshots)
```
