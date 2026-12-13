"""Every setting, read once from the environment (or a .env file).

Nothing else in the project reads os.environ. There are no default
credentials: a missing secret is an error at start-up, listed together with
every other problem so you fix them in one go.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from telebatch.utils import clock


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

    # Dashboard
    host: str = "0.0.0.0"
    port: int = 8080
    admin_user: str = "admin"
    admin_password: str = field(default="", repr=False)
    secret_key: str = field(default="", repr=False)
    public_url: str = ""
    trust_proxy: bool = False

    log_level: str = "INFO"
    timezone: str = "UTC"  # for what people read; stored times are always UTC
    demo: bool = False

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
            backup_hours=r.number("BACKUP_HOURS", d.backup_hours, 0, 24 * 30),
            db_check=r.flag("DB_CHECK_ON_START", d.db_check),
            heavy_slots=r.number("HEAVY_SLOTS", d.heavy_slots, 1, 32),
            light_slots=r.number("LIGHT_SLOTS", d.light_slots, 1, 64),
            upload_slots=r.number("UPLOAD_SLOTS", d.upload_slots, 1, 32),
            ready_limit=r.number("READY_LIMIT", d.ready_limit, 1, 1000),
            attempts=r.number("ATTEMPTS", d.attempts, 1, 10),
            job_timeout=r.number("JOB_TIMEOUT_MINUTES", d.job_timeout // 60, 1, 24 * 60) * 60,
            stall_timeout=r.number("STALL_TIMEOUT_SECONDS", d.stall_timeout, 10, 3600),
            max_crashes=r.number("MAX_CRASHES", d.max_crashes, 0, 10),
            max_file_mb=r.number("MAX_FILE_MB", d.max_file_mb),
            split_mb=r.number("SPLIT_MB", d.split_mb, 1, 3900),
            max_batch_items=r.number("MAX_BATCH_ITEMS", d.max_batch_items, 1, 100_000),
            max_batch_file_mb=r.number("MAX_BATCH_FILE_MB", d.max_batch_file_mb, 1, 50),
            auto_resume=r.flag("AUTO_RESUME", d.auto_resume),
            allow_private_urls=r.flag("ALLOW_PRIVATE_URLS", demo),
            host=r.text("HOST", "127.0.0.1" if demo else d.host),
            port=r.number("PORT", d.port, 0, 65535),
            admin_user=r.text("ADMIN_USER", d.admin_user),
            admin_password=r.text("ADMIN_PASSWORD", "demo" if demo else ""),
            secret_key=r.text("SECRET_KEY"),
            public_url=r.text("PUBLIC_URL").rstrip("/"),
            trust_proxy=r.flag("TRUST_PROXY", d.trust_proxy),
            log_level=r.text("LOG_LEVEL", d.log_level).upper(),
            timezone=_zone(r),
            demo=demo,
        )
        if settings.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            r.problems.append(f"LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR, got {settings.log_level!r}")
        if settings.admin_password and not demo and len(settings.admin_password) < 8:
            r.problems.append("ADMIN_PASSWORD must be at least 8 characters")
        if r.problems:
            raise ConfigError(r.problems)
        return settings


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
