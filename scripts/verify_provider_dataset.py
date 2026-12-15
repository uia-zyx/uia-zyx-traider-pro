"""Verify POST /api/providers/moex-iss/datasets end to end (real MOEX)."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from traider.api import create_app


def main() -> None:
    app = create_app(start_runtime=False)
    from traider.jobs import get_job_manager

    manager = get_job_manager()
    manager.start()
    try:
        with TestClient(app) as client:
            # 1. Without catalog -> explicit 422, not a silent empty job.
            resp = client.post(
                "/api/providers/moex-iss/datasets",
                json={"interval_min": 5, "start_at": "2026-12-01", "end_at": "2026-12-15"},
                headers={"Idempotency-Key": "prov-test-1"},
            )
            print("before catalog:", resp.status_code, resp.json().get("error", {}).get("code"))

            # 2. Discovery
            disc = client.post("/api/v1/market/discovery", json={"boards": ["TQBR"]})
            print("discovery:", disc.status_code)
            job_id = disc.json().get("job_id")
            for _ in range(120):
                state = client.get(f"/api/v1/jobs/{job_id}").json()
                if state.get("terminal"):
                    break
                time.sleep(0.5)
            print("discovery job:", state.get("status"))

            # 3. Get SBER id
            from traider.db import get_databases

            rows = get_databases().market.query_all(
                "SELECT instrument_id, secid FROM instruments WHERE secid IN ('SBER','GAZP')"
            )
            items = [dict(row) for row in rows]
            sber = next((item for item in items if item.get("secid") == "SBER"), None)
            print("SBER:", sber and sber.get("instrument_id"))

            # 4. Download a dataset
            resp = client.post(
                "/api/providers/moex-iss/datasets",
                json={
                    "instrument_ids": [sber["instrument_id"]],
                    "interval_min": 5,
                    "start_at": "2026-12-08",
                    "end_at": "2026-12-15",
                    "name": "SBER 5m smoke",
                },
                headers={"Idempotency-Key": "prov-test-2"},
            )
            print("create dataset:", resp.status_code)
            body = resp.json()
            print("body:", {k: body[k] for k in ("dataset_id", "job_id", "status", "interval_min")})
            manifest_id = body["manifest_id"]

            for _ in range(240):
                state = client.get(f"/api/v1/jobs/{body['job_id']}").json()
                if state.get("terminal"):
                    break
                time.sleep(0.5)
            print("sync job:", state.get("status"), str(state.get("result"))[:200])

            # 5. Verify manifest is readable and coverage has data
            manifest = client.get(f"/api/datasets/{manifest_id}/manifest").json()
            print("manifest:", manifest.get("manifest_id"), manifest.get("interval_min"))
            coverage = client.get(f"/api/datasets/{manifest_id}/coverage").json()
            print("coverage:", {k: coverage.get(k) for k in ("bars", "instruments", "partitions", "unavailable_reason")})
            bars_resp = client.get(
                f"/api/datasets/{manifest_id}/bars",
                params={"instrument_id": sber["instrument_id"], "limit": 5},
            )
            bars = bars_resp.json()
            print("bars:", bars_resp.status_code, len(bars.get("items", [])), bars.get("total"))
            if bars.get("items"):
                first = bars["items"][0]
                print("first bar:", {k: first[k] for k in ("ts", "available_at", "close")})
            updated = client.get(f"/api/v1/catalog/datasets").json()
            mine = next(
                (item for item in updated.get("items", []) if item["manifest_id"] == manifest_id),
                None,
            )
            print(
                "manifest row:",
                {
                    "bar_count": (mine or {}).get("bar_count"),
                    "availability": (mine or {}).get("availability"),
                    "start_at": (mine or {}).get("start_at"),
                    "end_at": (mine or {}).get("end_at"),
                },
            )
    finally:
        manager.stop()


if __name__ == "__main__":
    main()
