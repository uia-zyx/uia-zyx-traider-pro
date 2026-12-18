"""Runtime configuration.

All mutable state lives under ``TRAIDER_DATA_DIR`` so the Docker volume can be
backed up as one unit. Secrets are server-side only; nothing here is ever
exposed through ``VITE_*`` variables.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

_DEFAULT_DATA_DIR = Path("var")


def _env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return Path(raw).expanduser()


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True, slots=True)
class Settings:
    """Immutable resolved settings. Build with :func:`get_settings`."""

    data_dir: Path
    cache_dir: Path
    oms_db: Path
    jobs_db: Path
    models_db: Path
    market_db: Path
    api_reload: bool
    heavy_job_slots: int
    trainer_cpu_limit: int
    trainer_ram_limit_mb: int
    moex_base_url: str
    moex_max_concurrency: int
    moex_request_timeout_s: float
    moex_max_retries: int
    author: str
    environment: str

    @property
    def web_dist(self) -> Path:
        """Where the built SPA lives.

        ``TRAIDER_WEB_DIST`` overrides the default so the release container can
        mount the locally built ``dist/`` instead of serving a copy baked into
        the image. Without the override nothing changes: the path stays inside
        the package, which is what a self-contained image expects.
        """
        override = os.environ.get("TRAIDER_WEB_DIST", "").strip()
        if override:
            return Path(override).expanduser().resolve()
        return Path(__file__).resolve().parent / "web" / "dist"

    @property
    def parquet_root(self) -> Path:
        return self.data_dir / "parquet"

    @property
    def raw_root(self) -> Path:
        return self.cache_dir / "raw"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.cache_dir,
            self.raw_root,
            self.parquet_root,
            self.data_dir / "runs",
            self.data_dir / "reports",
            self.data_dir / "logs",
        ):
            path.mkdir(parents=True, exist_ok=True)

    def as_public_dict(self) -> dict[str, object]:
        """Non-secret view used by ``/api/capabilities``."""
        return {
            "environment": self.environment,
            "data_dir": str(self.data_dir),
            "market": "MOEX",
            "broker": "BCS",
            "heavy_job_slots": self.heavy_job_slots,
            "trainer_cpu_limit": self.trainer_cpu_limit,
            "trainer_ram_limit_mb": self.trainer_ram_limit_mb,
            "live_trading": False,
        }


def build_settings() -> Settings:
    data_dir = _env_path("TRAIDER_DATA_DIR", _DEFAULT_DATA_DIR)
    cache_dir = _env_path("CACHE_DIR", data_dir / "cache")
    return Settings(
        data_dir=data_dir,
        cache_dir=cache_dir,
        oms_db=_env_path("OMS_DB", data_dir / "oms.sqlite3"),
        jobs_db=_env_path("JOBS_DB", data_dir / "jobs.sqlite3"),
        models_db=_env_path("MODELS_DB", data_dir / "models.sqlite3"),
        market_db=_env_path("MARKET_DB", data_dir / "market.sqlite3"),
        api_reload=_env_flag("API_RELOAD", False),
        heavy_job_slots=_env_int("HEAVY_JOB_SLOTS", 1),
        trainer_cpu_limit=_env_int("TRAINER_CPU_LIMIT", max(1, (os.cpu_count() or 2) - 1)),
        trainer_ram_limit_mb=_env_int("TRAINER_RAM_LIMIT_MB", 6144),
        moex_base_url=os.environ.get("MOEX_BASE_URL", "https://iss.moex.com").rstrip("/"),
        moex_max_concurrency=_env_int("MOEX_MAX_CONCURRENCY", 4),
        moex_request_timeout_s=float(os.environ.get("MOEX_TIMEOUT_S", "20")),
        moex_max_retries=_env_int("MOEX_MAX_RETRIES", 4),
        author=os.environ.get("TRAIDER_AUTHOR", "traider-pro"),
        environment=os.environ.get("TRAIDER_ENV", "local"),
    )


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = build_settings()
        _settings.ensure_dirs()
    return _settings


def reset_settings_cache() -> None:
    """Test hook: drop the memoised settings so env changes take effect."""
    global _settings
    _settings = None
