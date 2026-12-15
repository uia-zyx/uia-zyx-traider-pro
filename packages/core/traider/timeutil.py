"""Time helpers.

Every timestamp that crosses the API boundary is timezone-aware UTC in
ISO-8601 form with a ``Z`` suffix. Naive datetimes are treated as *UTC* in
conversion helpers and rejected by the DTO validators.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
MOEX_TZ = MSK


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_now_iso() -> str:
    return to_iso(utc_now())


def to_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def from_iso(value: str) -> datetime:
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include an explicit UTC offset")
    return parsed.astimezone(UTC)


def to_msk(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(MSK)


def session_date_to_utc(day: date, *, hour: int = 0, minute: int = 0) -> datetime:
    """MOEX session wall-clock (Europe/Moscow) -> aware UTC datetime."""
    return datetime.combine(day, time(hour, minute), tzinfo=MSK).astimezone(UTC)


def utc_to_session_date(value: datetime) -> date:
    return to_msk(value).date()


def ms_to_iso(epoch_ms: int) -> str:
    return to_iso(datetime.fromtimestamp(epoch_ms / 1000, tz=UTC))  # type: ignore[return-value]


def iso_to_ms(value: str) -> int:
    return int(from_iso(value).timestamp() * 1000)


def floor_to_minutes(value: datetime, minutes: int) -> datetime:
    if minutes <= 0:
        raise ValueError("minutes must be positive")
    aligned = (value.minute // minutes) * minutes
    return value.replace(minute=aligned, second=0, microsecond=0)


def add_minutes(value: datetime, minutes: int) -> datetime:
    return value + timedelta(minutes=minutes)


def humanize_age(iso_ts: str | None) -> str | None:
    """Freshness label used by ``FreshnessIndicator``."""
    if not iso_ts:
        return None
    delta = utc_now() - from_iso(iso_ts)
    seconds = int(delta.total_seconds())
    if seconds < 0:
        return "только что"
    if seconds < 60:
        return f"{seconds} с назад"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    return f"{seconds // 86400} дн назад"
