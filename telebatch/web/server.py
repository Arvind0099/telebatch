"""The dashboard: a small aiohttp server in the bot's own process."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from html import escape
from pathlib import Path

from aiohttp import web

from telebatch import __version__
from telebatch.core.errors import JobError
from telebatch.db.sqlite import NotReady
from telebatch.db.store import StoreError
from telebatch.utils import clock
from telebatch.web import api, apiv1, clear, share
from telebatch.web.security import COOKIE, HEADERS, TTL, Sessions, client_address, is_https, same

LOG = logging.getLogger("telebatch.web")

HERE = Path(__file__).parent
PAGES = ("queue", "library", "failed", "history", "logs", "system", "settings")
OPEN = ("/health", "/login", "/static/", "/s/")  # /s/: shared pages, for anyone with the link


class WebServer:
    def __init__(self, app):
        self.app = app
        self.sessions = Sessions(app.settings)
        self.closing = asyncio.Event()
        self.streams: set[object] = set()  # open live connections
        self._runner: web.AppRunner | None = None
        self.port = 0
        version = hashlib.sha256()
        for path in sorted((HERE / "static").rglob("*")):
            if path.is_file():
                version.update(path.read_bytes())
        self._version = version.hexdigest()[:10]  # changes with every edit: browsers never keep an old file
        self._shell = self._page("shell.html")
        self._login = self._page("login.html")

    def _page(self, name: str) -> str:
        return (HERE / name).read_text(encoding="utf-8").replace("{{v}}", self._version).replace("{{version}}", __version__)

    def build(self) -> web.Application:
        server = web.Application(middlewares=[self._guard], client_max_size=8 * 1024 * 1024)
        r = server.router
        r.add_get("/health", self.health)
        if self.app.settings.dashboard_enabled:
            r.add_get("/", self.home)
            r.add_get("/login", self.login_page)
            r.add_post("/login", self.login)
            r.add_post("/logout", self.logout)
            for page in PAGES:
                r.add_get(f"/{page}", self.shell)
            r.add_static("/static/", HERE / "static", append_version=False)
            apiv1.register(r)  # /api/v1/…: programs with a key (API_ENABLED is checked per request)
            api.register(r)
            clear.register(r)
            share.register(r, self.app.settings)
        return server

    async def start(self) -> None:
        settings = self.app.settings
        self._runner = web.AppRunner(self.build(), access_log=None, handle_signals=False)
        await self._runner.setup()
        site = web.TCPSite(self._runner, settings.host, settings.port, shutdown_timeout=2.0)
        await site.start()
        self.port = self._runner.addresses[0][1]
        if settings.dashboard_enabled:
            LOG.info("Dashboard on http://%s:%d", "localhost" if settings.host in ("0.0.0.0", "::") else settings.host, self.port)
        else:
            LOG.info("Dashboard is off (no ADMIN_PASSWORD); /health on port %d", self.port)

    async def stop(self) -> None:
        self.closing.set()  # ends the event streams
        if self._runner:
            await self._runner.cleanup()

    # ── every request ───────────────────────────────────────────────
    @web.middleware
    async def _guard(self, request: web.Request, handler):
        request["web"] = self
        try:
            response = await self._checked(request, handler)
        except web.HTTPException as e:
            if not request.path.startswith("/api/") or e.status < 400:
                e.headers.update(HEADERS)
                raise
            response = api.fail(e.reason, e.status)
        except (StoreError, JobError) as e:  # meant for the user
            response = api.fail(str(e), 400)
        except NotReady as e:  # the library is loading (or closing)
            response = api.fail(str(e), 503)
        except (asyncio.CancelledError, ConnectionResetError):
            raise
        except Exception:
            LOG.exception("%s %s failed", request.method, request.path)
            response = api.fail("Something went wrong. The details are in the log.", 500)
        if not response.prepared:
            if request.path.startswith("/s/"):  # a shared page brings its own, stricter policy
                for name, value in HEADERS.items():
                    response.headers.setdefault(name, value)
            else:
                response.headers.update(HEADERS)
            if request.path.startswith("/static/"):
                # With a version in the address: keep it. Without (modules
                # importing each other): ask every time, usually a 304.
                response.headers["Cache-Control"] = ("public, max-age=31536000, immutable" if "v" in request.query
                                                     else "no-cache")
            else:
                response.headers.setdefault("Cache-Control", "no-store")
        return response

    async def _checked(self, request: web.Request, handler):
        if apiv1.is_v1(request.path):  # programs: a key, never the cookie (web/apiv1.py)
            return await apiv1.guard(request, handler, self.app)
        if not request.path.startswith(OPEN):
            if not self.sessions.valid(request.cookies.get(COOKIE)):
                if request.path.startswith("/api/"):
                    return api.fail("Please sign in.", 401)
                raise web.HTTPFound("/login")
            if request.method not in ("GET", "HEAD") and request.headers.get("X-Requested-With") != "telebatch":
                # A form on another site can't set this header.
                return api.fail("Cross-site request refused.", 403)
            if request.path.startswith("/api/") and not self.app.ready:
                return api.fail("The bot is starting…", 503)
        return await handler(request)

    # ── pages ───────────────────────────────────────────────────────
    async def health(self, request: web.Request) -> web.Response:
        # Always 200: a damaged file must not make an orchestrator restart a
        # bot whose repair failed again and again.
        db = self.app.db
        database = "loading" if not db.opened.is_set() else "damaged" if db.damaged else "ok"
        return web.json_response({"status": "ok" if self.app.ready else "starting", "version": __version__,
                                  "database": database})

    async def home(self, request: web.Request):
        raise web.HTTPFound("/queue")

    async def shell(self, request: web.Request) -> web.Response:
        # The zone per request: the browser formats every time in it.
        page = self._shell.replace("{{tz}}", escape(clock.name())).replace("{{tzlabel}}", escape(clock.label()))
        page = page.replace("{{share}}", "on" if self.app.settings.share_links else "off").replace(
            "{{shareexpiry}}", escape(self.app.settings.share_expiry))
        return web.Response(text=page, content_type="text/html")

    async def login_page(self, request: web.Request) -> web.Response:
        if self.sessions.valid(request.cookies.get(COOKIE)):
            raise web.HTTPFound("/queue")
        return web.Response(text=self._login, content_type="text/html")

    async def login(self, request: web.Request):
        settings = self.app.settings
        address = client_address(request, settings.trust_proxy)
        if self.sessions.blocked(address):
            return web.json_response({"ok": False, "error": "Too many attempts. Wait five minutes."}, status=429)
        form = await request.post()
        user = same(str(form.get("user", "")), settings.admin_user)
        password = same(str(form.get("password", "")), settings.admin_password)
        if not (user and password):
            self.sessions.failed(address)
            LOG.warning("Failed sign-in from %s", address)
            await asyncio.sleep(0.4)
            return web.json_response({"ok": False, "error": "Wrong name or password."}, status=403)
        self.sessions.succeeded(address)
        response = web.json_response({"ok": True})
        response.set_cookie(COOKIE, self.sessions.create(), max_age=TTL, httponly=True, samesite="Lax",
                            secure=is_https(request, settings.trust_proxy))
        return response

    async def logout(self, request: web.Request) -> web.Response:
        response = web.json_response({"ok": True})
        response.del_cookie(COOKIE)
        return response
