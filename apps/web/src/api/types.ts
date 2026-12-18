/**
 * Handwritten DTO mirror of the backend API.
 *
 * Kept structurally accurate against the live OpenAPI contract in
 * `docs/api-contract.json` (generated from the running app) and
 * `packages/core/traider/routers/*.py`.
 *
 * Rules used here:
 * - field names are snake_case, exactly as on the wire;
 * - monetary values arrive as exact decimal *strings* (never floats);
 * - timestamps are UTC ISO-8601 strings with a `Z` suffix;
 * - list endpoints return either a bare array or an `{items}` page — the query
 *   layer normalises both via `unwrapItems`;
 * - fields the current backend snapshot does not define are NOT invented here:
 *   a missing value renders as an honest dash instead of a fake one.
 */

/* ------------------------------------------------------------------------- */
/* Error envelope                                                             */
/* ------------------------------------------------------------------------- */

export interface FieldError {
  field: string
  message: string
  code?: string
}

export interface ApiErrorBody {
  code: string
  message: string
  field_errors?: FieldError[]
  retryable?: boolean
  request_id?: string
  details?: Record<string, unknown>
}

export interface ApiErrorEnvelope {
  error: ApiErrorBody
}

/* ------------------------------------------------------------------------- */
/* System                                                                     */
/* ------------------------------------------------------------------------- */

export interface HealthResponse {
  status: string
  version: string
  time: string
}

export interface ReadyCheck {
  name: string
  ok: boolean
  detail?: string
}

export interface ReadyResponse {
  ready: boolean
  checks: ReadyCheck[]
}

export interface Capabilities {
  environment: string
  market: string
  broker: string
  live_trading: boolean
  live_reason: string
  algorithms: string[]
  available_algorithms: string[]
  job_kinds: Record<string, boolean>
  heavy_job_slots: number
  features: Record<string, boolean>
  limits: Record<string, unknown>
}

export interface AlgorithmEntry {
  algorithm_id: string
  label: string
  family: string
  status: 'available' | 'planned' | 'incompatible' | string
  reason: string
  requires: string[]
}

/* ------------------------------------------------------------------------- */
/* Algorithm catalog (typed parameters, tasks, horizons)                     */
/* ------------------------------------------------------------------------- */

export interface AlgorithmParam {
  name: string
  label: string
  kind: 'int' | 'float' | 'bool' | 'enum' | string
  default: unknown
  minimum?: number | null
  maximum?: number | null
  step?: number | null
  options?: string[]
  help?: string
}

export interface AlgorithmTask {
  task: string
  label: string
}

export interface AlgorithmSchema {
  algorithm_id: string
  label: string
  family: string
  task: string
  status: string
  reason: string
  requires: string[]
  dependencies_available: boolean
  missing: string[]
  default_params: Record<string, unknown>
  supported_horizons: number[]
  prediction_horizons: number[]
  observation_intervals: number[]
  param_schema: AlgorithmParam[]
  input_schema?: string
  output_schema?: string
  limitations?: string[]
  supports_resume?: boolean
  artifact_format?: string
}

export interface AlgorithmCatalog {
  total: number
  items: AlgorithmSchema[]
  tasks: AlgorithmTask[]
}

/* ------------------------------------------------------------------------- */
/* Technical indicators (single registry, shared by screener and terminal)    */
/* ------------------------------------------------------------------------- */

export interface IndicatorSpec {
  indicator_id: string
  label: string
  group: string
  panel: 'overlay' | 'oscillator' | string
  units: string
  warmup: number
  params: Record<string, unknown>
  description: string
  bands?: number[]
}

export interface IndicatorGroup {
  group: string
  items: IndicatorSpec[]
}

export interface IndicatorCatalog {
  impl_version: string
  groups: IndicatorGroup[]
  total: number
}

export interface IndicatorSeries {
  indicator_id: string
  label: string
  panel: 'overlay' | 'oscillator' | string
  units: string
  bands: number[]
  values: (number | null)[]
}

export interface IndicatorSeriesResponse {
  manifest_id: string
  instrument_id: string
  interval_min: number
  impl_version: string
  warmup: number
  ts: string[]
  series: IndicatorSeries[]
  requested: string[]
  skipped: string[]
  message: string
}

/* ------------------------------------------------------------------------- */
/* Jobs                                                                      */
/* ------------------------------------------------------------------------- */

export type JobStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'interrupted'

export interface Job {
  job_id: string
  kind: string
  status: JobStatus | string
  weight: 'heavy' | 'light' | string
  priority: number
  progress: number
  stage: string
  message: string
  request: Record<string, unknown>
  result?: Record<string, unknown> | null
  error?: Record<string, unknown> | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
  heartbeat_at?: string | null
  events_url: string
  terminal: boolean
  attempts: number
  idempotency_key?: string | null
  resume_of?: string | null
  cancelled?: boolean
  owner_pid?: number | null
  request_id?: string
  schema_version?: number
}

export interface JobList {
  items: Job[]
  next_cursor?: string | null
  total: number
}

export interface JobSubmitRequest {
  kind: string
  request?: Record<string, unknown>
  priority?: number
}

export interface ResumeResponse {
  job: Job
  resumed_from: string
  note: string
}

export interface JobEvent {
  seq: number
  id: string
  event: string
  data: Record<string, unknown>
  created_at: string
}

/** `GET /api/v1/jobs/{id}/logs` returns `{job_id, logs: [{level, message, created_at}]}`. */
export interface JobLogEntry {
  level: string
  message: string
  created_at: string
}

export interface JobLogs {
  has_training_trace?: boolean
  items: JobLogEntry[]
  next_cursor?: string | null
  total?: number
}

/* ------------------------------------------------------------------------- */
/* Market / catalogue                                                        */
/* ------------------------------------------------------------------------- */

export interface CatalogStatus {
  instruments: number
  updated_at?: string | null
  age_seconds?: number | null
  max_age_seconds: number
  last_run?: Record<string, unknown> | null
}

export interface CoverageStatus {
  partitions: number
  bars: number
  first_day?: string | null
  last_day?: string | null
  updated_at?: string | null
  parquet_partitions: number
  checked_at: string
}

/** `GET /api/v1/market/status` — catalogue freshness and bar coverage. */
export interface MarketStatus {
  status: 'ok' | 'stale' | string
  catalog: CatalogStatus
  coverage: CoverageStatus
  last_closed_bar_at?: string | null
  next_poll_after?: string | null
  reasons: string[]
  source: string
  source_delay_seconds: number
  auto_refresh_enabled: boolean
  pending_sync?: Record<string, unknown> | null
  warnings?: string[]
}

/** `GET /api/v1/catalog/datasets` item. `instruments` is a list of ids. */
export interface DatasetManifest {
  manifest_id: string
  name: string
  symbol: string
  source: string
  interval_min: number
  start_at?: string | null
  end_at?: string | null
  instruments: unknown[]
  bar_count: number
  content_hash: string
  availability: string
  quality: Record<string, unknown>
  coverage: Record<string, unknown>
  created_at: string
  updated_at: string
}

/** `GET /api/datasets/{id}/coverage`. */
export interface DatasetCoverage {
  manifest_id: string
  interval_min: number
  partitions: number
  instruments: number
  bars: number
  first_ts?: string | null
  last_ts?: string | null
  bytes: number
  coverage_rows: number
  gap_days: number
  unavailable_reason?: string | null
  manifest_coverage?: Record<string, unknown>
}

/** `GET /api/datasets/{id}/quality`. */
export interface DatasetQuality {
  manifest_id: string
  dataset_hash: string
  instrument_count: number
  bar_count: number
  min_bars_per_instrument: number
  first_ts?: string | null
  last_ts?: string | null
  interval_min: number
  quality_ok: boolean
  checks: Array<Record<string, unknown>>
  warnings: string[]
  generated_at: string
}

/** Normalised instrument shape used by the UI (`DatasetInstrumentDto`). */
export interface Instrument {
  instrument_id: string
  secid?: string
  symbol?: string
  short_name?: string
  name?: string
  board?: string
  lot_size?: number
  currency?: string
  trading_status?: string
  bars?: number
  first_ts?: string | null
  last_ts?: string | null
}

/** Row of the discovered MOEX catalogue (`GET /api/v1/market/instruments`). */
export interface MarketInstrument {
  instrument_id: string
  secid: string
  short_name: string
  board: string
  currency?: string
  lot_size?: number
  trading_status?: string
  has_bars?: boolean
}

/** Bar as returned by `/api/datasets/{id}/bars` (mapped to `at` by the query). */
export interface Bar {
  at?: string
  ts?: string
  time?: string
  available_at?: string
  open: number | string
  high: number | string
  low: number | string
  close: number | string
  volume?: number | string
}

export interface BarsResponse {
  manifest_id?: string
  instrument_id?: string
  interval_min?: number
  available_at?: string | null
  bars: Bar[]
  next_cursor?: string | null
  returned?: number
  total?: number | null
  cutoff_applied?: boolean
  message?: string
}

/* ------------------------------------------------------------------------- */
/* Cache                                                                     */
/* ------------------------------------------------------------------------- */

export interface CacheStats {
  generated_at: string
  levels: string[]
  total_artifacts: number
  total_bytes: number
  hit_rate: number
  hits: number
  misses: number
  pins: number
  build_seconds: number
  by_level: Record<string, number>
}

export interface CacheArtifact {
  artifact_id: string
  kind: string
  cache_key: string
  size_bytes: number
  dtype?: string | null
  shape?: string | null
  pins: number
  hits: number
  created_at: string
  verified_at?: string | null
  checksum?: string
}

export interface CacheArtifactList {
  items: CacheArtifact[]
  next_cursor?: string | null
  total: number
  levels: string[]
}

export interface CacheVerifyResult {
  checked: number
  ok: boolean
  corrupt: Array<Record<string, unknown>>
  missing: Array<Record<string, unknown>>
}

export interface CacheGcEntry {
  artifact_id: string
  kind: string
  size_bytes: number
  created_at: string
  reasons: string[]
}

export interface CacheGcPreview {
  removable: CacheGcEntry[]
  protected: CacheGcEntry[]
  reclaimable_bytes: number
  count: number
}

export interface CacheGcResult {
  removed: number
  requested: number
  protected: number
}

/* ------------------------------------------------------------------------- */
/* Screener                                                                  */
/* ------------------------------------------------------------------------- */

export type ScreenerPreset = 'balanced' | 'volatile' | 'liquid' | 'intraday' | 'scalp'
export type ScreenerHorizon = 1 | 3 | 5 | 10 | 20 | 30
export type ScreenerMode = 'daily' | 'intraday'
export type ScreenerUniverse = 'history' | 'all' | 'echelon3'

/** `POST /api/screeners/runs` — strict request; only these fields are accepted. */
export interface ScreenerRunRequest {
  interval_min?: number
  horizon_min?: number
  horizon_days?: number | null
  horizons_days?: number[]
  positions?: number
  candidates?: number
  preset?: ScreenerPreset | string
  lookback_days?: number
  min_observations?: number
  max_gap_ratio?: number
  max_staleness_minutes?: number
  capital?: number
  instrument_ids?: string[]
  horizons?: number[]
  /** Intraday holding grid: 15..360 minutes. */
  horizons_min?: number[]
  /** `intraday` forces the position to close inside the same session. */
  mode?: ScreenerMode
  force_session_close?: boolean
  /** Restrict the run to a subset of rules instead of all of them. */
  strategies?: string[]
  as_of?: string
  auto_prepare?: boolean
  universe?: ScreenerUniverse
}

/** 202 response of `POST /api/screeners/runs` — the run is executed in the background. */
export interface ScreenerRunStarted {
  run_id: string
  job_id: string
  status: string
  as_of: string
  events_url: string
  note: string
}

export interface ScreenerCandidate {
  instrument_id: string
  secid?: string
  short_name?: string
  score?: number
  rank?: number | null
  score_components?: Record<string, unknown>
  selection_reason?: string
  horizon_min?: number
  horizon_days?: number | null
  strategy?: string
  net_expectancy?: number
  median_trade_return?: number
  share_positive_windows?: number
  max_drawdown?: number
  turnover?: number
  trade_count?: number
  uncertainty?: number
  liquidity?: number
  horizons?: Record<string, unknown>
  /** Rule × holding matrix: `{ rule: { minutes: { trades, net_expectancy, … } } }`. */
  horizon_table?: Record<string, Record<string, Record<string, unknown>>>
  mode?: string
  train?: Record<string, unknown> | null
  validation?: Record<string, unknown> | null
  test?: Record<string, unknown> | null
  freshness?: {
    bars?: number
    last_ts?: string | null
    last_available_at?: string | null
    interval_min?: number
  }
}

export interface ScreenerRun {
  run_id: string
  job_id?: string | null
  status: 'queued' | 'running' | 'complete' | 'empty' | 'failed' | 'cancelled' | string
  as_of: string
  preset: string
  horizon_min: number
  horizon_days?: number | null
  interval_min: number
  positions: number
  params: Record<string, unknown>
  results: ScreenerCandidate[]
  excluded: Array<Record<string, unknown>>
  summary: Record<string, unknown>
  error?: string | null
  created_at: string
  finished_at?: string | null
  survivorship_bias?: boolean
  events_url?: string | null
  /** Rule × holding matrix, present on intraday runs. */
  horizon_table?: Record<string, Record<string, Record<string, unknown>>>
  mode?: string
}

export interface ScreenerRunList {
  items: ScreenerRun[]
  next_cursor?: string | null
  total?: number
}

/* ------------------------------------------------------------------------- */
/* Fee profiles and research presets                                         */
/* ------------------------------------------------------------------------- */

/** One version of a cost scenario. Rates are decimal strings in basis points. */
export interface FeeProfile {
  profile_id: string
  version: number
  label: string
  status: string
  source: string
  currency: string
  buy_bps: string
  sell_bps: string
  slippage_buy_bps: string
  slippage_sell_bps: string
  exchange_buy_bps?: string | null
  exchange_sell_bps?: string | null
  monthly_rub?: string | null
  rounding: string
  round_trip_bps: number
  /** `true` only when an operator confirmed the contract, never by default. */
  is_confirmed_tariff: boolean
  assumptions?: string[]
  created_at?: string | null
}

export interface FeeProfileList {
  items: FeeProfile[]
  active: FeeProfile
  note: string
}

export interface FeeProfileRequest {
  label: string
  status?: string
  buy_bps?: string
  sell_bps?: string
  slippage_bps?: string
  slippage_buy_bps?: string
  slippage_sell_bps?: string
  exchange_buy_bps?: string | null
  exchange_sell_bps?: string | null
  monthly_rub?: string | null
  profile_id?: string
}

export interface FeePreviewRequest {
  buy_bps?: string
  sell_bps?: string
  slippage_bps?: string
  slippage_buy_bps?: string
  slippage_sell_bps?: string
  buy_notional?: string
  sell_notional?: string
  price?: string
  monthly_rub?: string | null
  exchange_buy_bps?: string | null
  exchange_sell_bps?: string | null
}

export interface FeePreviewLeg {
  side: string
  reference_price: string
  quantity: number
  notional: string
  broker: string
  exchange: string
  slippage: string
  costs: string
  cash_delta: string
  costs_bps: string
  excluded_unconfirmed: string[]
}

export interface FeePreview {
  profile: Record<string, unknown>
  legs: FeePreviewLeg[]
  total_costs: string
  total_turnover: string
  costs_bps_of_turnover: string
  monthly_rub: string | null
  cash_change: string
  excluded_unconfirmed: string[]
  scenario_only: boolean
  note: string
}

export interface ResearchPreset {
  preset_id: string
  label: string
  aggressive: boolean
  family: string
  models: string[]
  available: boolean
  unavailable_reason: string
  principle: string
  rebalance_bars: number
  position_cap: number
  gross_cap: number
  max_positions: number
  risk_per_trade: number
  daily_loss_trigger: number
  drawdown_trigger: number
  turnover_daily_cap: number
  edge_buffer_bps: number
  bar_min: number
  horizon_bars: number
  stop_atr: number
  take_atr: number
  payload: Record<string, unknown>
}

export interface ResearchPresetList {
  spec_version: number
  ui_default: string
  items: ResearchPreset[]
  note: string
}

/* ------------------------------------------------------------------------- */
/* Research protocol and the three verdicts                                  */
/* ------------------------------------------------------------------------- */

export interface ProtocolHistory {
  first_ts?: string | null
  last_ts?: string | null
  months: number
  trading_days: number
  instruments: number
  bars: number
  min_pre_holdout_months: number
  holdout_months: number
  required_months: number
  sufficient: boolean
  deficit_months: number
  message: string
  next_steps: string[]
}

export interface ProtocolAttempts {
  limit: number
  used: number
  remaining: number
  exhausted: boolean
  attempts: Array<{ kind: string; id: string; status: string; counted: boolean }>
  note: string
}

export interface ResearchProtocol {
  protocol_version: string
  title: string
  status: string
  goal: {
    metric: string
    operator: string
    threshold_fraction: number
    holdout_months: number
    timezone: string
    monthly_rate_reference: number
  }
  history: ProtocolHistory
  protocol: Record<string, unknown>
  stress: Array<Record<string, unknown>>
  attempts: ProtocolAttempts
  limits: Record<string, unknown>
  note: string
}

export type Verdict = 'pass' | 'fail' | 'insufficient'

export interface VerdictBlock {
  verdict: Verdict
  label: string
  reason?: string
  reasons?: string[]
}

export interface ResearchVerdicts {
  protocol_version: string
  target: { operator: string; return_fraction: number; months: number; note: string }
  correctness: VerdictBlock
  goal: VerdictBlock
  paper_readiness: VerdictBlock
  net_pnl_pct: number | null
  max_drawdown: number | null
  history_sufficient: boolean
  attempts: ProtocolAttempts
  note: string
}

/* ------------------------------------------------------------------------- */
/* Research: preflight, experiments, models                                   */
/* ------------------------------------------------------------------------- */

/** Basis points accepted as a decimal string; ``undefined`` means "use default". */
export type Bps = string | number | undefined


export interface PreflightRequest {
  auto_training?: boolean
  budget?: 'quick' | 'standard' | 'deep'
  device?: 'auto' | 'cpu' | 'cuda'
  dataset: string
  algorithms: string[]
  preset?: string
  feature_ids?: string[]
  feature_selection?: string
  n_folds?: number
  horizon_bars?: number
  embargo_bars?: number
  test_fraction?: number
  risk_profile?: string
  capital?: string
  /** Independent sides: 0 bps buy is an assumption, 3 bps sell is the parameter. */
  buy_bps?: Bps
  sell_bps?: Bps
  /** Legacy symmetric rate; never sent together with buy_bps/sell_bps. */
  commission_bps?: number
  slippage_bps?: number
  slippage_buy_bps?: Bps
  slippage_sell_bps?: Bps
  graph?: FeatureGraph | null
  interval_min?: number
  /**
   * Research preset id from `GET /api/v1/research/presets`. The server resolves
   * its limits itself and rejects an explicit `risk_limits` that widens them,
   * so the form cannot invent a larger position or gross cap.
   */
  active_research?: boolean
  research_preset?: string
  /** Instruments per step; the preset narrows it, never widens it. */
  top_k?: number
  /** Model parameters from the catalog schema (typed, never free-form JSON). */
  params?: Record<string, unknown>
}

export interface PreflightIssue {
  code?: string
  message: string
  field?: string
  hint?: string
  severity?: string
}

export interface PreflightCheck {
  name: string
  ok: boolean
  detail?: string
}

/** `POST /api/v1/research/preflight`. */
export interface PreflightResponse {
  automatic?: { features: string[]; params: Record<string, unknown>; horizon_bars: number; folds: number; interval_min: number }
  ready: boolean
  errors: PreflightIssue[]
  warnings: PreflightIssue[]
  cache_estimate: {
    rows?: number
    features?: number
    folds?: number
    algorithms?: number
    estimated_bytes?: number
    estimated_megabytes?: number
    by_level?: Record<string, number>
    row_bytes_estimate?: number
    interval_min?: number
    note?: string
  }
  effective_config: Record<string, unknown>
  config_hash: string
  dependencies: Record<string, boolean>
  graph_validation: Record<string, unknown>
  checks: PreflightCheck[]
  dataset: {
    manifest_id?: string
    dataset_hash?: string
    instrument_count?: number
    bar_count?: number
    min_bars_per_instrument?: number
    coverage_ratio?: number
    first_ts?: string | null
    last_ts?: string | null
    interval_min?: number
    quality_ok?: boolean
  }
  /**
   * Present when the request named a research preset: what the server applied
   * and what it had to clamp. The run is the hypothesis it claims to be.
   */
  research_preset?: {
    preset_id: string
    applied: boolean
    resolved_limits: Record<string, number>
    top_k: number
    blockers: string[]
    notes?: string[]
    preset: Record<string, unknown> | null
  }
}

/** Value stored in `jobs.result` by the `train_experiment` handler. */
export interface TrainResult {
  experiment_id: string
  run_id?: string
  dataset?: string
  dataset_hash?: string
  graph_hash?: string
  algorithms?: string[]
  effective_config?: Record<string, unknown>
  folds?: ExperimentFold[]
  cv?: Record<string, unknown>
  test?: Record<string, unknown>
  benchmarks?: Record<string, unknown>
  models?: Array<Record<string, unknown>>
  trials?: Array<Record<string, unknown>>
  checkpoints?: Record<string, unknown>
  causality?: Record<string, unknown>
  cache_stats?: Record<string, unknown>
  warnings?: string[]
  metrics_note?: string
}

/** Derived experiment row for the Lab history (built from `jobs`). */
export interface Experiment {
  experiment_id: string
  job_id?: string | null
  dataset?: string
  algorithm?: string
  status: string
  metrics?: ExperimentMetrics
  equity?: EquityPoint[]
  folds?: ExperimentFold[]
  cache_stats?: Record<string, unknown>
  causality?: Record<string, unknown> | null
  error?: string | ApiErrorBody | null
  created_at: string
  started_at?: string | null
  finished_at?: string | null
}

export interface ExperimentMetrics {
  net_pnl?: string
  gross_pnl?: string
  max_drawdown?: string
  max_drawdown_ratio?: number | string
  turnover?: string
  trades?: number
  trade_count?: number
  hit_rate?: number | string
  sharpe?: number | string
  coverage_ratio?: number | string
  benchmark_return?: string | number | null
  validation?: Record<string, string | number | null>
  test?: Record<string, unknown>
  [key: string]: unknown
}

export interface EquityPoint {
  at: string
  equity: string | number
  benchmark?: string | number | null
  drawdown?: string | number | null
  segment?: 'validation' | 'test' | string
}

export interface ExperimentFold {
  fold?: number
  fold_index?: number
  train_start?: string
  train_end?: string
  validation_start?: string
  validation_end?: string
  test_start?: string
  test_end?: string
  purge_min?: number
  embargo_min?: number
  metrics?: ExperimentMetrics
  equity_points?: number
  trades?: number
  scaler_id?: string
  n_train?: number
  n_validation?: number
}

export interface ExperimentList {
  items: Experiment[]
  next_cursor?: string | null
  total?: number
}

export interface ModelCheckpointSummary {
  kind: string
  has_weights: boolean
  features: string[]
  dataset_hash: string
  graph_hash: string
  scaler_id: string
  note: string
}

export interface ModelMetrics {
  cv: Record<string, unknown>
  test: Record<string, unknown>
  benchmarks: Record<string, unknown>
}

export interface Model {
  model_id: string
  experiment_id?: string | null
  name: string
  algorithm: string
  dataset: string
  status: 'candidate' | 'validated' | 'rejected' | 'approved_paper' | 'paper_champion' | 'suspended' | string
  checkpoint_kind: string
  metrics: ModelMetrics
  config: Record<string, unknown>
  checkpoint: ModelCheckpointSummary
  created_at: string
  updated_at: string
  approvals: ModelApproval[]
  warnings: string[]
}

export interface ModelApproval {
  approval_id?: string
  model_id?: string
  kind?: string
  actor: string
  reason: string
  approved: boolean
  created_at: string
}

export interface ModelList {
  items: Model[]
  next_cursor?: string | null
  total?: number
}

/** `POST /api/models/{id}/validate` response. */
export interface ModelValidationReport {
  model_id?: string
  passed: boolean
  checks: Array<{ name: string; passed: boolean; detail?: string }>
  blockers: string[]
  warnings: string[]
  validated_at: string
  note: string
}

export interface ChampionInfo {
  model_id?: string | null
  name?: string | null
  algorithm?: string | null
  since?: string | null
  metrics?: ModelMetrics | null
  note: string
}

export interface SuspendInfo {
  model_id: string
  status: string
  reason: string
  suspended_at: string
}

/* ------------------------------------------------------------------------- */
/* Accounts, portfolio, trading                                              */
/* ------------------------------------------------------------------------- */

export interface Account {
  account_id: string
  kind: 'paper' | 'registry' | string
  name: string
  currency: string
  mode: string
  status: string
  initial_cash: string
  cash: string
  buying_power: string
  risk_profile_id: string
  bounds: Record<string, unknown>
  bcs_link: Record<string, unknown>
  live_enabled: boolean
  registry_kind?: string | null
  paper_binding?: Record<string, unknown> | null
  created_at: string
  updated_at: string
}

export interface AccountList {
  items: Account[]
  next_cursor?: string | null
  total: number
}

/** One row of `GET /api/v1/accounts/summary`. */
export interface AccountSummary {
  account_id: string
  name: string
  kind: string
  mode: string
  currency: string
  cash: string
  equity: string
  positions_value: string
  realized_pnl: string
  positions_count: number
  as_of: string
}

export interface AccountSummaryList {
  items: AccountSummary[]
  currencies: string[]
  note: string
}

export interface Position {
  instrument_id: string
  symbol?: string
  quantity: number
  avg_price: string
  book_value: string
  realized_pnl?: string
  updated_at?: string
}

export interface Portfolio {
  account_id?: string
  as_of?: string | null
  cash?: string
  equity?: string
  buying_power?: string
  positions_value?: string
  realized_pnl?: string
  positions?: Position[]
  book_value_total?: string
  note?: string
}

export interface RiskProfile {
  profile_id: string
  name: string
  version?: number
  limits?: Record<string, unknown>
  created_at?: string
}

export interface CreateAccountRequest {
  name: string
  initial_cash: string
  risk_profile_id: string
  currency?: string
}

export interface OrderPreviewRequest {
  account_id: string
  instrument_id: string
  side: 'buy' | 'sell'
  quantity: number
  order_type: 'market' | 'limit'
  price?: string | null
  reference_price?: string | null
  time_in_force?: string
  expert?: boolean
}

export interface RiskCheck {
  name: string
  ok: boolean
  detail?: string
}

export interface RiskLimits {
  max_position_weight?: number
  max_gross_exposure?: number
  max_positions?: number
  stop_loss_pct?: number
  [key: string]: unknown
}

/** `decision` block of `POST /api/accounts/orders/preview`. */
export interface OrderRiskDecision {
  allowed: boolean
  reasons: string[]
  warnings?: string[]
  checks: RiskCheck[]
  resolved_price?: string | null
  lot_size?: number
  quantity?: number
  requested_quantity?: number
  estimated_notional?: string
  estimated_fee?: string
  cash_impact?: string
  projected_exposure?: string
  projected_weight?: string
  projected_positions?: number
  capital?: string
  cash?: string
  buying_power?: string
  day_realized_pnl?: string
  limits?: RiskLimits | null
  expert_override?: boolean
}

export interface OrderPreview {
  preview_id: string
  allowed: boolean
  reasons: string[]
  warnings: string[]
  decision: OrderRiskDecision
  order: Record<string, unknown>
  note?: string
}

export interface OrderSubmitRequest {
  account_id: string
  client_order_id: string
  preview_id: string
  instrument_id: string
  side: 'buy' | 'sell'
  quantity: number
  order_type: 'market' | 'limit'
  price?: string | null
  reference_price?: string | null
  time_in_force?: string
  expert?: boolean
  deployment_id?: string | null
  model_id?: string | null
}

export interface Order {
  order_id: string
  client_order_id: string
  account_id: string
  instrument_id: string
  symbol?: string
  side: 'buy' | 'sell' | string
  order_type: string
  quantity: number
  remaining_quantity: number
  price?: string | null
  filled_quantity: number
  avg_fill_price?: string | null
  status: string
  time_in_force: string
  reject_reason?: string | null
  source?: string
  deployment_id?: string | null
  model_id?: string | null
  created_at: string
  updated_at: string
}

export interface OrderList {
  items: Order[]
  next_cursor?: string | null
  total: number
}

export interface LedgerEntry {
  entry_id: string
  account_id: string
  seq: number
  entry_type: string
  instrument_id?: string | null
  amount: string
  quantity: number
  balance_after: string
  reference_id?: string | null
  created_at: string
  checksum: string
}

export interface LedgerList {
  items: LedgerEntry[]
  next_cursor?: string | null
  total: number
  note: string
}

/** `GET /api/accounts/{id}/ledger/verify`. */
export interface LedgerVerifyResult {
  account_id: string
  ok: boolean
  entries_checked: number
  chain_ok: boolean
  first_bad_seq?: number | null
  first_bad_reason?: string
  mismatches: number
  cash_from_ledger: string
  cash_recorded: string
  cash_matches: boolean
  genesis_checksum: string
  note: string
}

export interface ReconcileFinding {
  check: string
  ok: boolean
  severity: string
  detail: string
  manual_action?: string
}

/** `GET /api/accounts/{id}/reconcile`. */
export interface ReconcileReport {
  account_id: string
  ok: boolean
  as_of: string
  findings: ReconcileFinding[]
  cash_recorded: string
  cash_from_ledger: string
  positions_book_value: string
  equity_book: string
  unapplied_intents: number
  report_only: boolean
  note: string
}

/** `POST /api/risk/kill-switch` response (`KillSwitchDto`). */
export interface KillSwitchResult {
  switch_id: string
  account_id?: string | null
  scope: string
  active: boolean
  reason: string
  actor: string
  created_at: string
  cleared_at?: string | null
}

/* ------------------------------------------------------------------------- */
/* Simulations / replay                                                      */
/* ------------------------------------------------------------------------- */

export interface ReplaySession {
  session_id: string
  model_id: string
  manifest_id: string
  status: 'created' | 'playing' | 'paused' | 'finished' | 'stopped' | string
  playing: boolean
  clock: string
  virtual_clock?: string
  start: string
  end: string
  interval_min: number
  speed: number
  account_id: string
  instrument_ids: string[]
  bars_visible: number
  results?: Record<string, unknown>
  created_at: string
  updated_at: string
  detail: Record<string, unknown>
}

export interface ReplayCreateRequest {
  dataset: string
  start: string
  end: string
  model_id?: string
  account_id?: string
  interval_min?: number
  speed?: number
  instrument_ids?: string[]
}

export type ReplayAction = 'play' | 'pause' | 'step' | 'speed' | 'reset' | 'stop'

export interface ReplayControlRequest {
  action: ReplayAction
  speed?: number
}

export interface ReplayBars {
  rows?: Array<Record<string, unknown>>
  count: number
  withheld: number
  warning?: string
  truncated?: boolean
}

export interface ReplayControlResponse {
  session: ReplaySession
  bars: ReplayBars
  rule: string
}

export interface SimulationRequest {
  instrument_id: string
  dataset: string
  signals?: number[] | null
  entry_threshold?: number
  capital?: string
  commission_bps?: number
  slippage_bps?: number
  max_participation?: number
  lot?: number
  stop_loss_pct?: number
  take_profit_pct?: number
}

export interface SimulationMetrics {
  initial_cash: string
  final_equity: string
  net_pnl: string
  net_pnl_pct: number
  max_drawdown: number
  turnover: number
  trade_count: number
  skipped_count: number
  steps: number
  fill_rate: number
}

export interface SimulationTrade {
  instrument_id: string
  side: string
  quantity: number
  price: string
  notional: string
  cost: string
  executed_at: string
  reason: string
}

export interface SimulationPoint {
  step: number
  equity?: number
  drawdown?: number
}

export interface SimulationResponse {
  instrument_id: string
  dataset: string
  dataset_hash: string
  bars: number
  metrics: SimulationMetrics
  equity: SimulationPoint[]
  drawdown: SimulationPoint[]
  trades: SimulationTrade[]
  skipped: Array<Record<string, unknown>>
  costs: Record<string, unknown>
  warnings: string[]
  scope: string
  generated_at: string
}

export interface SimulationScope {
  scope: string
  supported_instruments: number
  multi_instrument: {
    supported: boolean
    reason: string
    alternatives: string[]
  }
  execution_model: string
  tie_break: string
  experiments_available: number
}

/* ------------------------------------------------------------------------- */
/* Deployments / feature graphs                                              */
/* ------------------------------------------------------------------------- */

export interface Deployment {
  deployment_id: string
  name: string
  model_id: string
  account_id?: string | null
  universe_id?: string | null
  status: string
  config: Record<string, unknown>
  risk_profile_id?: string | null
  last_heartbeat?: string | null
  runtime?: Record<string, unknown> | null
  created_at: string
  updated_at: string
}

export interface DeploymentList {
  items: Deployment[]
  next_cursor?: string | null
  total: number
  automatic_worker?: Record<string, unknown> | null
  note?: string
}

/** Canonical feature-graph node kinds accepted by the backend validator. */
export type FeatureGraphNodeKind =
  | 'Source'
  | 'Resample'
  | 'Indicators'
  | 'Normalize'
  | 'Assemble'
  | 'ModelInput'
  | 'Label'
  | string

export interface FeatureGraphNode {
  node_id: string
  kind: FeatureGraphNodeKind
  label?: string
  params?: Record<string, unknown>
  warmup?: number | null
  inputs?: string[]
  units?: string
}

export interface FeatureGraphEdge {
  from: string
  to: string
  units?: string
}

export interface FeatureGraph {
  preset?: string
  version?: number
  nodes: FeatureGraphNode[]
  edges: FeatureGraphEdge[]
}

export interface FeatureGraphValidationIssue {
  node_id?: string
  code?: string
  severity?: 'error' | 'warning' | string
  message: string
}

export interface FeatureGraphValidation {
  ok: boolean
  label_isolated: boolean
  graph_hash: string
  warmup: number
  order: string[]
  feature_ids: string[]
  errors: FeatureGraphValidationIssue[]
  warnings: FeatureGraphValidationIssue[]
}

export interface FeatureCatalogItem {
  feature_id: string
  description?: string
  units?: string
  warmup?: number
  preset?: string
  source?: string
  inputs?: string[]
  causal?: boolean
  params?: Record<string, unknown>
}

export interface FeatureCatalog {
  impl_version: string
  presets: string[]
  total: number
  items: FeatureCatalogItem[]
  note: string
  graph_presets?: FeatureGraphPreset[]
}

/** A feature preset offered by the backend (`/api/v1/catalog/features` → `presets`). */
export interface FeatureGraphPreset {
  preset_id: string
  label: string
  description?: string
  feature_ids?: string[]
  graph?: FeatureGraph
}

export interface GraphRunResponse {
  manifest_id: string
  dataset_hash: string
  graph_hash: string
  preset: string
  rows: number
  instruments: number
  feature_ids: string[]
  warmup: number
  columns: string[]
  preview: Array<Record<string, unknown>>
  validation: FeatureGraphValidation
  labels?: Record<string, unknown> | null
  cache: Record<string, unknown>
}

export interface Pipeline {
  pipeline_id: string
  name: string
  version: number
  preset: string
  graph_hash: string
  graph: FeatureGraph
  validation: FeatureGraphValidation
  created_at: string
  updated_at: string
}

export interface PipelineList {
  items: Pipeline[]
  next_cursor?: string | null
  total: number
}

/* ------------------------------------------------------------------------- */
/* Renderers & horizon validation (read-only helpers)                        */
/* ------------------------------------------------------------------------- */

/** `GET /api/renderers` item — a fixed, server-defined chart renderer. */
export interface Renderer {
  renderer_id: string
  title: string
  description: string
  available: boolean
  kind: string
  source: string
  fields: string[]
  x?: string | null
  series?: string[]
}

export interface RendererList {
  items: Renderer[]
  total: number
  note?: string
}

/** `GET /api/renderers/{id}/schema` — what the renderer accepts and returns. */
export interface RendererSchema {
  renderer_id: string
  title: string
  query: Record<string, unknown>
  response: Record<string, unknown>
}

/** `POST /api/renderers/equity/query` — exactly one of the references is needed. */
export interface EquityQueryRequest {
  experiment_id?: string | null
  job_id?: string | null
  run_id?: string | null
  limit?: number
}

export interface EquityQueryResponse {
  renderer_id?: string
  experiment_id: string
  available: boolean
  reason?: string
  points: Array<Record<string, unknown>>
  returned?: number
  metrics?: Record<string, unknown>
}

/** `POST /api/horizons/validate` — purge/embargo arithmetic before a run. */
export interface HorizonValidateRequest {
  interval_min?: number
  horizon_min?: number | null
  horizon_bars?: number | null
  embargo_bars?: number
  n_folds?: number
  test_fraction?: number
  dataset?: string | null
}

export interface HorizonBlocker {
  code?: string
  message?: string
}

export interface HorizonFoldInfo {
  fold_index?: number
  n_train?: number
  n_validation?: number
  train_start?: string
  train_end?: string
  validation_end?: string
}

export interface HorizonValidateResponse {
  ok: boolean
  interval_min: number
  horizon_bars: number
  horizon_min: number
  purge_minutes: number
  embargo_minutes: number
  embargo_bars: number
  n_folds: number
  test_fraction: number
  supported_horizons: number[]
  supported: boolean
  dataset?: string | null
  folds?: HorizonFoldInfo[]
  warnings?: string[]
  blockers?: HorizonBlocker[]
  note?: string
}

/* ------------------------------------------------------------------------- */
/* Universes                                                                 */
/* ------------------------------------------------------------------------- */

export interface UniverseBuildRequest {
  run_id: string
  name?: string | null
  positions?: number | null
  candidates?: number | null
  exclude?: string[]
  as_of?: string | null
}

export interface UniverseMember {
  instrument_id: string
  secid?: string
  short_name?: string
  score?: number
  rank?: number
  selection_reason?: string
  strategy?: string
  horizon_min?: number
  net_expectancy?: number
  max_drawdown?: number
  trade_count?: number
}

export interface Universe {
  universe_id: string
  name: string
  as_of: string
  size: number
  k_candidates: number
  members: UniverseMember[]
  source_run_id?: string | null
  policy: Record<string, unknown>
  content_hash: string
  created_at: string
  warnings?: string[]
}

/* ------------------------------------------------------------------------- */
/* Typed path map (kept for generated-contract compatibility)                */
/* ------------------------------------------------------------------------- */

type JsonOk<T, S extends number = 200> = {
  responses: { [K in S]: { content: { 'application/json': T } } }
}

type JsonBody<T, R> = { requestBody: { content: { 'application/json': T } } } & R

/** Minimal typed route map — extended as the generated spec lands. */
export interface ApiPaths {
  '/health': { get: JsonOk<HealthResponse> }
  '/ready': { get: JsonOk<ReadyResponse> }
  '/api/capabilities': { get: JsonOk<Capabilities> }
  '/api/algorithms': { get: JsonOk<AlgorithmEntry[]> }
  '/api/v1/catalog/algorithm-schemas': { get: JsonOk<AlgorithmCatalog> }

  '/api/v1/jobs': {
    get: JsonOk<JobList>
    post: JsonBody<JobSubmitRequest, JsonOk<Job, 202>>
  }
  '/api/v1/jobs/active': { get: JsonOk<Job[]> }
  '/api/v1/jobs/{job_id}': { get: JsonOk<Job>; delete: JsonOk<void, 204> }
  '/api/v1/jobs/{job_id}/snapshot': { get: JsonOk<Job> }
  '/api/v1/jobs/{job_id}/cancel': { post: JsonOk<Job> }
  '/api/v1/jobs/{job_id}/resume': { post: JsonOk<ResumeResponse, 202> }
  '/api/v1/jobs/{job_id}/logs': { get: JsonOk<JobLogs> }

  '/api/v1/market/status': { get: JsonOk<MarketStatus> }
  '/api/v1/market/sync': { post: JsonBody<Record<string, unknown>, JsonOk<Job, 202>> }
  '/api/v1/market/discovery': { post: JsonBody<Record<string, unknown>, JsonOk<Job, 202>> }

  '/api/v1/catalog/datasets': { get: JsonOk<{ items: DatasetManifest[]; total: number }> }
  '/api/v1/catalog/instruments': { get: JsonOk<{ items: Instrument[]; total: number }> }
  '/api/v1/catalog/risk-profiles': { get: JsonOk<RiskProfile[]> }
  '/api/v1/catalog/features': { get: JsonOk<FeatureCatalog> }
  '/api/v1/catalog/indicators': { get: JsonOk<IndicatorCatalog> }

  '/api/datasets/{manifest_id}/coverage': { get: JsonOk<DatasetCoverage> }
  '/api/datasets/{manifest_id}/quality': { get: JsonOk<DatasetQuality> }
  '/api/datasets/{manifest_id}/instruments': { get: JsonOk<{ items: Instrument[]; total: number }> }
  '/api/datasets/{manifest_id}/bars': { get: JsonOk<{ items: Bar[]; returned: number }> }
  '/api/datasets/{manifest_id}/indicators': { get: JsonOk<IndicatorSeriesResponse> }

  '/api/v1/cache/stats': { get: JsonOk<CacheStats> }
  '/api/v1/cache/verify': { get: JsonOk<CacheVerifyResult> }
  '/api/v1/cache/gc/preview': { get: JsonOk<CacheGcPreview> }
  '/api/v1/cache/gc': { post: JsonOk<CacheGcResult> }
  '/api/v1/catalog/cache-artifacts': { get: JsonOk<CacheArtifactList> }

  '/api/screeners/runs': {
    get: JsonOk<ScreenerRunList>
    post: JsonBody<ScreenerRunRequest, JsonOk<ScreenerRunStarted, 202>>
  }
  '/api/screeners/runs/{run_id}': { get: JsonOk<ScreenerRun> }

  '/api/v1/research/preflight': { post: JsonBody<PreflightRequest, JsonOk<PreflightResponse>> }

  '/api/models': { get: JsonOk<ModelList> }
  '/api/models/{model_id}': { get: JsonOk<Model> }
  '/api/models/{model_id}/validate': { post: JsonOk<ModelValidationReport> }
  '/api/models/{model_id}/approvals': { post: JsonOk<ModelApproval, 201> }
  '/api/models/{model_id}/paper-champion': { post: JsonOk<ChampionInfo> }
  '/api/models/{model_id}/suspend': { post: JsonOk<SuspendInfo> }

  '/api/accounts': { get: JsonOk<AccountList> }
  '/api/accounts/{account_id}': { get: JsonOk<Account> }
  '/api/v1/accounts/summary': { get: JsonOk<AccountSummaryList> }
  '/api/accounts/{account_id}/positions': { get: JsonOk<{ items: Position[] }> }
  '/api/accounts/{account_id}/orders': { get: JsonOk<OrderList> }
  '/api/accounts/{account_id}/ledger': { get: JsonOk<LedgerList> }
  '/api/accounts/{account_id}/ledger/verify': { get: JsonOk<LedgerVerifyResult> }
  '/api/accounts/{account_id}/reconcile': { get: JsonOk<ReconcileReport> }
  '/api/accounts/orders/preview': { post: JsonBody<OrderPreviewRequest, JsonOk<OrderPreview>> }
  '/api/accounts/orders': { post: JsonBody<OrderSubmitRequest, JsonOk<Order, 201>> }
  '/api/orders/{order_id}/cancel': { post: JsonOk<Order> }
  '/api/risk/kill-switch': { post: JsonBody<{ account_id?: string; reason: string; scope?: string }, JsonOk<KillSwitchResult, 201>> }

  '/api/simulations': { get: JsonOk<SimulationScope>; post: JsonBody<SimulationRequest, JsonOk<SimulationResponse, 201>> }

  '/api/v1/replay/sessions': {
    get: JsonOk<ReplaySession[]>
    post: JsonBody<ReplayCreateRequest, JsonOk<ReplaySession, 201>>
  }
  '/api/v1/replay/{session_id}': { get: JsonOk<ReplaySession> }
  '/api/v1/replay/{session_id}/control': { post: JsonBody<ReplayControlRequest, JsonOk<ReplayControlResponse>> }

  '/api/feature-graphs/validate': { post: JsonBody<{ graph: FeatureGraph }, JsonOk<FeatureGraphValidation>> }
  '/api/datasets/{manifest_id}/feature-graphs/run': {
    post: JsonBody<{ graph?: FeatureGraph; preset?: string; horizon_bars?: number; preview_rows?: number }, JsonOk<GraphRunResponse>>
  }
  '/api/v1/feature-pipelines': {
    get: JsonOk<PipelineList>
    post: JsonBody<{ name: string; graph: FeatureGraph; preset?: string }, JsonOk<Pipeline, 201>>
  }
  '/api/v1/feature-pipelines/{pipeline_id}': { get: JsonOk<Pipeline> }
  '/api/v1/feature-pipelines/{pipeline_id}/versions': { post: JsonOk<Pipeline, 201> }

  '/api/universes/build': { post: JsonBody<UniverseBuildRequest, JsonOk<Universe, 201>> }
  '/api/v1/deployments': { get: JsonOk<DeploymentList> }
  '/api/v1/deployments/{deployment_id}/{action}': { post: JsonOk<Deployment> }

  '/api/renderers': { get: JsonOk<RendererList> }
  '/api/renderers/{renderer_id}/schema': { get: JsonOk<RendererSchema> }
  '/api/renderers/equity/query': { post: JsonBody<EquityQueryRequest, JsonOk<EquityQueryResponse>> }
  '/api/horizons/validate': { post: JsonBody<HorizonValidateRequest, JsonOk<HorizonValidateResponse>> }
}

/** Collection responses that may be either a bare array or an `items` page. */
export function unwrapItems<T>(payload: T[] | { items?: T[] } | null | undefined): T[] {
  if (Array.isArray(payload)) return payload
  if (payload && Array.isArray(payload.items)) return payload.items
  return []
}
