"""Every setting, read once from the environment (or a .env file); for the
live ones that is only the default.

Nothing else in the project reads os.environ. There are no default
credentials: a missing secret is an error at start-up, listed together with
every other problem so you fix them in one go.

Two kinds of setting:
* env-only: credentials, owner ids, chats, paths, MongoDB, the dashboard's
  address and password, and the security switches ALLOW_PRIVATE_URLS,
  TRUST_PROXY, API_ENABLED, API_CORS_ORIGINS and SHARE_LINKS (a stolen
  dashboard session must not weaken them), and JS_RUNTIMES (it can name a
  program for yt-dlp to start). Read once;
  they never change while running. Nothing used before the database opens
  can be live (DB_CHECK_ON_START: the check runs before it opens).
* live (`TUNABLES` below): limits, timeouts, slots... The environment gives
  their default; /control and the dashboard's Settings page change them
  while the bot runs (core/live.py). Code reads them through `app.settings`,
  which gives the live value, so a read must happen when it is used.
"""
from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from telebatch.core.live import Setting
from telebatch.postprocess.pdfmark import COLORS as MARK_COLORS
from telebatch.postprocess.pdfmark import MAX_TEXT as MARK_MAX_TEXT
from telebatch.postprocess.pdfmark import STYLES as MARK_STYLES
from telebatch.postprocess.pdfmark import check_text as check_mark_text
from telebatch.utils import clock, host, jsruntime

# How long a shared link works: the choices of the Share dialog.
SHARE_EXPIRY = {"1h": 3600, "24h": 86400, "7d": 7 * 86400}


class ConfigError(Exception):
    """One or more settings are missing or invalid."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("Configuration problems:\n" + "\n".join(f"  - {p}" for p in problems))


def load_env_file(path: Path) -> dict[str, str]:
    """A small .env reader: KEY=value, # comments, optional quotes."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        values[key.strip()] = value
    return values


class _Reader:
    """Typed access to the environment that collects problems."""

    def __init__(self, env: Mapping[str, str]):
        self.env = env
        self.problems: list[str] = []

    def text(self, key: str, default: str = "", required: bool = False) -> str:
        value = (self.env.get(key) or "").strip()
        if not value and required:
            self.problems.append(f"{key} is required")
        return value or default

    def number(self, key: str, default: int, low: int = 0, high: int = 10**9) -> int:
        raw = self.text(key)
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError:
            self.problems.append(f"{key} must be a whole number, got {raw!r}")
            return default
        if not low <= value <= high:
            self.problems.append(f"{key} must be between {low} and {high}, got {value}")
            return default
        return value

    def flag(self, key: str, default: bool) -> bool:
        raw = self.text(key).lower()
        if not raw:
            return default
        if raw in ("1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        self.problems.append(f"{key} must be true or false, got {raw!r}")
        return default

    def ids(self, key: str, required: bool = False) -> tuple[int, ...]:
        raw = self.text(key, required=required).replace(",", " ").split()
        out = []
        for part in raw:
            try:
                out.append(int(part))
            except ValueError:
                self.problems.append(f"{key}: {part!r} is not a numeric id")
        return tuple(dict.fromkeys(out))

    def chat(self, key: str, default: int = 0, required: bool = False) -> int:
        ids = self.ids(key, required=required)
        return ids[0] if ids else default

    def live(self, key: str):
        """A live setting's environment default, checked by its own rules
        (the same range /control allows), scaled to what the code uses."""
        spec = _TUNABLE[key]
        default = getattr(Settings, key)
        raw = self.text(spec.env)
        if not raw:
            return default
        try:
            # A choice may be written in any case (info, 7D).
            value = spec.parse(next((c for c in spec.choices if str(c).lower() == raw.lower()), raw)
                               if spec.kind == "choice" else raw)
        except ValueError as e:
            self.problems.append(f"{spec.env}: {str(e).removeprefix(spec.label + ': ').rstrip('.')} (got {raw!r})")
            return default
        return value * spec.scale if spec.kind == "int" else value


@dataclass(frozen=True)
class Settings:
    # Telegram
    api_id: int = 0
    api_hash: str = field(default="", repr=False)
    bot_token: str = field(default="", repr=False)
    owner_ids: tuple[int, ...] = ()
    sudo_ids: tuple[int, ...] = ()
    storage_chat: int = 0
    backup_chat: int = 0

    # Data
    data_dir: Path = Path("data")
    plugins_dir: Path = Path("plugins")
    mongo_uri: str = field(default="", repr=False)
    mongo_db: str = "telebatch"
    backup_hours: int = 24
    db_check: bool = True  # quick_check the library file at start, repair it if damaged

    # Pipeline
    heavy_slots: int = 2
    light_slots: int = 4
    upload_slots: int = 3
    ready_limit: int = 20
    attempts: int = 2
    job_timeout: int = 3 * 3600
    stall_timeout: int = 300
    max_crashes: int = 2
    max_file_mb: int = 0
    split_mb: int = 1900
    max_batch_items: int = 5000
    max_batch_file_mb: int = 4
    auto_resume: bool = True
    allow_private_urls: bool = False
    # HLS pieces the server no longer has: at most this share (in %) of a
    # track is left out; above it, or at 0, the file fails instead.
    missing_pieces_max_percent: int = 20

    # YouTube
    block_wait_minutes: int = 30     # links of a site that refuses the server wait this long; 0 = fail them
    youtube_fallback_clients: str = "tv_samsung,web_embedded"  # one more try with these; "" = none ("off")

    # Post-processing (postprocess/). All live; the watermark's six can also
    # be changed with /watermark or on the System page (postprocess/options.py).
    process_slots: int = 2
    pdf_mark_enabled: bool = False
    pdf_mark_text: str = ""
    pdf_mark_style: str = "diagonal"
    pdf_mark_color: str = "gray"
    pdf_mark_opacity: int = 20
    pdf_mark_size: int = 100

    # Dashboard
    host: str = "0.0.0.0"
    port: int = 8080
    admin_user: str = "admin"
    admin_password: str = field(default="", repr=False)
    secret_key: str = field(default="", repr=False)
    public_url: str = ""
    trust_proxy: bool = False
    # Shared links (/s/<token>). The switch is env-only (security: pages
    # anyone with the link can open); the expiry and the size are live.
    share_links: bool = True     # false hides every Share button and every /s/ link answers 404
    share_expiry: str = "7d"     # what the Share dialog offers first: 1h, 24h or 7d
    share_max_mb: int = 4        # one shared page (page + text, before compression)

    # Downloads
    fragment_connections: int = 8  # yt-dlp --concurrent-fragments

    # Batch API for other programs (/api/v1, keys made on the dashboard).
    # The switch and the origins are env-only (security); the limits are live.
    api_enabled: bool = True
    api_rate_per_minute: int = 60
    api_max_open_files: int = 20_000
    api_cors_origins: tuple[str, ...] = ()

    log_level: str = "INFO"
    timezone: str = "UTC"  # for what people read; stored times are always UTC
    dyno: str = ""         # set by Heroku (web.1): turns on the restart countdown
    js_runtimes: str = "auto"  # JavaScript for yt-dlp (YouTube): auto | none | node,deno,…
    runs_on: str = ""  # detected, not set: termux, windows, heroku, render, container, … (utils/host.py)
    demo: bool = False
    # Live settings whose environment variable was set (for the start log)
    explicit: frozenset[str] = field(default=frozenset(), repr=False)

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "telebatch.db"

    @property
    def dashboard_enabled(self) -> bool:
        return bool(self.admin_password)

    def secrets(self) -> list[str]:
        """Values that must never appear in a log line."""
        return [s for s in (self.api_hash, self.bot_token, self.mongo_uri,
                            self.admin_password, self.secret_key) if len(s) >= 6]

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None, *, demo: bool = False,
                 env_file: str | Path = ".env") -> Settings:
        """Real environment variables win over the .env file. `demo` needs no
        Telegram account: files are "uploaded" to a local folder."""
        merged = load_env_file(Path(env_file)) if env is None else {}
        merged.update(os.environ if env is None else env)
        r = _Reader(merged)
        d = cls()  # defaults

        need = not demo
        settings = cls(
            api_id=r.chat("API_ID", required=need),
            api_hash=r.text("API_HASH", required=need),
            bot_token=r.text("BOT_TOKEN", required=need),
            owner_ids=r.ids("OWNER_ID", required=need),
            sudo_ids=r.ids("SUDO_IDS"),
            storage_chat=r.chat("STORAGE_CHAT", required=need),
            backup_chat=r.chat("BACKUP_CHAT"),
            data_dir=Path(r.text("DATA_DIR", "demo-data" if demo else str(d.data_dir))),
            plugins_dir=Path(r.text("PLUGINS_DIR", str(d.plugins_dir))),
            mongo_uri=r.text("MONGO_URI"),
            mongo_db=r.text("MONGO_DB", d.mongo_db),
            backup_hours=r.live("backup_hours"),
            db_check=r.flag("DB_CHECK_ON_START", d.db_check),
            heavy_slots=r.live("heavy_slots"),
            light_slots=r.live("light_slots"),
            upload_slots=r.live("upload_slots"),
            ready_limit=r.live("ready_limit"),
            fragment_connections=r.live("fragment_connections"),
            attempts=r.live("attempts"),
            job_timeout=r.live("job_timeout"),
            stall_timeout=r.live("stall_timeout"),
            max_crashes=r.live("max_crashes"),
            max_file_mb=r.live("max_file_mb"),
            split_mb=r.live("split_mb"),
            max_batch_items=r.live("max_batch_items"),
            max_batch_file_mb=r.live("max_batch_file_mb"),
            auto_resume=r.live("auto_resume"),
            allow_private_urls=r.flag("ALLOW_PRIVATE_URLS", demo),
            missing_pieces_max_percent=r.live("missing_pieces_max_percent"),
            block_wait_minutes=r.live("block_wait_minutes"),
            youtube_fallback_clients=r.live("youtube_fallback_clients"),
            process_slots=r.live("process_slots"),
            pdf_mark_enabled=r.live("pdf_mark_enabled"),
            pdf_mark_text=r.live("pdf_mark_text"),
            pdf_mark_style=r.live("pdf_mark_style"),
            pdf_mark_color=r.live("pdf_mark_color"),
            pdf_mark_opacity=r.live("pdf_mark_opacity"),
            pdf_mark_size=r.live("pdf_mark_size"),
            host=r.text("HOST", "127.0.0.1" if demo else d.host),
            port=r.number("PORT", d.port, 0, 65535),
            admin_user=r.text("ADMIN_USER", d.admin_user),
            admin_password=r.text("ADMIN_PASSWORD", "demo" if demo else ""),
            secret_key=r.text("SECRET_KEY"),
            public_url=r.text("PUBLIC_URL").rstrip("/"),
            trust_proxy=r.flag("TRUST_PROXY", d.trust_proxy),
            api_enabled=r.flag("API_ENABLED", d.api_enabled),
            api_rate_per_minute=r.live("api_rate_per_minute"),
            api_max_open_files=r.live("api_max_open_files"),
            api_cors_origins=_origins(r),
            share_links=r.flag("SHARE_LINKS", d.share_links),
            share_expiry=r.live("share_expiry"),
            share_max_mb=r.live("share_max_mb"),
            log_level=r.live("log_level"),
            timezone=_zone(r),
            dyno=r.text("DYNO"),
            js_runtimes=_js_runtimes(r),
            runs_on=host.detect(merged),
            demo=demo,
            explicit=frozenset(t.env for t in TUNABLES if t.env and r.text(t.env)),
        )
        if settings.admin_password and not demo and len(settings.admin_password) < 8:
            r.problems.append("ADMIN_PASSWORD must be at least 8 characters")
        if r.problems:
            raise ConfigError(r.problems)
        return settings


def fallback_clients(raw: str) -> str:
    """YOUTUBE_FALLBACK_CLIENTS: yt-dlp player client names, comma-separated,
    de-duplicated; "" for "off" (or "none", or nothing). Names change with
    YouTube, so they are a setting and only their shape is checked: nothing
    else can reach yt-dlp's command line through it."""
    text = raw.strip()
    if text.lower() in ("", "off", "none", "no", "false", "0"):
        return ""
    names = [part.strip() for part in text.split(",") if part.strip()]
    if not names or not all(re.fullmatch(r"[A-Za-z0-9_-]{1,40}", n) for n in names):
        raise ValueError("client names like tv_samsung,web_embedded are needed (or off).")
    return ",".join(dict.fromkeys(names))


# ── live settings ───────────────────────────────────────────────────
# One line per tunable: the dashboard's Settings page, /control, the
# environment variable's range and the API all come from here. The key is
# the Settings field; `default` is filled from the environment at start.
# Add one: a field on Settings, a Setting(...) here, read it where it is
# used as app.settings.<key> (ctx.settings.<key> in a source).
TUNABLES: tuple[Setting, ...] = (
    # Speed
    Setting("heavy_slots", "Big downloads at once", "Speed", "int", None, lo=1, hi=32,
            short="Big downloads", env="HEAVY_SLOTS",
            help="Videos and other heavy sources running together. Each needs memory and bandwidth."),
    Setting("light_slots", "Small downloads at once", "Speed", "int", None, lo=1, hi=64,
            short="Small downloads", env="LIGHT_SLOTS", help="Documents and other quick files running together."),
    Setting("upload_slots", "Uploads at once", "Speed", "int", None, lo=1, hi=32,
            short="Uploads", env="UPLOAD_SLOTS", help="Files sent to the storage chat together."),
    Setting("ready_limit", "Finished files waiting", "Speed", "int", None, lo=1, hi=1000, step=5,
            short="Waiting files", env="READY_LIMIT",
            help="New downloads wait while this many finished files wait for an upload (disk space)."),
    Setting("fragment_connections", "Pieces per video at once", "Speed", "int", None, lo=1, hi=32,
            short="Pieces at once", env="FRAGMENT_CONNECTIONS",
            help="Parts of one streamed (HLS/DASH) video yt-dlp fetches together. Applies to the next download."),
    Setting("process_slots", "Files processed at once", "Speed", "int", None, lo=1, hi=16,
            short="Processing", env="PROCESS_SLOTS",
            help="Downloaded files changed before their upload (the PDF watermark) together, for videos and for "
                 "documents each. Every open PDF takes memory; they count toward the finished files waiting."),
    # Reliability
    Setting("attempts", "Tries per file", "Reliability", "int", None, lo=1, hi=10,
            short="Tries", env="ATTEMPTS", help="Runs of a download before it counts as failed (passing errors only)."),
    Setting("job_timeout", "Time limit per file", "Reliability", "int", None, lo=1, hi=24 * 60, step=15,
            unit="min", scale=60, short="Time limit", env="JOB_TIMEOUT_MINUTES",
            help="One run of one download may take this long. Applies to the next run."),
    Setting("stall_timeout", "Stuck for", "Reliability", "int", None, lo=10, hi=3600, step=30,
            unit="s", short="Stuck for", env="STALL_TIMEOUT_SECONDS",
            help="A download that shows no progress this long is stopped."),
    Setting("max_crashes", "Crashes a file may cause", "Reliability", "int", None, lo=0, hi=10,
            short="Crashes", env="MAX_CRASHES",
            help="A file that was running when the bot died this many times more is failed, not resumed."),
    Setting("auto_resume", "Resume after a restart", "Reliability", "bool", None,
            short="Auto resume", env="AUTO_RESUME", help="Continue a stopped queue when the bot starts again."),
    Setting("missing_pieces_max_percent", "Missing pieces left out", "Reliability", "int", None, lo=0, hi=100,
            step=5, unit="%", zero="never", short="Missing pieces", env="MISSING_PIECES_MAX_PERCENT",
            help="An HLS video whose server lost pieces (404/410) is uploaded without them while no track "
                 "lost more than this share; above it the file fails. 0 never leaves pieces out."),
    # Limits
    Setting("max_file_mb", "Largest download", "Limits", "int", None, lo=0, hi=1_000_000, step=100,
            unit="MB", zero="no limit", short="Largest file", env="MAX_FILE_MB",
            help="Downloads bigger than this fail early. 0 means no limit."),
    Setting("split_mb", "Split uploads above", "Limits", "int", None, lo=1, hi=3900, step=100,
            unit="MB", short="Split above", env="SPLIT_MB",
            help="Bigger files are uploaded in parts. Telegram's limit is 2000 MB (4000 MB with Premium)."),
    Setting("max_batch_items", "Links per batch", "Limits", "int", None, lo=1, hi=100_000, step=500,
            short="Links per batch", env="MAX_BATCH_ITEMS",
            help="Links read from one batch file, all its batches together; the rest is left out."),
    Setting("max_batch_file_mb", "Batch file size", "Limits", "int", None, lo=1, hi=50, unit="MB",
            short="Batch file", env="MAX_BATCH_FILE_MB",
            help="Bigger .txt/.json/.csv lists, and bigger texts of a New batch on the dashboard, are refused."),
    # Maintenance
    Setting("backup_hours", "Backup every", "Maintenance", "int", None, lo=0, hi=24 * 30, step=6,
            unit="h", zero="off", short="Backup every", env="BACKUP_HOURS",
            help="The database is sent to the backup chat this often. 0 turns it off."),
    Setting("log_level", "Log detail", "Maintenance", "choice", None,
            choices=("DEBUG", "INFO", "WARNING", "ERROR"), short="Log detail", env="LOG_LEVEL",
            help="DEBUG shows every step, ERROR only failures. Applies at once."),
    Setting("timezone", "Time zone", "Maintenance", "text", None, hi=64, short="Time zone", env="TIMEZONE",
            check=lambda name: clock.resolve(name)[0],
            help="For times in logs, messages and the dashboard: a name like Asia/Kolkata or Europe/Berlin."),
    # YouTube (docs/YOUTUBE.md)
    Setting("block_wait_minutes", "Wait when YouTube refuses the server", "YouTube", "int", None, lo=0, hi=240,
            step=10, unit="min", zero="fail at once", short="Refused: wait", env="BLOCK_WAIT_MINUTES",
            help="YouTube links wait this long when YouTube blocks the server's IP; the rest goes on. 0 fails "
                 "them at once. A wait that has begun keeps its end."),
    Setting("youtube_fallback_clients", "Second try with player clients", "YouTube", "text", None, hi=200,
            short="Fallback clients", env="YOUTUBE_FALLBACK_CLIENTS", check=fallback_clients,
            help="yt-dlp player clients for one more try at once after such a refusal, comma-separated "
                 "(tv_samsung,web_embedded). off: no second try. Applies to the next download."),
    # PDF watermark (postprocess/, docs/CONFIGURATION.md). /watermark and the
    # System page's card change the same values, with a preview.
    Setting("pdf_mark_enabled", "PDF watermark", "PDF watermark", "bool", None,
            short="Watermark", env="PDF_MARK_ENABLED",
            help="Write a line of text on every page of downloaded PDFs (needs pikepdf). Files already in the "
                 "library are not changed."),
    Setting("pdf_mark_text", "Watermark text", "PDF watermark", "text", None, hi=MARK_MAX_TEXT, zero="none",
            short="Text", env="PDF_MARK_TEXT", check=check_mark_text,
            help="One line: Latin letters, digits and common symbols. Empty: nothing is written."),
    Setting("pdf_mark_style", "Watermark style", "PDF watermark", "choice", None, choices=MARK_STYLES,
            short="Style", env="PDF_MARK_STYLE", help="Where the text goes on the page."),
    Setting("pdf_mark_color", "Watermark colour", "PDF watermark", "choice", None, choices=tuple(MARK_COLORS),
            short="Colour", env="PDF_MARK_COLOR"),
    Setting("pdf_mark_opacity", "Watermark strength", "PDF watermark", "int", None, lo=3, hi=100, step=5,
            unit="%", short="Strength", env="PDF_MARK_OPACITY",
            help="How much of the page shows through: low is faint."),
    Setting("pdf_mark_size", "Watermark size", "PDF watermark", "int", None, lo=25, hi=200, step=25,
            unit="%", short="Size", env="PDF_MARK_SIZE", help="Bigger or smaller than the style's own size."),
    # Sharing (pages as links at /s/<token>). SHARE_LINKS stays env-only.
    Setting("share_expiry", "Shared links last", "Sharing", "choice", None, choices=tuple(SHARE_EXPIRY),
            short="Links last", env="SHARE_EXPIRY",
            help="What the Share dialog offers first (the log always offers 24h). Links already made "
                 "keep their end."),
    Setting("share_max_mb", "Largest shared page", "Sharing", "int", None, lo=1, hi=6, unit="MB",
            short="Shared page", env="SHARE_MAX_MB",
            help="A page and its text together, before compression. Bigger ones are refused: narrow "
                 "the page down with its search or filters first."),
    # API (batches from programs, /api/v1). API_ENABLED and API_CORS_ORIGINS stay env-only.
    Setting("api_rate_per_minute", "API requests per minute", "API", "int", None, lo=1, hi=6000, step=10,
            short="API rate", env="API_RATE_PER_MINUTE",
            help="Requests one API key may make in a minute. Applies to the next request."),
    Setting("api_max_open_files", "API files waiting per person", "API", "int", None, lo=0, hi=1_000_000,
            step=1000, unit="files", zero="no limit", short="API waiting", env="API_MAX_OPEN_FILES",
            help="A new API batch is refused (429) while this many files wait for the person its key "
                 "acts for: every waiting file takes memory. 0 means no limit."),
)
_TUNABLE = {t.key: t for t in TUNABLES}
# The ones that size the scheduler: a change wakes its dispatcher.
SLOT_KEYS = ("heavy_slots", "light_slots", "upload_slots", "ready_limit", "process_slots")
# Pyrogram fixes its parallel transfers when the client starts: the most
# uploads /control may allow, so raising upload_slots needs no restart.
UPLOAD_SLOTS_MAX: int = _TUNABLE["upload_slots"].hi


def live_specs(env: Settings) -> list[Setting]:
    """The live settings with the environment's values as defaults (in the
    unit they are shown in: job_timeout in minutes)."""
    return [replace(t, default=getattr(env, t.key) // t.scale if t.kind == "int" else getattr(env, t.key))
            for t in TUNABLES]


def _origins(r: _Reader) -> tuple[str, ...]:
    """API_CORS_ORIGINS: exact web origins (https://app.example.com[:port])
    whose pages may call /api/v1. Never "*": a key in a page any site can
    script would be a key for everybody."""
    out = []
    for raw in r.text("API_CORS_ORIGINS").replace(",", " ").split():
        origin = raw.lower().rstrip("/")
        if origin == "*" or "*" in origin:
            r.problems.append("API_CORS_ORIGINS: '*' is not allowed; list the exact origins")
            continue
        match = re.fullmatch(r"(https?)://([a-z0-9.-]+|\[[0-9a-f:.]+\])(:\d{1,5})?", origin)
        if not match:
            r.problems.append(f"API_CORS_ORIGINS: {raw!r} is not an origin like https://app.example.com")
            continue
        out.append(origin)
    return tuple(dict.fromkeys(out))


def _js_runtimes(r: _Reader) -> str:
    value = r.text("JS_RUNTIMES", "auto")
    try:
        jsruntime.parse(value)
    except ValueError as e:
        r.problems.append(f"JS_RUNTIMES: {e}")
        return "auto"
    return value


def _zone(r: _Reader) -> str:
    """TIMEZONE, else TZ if it is a tz database name, else UTC. TZ is often
    meant for the C library (":/etc/localtime"): then it is ignored quietly."""
    wanted = r.text("TIMEZONE")
    try:
        return clock.resolve(wanted or r.text("TZ").lstrip(":"))[0]
    except ValueError as e:
        if wanted:
            r.problems.append(f"TIMEZONE: {e}")
        return "UTC"
