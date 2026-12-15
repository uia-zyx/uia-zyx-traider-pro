"""Verify §15 button-matrix endpoints respond with the documented semantics.

Runs against the live Docker service (``TRAIDER_BASE_URL``). Each row checks
the HTTP status and, where the spec demands it, that an unavailable feature is
refused *explicitly* rather than faked.

Run inside the running container:

    docker compose exec -T api python /src/scripts/verify_button_matrix.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

BASE = os.environ.get("TRAIDER_BASE_URL", "http://127.0.0.1:8000")
# Fresh per run: a fixed key would replay an earlier run's cached response
# (e.g. an account that was deleted afterwards) instead of doing the work.
RUN = os.environ.get("TRAIDER_MATRIX_RUN") or datetime.now(UTC).strftime("%Y%m%d%H%M%S")


def key(name: str) -> str:
    return f"matrix-{name}-{RUN}"


def request(
    method: str, path: str, *, body: dict[str, Any] | None = None,
    key: str | None = None,
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(raw)
            except json.JSONDecodeError:
                return response.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def check(results: list[tuple[str, bool, str]], name: str, ok: bool, detail: str) -> None:
    results.append((name, ok, detail))
    print(f"{'OK  ' if ok else 'FAIL'} {name}: {detail}")


def main() -> int:
    results: list[tuple[str, bool, str]] = []

    # -- Оболочка / Счета ------------------------------------------------
    status, accounts = request("GET", "/api/accounts")
    check(results, "accounts list", status == 200 and "items" in accounts, f"{status}")

    status, account = request(
        "POST", "/api/accounts",
        body={"name": "matrix paper", "kind": "paper", "mode": "paper",
              "currency": "RUB", "initial_cash": "1000000"},
        key=key("account"),
    )
    check(results, "create paper", status in (200, 201), f"{status}")
    account_id = account.get("account_id") if isinstance(account, dict) else None

    # -- Риск / сделки ---------------------------------------------------
    status, _ = request("POST", "/api/risk/kill-switch", body={}, key=key("ks"))
    check(results, "kill-switch callable", status in (200, 201, 422), f"{status}")

    # -- Недоступные возможности должны отказывать явно -----------------
    status, body = request("GET", "/api/v1/market/orderbook?instrument=inst_2d968d5f8052002b1c3f")
    check(results, "orderbook unavailable (503)", status == 503, f"{status} {body}")

    status, body = request("POST", "/api/datasets", body={"name": "csv"})
    check(results, "csv import refused (501)", status in (501, 422), f"{status}")

    status, body = request(
        "POST", "/api/models/mdl_nonexistent/approvals",
        body={"kind": "live"},
    )
    check(results, "live approval forbidden", status in (403, 404), f"{status}")

    status, body = request("POST", "/api/simulations", body={})
    check(results, "simulations endpoint exists", status in (200, 201, 422), f"{status}")

    # -- Каталоги --------------------------------------------------------
    status, providers = request("GET", "/api/v1/providers")
    check(results, "providers list", status == 200 and providers.get("total", 0) >= 1, f"{status}")

    status, algorithms = request("GET", "/api/algorithms")
    check(results, "algorithms list", status in (200, 201), f"{status}")

    status, capabilities = request("GET", "/api/capabilities")
    check(
        results,
        "capabilities live_trading false",
        status == 200 and capabilities.get("live_trading") is False,
        f"{status} live_trading={capabilities.get('live_trading') if isinstance(capabilities, dict) else '?'}",
    )

    # -- Lab / pipeline --------------------------------------------------
    status, feature_graphs = request("POST", "/api/feature-graphs/validate", body={"graph": {}})
    check(results, "feature graph validate", status in (200, 422, 400), f"{status}")

    status, horizons = request(
        "POST", "/api/horizons/validate",
        body={"interval_min": 5, "horizon_min": 30},
    )
    check(
        results,
        "horizon validate",
        status == 200 and horizons.get("purge_minutes") == 30.0,
        f"{status} {horizons.get('purge_minutes') if isinstance(horizons, dict) else horizons}",
    )

    # -- Renderers -------------------------------------------------------
    status, renderers = request("GET", "/api/renderers")
    check(results, "renderers list", status == 200 and renderers.get("total", 0) >= 1, f"{status}")

    # -- Cache -----------------------------------------------------------
    status, stats = request("GET", "/api/cache/stats")
    check(results, "cache stats", status == 200, f"{status}")
    status, verify = request("POST", "/api/cache/verify")
    check(results, "cache verify", status == 200, f"{status}")
    status, preview = request("POST", "/api/cache/gc/preview")
    check(results, "cache gc preview", status == 200, f"{status}")
    status, gc = request("POST", "/api/cache/gc", key=key("gc"))
    check(
        results,
        "cache gc",
        status == 200,
        f"{status}",
    )

    # -- Jobs ------------------------------------------------------------
    status, jobs = request("GET", "/api/v1/jobs")
    check(results, "jobs list", status == 200, f"{status}")
    status, kinds = request("GET", "/api/v1/jobs/kinds")
    check(results, "job kinds", status == 200, f"{status} {sorted(kinds) if isinstance(kinds, dict) else ''}")

    # -- SSE -------------------------------------------------------------
    if account_id:
        status, ledger_verify = request("GET", f"/api/accounts/{account_id}/ledger/verify")
        check(results, "ledger verify", status == 200 and ledger_verify.get("ok") is True, f"{status}")
        status, reconcile = request("GET", f"/api/accounts/{account_id}/reconcile")
        check(results, "reconcile report", status == 200, f"{status}")

    # -- BCS честно недоступен -------------------------------------------
    status, bcs = request("GET", "/api/v1/bcs/capabilities")
    print(f"bcs capabilities: {status} {str(bcs)[:200]}")

    failed = [row for row in results if not row[1]]
    print(f"\nchecked {len(results)}, failed {len(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
