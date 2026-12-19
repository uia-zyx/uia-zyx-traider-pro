"""Official BCS Trade API, read scope only. No order mutation methods."""
from __future__ import annotations

import math
import os
import re
import threading
import time
from decimal import Decimal, InvalidOperation

import httpx
from ..errors import ProviderUnavailableError
from ..timeutil import utc_now_iso

AUTH = "https://be.broker.ru/trade-api-keycloak/realms/tradeapi/protocol/openid-connect/token"
PORTFOLIO = "https://be.broker.ru/trade-api-bff-portfolio/api/v1/portfolio"
_lock = threading.RLock()
_token = ""
_refresh = ""
_original = ""
_expires = 0.
_snapshot = None
_read_at = 0.


def configured() -> bool:
    return bool(os.environ.get("BCS_REFRESH_TOKEN", "").strip())


def _decimal(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def normalize(data: dict) -> dict:
    """Only documented fields. No account IDs, raw payload or credentials leave this module."""
    if not isinstance(data, dict) or not isinstance(data.get("positions"), list):
        raise ProviderUnavailableError("БКС вернул неизвестный формат портфеля")
    positions = []
    for row in data["positions"]:
        if not isinstance(row, dict):
            raise ProviderUnavailableError("БКС вернул неизвестный формат позиции")
        ticker = row.get("ticker")
        qty, current, share = (_decimal(row.get(k)) for k in ("quantity", "currentValueRub", "portfolioShare"))
        if not isinstance(ticker, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,34}", ticker) or qty is None:
            continue
        if not qty or not math.isfinite(float(qty)):
            continue
        positions.append({"ticker": ticker, "quantity": float(qty), "ai_quantity": 0,
                          "book_value": str(current) if current is not None else None,
                          "weight": float(share / 100) if share is not None and math.isfinite(float(share/100)) else None,
                          "mixed": True, "term": str(row.get("term", ""))[:12]})
    # API portfolio positions may include settlement terms and cash-like assets.
    # Do not sum them into an invented account equity or buying power.
    return {"available": True, "cash": None, "buying_power": None, "book_equity": None,
            "positions": positions, "orders": [], "fills": [], "as_of": utc_now_iso(),
            "valuation": "broker_current", "account": "bcs"}


def _empty(reason: str) -> dict:
    return {"available": False, "cash": None, "buying_power": None, "book_equity": None,
            "positions": [], "orders": [], "fills": [], "reason": reason, "account": "bcs",
            "valuation": "broker_current"}


def snapshot(*, refresh=False) -> dict:
    """No network on UI polling. Refresh explicitly or before a research cycle."""
    global _token, _refresh, _original, _expires, _snapshot, _read_at
    secret = os.environ.get("BCS_REFRESH_TOKEN", "").strip()
    with _lock:
        if secret != _original:
            _original, _refresh, _token, _expires, _snapshot, _read_at = secret, secret, "", 0., None, 0.
        if not secret:
            return _empty("Задайте BCS_REFRESH_TOKEN на сервере")
        if not refresh:
            if _snapshot is None:
                return _empty("Обновите портфель БКС")
            if time.monotonic() - _read_at > 300:
                return _empty("Портфель БКС устарел — обновите данные")
            return _snapshot
        try:
            with httpx.Client(timeout=httpx.Timeout(12, connect=5), follow_redirects=False, trust_env=False) as client:
                if not _token or time.monotonic() >= _expires:
                    response = client.post(AUTH, data={"client_id": "trade-api-read", "grant_type": "refresh_token", "refresh_token": _refresh})
                    response.raise_for_status()
                    payload = response.json()
                    _token = payload["access_token"]
                    if not isinstance(_token, str) or not _token:
                        raise ValueError()
                    _refresh = payload.get("refresh_token") or _refresh
                    _expires = time.monotonic() + max(0, min(86400, float(payload["expires_in"])) - 60)
                response = client.get(PORTFOLIO, headers={"Authorization": "Bearer " + _token})
                response.raise_for_status()
                _snapshot = normalize(response.json())
                _read_at = time.monotonic()
                return _snapshot
        except (httpx.HTTPError, ValueError, TypeError, KeyError, ProviderUnavailableError):
            _token, _expires, _snapshot = "", 0., None
            raise ProviderUnavailableError("Не удалось получить портфель БКС. Проверьте токен чтения и доступность API.") from None
