"""Acceptance smoke against the *running* Docker service over real HTTP.

Unlike ``acceptance_smoke.py`` (which uses FastAPI's TestClient in-process), this
script talks to the deployed container at ``TRAIDER_BASE_URL`` (default
``http://127.0.0.1:8000``). It is the check that the shipped image actually
serves the product: health, readiness, discovery, a real MOEX download, the
screener, training, model validation, a paper order and ledger verification.

Run from the host (with the release service published on port 8000) or from
inside the compose network:

    python scripts/live_api_smoke.py
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from typing import Any

BASE = os.environ.get("TRAIDER_BASE_URL", "http://127.0.0.1:8000")
# A fresh suffix per run: idempotency keys identify one logical submission, so
# re-running the smoke must not replay a previous run's cached response (which
# may point at an account/model that was since deleted).
RUN = os.environ.get("TRAIDER_SMOKE_RUN") or datetime.now(UTC).strftime("%Y%m%d%H%M%S")


def key(name: str) -> str:
    return f"live-{name}-{RUN}"


def _request(
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    timeout: float = 60.0,
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    request = urllib.request.Request(
        BASE + path, data=data, headers=headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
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


def _wait_job(job_id: str, *, timeout: float, label: str) -> dict[str, Any]:
    started = time.time()
    while True:
        status, body = _request("GET", f"/api/v1/jobs/{job_id}")
        if status != 200:
            raise RuntimeError(f"{label}: job read failed {status}: {body}")
        if body.get("terminal"):
            break
        if time.time() - started > timeout:
            raise TimeoutError(f"{label} timed out after {timeout}s")
        time.sleep(1.0)
    elapsed = time.time() - started
    print(f"[{label}] {body['status']} in {elapsed:.1f}s")
    if body["status"] != "succeeded":
        print("  error:", json.dumps(body.get("error"), ensure_ascii=False)[:600])
    return body


def main() -> int:
    failures: list[str] = []
    print("base:", BASE)

    status, health = _request("GET", "/health")
    print("health:", status, health)
    if status != 200:
        print("FAILURES: health")
        return 1
    status, ready = _request("GET", "/ready")
    print("ready:", status, ready.get("ready") if isinstance(ready, dict) else ready)
    if status != 200 or not (isinstance(ready, dict) and ready.get("ready")):
        failures.append("ready")

    status, caps = _request("GET", "/api/capabilities")
    print("capabilities:", status, {k: caps.get(k) for k in ("live_trading", "market")} if isinstance(caps, dict) else caps)
    if isinstance(caps, dict) and caps.get("live_trading") is not False:
        failures.append("capabilities: live_trading must be false")

    # -- discovery -------------------------------------------------------
    status, submitted = _request(
        "POST", "/api/v1/market/discovery", body={"boards": ["TQBR"]},
        idempotency_key=key("disc"),
    )
    print("discovery submit:", status)
    if status not in (200, 202):
        failures.append(f"discovery submit {status}: {submitted}")
    else:
        state = _wait_job(submitted["job_id"], timeout=300, label="market_discovery")
        if state["status"] != "succeeded":
            failures.append("discovery")

    status, market = _request("GET", "/api/v1/market/status")
    catalog = (market.get("catalog") or {}) if isinstance(market, dict) else {}
    print("catalog instruments:", catalog.get("instruments"))
    if int(catalog.get("instruments") or 0) <= 0:
        failures.append("catalog empty")
        print("FAILURES:", failures)
        return 1

    # Resolve SBER/GAZP/LKOH ids. The public quotes endpoint keys on
    # instrument_id and pages at 200, and `/api/v1/catalog/instruments` reflects
    # *stored bars* (still empty before the first download), so this launcher
    # reads the discovered catalog directly — same data the provider route
    # validates against.
    ids = _resolve_target_ids()
    print("target ids:", ids)
    if len(ids) < 2:
        failures.append("target instruments not found")
        print("FAILURES:", failures)
        return 1

    # -- real MOEX download ----------------------------------------------
    today = datetime.now(UTC).date()
    payload = {
        "instrument_ids": ids,
        "interval_min": 5,
        "start_at": (today - timedelta(days=14)).isoformat(),
        "end_at": today.isoformat(),
        "name": "live smoke 5m",
    }
    status, dataset = _request(
        "POST", "/api/providers/moex-iss/datasets", body=payload,
        idempotency_key=key("dataset"),
    )
    print("dataset submit:", status)
    if status not in (200, 202):
        failures.append(f"dataset submit {status}: {dataset}")
        print("FAILURES:", failures)
        return 1
    manifest_id = dataset["manifest_id"]
    state = _wait_job(dataset["job_id"], timeout=900, label="provider data_sync")
    if state["status"] != "succeeded":
        failures.append("provider sync")
    print("sync result:", json.dumps(state.get("result"), ensure_ascii=False)[:220])

    status, manifest = _request("GET", f"/api/datasets/{manifest_id}/manifest")
    print("manifest:", {k: manifest.get(k) for k in ("bar_count", "availability", "interval_min")})
    if int(manifest.get("bar_count") or 0) <= 0:
        failures.append("manifest bar_count zero")
    status, coverage = _request("GET", f"/api/datasets/{manifest_id}/coverage")
    print("coverage:", {k: coverage.get(k) for k in ("bars", "instruments", "partitions")})
    if int(coverage.get("bars") or 0) <= 0:
        failures.append("coverage bars zero")

    status, bars = _request(
        "GET",
        f"/api/datasets/{manifest_id}/bars?instrument_id={ids[0]}&limit=5",
    )
    print("bars:", status, len(bars.get("items", [])) if isinstance(bars, dict) else bars)
    if status != 200 or not (isinstance(bars, dict) and bars.get("items")):
        failures.append("bars endpoint returned nothing")

    # -- screener --------------------------------------------------------
    status, submitted = _request(
        "POST",
        "/api/v1/jobs",
        body={
            "kind": "screener_run",
            "request": {
                "instrument_ids": ids,
                "preset": "balanced",
                "interval_min": 5,
                "horizon_min": 30,
                "positions": 2,
                "candidates": 3,
                "lookback_days": 10,
            },
        },
        idempotency_key=key("screener"),
    )
    if status not in (200, 202):
        failures.append(f"screener submit {status}: {submitted}")
    else:
        state = _wait_job(submitted["job_id"], timeout=600, label="screener_run")
        result = state.get("result") or {}
        ranked = result.get("results") or []
        print("screener:", result.get("status"), "ranked", len(ranked))
        if result.get("status") != "complete" or not ranked:
            failures.append(f"screener status={result.get('status')} ranked={len(ranked)}")

    # -- preflight + training -------------------------------------------
    status, preflight = _request(
        "POST",
        "/api/v1/research/preflight",
        body={
            "dataset": manifest_id,
            "algorithms": ["Ridge"],
            "preset": "technical",
            "interval_min": 5,
            "horizon_bars": 3,
            "n_folds": 3,
        },
    )
    print("preflight:", status, preflight.get("ok") if isinstance(preflight, dict) else preflight)
    if status != 200:
        failures.append(f"preflight {status}")
    elif isinstance(preflight, dict) and preflight.get("ok") is False:
        failures.append("preflight blocked")

    status, submitted = _request(
        "POST",
        "/api/v1/jobs",
        body={
            "kind": "train_experiment",
            "request": {
                "dataset": manifest_id,
                "algorithms": ["Ridge"],
                "preset": "technical",
                "interval_min": 5,
                "horizon_bars": 3,
                "n_folds": 3,
                "initial_cash": "1000000",
            },
        },
        idempotency_key=key("train"),
    )
    if status not in (200, 202):
        failures.append(f"train submit {status}: {submitted}")
    else:
        state = _wait_job(submitted["job_id"], timeout=1800, label="train_experiment")
        result = state.get("result") or {}
        print("train models:", len(result.get("models") or []))
        print("cv:", json.dumps(result.get("cv"), ensure_ascii=False)[:220])
        if state["status"] != "succeeded":
            failures.append("train")
        if not (result.get("models") or []):
            failures.append("training produced no model")

    # -- model registry --------------------------------------------------
    status, registry = _request("GET", "/api/models")
    items = registry.get("items", []) if isinstance(registry, dict) else []
    print("registry:", len(items))
    if not items:
        failures.append("model registry empty")
    else:
        model_id = items[0]["model_id"]
        status, validation = _request("POST", f"/api/models/{model_id}/validate")
        print("validate:", status, validation.get("passed") if isinstance(validation, dict) else validation)
        if status != 200 or not (isinstance(validation, dict) and validation.get("passed")):
            failures.append("model validation failed")
        else:
            status, approval = _request(
                "POST",
                f"/api/models/{model_id}/approvals",
                body={"kind": "paper"},
            )
            print("approve:", status)
            if status not in (200, 201):
                failures.append(f"approve {status}: {approval}")

    # -- paper account + order -------------------------------------------
    status, account = _request(
        "POST",
        "/api/accounts",
        body={
            "name": "live smoke",
            "kind": "paper",
            "mode": "paper",
            "currency": "RUB",
            "initial_cash": "1000000",
        },
        idempotency_key=key("account"),
    )
    print("account:", status)
    if status not in (200, 201):
        failures.append(f"account create {status}: {account}")
    else:
        account_id = account["account_id"]
        # The last close of the newest bar is the reference price for preview.
        status, tail = _request(
            "GET",
            f"/api/datasets/{manifest_id}/bars?instrument_id={ids[0]}&limit=5000",
        )
        tail_items = tail.get("items", []) if isinstance(tail, dict) else []
        reference_price = str(tail_items[-1]["close"]) if tail_items else "100.00"
        quantity = 10
        preview_payload = {
            "account_id": account_id,
            "instrument_id": ids[0],
            "side": "buy",
            "quantity": quantity,
            "order_type": "market",
            "reference_price": reference_price,
        }
        status, preview = _request(
            "POST", "/api/accounts/orders/preview", body=preview_payload,
            idempotency_key=key("preview"),
        )
        print("preview:", status, "allowed:", preview.get("allowed") if isinstance(preview, dict) else preview)
        if status not in (200, 201, 202):
            failures.append(f"preview {status}: {preview}")
        else:
            submit_payload = dict(preview_payload)
            submit_payload.update(
                {
                    "client_order_id": "live-order-1",
                    "preview_id": preview.get("preview_id"),
                }
            )
            status, order = _request(
                "POST", "/api/accounts/orders", body=submit_payload,
                idempotency_key=key("order"),
            )
            print("order:", status, order.get("status") if isinstance(order, dict) else order)
            if status not in (200, 201, 202):
                failures.append(f"order create {status}: {order}")

        status, verify = _request("GET", f"/api/accounts/{account_id}/ledger/verify")
        print("ledger verify:", status, verify.get("ok") if isinstance(verify, dict) else verify)
        if status != 200 or not (isinstance(verify, dict) and verify.get("ok")):
            failures.append("ledger verify failed")

    print("FAILURES:", failures or "none")
    return 1 if failures else 0


def _resolve_target_ids() -> list[str]:
    """SBER/GAZP/LKOH ids from the discovered market catalog."""
    try:
        from traider.db import get_databases
    except ImportError:
        return []
    rows = get_databases().market.query_all(
        "SELECT instrument_id FROM instruments"
        " WHERE UPPER(secid) IN ('SBER','GAZP','LKOH') ORDER BY secid"
    )
    return [str(row["instrument_id"]) for row in rows]


if __name__ == "__main__":
    sys.exit(main())
