<p align="center">
  <img src="static/Timerchen.png" alt="Timerchen, the EventTimer mascot" width="180">
</p>

<h1 align="center">EventTimer</h1>

<p align="center">
  A Discord bot for scheduling recurring and one-time events, with a web dashboard for configuration.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10 or newer">
  <img src="https://img.shields.io/badge/discord.py-2.x-5865F2?logo=discord&logoColor=white" alt="discord.py 2">
  <img src="https://img.shields.io/badge/tests-pytest-0A9EDC?logo=pytest&logoColor=white" alt="pytest">
</p>

EventTimer helps Discord communities keep track of boss timers, game events, and other scheduled activities. Create events with slash commands or manage them from the browser. The bot posts reminders in your chosen Discord channel and keeps its schedules on disk.

## Features

- Recurring events by weekday, daily, monthly, or every two weeks.
- One-time events with timezone-aware dates and times.
- Skip the next occurrence of a recurring event without deleting its schedule.
- Configurable alert lead time, mention, and event details.
- Flask-based admin dashboard for event, channel, and access configuration.
- Discord OAuth sign-in with an owner-managed allowlist of Discord user IDs.
- Discord usernames fetched automatically, with an editable label as a fallback.
- Event image uploads, clipboard paste, and a reusable image library.
- JSON-based local persistence; no database service required.
- English, German, and Russian interface text.

## Screenshots

<p align="center">
  <img src="docs/screenshots/admin-dashboard.png" alt="EventTimer dashboard showing recurring and one-time events with outlined actions" width="100%">
</p>

<p align="center">
  <img src="docs/screenshots/event-editor.png" alt="EventTimer event editor" width="49%">
  <img src="docs/screenshots/bot-settings.png" alt="EventTimer bot settings and website access management" width="49%">
</p>

<p align="center"><em>Screenshots use sample events and account data.</em></p>

## How it fits together

```mermaid
flowchart LR
    Browser[Admin browser] -->|HTTPS| Web[Flask admin website]
    Web <-->|Discord OAuth2| OAuth[Discord identity]
    Web -->|schedule and settings| Bot[EventTimer bot]
    Bot <-->|Gateway and API| Server[Discord server]
    Bot <--> Files[(Local JSON data and images)]
```

The admin website and bot run in the same Python process. The website uses Discord OAuth to identify a user; the configured ID allowlist decides who can manage the dashboard.

## Requirements

- Python 3.10 or newer.
- A Discord application and bot, invited to your server.
- A Discord server where you can configure channels and roles.

## Quick start

### Linux (including Debian)

```bash
git clone https://github.com/PatrickDegner/EventTimer.git
cd EventTimer
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` with your bot token and timezone, then start the bot:

```bash
python main.py
```

If you prefer not to activate the virtual environment, run `.venv/bin/python main.py`.

### Windows PowerShell

```powershell
git clone https://github.com/PatrickDegner/EventTimer.git
Set-Location EventTimer
py -3.10 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python main.py
```

The bot can run without the admin website. Configure the Discord bot first; the dashboard becomes available after its OAuth and owner settings are provided.

## Discord bot setup

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications).
2. Create a bot, copy its token, and put the token in `.env` as `BOT_TOKEN`. Keep this secret private.
3. Invite the bot to your server with the `bot` and `applications.commands` OAuth scopes. Grant the channel and role permissions it needs to post event messages and reminders.
4. Copy your Discord user ID (enable Developer Mode in Discord, then use **Copy User ID**).
5. Set `TIMEZONE` to your server's default IANA timezone, for example `Europe/Berlin`.
6. Start the bot. Use the dashboard setup below to select the event channel and, if desired, restrict slash-command management to specific roles.

## Admin website and access

The website is disabled until Discord OAuth and the owner are configured. Add these values to `.env`:

| Variable | Purpose |
| --- | --- |
| `DISCORD_OAUTH_CLIENT_ID` | Application's client ID from the Developer Portal. |
| `DISCORD_OAUTH_CLIENT_SECRET` | Application's OAuth2 client secret. Keep it private. |
| `DISCORD_OAUTH_REDIRECT_URI` | Exact public callback URL, ending in `/oauth/callback`. |
| `ADMIN_WEB_OWNER_ID` | Discord user ID of the primary administrator for all servers. |
| `ADMIN_WEB_HOST` | Bind address; defaults to `127.0.0.1`. |
| `ADMIN_WEB_PORT` | Listen port; defaults to `8080`. |

In the Developer Portal, add the exact same `DISCORD_OAUTH_REDIRECT_URI` under **OAuth2 → Redirects**. For example:

```text
https://your-public-host.example/oauth/callback
```

The bot discovers the servers it has joined. The primary administrator can select any of them in the dashboard and add or remove Discord user IDs for that server. Other users see only servers where they have been explicitly granted access. Names are looked up through Discord when possible; a custom label can be entered or edited to make an ID recognizable.

Website access is based on per-server allowlisted Discord user IDs, not Discord server roles or membership. The primary administrator alone can manage these allowlists; other allowed users can manage the rest of their permitted dashboards. Slash-command manager roles are configured separately and do not grant website access.

If Discord returns a channel type the installed discord.py version does not recognize, the dashboard uses the bot's cached text channels instead. The cache may briefly lag behind server changes; the bot logs when this fallback is used.

### Exposing the website

Keep the web port bound to localhost and expose it through an HTTPS reverse proxy or tunnel. For a temporary Cloudflare Quick Tunnel:

```bash
cloudflared tunnel --url http://127.0.0.1:8080
```

Use the generated HTTPS URL as the base of `DISCORD_OAUTH_REDIRECT_URI`, followed by `/oauth/callback`, and register that exact callback in the Discord Developer Portal. Quick Tunnel URLs are temporary and can change when restarted; update both locations when they do. Quick Tunnels are intended for testing and do not have an uptime guarantee.

Cloudflare Access can be added as an extra sign-in layer, but is not required for EventTimer's Discord OAuth and user-ID allowlist. Do not expose the Flask port directly to the public internet.

## Using the bot

The bot provides the `/boss` slash-command group:

| Command | Description |
| --- | --- |
| `/boss add static` | Add a recurring event. |
| `/boss add onetime` | Add a one-time event. |
| `/boss list` | Show upcoming timers. |
| `/boss edit` | Change the next timer for an event. |
| `/boss skip` | Skip the next occurrence of a recurring event. |
| `/boss delete` | Remove an event and its timers (with confirmation). |

For event creation, provide an image attachment where prompted. The dashboard also supports uploading an image, pasting one from the clipboard, or selecting a saved image.

To delete a saved image, select it in the event editor and use the delete button next to the image dropdown. Images used by an event or timer cannot be deleted until they are no longer in use.

### Schedule and time examples

Recurring schedules accept values such as:

```text
daily
weekdays
weekends
Tuesday and Thursday
every 2 weeks on Saturday
monthly
15th
```

Times use 24-hour `HH:MM` format. One-time dates accept `YYYY-MM-DD`, `DD.MM.YYYY`, or `DD/MM/YYYY`, as well as `today` and `tomorrow`. Use the `timezone` option to specify an IANA timezone such as `America/New_York`; otherwise the configured server timezone is used.

Expired one-time events are removed automatically, including after a restart. Their temporary images are deleted only if no other event or timer uses them; reused library images are kept.

Alerts default to five minutes before an event. Configure an alert from 1 to 60 minutes, and choose a mention such as `@here`, `@everyone`, or a role.

## Configuration reference

| Variable | Default | Notes |
| --- | --- | --- |
| `BOT_TOKEN` | — | Required to connect the Discord bot. |
| `TIMEZONE` | System timezone | Default timezone for schedules; use an IANA name such as `Europe/Berlin`. |
| `STARTUP_RETRY_DELAY_SECONDS` | `2` | Delay between connection retries. |
| `MAX_STARTUP_RETRIES` | `10` | Set to `0` to retry indefinitely. |
| `DISCORD_OAUTH_CLIENT_ID` | — | Enables dashboard Discord OAuth. |
| `DISCORD_OAUTH_CLIENT_SECRET` | — | Enables dashboard Discord OAuth. |
| `DISCORD_OAUTH_REDIRECT_URI` | — | Must exactly match the Developer Portal callback URL. |
| `ADMIN_WEB_GUILD_ID` | — | Only needed to migrate data from an older single-server installation. |
| `ADMIN_WEB_OWNER_ID` | — | Primary dashboard administrator's Discord user ID. |
| `ADMIN_WEB_HOST` | `127.0.0.1` | Web server bind address. Keep local when using a proxy or tunnel. |
| `ADMIN_WEB_PORT` | `8080` | Web server port. |

See [`.env.example`](.env.example) for the environment file template. Never commit `.env`, bot tokens, or OAuth client secrets.

## Data and backups

Runtime data is stored separately under `data/guilds/<server-id>/`: each server has its own `bot_settings.json`, `events.json`, `timers.json`, and `static_images/`. Data is retained if the bot leaves a server. Back up the runtime data and images regularly, and stop the bot before manually editing its JSON files.

The dashboard's website-user allowlist is stored in each server's bot settings and is separate from event/timer backups. A dashboard backup belongs to the selected server; restored channel and role IDs must belong to that server. Keep a secure copy of your `.env` values as well; they contain credentials and are not included in application backups.

### Migrating an existing installation

1. Stop the bot and back up the entire `data/` directory and your `.env` file.
2. Before starting the updated bot, set `ADMIN_WEB_GUILD_ID` to the ID of the server that owns the existing single-server data. Do this before configuring that server in the new dashboard.
3. Start the bot. It copies the legacy data and referenced images to that server's folder, retaining the original files as a backup. Existing destination data is never overwritten, and the same legacy data cannot be migrated into another server; resolve any destination conflict before retrying.
4. Verify the events, images, channel, roles and website users in the dashboard. You can then remove `ADMIN_WEB_GUILD_ID`. The retained legacy files are no longer updated.

On a new installation `ADMIN_WEB_GUILD_ID` is unnecessary. If legacy files exist without that setting, the bot logs a warning and leaves them untouched.

## Development

Install the requirements as described above, then run the test suite:

```bash
python -m pytest -q
```

GitHub Actions runs this test suite for every branch push and for pull requests targeting `main`, across Python 3.10 through 3.14.

Useful project locations:

```text
main.py             Bot startup
admin_web.py        Flask website and Discord OAuth
cogs/               Discord bot features and event scheduling
templates/          Admin website templates
static/             Website assets and project mascot
tests/              Automated tests
data/               Runtime settings and timer data (created locally)
```
