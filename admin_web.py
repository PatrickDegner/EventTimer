import asyncio
import hmac
import inspect
import io
import secrets
import threading
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode

from flask import (
    Flask,
    abort,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.serving import make_server


DISCORD_AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
MAX_BACKUP_ARCHIVE_BYTES = 100 * 1024 * 1024


class DiscordOAuthError(Exception):
    pass


def create_admin_app(
    controller,
    client_id: str,
    redirect_uri: str,
    secret_key: str | None = None,
    admin_enabled: bool = True,
) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static", static_url_path="/assets")
    app.secret_key = secret_key or secrets.token_bytes(32)
    app.config.update(
        MAX_CONTENT_LENGTH=MAX_BACKUP_ARCHIVE_BYTES + 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=redirect_uri.startswith("https://"),
        PERMANENT_SESSION_LIFETIME=timedelta(hours=4),
        SESSION_REFRESH_EACH_REQUEST=False,
    )

    @app.before_request
    def limit_request_body():
        if not admin_enabled and request.endpoint not in {"public_timers", "public_timer_image"}:
            abort(404)
        limit = (
            MAX_BACKUP_ARCHIVE_BYTES + 1024 * 1024
            if request.endpoint == "restore_backup"
            else 11 * 1024 * 1024
        )
        if request.content_length is not None and request.content_length > limit:
            abort(413)

    @app.after_request
    def add_security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self'; "
            "script-src 'self'; object-src 'none'; base-uri 'self'; "
            "form-action 'self'; frame-ancestors 'none'"
        )
        response.headers["Cache-Control"] = "no-store"
        if request.endpoint in {"public_timers", "public_timer_image"}:
            response.headers["Access-Control-Allow-Origin"] = "*"
        return response

    def csrf_token() -> str:
        token = session.get("_csrf_token")
        if token is None:
            token = secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return token

    def csrf_is_valid() -> bool:
        expected = session.get("_csrf_token", "")
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        return bool(expected) and hmac.compare_digest(
            str(expected).encode("utf-8"), str(supplied).encode("utf-8")
        )

    def has_web_access() -> bool:
        user = session.get("discord_user")
        if not isinstance(user, dict) or not user.get("id"):
            return False
        return controller.dispatch(
            controller.cog.admin_user_has_access, str(user["id"])
        )

    def login_required(json_response: bool = False, guild_required: bool = True):
        def decorate(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                had_session = bool(session.get("discord_user"))
                try:
                    authorized = has_web_access()
                except DiscordOAuthError as exc:
                    return handle_oauth_error(exc, json_response)
                if not authorized:
                    session.clear()
                    if json_response:
                        status = 403 if had_session else 401
                        message = (
                            "Dein Discord-Konto hat keine Berechtigung für diese Website."
                            if had_session
                            else "Bitte melde dich mit Discord an."
                        )
                        return jsonify(error=message), status
                    return redirect(url_for("login", denied=1 if had_session else None))
                if guild_required:
                    guild_id = request.headers.get("X-Guild-ID") or request.args.get("guild_id", "")
                    g.guild_cog = controller.dispatch(
                        controller.cog.admin_guild_context, str(session["discord_user"]["id"]), guild_id
                    )
                    if g.guild_cog is None:
                        return jsonify(error="Kein Zugriff auf diesen Discord-Server."), 403
                return view(*args, **kwargs)

            return wrapped

        return decorate

    def is_primary_admin() -> bool:
        user = session.get("discord_user")
        owner_id = getattr(controller.cog, "admin_web_owner_id", None)
        return (
            isinstance(user, dict)
            and owner_id is not None
            and str(user.get("id")) == str(owner_id)
        )

    def primary_admin_required():
        def decorate(view):
            @wraps(view)
            def wrapped(*args, **kwargs):
                if not is_primary_admin():
                    return jsonify(
                        error="Nur der Hauptadmin darf Website-Zugriffe verwalten."
                    ), 403
                return view(*args, **kwargs)

            return wrapped

        return decorate

    def require_csrf():
        if not csrf_is_valid():
            return jsonify(error="Das Formular ist abgelaufen. Lade die Seite neu und versuche es erneut."), 400
        return None

    def render_login(error: str | None = None, status: int = 200):
        if error is None and request.args.get("denied"):
            error = "Dein Discord-Konto ist für diese Website nicht freigeschaltet."
        return render_template(
            "login.html",
            login_url=url_for("discord_login"),
            error=error,
        ), status

    def handle_oauth_error(error: DiscordOAuthError, json_response: bool = False):
        app.logger.warning("Discord OAuth operation failed: %s", error)
        if json_response:
            return jsonify(error="Die Discord-Berechtigung konnte gerade nicht geprüft werden."), 503
        return render_login(
            "Die Discord-Anmeldung ist momentan nicht verfügbar. Bitte versuche es erneut.",
            503,
        )

    @app.get("/login")
    def login():
        return render_login()

    @app.get("/login/discord")
    def discord_login():
        state = secrets.token_urlsafe(32)
        session["oauth_state"] = state
        query = urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "identify",
            "state": state,
        })
        return redirect(f"{DISCORD_AUTHORIZE_URL}?{query}")

    @app.get("/oauth/callback")
    def oauth_callback():
        expected_state = session.pop("oauth_state", None)
        returned_state = request.args.get("state", "")
        if (
            not expected_state
            or not returned_state
            or not hmac.compare_digest(expected_state, returned_state)
            or request.args.get("iss") != "https://discord.com"
        ):
            return render_login("Discord-Anmeldung fehlgeschlagen. Bitte starte sie erneut.", 400)

        if request.args.get("error"):
            return render_login("Discord-Anmeldung wurde abgebrochen.", 401)

        code = request.args.get("code", "")
        if not code:
            return render_login("Discord hat keinen Anmeldecode zurückgegeben.", 400)

        try:
            user = controller.dispatch(
                controller.cog.admin_authenticate_discord,
                code,
            )
        except DiscordOAuthError as exc:
            return handle_oauth_error(exc)
        if not user:
            return render_login(
                "Dein Discord-Konto ist für diese Website nicht freigeschaltet.",
                403,
            )

        session.clear()
        session["discord_user"] = {
            "id": str(user["id"]),
            "name": str(user["name"]),
        }
        session.permanent = True
        csrf_token()
        return redirect(url_for("index"))

    @app.post("/logout")
    @login_required(guild_required=False)
    def logout():
        invalid = require_csrf()
        if invalid:
            return invalid
        session.clear()
        return redirect(url_for("login"))

    @app.get("/")
    @login_required(guild_required=False)
    def index():
        user = session["discord_user"]
        guilds = controller.dispatch(controller.cog.admin_list_guilds, str(user["id"]))
        requested_guild = request.args.get("guild_id")
        if requested_guild is not None and not any(guild["id"] == requested_guild for guild in guilds):
            abort(403)
        if not guilds:
            return render_template("no_guild.html", csrf_token=csrf_token())
        selected_guild = requested_guild or guilds[0]["id"]
        return render_template(
            "admin.html",
            csrf_token=csrf_token(),
            user_name=user["name"],
            is_primary_admin=is_primary_admin(),
            guilds=guilds,
            selected_guild_id=selected_guild,
        )

    @app.get("/api/events")
    @login_required(json_response=True)
    def list_events():
        events = controller.dispatch(g.guild_cog.admin_list_events)
        for event in events:
            image = event.get("image")
            event["image_url"] = f"/images?{urlencode({'path': image, 'guild_id': g.guild_cog.admin_web_guild_id})}" if image else None
        return jsonify(events)

    def public_context(guild_id: int):
        context = controller.dispatch(controller.cog.public_guild_context, guild_id)
        if context is None:
            abort(404)
        return context

    @app.get("/api/v1/guilds/<int:guild_id>/timers")
    def public_timers(guild_id: int):
        context = public_context(guild_id)
        timers = controller.dispatch(context.public_list_timers)
        for timer in timers:
            has_image = timer.pop("has_image")
            timer["image_url"] = (
                url_for("public_timer_image", guild_id=guild_id, timestamp=timer["timestamp"])
                if has_image else None
            )
        return jsonify({"guild_id": str(guild_id), "timers": timers})

    @app.get("/api/v1/guilds/<int:guild_id>/timers/<int:timestamp>/image")
    def public_timer_image(guild_id: int, timestamp: int):
        context = public_context(guild_id)
        path = controller.dispatch(context.public_timer_image, timestamp)
        if path is None:
            abort(404)
        return send_file(path, conditional=True)

    @app.get("/api/images")
    @login_required(json_response=True)
    def list_images():
        return jsonify(controller.dispatch(g.guild_cog.admin_list_images))

    @app.delete("/api/images")
    @login_required(json_response=True)
    def delete_image():
        invalid = require_csrf()
        if invalid:
            return invalid
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            raise ValueError("Das Bild ist nicht verfügbar.")
        controller.dispatch(g.guild_cog.admin_delete_image, payload.get("path"))
        return jsonify(ok=True)

    @app.get("/api/roles")
    @login_required(json_response=True)
    def list_roles():
        return jsonify(controller.dispatch(g.guild_cog.admin_list_roles))

    @app.get("/api/timezones")
    @login_required(json_response=True)
    def list_timezones():
        return jsonify(controller.dispatch(g.guild_cog.admin_list_timezones))

    @app.get("/api/channels")
    @login_required(json_response=True)
    def list_channels():
        return jsonify(controller.dispatch(g.guild_cog.admin_list_text_channels))

    @app.get("/api/settings")
    @login_required(json_response=True)
    def get_bot_settings():
        return jsonify(controller.dispatch(g.guild_cog.admin_get_bot_settings))

    @app.route("/api/public-timers", methods=["GET", "PUT"])
    @login_required(json_response=True)
    def public_timer_settings():
        if request.method == "GET":
            return jsonify(controller.dispatch(g.guild_cog.admin_get_public_timer_settings))
        invalid = require_csrf()
        if invalid:
            return invalid
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
            return jsonify(error="public_timer_enabled must be a boolean."), 400
        return jsonify(controller.dispatch(
            g.guild_cog.admin_set_public_timer_enabled, payload["enabled"]
        ))

    @app.get("/api/access-users")
    @login_required(json_response=True)
    @primary_admin_required()
    def get_access_users():
        return jsonify({"users": controller.dispatch(
            g.guild_cog.admin_get_web_users,
        )})

    @app.put("/api/access-users")
    @login_required(json_response=True)
    @primary_admin_required()
    def update_access_users():
        invalid = require_csrf()
        if invalid:
            return invalid
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(
                error="Die Nutzerliste muss gültige Discord-Benutzer-IDs enthalten."
            ), 400
        users = controller.dispatch(
            g.guild_cog.admin_update_web_users,
            payload.get("users"),
        )
        return jsonify({"users": users})

    @app.post("/api/settings")
    @login_required(json_response=True)
    def save_bot_settings():
        invalid = require_csrf()
        if invalid:
            return invalid
        settings = request.get_json(silent=True)
        return jsonify(controller.dispatch(
            g.guild_cog.admin_update_bot_settings,
            settings,
        ))

    @app.post("/api/events")
    @login_required(json_response=True)
    def save_event():
        invalid = require_csrf()
        if invalid:
            return invalid

        upload = request.files.get("image_upload")
        upload_bytes = upload.read() if upload and upload.filename else None
        upload_name = upload.filename if upload_bytes else None
        event = controller.dispatch(
            g.guild_cog.admin_save_event,
            request.form.to_dict(),
            upload_bytes,
            upload_name,
        )
        return jsonify(event)

    @app.delete("/api/events/<event_id>")
    @login_required(json_response=True)
    def delete_event(event_id):
        invalid = require_csrf()
        if invalid:
            return invalid
        controller.dispatch(g.guild_cog.admin_delete_event, event_id)
        return jsonify(ok=True)

    @app.post("/api/events/<event_id>/skip")
    @login_required(json_response=True)
    def skip_event(event_id):
        invalid = require_csrf()
        if invalid:
            return invalid
        return jsonify(controller.dispatch(g.guild_cog.admin_skip_event, event_id))

    @app.get("/api/backup")
    @login_required(json_response=True)
    def download_backup():
        backup = controller.dispatch(g.guild_cog.admin_export_backup)
        return send_file(
            io.BytesIO(backup),
            mimetype="application/zip",
            as_attachment=True,
            download_name="raven-timer-backup.zip",
        )

    @app.post("/api/backup")
    @login_required(json_response=True)
    def restore_backup():
        invalid = require_csrf()
        if invalid:
            return invalid

        upload = request.files.get("backup")
        if upload is None or not upload.filename:
            raise ValueError("Wähle eine Backup-Datei aus.")
        backup = upload.stream.read(MAX_BACKUP_ARCHIVE_BYTES + 1)
        if len(backup) > MAX_BACKUP_ARCHIVE_BYTES:
            abort(413)

        result = controller.dispatch(g.guild_cog.admin_import_backup, backup)
        return jsonify(ok=True, **result)

    @app.get("/images")
    @app.get("/images/<path:image_path>")
    @login_required(json_response=True)
    def event_image(image_path: str | None = None):
        if image_path is None:
            image_path = request.args.get("path", "")
        path = controller.dispatch(g.guild_cog.admin_resolve_image, image_path)
        if path is None:
            abort(404)
        return send_file(path, conditional=True)

    @app.errorhandler(FutureTimeoutError)
    def bot_unavailable(_error):
        return jsonify(error="Der Bot hat nicht rechtzeitig geantwortet. Bitte versuche es erneut."), 503

    @app.errorhandler(DiscordOAuthError)
    def discord_api_unavailable(error):
        app.logger.warning("Discord API operation failed: %s", error)
        return jsonify(error="Discord-Serverinformationen konnten nicht geladen werden."), 503

    @app.errorhandler(413)
    def upload_too_large(_error):
        if request.endpoint == "restore_backup":
            return jsonify(error="Das Backup darf höchstens 100 MB groß sein."), 413
        return jsonify(error="Das Bild darf höchstens 10 MB groß sein."), 413

    @app.errorhandler(ValueError)
    def invalid_request(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(KeyError)
    def missing_event(error):
        return jsonify(error=str(error).strip("'")), 404

    return app


class AdminWebServer:
    def __init__(
        self, cog, client_id: str, redirect_uri: str, host: str, port: int,
        admin_enabled: bool = True,
    ):
        self.cog = cog
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.host = host
        self.port = port
        self.admin_enabled = admin_enabled
        self.loop: asyncio.AbstractEventLoop | None = None
        self.server = None
        self.thread: threading.Thread | None = None

    def dispatch(self, callback, *args):
        if self.loop is None or self.loop.is_closed():
            raise RuntimeError("The Discord bot event loop is not available.")

        async def invoke():
            result = callback(*args)
            if inspect.isawaitable(result):
                return await result
            return result

        future = asyncio.run_coroutine_threadsafe(invoke(), self.loop)
        return future.result(timeout=30)

    def start(self, loop: asyncio.AbstractEventLoop):
        if self.server is not None:
            return
        self.loop = loop
        app = create_admin_app(
            self, self.client_id, self.redirect_uri, admin_enabled=self.admin_enabled
        )
        self.server = make_server(self.host, self.port, app, threaded=True)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name="boss-admin-web",
            daemon=True,
        )
        self.thread.start()
        print(f"Boss admin website listening at http://{self.host}:{self.port}")

    def stop(self):
        if self.server is None:
            return
        self.server.shutdown()
        self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.server = None
        self.thread = None
        self.loop = None
