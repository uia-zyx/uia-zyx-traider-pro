"""End-to-end acceptance smoke: the full product path, through real HTTP.

Steps (all against the real MOEX ISS, real Parquet store, real ML stack):

    1. discovery             POST /api/v1/market/discovery
    2. provider download     POST /api/providers/moex-iss/datasets  -> data_sync job
    3. screener              POST /api/v1/jobs  (screener_run)
    4. preflight             POST /api/v1/research/preflight
    5. training              POST /api/v1/jobs  (train_experiment, ridge)
    6. model registry        GET  /api/models, POST /api/models/{id}/validate, /approvals
    7. paper account         POST /api/accounts
    8. order preview + order POST /api/accounts/orders/preview, /api/accounts/orders
    9. ledger reconcilation  GET  /api/accounts/{id}/ledger/verify

Nothing is mocked. A failed step is recorded and reported; the script exits
non-zero if any step failed.

Usage:

    docker run --rm -v "${PWD}:/src" -e PYTHONPATH=/src/packages/core \
        -e TRAIDER_DATA_DIR=/tmp/smoke -w /src traider-python-deps:local \
        python scripts/acceptance_smoke.py
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any

from fastapi.testclient import TestClient

from traider.api import create_app
from traider.jobs import get_job_manager

TARGETS = ("SBER", "GAZP", "LKOH")


def _wait_job(client: TestClient, job_id: str, *, timeout: float, label: str) -> dict[str, Any]:
    started = time.time()
    while True:
        state = client.get(f"/api/v1/jobs/{job_id}").json()
        if state.get("terminal"):
            break
        if time.time() - started > timeout:
            raise TimeoutError(f"{label} timed out after {timeout}s")
        time.sleep(0.5)
    elapsed = time.time() - started
    print(f"[{label}] {state['status']} in {elapsed:.1f}s")
    if state["status"] != "succeeded":
        print("  error:", json.dumps(state.get("error"), ensure_ascii=False)[:500])
    return state


def _submit(client: TestClient, kind: str, request: dict[str, Any], *, key: str) -> dict[str, Any]:
    response = client.post(
        "/api/v1/jobs",
        json={"kind": kind, "request": request},
        headers={"Idempotency-Key": key},
    )
    if response.status_code not in (200, 202):
        raise RuntimeError(f"submit {kind} -> {response.status_code}: {response.text[:400]}")
    return response.json()


def main() -> int:
    app = create_app(start_runtime=False)
    manager = get_job_manager()
    manager.start()
    # Production ``_start_runtime`` seeds the risk profiles and the default
    # paper account before starting workers. The smoke starts the runtime by
    # hand, so it must do the same to behave like the deployed service.
    from traider.services.bootstrap import ensure_default_account, seed_risk_profiles

    seed_risk_profiles()
    ensure_default_account()
    failures: list[str] = []
    try:
        with TestClient(app) as client:
            # ---------------------------------------------------------- 1
            job = _submit(client, "market_discovery", {"boards": ["TQBR"]}, key="smoke-discovery")
            state = _wait_job(client, job["job_id"], timeout=300, label="market_discovery")
            if state["status"] != "succeeded":
                failures.append("discovery")
            catalog = client.get("/api/v1/market/status").json()
            print("  catalog instruments:", (catalog.get("catalog") or {}).get("instruments"))

            # Resolve instrument ids from the market store: the quotes endpoint
            # keys on ids, so discovery output is the source of truth.
            from traider.db import get_databases

            market_db = get_databases().market
            db_rows = market_db.query_all(
                "SELECT instrument_id, secid FROM instruments WHERE secid IN ('SBER','GAZP','LKOH')"
            )
            ids = [row["instrument_id"] for row in db_rows]
            print("  target ids:", ids)
            if len(ids) < 2:
                failures.append("instruments not discovered")
                print("FAILURES:", failures)
                return 1

            # ---------------------------------------------------------- 2
            end = client.get("/api/v1/market/status").json()
            _ = end
            import datetime as _dt

            today = _dt.datetime.now(_dt.UTC).date()
            start_day = (today - _dt.timedelta(days=14)).isoformat()
            end_day = today.isoformat()
            response = client.post(
                "/api/providers/moex-iss/datasets",
                json={
                    "instrument_ids": ids,
                    "interval_min": 5,
                    "start_at": start_day,
                    "end_at": end_day,
                    "name": "smoke 5m",
                },
                headers={"Idempotency-Key": "smoke-dataset"},
            )
            if response.status_code != 202:
                failures.append(f"dataset create {response.status_code}")
                print("  dataset error:", response.text[:400])
                print("FAILURES:", failures)
                return 1
            dataset = response.json()
            manifest_id = dataset["manifest_id"]
            print("  dataset:", manifest_id, "interval", dataset["interval_min"])
            state = _wait_job(
                client, dataset["job_id"], timeout=900, label="provider data_sync"
            )
            if state["status"] != "succeeded":
                failures.append("provider sync")
            result = state.get("result") or {}
            print("  sync:", result.get("status"), "bars", result.get("bars_written"))

            manifest = client.get(f"/api/datasets/{manifest_id}/manifest").json()
            print(
                "  manifest:",
                {k: manifest.get(k) for k in ("bar_count", "availability", "interval_min")},
            )
            if int(manifest.get("bar_count") or 0) <= 0:
                failures.append("manifest bar_count is zero")

            coverage = client.get(f"/api/datasets/{manifest_id}/coverage").json()
            print("  coverage:", {k: coverage.get(k) for k in ("bars", "instruments", "partitions")})
            if int(coverage.get("bars") or 0) <= 0:
                failures.append("dataset coverage has no bars")

            # ---------------------------------------------------------- 3
            job = _submit(
                client,
                "screener_run",
                {
                    "instrument_ids": ids,
                    "preset": "balanced",
                    "interval_min": 5,
                    "horizon_min": 30,
                    "positions": 2,
                    "candidates": 3,
                    "lookback_days": 10,
                },
                key="smoke-screener",
            )
            state = _wait_job(client, job["job_id"], timeout=600, label="screener_run")
            if state["status"] != "succeeded":
                failures.append("screener")
            screener = state.get("result") or {}
            ranked = screener.get("results") or []
            print("  screener:", screener.get("status"), "ranked", len(ranked))
            if screener.get("status") != "complete" or not ranked:
                failures.append(f"screener status={screener.get('status')} ranked={len(ranked)}")

            # ---------------------------------------------------------- 4
            preflight = client.post(
                "/api/v1/research/preflight",
                json={
                    "dataset": manifest_id,
                    "algorithms": ["Ridge"],
                    "preset": "technical",
                    "interval_min": 5,
                    "horizon_bars": 3,
                    "n_folds": 3,
                },
            )
            print("  preflight:", preflight.status_code)
            pf = preflight.json()
            if preflight.status_code != 200:
                failures.append(f"preflight {preflight.status_code}")
                print("  preflight body:", json.dumps(pf, ensure_ascii=False)[:500])
            else:
                print("  preflight ok:", pf.get("ok", pf.get("allowed")))
                if pf.get("ok") is False or pf.get("allowed") is False:
                    failures.append("preflight blocked")

            # ---------------------------------------------------------- 5
            job = _submit(
                client,
                "train_experiment",
                {
                    "dataset": manifest_id,
                    "algorithms": ["Ridge"],
                    "preset": "technical",
                    "interval_min": 5,
                    "horizon_bars": 3,
                    "n_folds": 3,
                    "initial_cash": "1000000",
                },
                key="smoke-train",
            )
            train = _wait_job(client, job["job_id"], timeout=1800, label="train_experiment")
            if train["status"] != "succeeded":
                failures.append("train")
                print("  train error:", json.dumps(train.get("error"), ensure_ascii=False)[:800])
            train_result = train.get("result") or {}
            models_created = train_result.get("models") or []
            print("  models created:", len(models_created))
            print("  cv metrics:", json.dumps(train_result.get("cv"), ensure_ascii=False)[:300])
            if not models_created:
                failures.append("training produced no model")

            # ---------------------------------------------------------- 6
            registry = client.get("/api/models").json()
            items = registry.get("items", [])
            print("  registry size:", len(items))
            if not items:
                failures.append("model registry empty")
            else:
                model_id = items[0]["model_id"]
                detail = client.get(f"/api/models/{model_id}").json()
                print("  model:", model_id, detail.get("algorithm"), detail.get("status"))
                validation = client.post(f"/api/models/{model_id}/validate")
                print("  validate:", validation.status_code)
                if validation.status_code == 200:
                    v = validation.json()
                    print("    passed:", v.get("passed"), "blockers:", len(v.get("blockers", [])))
                    if not v.get("passed"):
                        failures.append("model validation failed")
                    else:
                        approval = client.post(
                            f"/api/models/{model_id}/approvals",
                            json={"kind": "paper", "reason": "acceptance smoke", "actor": "smoke"},
                        )
                        print("  approve:", approval.status_code)
                        if approval.status_code not in (200, 201):
                            failures.append(f"approve {approval.status_code}")
                else:
                    failures.append(f"validate {validation.status_code}")

            # ---------------------------------------------------------- 7
            account = client.post(
                "/api/accounts",
                json={
                    "name": "acceptance smoke",
                    "kind": "paper",
                    "mode": "paper",
                    "currency": "RUB",
                    "initial_cash": "1000000",
                },
            )
            if account.status_code not in (200, 201):
                failures.append(f"account create {account.status_code}")
                print("  account error:", account.text[:400])
            else:
                acc = account.json()
                account_id = acc["account_id"]
                print("  account:", account_id, "cash", acc.get("cash"))

                # ------------------------------------------------------ 8
                # Use the catalog lot size: ordering 1 share of SBER (lot 10) is
                # correctly rejected by risk, so the smoke orders one full lot.
                from traider.oms import risk as risk_svc

                instrument = ids[0]
                rule = risk_svc.get_instrument_rule(instrument)
                quantity = int(rule.lot_size) if rule else 10
                print("  order qty:", quantity, "lot:", rule.lot_size if rule else None)
                # Reference price comes from the last stored bar — never a
                # hardcoded number, since a stale price would distort risk math.
                bars_resp = client.get(
                    f"/api/datasets/{manifest_id}/bars",
                    params={"instrument_id": instrument, "limit": 1},
                )
                last_bars = bars_resp.json().get("items", []) if bars_resp.status_code == 200 else []
                if not last_bars:
                    failures.append("no bars for order reference price")
                    reference_price = "100.00"
                else:
                    # Newest bar is last in the ordered response; fetch the tail.
                    tail = client.get(
                        f"/api/datasets/{manifest_id}/bars",
                        params={"instrument_id": instrument, "limit": 5000},
                    ).json().get("items", [])
                    reference_price = str(tail[-1]["close"]) if tail else "100.00"
                print("  reference price:", reference_price)
                preview = client.post(
                    "/api/accounts/orders/preview",
                    json={
                        "account_id": account_id,
                        "instrument_id": instrument,
                        "side": "buy",
                        "quantity": quantity,
                        "order_type": "market",
                        "reference_price": reference_price,
                    },
                    headers={"Idempotency-Key": "smoke-preview"},
                )
                print("  preview:", preview.status_code)
                preview_body = preview.json()
                if preview.status_code not in (200, 201, 202):
                    failures.append(f"order preview {preview.status_code}")
                    print("  preview body:", json.dumps(preview_body, ensure_ascii=False)[:500])
                else:
                    preview_id = preview_body.get("preview_id")
                    order = client.post(
                        "/api/accounts/orders",
                        json={
                            "account_id": account_id,
                            "client_order_id": "smoke-order-1",
                            "instrument_id": instrument,
                            "side": "buy",
                            "quantity": quantity,
                            "order_type": "market",
                            "reference_price": reference_price,
                            "preview_id": preview_id,
                        },
                        headers={"Idempotency-Key": "smoke-order"},
                    )
                    print("  order:", order.status_code)
                    if order.status_code not in (200, 201, 202):
                        failures.append(f"order create {order.status_code}")
                        print("  order body:", order.text[:500])

                verify = client.get(f"/api/accounts/{account_id}/ledger/verify").json()
                print("  ledger verify:", verify.get("ok"), "entries", verify.get("entries"))
                if not verify.get("ok"):
                    failures.append("ledger verify failed")
    except Exception as exc:  # noqa: BLE001 - report, never mask
        failures.append(f"exception: {exc}")
        import traceback

        traceback.print_exc()
    finally:
        manager.stop()

    print("FAILURES:", failures or "none")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
