"""Canonical SQLite schema, one migration list per database file.

Everything persistent in the product is defined here. This module is the
single source of truth for storage contracts; routers and services must not
create tables on the fly.

Conventions:

* ids are opaque ``str`` (uuid4 hex or deterministic ``sha256`` prefixes);
  they are never parsed for meaning;
* money and prices are ``TEXT`` holding exact decimal strings (never float);
* every timestamp is UTC ISO-8601 with ``Z``;
* ``payload``/``detail`` columns hold JSON encoded with ``json.dumps``;
* soft state machines are validated in Python, not by DB constraints, so that
  the error envelope stays structured.
"""

from __future__ import annotations

JOBS_MIGRATIONS: list[list[str]] = [
    # 1 — job manager, SSE event log, idempotency, durable scheduler lease
    [
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id            TEXT PRIMARY KEY,
            kind              TEXT NOT NULL,
            status            TEXT NOT NULL,
            weight            TEXT NOT NULL DEFAULT 'heavy',
            priority          INTEGER NOT NULL DEFAULT 100,
            request           TEXT NOT NULL DEFAULT '{}',
            result            TEXT,
            error             TEXT,
            progress          REAL NOT NULL DEFAULT 0.0,
            stage             TEXT NOT NULL DEFAULT '',
            message           TEXT NOT NULL DEFAULT '',
            idempotency_key   TEXT,
            resume_of         TEXT,
            cancelled         INTEGER NOT NULL DEFAULT 0,
            attempts          INTEGER NOT NULL DEFAULT 0,
            created_at        TEXT NOT NULL,
            started_at        TEXT,
            finished_at       TEXT,
            heartbeat_at      TEXT,
            owner_pid         INTEGER,
            request_id        TEXT NOT NULL DEFAULT '',
            schema_version    INTEGER NOT NULL DEFAULT 1
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, priority, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_jobs_kind ON jobs(kind, created_at)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_jobs_idempotency "
        "ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL",
        """
        CREATE TABLE IF NOT EXISTS job_events (
            seq         INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id      TEXT NOT NULL,
            event_type  TEXT NOT NULL,
            payload     TEXT NOT NULL DEFAULT '{}',
            created_at  TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_job_events_job ON job_events(job_id, seq)",
        """
        CREATE TABLE IF NOT EXISTS job_logs (
            seq         INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id      TEXT NOT NULL,
            level       TEXT NOT NULL DEFAULT 'info',
            message     TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_job_logs_job ON job_logs(job_id, seq)",
        """
        CREATE TABLE IF NOT EXISTS scheduler_leases (
            name          TEXT PRIMARY KEY,
            owner_pid     INTEGER NOT NULL,
            acquired_at   TEXT NOT NULL,
            renewed_at    TEXT NOT NULL,
            expires_at    TEXT NOT NULL,
            payload       TEXT NOT NULL DEFAULT '{}'
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS scheduler_runs (
            name        TEXT NOT NULL,
            slot_key    TEXT NOT NULL,
            ran_at      TEXT NOT NULL,
            detail      TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY (name, slot_key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            scope        TEXT NOT NULL,
            key          TEXT NOT NULL,
            fingerprint  TEXT NOT NULL,
            response     TEXT NOT NULL DEFAULT '{}',
            status_code  INTEGER NOT NULL DEFAULT 200,
            created_at   TEXT NOT NULL,
            PRIMARY KEY (scope, key)
        )
        """,
    ],
]

MARKET_MIGRATIONS: list[list[str]] = [
    # 1 — instrument catalog, discovery runs, bars coverage, sync jobs
    [
        """
        CREATE TABLE IF NOT EXISTS instruments (
            instrument_id   TEXT PRIMARY KEY,
            secid           TEXT NOT NULL,
            board           TEXT NOT NULL,
            engine          TEXT NOT NULL DEFAULT 'stock',
            market          TEXT NOT NULL DEFAULT 'shares',
            short_name      TEXT NOT NULL DEFAULT '',
            name            TEXT NOT NULL DEFAULT '',
            isin            TEXT NOT NULL DEFAULT '',
            currency        TEXT NOT NULL DEFAULT 'RUB',
            lot_size        INTEGER NOT NULL DEFAULT 1,
            price_step      TEXT NOT NULL DEFAULT '0.01',
            min_step        TEXT,
            trading_status  TEXT NOT NULL DEFAULT 'unknown',
            list_level      INTEGER,
            issue_size      TEXT,
            first_trade_at  TEXT,
            source          TEXT NOT NULL DEFAULT 'moex-iss',
            availability    TEXT NOT NULL DEFAULT 'unverified',
            discovered_at   TEXT NOT NULL,
            updated_at      TEXT NOT NULL,
            raw             TEXT NOT NULL DEFAULT '{}'
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_instruments_key ON instruments(secid, board)",
        "CREATE INDEX IF NOT EXISTS idx_instruments_board ON instruments(board)",
        """
        CREATE TABLE IF NOT EXISTS instrument_history (
            instrument_id   TEXT NOT NULL,
            observed_at     TEXT NOT NULL,
            trading_status  TEXT NOT NULL DEFAULT 'unknown',
            list_level      INTEGER,
            PRIMARY KEY (instrument_id, observed_at),
            FOREIGN KEY(instrument_id) REFERENCES instruments(instrument_id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS discovery_runs (
            run_id          TEXT PRIMARY KEY,
            job_id          TEXT,
            status          TEXT NOT NULL,
            started_at      TEXT NOT NULL,
            finished_at     TEXT,
            boards          TEXT NOT NULL DEFAULT '[]',
            instruments_seen INTEGER NOT NULL DEFAULT 0,
            instruments_new  INTEGER NOT NULL DEFAULT 0,
            instruments_updated INTEGER NOT NULL DEFAULT 0,
            error           TEXT,
            detail          TEXT NOT NULL DEFAULT '{}'
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS bar_coverage (
            instrument_id   TEXT NOT NULL,
            interval_min    INTEGER NOT NULL,
            day             TEXT NOT NULL,
            bar_count       INTEGER NOT NULL DEFAULT 0,
            first_ts        TEXT,
            last_ts         TEXT,
            revision        INTEGER NOT NULL DEFAULT 1,
            source          TEXT NOT NULL DEFAULT 'moex-iss',
            available_at    TEXT,
            status          TEXT NOT NULL DEFAULT 'complete',
            checksum        TEXT,
            updated_at      TEXT NOT NULL,
            PRIMARY KEY (instrument_id, interval_min, day)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_coverage_day ON bar_coverage(day, interval_min)",
        """
        CREATE TABLE IF NOT EXISTS sync_runs (
            sync_id         TEXT PRIMARY KEY,
            job_id          TEXT,
            status          TEXT NOT NULL,
            interval_min    INTEGER NOT NULL,
            start_day       TEXT,
            end_day         TEXT,
            instrument_ids  TEXT NOT NULL DEFAULT '[]',
            bars_written    INTEGER NOT NULL DEFAULT 0,
            gaps_found      INTEGER NOT NULL DEFAULT 0,
            failures        TEXT NOT NULL DEFAULT '[]',
            started_at      TEXT NOT NULL,
            finished_at     TEXT,
            error           TEXT,
            detail          TEXT NOT NULL DEFAULT '{}'
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_sync_runs_created ON sync_runs(started_at)",
        """
        CREATE TABLE IF NOT EXISTS discovery_state (
            key         TEXT PRIMARY KEY,
            value       TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        )
        """,
    ],
]

MODELS_MIGRATIONS: list[list[str]] = [
    # 1 — datasets/manifests, universes, screeners, feature pipelines,
    #     experiments, models, approvals, replay sessions, artifact cache
    [
        """
        CREATE TABLE IF NOT EXISTS dataset_manifests (
            manifest_id      TEXT PRIMARY KEY,
            name             TEXT NOT NULL,
            symbol           TEXT NOT NULL DEFAULT '',
            source           TEXT NOT NULL DEFAULT 'moex-iss',
            interval_min     INTEGER NOT NULL DEFAULT 5,
            start_at         TEXT,
            end_at           TEXT,
            instruments      TEXT NOT NULL DEFAULT '[]',
            bar_count        INTEGER NOT NULL DEFAULT 0,
            content_hash     TEXT NOT NULL DEFAULT '',
            quality          TEXT NOT NULL DEFAULT '{}',
            coverage         TEXT NOT NULL DEFAULT '{}',
            availability     TEXT NOT NULL DEFAULT 'unverified',
            created_at       TEXT NOT NULL,
            updated_at       TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS instrument_universes (
            universe_id     TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            as_of           TEXT NOT NULL,
            size            INTEGER NOT NULL DEFAULT 0,
            k_candidates    INTEGER NOT NULL DEFAULT 0,
            members         TEXT NOT NULL DEFAULT '[]',
            source_run_id   TEXT,
            policy          TEXT NOT NULL DEFAULT '{}',
            content_hash    TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS screener_runs (
            run_id          TEXT PRIMARY KEY,
            job_id          TEXT,
            status          TEXT NOT NULL,
            as_of           TEXT NOT NULL,
            preset          TEXT NOT NULL DEFAULT 'balanced',
            horizon_min     INTEGER NOT NULL DEFAULT 30,
            interval_min    INTEGER NOT NULL DEFAULT 5,
            positions       INTEGER NOT NULL DEFAULT 5,
            params          TEXT NOT NULL DEFAULT '{}',
            results         TEXT NOT NULL DEFAULT '[]',
            excluded        TEXT NOT NULL DEFAULT '[]',
            summary         TEXT NOT NULL DEFAULT '{}',
            error           TEXT,
            created_at      TEXT NOT NULL,
            finished_at     TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_screener_runs_created ON screener_runs(created_at)",
        """
        CREATE TABLE IF NOT EXISTS feature_pipelines (
            pipeline_id     TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            version         INTEGER NOT NULL DEFAULT 1,
            preset          TEXT NOT NULL DEFAULT 'basic',
            graph           TEXT NOT NULL DEFAULT '{}',
            graph_hash      TEXT NOT NULL DEFAULT '',
            validation      TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_pipelines_hash ON feature_pipelines(graph_hash)",
        """
        CREATE TABLE IF NOT EXISTS feature_pipeline_versions (
            pipeline_id     TEXT NOT NULL,
            version         INTEGER NOT NULL,
            graph           TEXT NOT NULL DEFAULT '{}',
            graph_hash      TEXT NOT NULL DEFAULT '',
            created_at      TEXT NOT NULL,
            PRIMARY KEY (pipeline_id, version),
            FOREIGN KEY(pipeline_id) REFERENCES feature_pipelines(pipeline_id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS experiments (
            experiment_id   TEXT PRIMARY KEY,
            job_id          TEXT,
            dataset         TEXT NOT NULL DEFAULT '',
            algorithm       TEXT NOT NULL DEFAULT 'Ridge',
            status          TEXT NOT NULL,
            config          TEXT NOT NULL DEFAULT '{}',
            preflight       TEXT NOT NULL DEFAULT '{}',
            metrics         TEXT NOT NULL DEFAULT '{}',
            equity          TEXT NOT NULL DEFAULT '[]',
            folds           TEXT NOT NULL DEFAULT '[]',
            cache_stats     TEXT NOT NULL DEFAULT '{}',
            error           TEXT,
            created_at      TEXT NOT NULL,
            started_at      TEXT,
            finished_at     TEXT
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_experiments_created ON experiments(created_at)",
        """
        CREATE TABLE IF NOT EXISTS experiment_trials (
            experiment_id   TEXT NOT NULL,
            trial_number    INTEGER NOT NULL,
            status          TEXT NOT NULL DEFAULT 'complete',
            params          TEXT NOT NULL DEFAULT '{}',
            metrics         TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            PRIMARY KEY (experiment_id, trial_number),
            FOREIGN KEY(experiment_id) REFERENCES experiments(experiment_id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS models (
            model_id        TEXT PRIMARY KEY,
            experiment_id   TEXT,
            name            TEXT NOT NULL,
            algorithm       TEXT NOT NULL,
            dataset         TEXT NOT NULL DEFAULT '',
            status          TEXT NOT NULL DEFAULT 'candidate',
            metrics         TEXT NOT NULL DEFAULT '{}',
            config          TEXT NOT NULL DEFAULT '{}',
            checkpoint      TEXT NOT NULL DEFAULT '{}',
            checkpoint_kind TEXT NOT NULL DEFAULT 'exact',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_models_created ON models(created_at)",
        """
        CREATE TABLE IF NOT EXISTS model_approvals (
            approval_id     TEXT PRIMARY KEY,
            model_id        TEXT NOT NULL,
            kind            TEXT NOT NULL DEFAULT 'paper',
            actor           TEXT NOT NULL,
            reason          TEXT NOT NULL,
            approved        INTEGER NOT NULL DEFAULT 1,
            created_at      TEXT NOT NULL,
            FOREIGN KEY(model_id) REFERENCES models(model_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_approvals_model ON model_approvals(model_id, created_at)",
        """
        CREATE TABLE IF NOT EXISTS replay_sessions (
            session_id      TEXT PRIMARY KEY,
            model_id        TEXT NOT NULL,
            manifest_id     TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'created',
            clock           TEXT,
            start_at        TEXT,
            end_at          TEXT,
            speed           REAL NOT NULL DEFAULT 1.0,
            playing         INTEGER NOT NULL DEFAULT 0,
            account_id      TEXT,
            results         TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS causality_reports (
            run_id          TEXT PRIMARY KEY,
            experiment_id   TEXT,
            job_id          TEXT,
            pass_count      INTEGER NOT NULL DEFAULT 0,
            fail_count      INTEGER NOT NULL DEFAULT 0,
            checks          TEXT NOT NULL DEFAULT '[]',
            created_at      TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS cache_artifacts (
            artifact_id     TEXT PRIMARY KEY,
            kind            TEXT NOT NULL,
            cache_key       TEXT NOT NULL,
            path            TEXT NOT NULL,
            size_bytes      INTEGER NOT NULL DEFAULT 0,
            checksum        TEXT NOT NULL DEFAULT '',
            dtype           TEXT,
            shape           TEXT,
            dependencies    TEXT NOT NULL DEFAULT '[]',
            pins            INTEGER NOT NULL DEFAULT 0,
            lease_until     TEXT,
            hits            INTEGER NOT NULL DEFAULT 0,
            last_hit_at     TEXT,
            created_at      TEXT NOT NULL,
            verified_at     TEXT
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_cache_key ON cache_artifacts(kind, cache_key)",
        "CREATE INDEX IF NOT EXISTS idx_cache_kind ON cache_artifacts(kind, created_at)",
        """
        CREATE TABLE IF NOT EXISTS deployments (
            deployment_id   TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            model_id        TEXT NOT NULL,
            account_id      TEXT,
            universe_id     TEXT,
            status          TEXT NOT NULL DEFAULT 'draft',
            config          TEXT NOT NULL DEFAULT '{}',
            risk_profile_id TEXT,
            last_heartbeat  TEXT,
            runtime         TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
    ],
    # 2 - versioned fee scenarios and the research preset catalogue. A tariff is
    #     a *versioned* assumption: editing it creates a new version, so an old
    #     run can always be explained by the profile it actually used.
    [
        """
        CREATE TABLE IF NOT EXISTS fee_profiles (
            profile_id      TEXT NOT NULL,
            version         INTEGER NOT NULL,
            label           TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'assumption',
            source          TEXT NOT NULL DEFAULT '',
            currency        TEXT NOT NULL DEFAULT 'RUB',
            buy_bps         TEXT NOT NULL DEFAULT '0',
            sell_bps        TEXT NOT NULL DEFAULT '0',
            slippage_buy_bps TEXT NOT NULL DEFAULT '2',
            slippage_sell_bps TEXT NOT NULL DEFAULT '2',
            exchange_buy_bps TEXT,
            exchange_sell_bps TEXT,
            monthly_rub     TEXT,
            rounding        TEXT NOT NULL DEFAULT 'per_fill_half_up_to_kopeck',
            assumptions     TEXT NOT NULL DEFAULT '[]',
            payload         TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            PRIMARY KEY (profile_id, version)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_fee_profiles_created ON fee_profiles(created_at)",
        """
        CREATE TABLE IF NOT EXISTS research_presets (
            preset_id       TEXT PRIMARY KEY,
            version         INTEGER NOT NULL DEFAULT 1,
            label           TEXT NOT NULL,
            aggressive      INTEGER NOT NULL DEFAULT 0,
            family          TEXT NOT NULL DEFAULT 'ranking',
            models          TEXT NOT NULL DEFAULT '[]',
            payload         TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
    ],
    # 2 — сводная матрица «правило × удержание» сохраняется вместе с прогоном:
    # её нельзя восстановить из кандидатов, если кандидатов позже отфильтровали.
    [
        "ALTER TABLE screener_runs ADD COLUMN horizon_table TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE screener_runs ADD COLUMN mode TEXT NOT NULL DEFAULT 'daily'",
    ],
]

OMS_MIGRATIONS: list[list[str]] = [
    # 1 — accounts, orders, fills, ledger, risk, outbox, kill-switch
    [
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_id      TEXT PRIMARY KEY,
            kind            TEXT NOT NULL DEFAULT 'paper',
            name            TEXT NOT NULL,
            currency        TEXT NOT NULL DEFAULT 'RUB',
            mode            TEXT NOT NULL DEFAULT 'paper',
            status          TEXT NOT NULL DEFAULT 'active',
            initial_cash    TEXT NOT NULL DEFAULT '0',
            cash            TEXT NOT NULL DEFAULT '0',
            buying_power    TEXT NOT NULL DEFAULT '0',
            risk_profile_id TEXT NOT NULL DEFAULT 'default',
            bounds          TEXT NOT NULL DEFAULT '{}',
            bcs_link        TEXT NOT NULL DEFAULT '{}',
            live_enabled    INTEGER NOT NULL DEFAULT 0,
            registry_kind   TEXT,
            paper_binding   TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_accounts_kind ON accounts(kind, created_at)",
        """
        CREATE TABLE IF NOT EXISTS risk_profiles (
            profile_id      TEXT PRIMARY KEY,
            name            TEXT NOT NULL,
            version         INTEGER NOT NULL DEFAULT 1,
            limits          TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS instrument_rules (
            instrument_id   TEXT PRIMARY KEY,
            lot_size        INTEGER,
            price_step      TEXT,
            min_price       TEXT,
            max_price       TEXT,
            source          TEXT NOT NULL DEFAULT 'manual-expert',
            updated_at      TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id        TEXT PRIMARY KEY,
            client_order_id TEXT NOT NULL,
            account_id      TEXT NOT NULL,
            instrument_id   TEXT NOT NULL,
            side            TEXT NOT NULL,
            order_type      TEXT NOT NULL DEFAULT 'limit',
            quantity        INTEGER NOT NULL,
            price           TEXT,
            filled_quantity INTEGER NOT NULL DEFAULT 0,
            avg_fill_price  TEXT,
            status          TEXT NOT NULL,
            time_in_force   TEXT NOT NULL DEFAULT 'day',
            reject_reason   TEXT,
            preview         TEXT NOT NULL DEFAULT '{}',
            risk_decision   TEXT NOT NULL DEFAULT '{}',
            source          TEXT NOT NULL DEFAULT 'manual',
            deployment_id   TEXT,
            model_id        TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_client ON orders(account_id, client_order_id)",
        "CREATE INDEX IF NOT EXISTS idx_orders_account ON orders(account_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, created_at)",
        """
        CREATE TABLE IF NOT EXISTS fills (
            fill_id         TEXT PRIMARY KEY,
            order_id        TEXT NOT NULL,
            account_id      TEXT NOT NULL,
            instrument_id   TEXT NOT NULL,
            side            TEXT NOT NULL,
            quantity        INTEGER NOT NULL,
            price           TEXT NOT NULL,
            fee             TEXT NOT NULL DEFAULT '0',
            executed_at     TEXT NOT NULL,
            simulated       INTEGER NOT NULL DEFAULT 0,
            detail          TEXT NOT NULL DEFAULT '{}',
            FOREIGN KEY(order_id) REFERENCES orders(order_id) ON DELETE CASCADE
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_fills_account ON fills(account_id, executed_at)",
        "CREATE INDEX IF NOT EXISTS idx_fills_order ON fills(order_id)",
        """
        CREATE TABLE IF NOT EXISTS ledger_entries (
            entry_id        TEXT PRIMARY KEY,
            account_id      TEXT NOT NULL,
            seq             INTEGER NOT NULL,
            entry_type      TEXT NOT NULL,
            instrument_id   TEXT,
            amount          TEXT NOT NULL DEFAULT '0',
            quantity        INTEGER NOT NULL DEFAULT 0,
            balance_after   TEXT NOT NULL DEFAULT '0',
            reference_id    TEXT,
            created_at      TEXT NOT NULL,
            checksum        TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_seq ON ledger_entries(account_id, seq)",
        "CREATE INDEX IF NOT EXISTS idx_ledger_account ON ledger_entries(account_id, created_at)",
        """
        CREATE TABLE IF NOT EXISTS positions (
            account_id      TEXT NOT NULL,
            instrument_id   TEXT NOT NULL,
            quantity        INTEGER NOT NULL DEFAULT 0,
            avg_price       TEXT NOT NULL DEFAULT '0',
            realized_pnl    TEXT NOT NULL DEFAULT '0',
            updated_at      TEXT NOT NULL,
            PRIMARY KEY (account_id, instrument_id),
            FOREIGN KEY(account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS risk_events (
            event_id        TEXT PRIMARY KEY,
            account_id      TEXT,
            kind            TEXT NOT NULL,
            severity        TEXT NOT NULL DEFAULT 'info',
            message         TEXT NOT NULL,
            detail          TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_risk_events_created ON risk_events(created_at)",
        """
        CREATE TABLE IF NOT EXISTS kill_switches (
            switch_id       TEXT PRIMARY KEY,
            account_id      TEXT,
            scope           TEXT NOT NULL DEFAULT 'account',
            active          INTEGER NOT NULL DEFAULT 1,
            reason          TEXT NOT NULL DEFAULT '',
            actor           TEXT NOT NULL DEFAULT 'manual',
            created_at      TEXT NOT NULL,
            cleared_at      TEXT
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS outbox_intents (
            intent_id       TEXT PRIMARY KEY,
            account_id      TEXT NOT NULL,
            client_order_id TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'pending',
            intent          TEXT NOT NULL DEFAULT '{}',
            attempts        INTEGER NOT NULL DEFAULT 0,
            last_error      TEXT,
            claimed_by      TEXT,
            claimed_at      TEXT,
            broker_ref      TEXT,
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_outbox_client ON outbox_intents(account_id, client_order_id)",
        "CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox_intents(account_id, status)",
        """
        CREATE TABLE IF NOT EXISTS bcs_connections (
            connection_id   TEXT PRIMARY KEY,
            label           TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'unconfigured',
            endpoint        TEXT NOT NULL DEFAULT '',
            credentials_ref TEXT NOT NULL DEFAULT '',
            live_confirmed  INTEGER NOT NULL DEFAULT 0,
            capabilities    TEXT NOT NULL DEFAULT '{}',
            created_at      TEXT NOT NULL,
            updated_at      TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS portfolio_snapshots (
            snapshot_id     TEXT PRIMARY KEY,
            account_id      TEXT NOT NULL,
            as_of           TEXT NOT NULL,
            cash            TEXT NOT NULL DEFAULT '0',
            equity          TEXT NOT NULL DEFAULT '0',
            positions_value TEXT NOT NULL DEFAULT '0',
            detail          TEXT NOT NULL DEFAULT '{}'
        )
        """,
    ],
]

MIGRATIONS: dict[str, list[list[str]]] = {
    "jobs": JOBS_MIGRATIONS,
    "market": MARKET_MIGRATIONS,
    "models": MODELS_MIGRATIONS,
    "oms": OMS_MIGRATIONS,
}
SCHEMA_VERSION: dict[str, int] = {key: len(value) for key, value in MIGRATIONS.items()}
