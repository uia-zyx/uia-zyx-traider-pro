# Traider Pro frontend — contract audit (current state)

This file started as a list of missing/mismatched backend contracts discovered
while wiring the SPA. Most items have since been **implemented on the backend**;
the table below records the resolution so nobody works around a fixed gap.

## Resolved on the backend

| # | Gap found | Resolution |
|---|---|---|
| 1 | `POST /api/providers/moex-iss/datasets` missing | Implemented (`routers/providers.py`): 202 + job, manifest created as `preparing` and filled from measured bars when sync finishes. `board` scopes the catalog, `mode` maps to `force`. |
| 2 | `POST /api/cache/gc` missing; admin token required | Implemented `/api/cache/gc`; **authentication removed** — no admin token anywhere |
| 3 | `GET /api/v1/jobs/active` array vs `{items}` | Frontend accepts both; DTO documented in contract |
| 4 | `POST /api/v1/jobs/{id}/resume` returns `{job, resumed_from, note}` | Frontend uses `result.job.job_id` |
| 5 | `GET /api/arena/sessions/{id}` missing | Implemented (`routers/arena.py`) |
| 6 | `GET /api/renderers`, `/api/renderers/{id}/schema`, `POST /api/renderers/equity/query` missing | Implemented (`routers/renderers.py`), backed by real `experiments.equity` |
| 7 | `POST /api/horizons/validate` missing | Implemented (`routers/renderers.py`): product grid + purge/embargo + folds when a dataset is given |
| 8 | `GET /api/accounts/{id}/fills` missing | Still deliberately absent — no fills read model. Terminal shows an honest note; execution volume is visible in orders (`filled_quantity`, `avg_fill_price`). |
| 9 | `GET /api/v1/experiments` list missing | Still absent — Lab history is derived from jobs + `experiments` (no dedicated list route in the spec registry). |
| 10 | `GET /api/accounts/{id}/portfolio` missing | By design: `/positions` + `/api/v1/accounts/summary` cover it. No `equity` on `AccountDto`. |
| 11 | `GET /api/feature-graphs/presets` missing | Presets come from the feature-graph catalog the component already uses. |
| 12 | `GET /api/v1/replay/sessions/{id}/results` missing | By design: replay exposes `/api/v1/replay/{id}` + `/control`. |
| 13 | `limit=500` on `/api/datasets/{id}/instruments` rejected (422) | Backend page cap raised to 1000 (TQBR is ~514 instruments). |
| 14 | `GET /api/v1/market/orderbook` | Returns **503** — ISS has no DOM; never synthesised. |
| 15 | `POST /api/datasets` (CSV) | Returns **501** — CSV import is not implemented; history comes from MOEX. |
| 16 | `X-Admin-Token` / `TRAIDER_ADMIN_TOKEN` | **Removed from backend and UI.** The service has no login: local single-user, bound to `127.0.0.1`; cross-site mutations still blocked by the `Origin` check (CSRF, not auth). |

## Current DTO shapes (authoritative)

`docs/api-contract.json` is generated from the live OpenAPI
(`scripts/dump_api_contract.py`). `GET /api/accounts/{id}/ledger/verify` returns
`{account_id, ok, entries_checked, chain_ok, first_bad_seq, first_bad_reason,
mismatches, cash_from_ledger, cash_recorded, cash_matches, genesis_checksum,
note}`. `GET /api/accounts/{id}/reconcile` returns
`{account_id, ok, as_of, findings[], cash_recorded, cash_from_ledger,
positions_book_value, equity_book, unapplied_intents, report_only, note}`.
`KillSwitchDto` is `{switch_id, account_id, scope, active, reason, actor,
created_at, cleared_at}`. Model lifecycle is derived from a single `status`:
`candidate | validated | rejected | approved_paper | paper_champion | suspended`.
