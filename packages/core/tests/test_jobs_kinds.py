"""One experiment list: one ordering, one cursor.

``useExperiments`` used to fetch ``train_experiment`` and ``rl_train`` jobs
separately and concatenate them, then hand out whichever cursor came back first.
For a busy installation the two offset spaces are independent, so paging the
merged list could skip or repeat rows (audit §9 «Контракты и запросы»).

The fix is server-side: ``GET /api/v1/jobs?kinds=a,b`` filters with a single
``IN`` clause, so ordering and the cursor describe one list.
"""

from __future__ import annotations

from fastapi.testclient import TestClient


def _job(client: TestClient, kind: str, name: str) -> str:
    response = client.post(
        "/api/v1/jobs",
        json={"kind": kind, "request": {"note": name}},
    )
    assert response.status_code in {200, 201, 202}, response.text
    return response.json()["job_id"]


def test_kinds_filter_returns_both_kinds_in_one_list(client: TestClient) -> None:
    supervised = _job(client, "train_experiment", "s")
    portfolio = _job(client, "rl_train", "p")
    other = _job(client, "data_sync", "d")

    body = client.get("/api/v1/jobs", params={"kinds": "train_experiment,rl_train"}).json()
    ids = {item["job_id"] for item in body["items"]}
    assert {supervised, portfolio} <= ids
    assert other not in ids, "a kind outside the filter must not appear"


def test_kinds_filter_reports_its_own_total(client: TestClient) -> None:
    _job(client, "train_experiment", "s")
    _job(client, "rl_train", "p")
    _job(client, "data_sync", "d")
    body = client.get("/api/v1/jobs", params={"kinds": "train_experiment,rl_train"}).json()
    assert body["total"] == 2, "the total describes the filtered list, not the whole table"


def test_kinds_cursor_pages_the_merged_list_without_repeats(client: TestClient) -> None:
    created = {_job(client, kind, str(index)) for index, kind in enumerate(
        ["train_experiment", "rl_train", "train_experiment", "rl_train"]
    )}
    first = client.get(
        "/api/v1/jobs", params={"kinds": "train_experiment,rl_train", "limit": 2}
    ).json()
    assert first["next_cursor"] is not None
    second = client.get(
        "/api/v1/jobs",
        params={
            "kinds": "train_experiment,rl_train",
            "limit": 2,
            "cursor": first["next_cursor"],
        },
    ).json()
    page_one = {item["job_id"] for item in first["items"]}
    page_two = {item["job_id"] for item in second["items"]}
    assert not (page_one & page_two), "a cursor must not repeat rows"
    assert page_one | page_two == created
    assert second["next_cursor"] is None


def test_a_single_kind_still_works(client: TestClient) -> None:
    supervised = _job(client, "train_experiment", "s")
    _job(client, "rl_train", "p")
    body = client.get("/api/v1/jobs", params={"kind": "train_experiment"}).json()
    assert [item["job_id"] for item in body["items"]] == [supervised]
