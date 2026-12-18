/**
 * Vue Query composables — ALL server state lives here.
 *
 * Conventions:
 * - one composable per resource, returning the standard `useQuery` result;
 * - collection endpoints are normalised to `{items}` here because the backend
 *   returns a mix of bare arrays, `{items}` pages and `{job_id, logs}` objects;
 * - a 404/501 is not a crash: `isContractUnavailable` lets a view render an
 *   honest "этот контракт ещё не опубликован" panel instead of fake data;
 * - DTOs are mapped to the shapes the UI needs (e.g. `bars.items[] → bars[]`,
 *   `instruments.items[] → Instrument[]`), never invented.
 */

import { computed, type Ref } from 'vue'
import { useMutation, useQuery, useQueryClient, type UseQueryReturnType } from '@tanstack/vue-query'
import { apiGet, apiPost, ApiError } from './client'
import { unwrapItems } from './types'
import type {
  Account,
  AccountList,
  AccountSummaryList,
  AlgorithmEntry,
  AlgorithmCatalog,
  ApiPaths,
  Bar,
  BarsResponse,
  CacheArtifactList,
  CacheStats,
  Capabilities,
  DatasetCoverage,
  DatasetManifest,
  DatasetQuality,
  DeploymentList,
  Experiment,
  ExperimentFold,
  ExperimentList,
  ExperimentMetrics,
  FeatureCatalog,
  FeatureGraphPreset,
  FeePreview,
  FeePreviewRequest,
  FeeProfile,
  FeeProfileList,
  FeeProfileRequest,
  HealthResponse,
  HorizonValidateRequest,
  HorizonValidateResponse,
  IndicatorCatalog,
  IndicatorSeriesResponse,
  Instrument,
  MarketInstrument,
  Job,
  JobList,
  JobLogs,
  LedgerList,
  MarketStatus,
  Model,
  ModelList,
  OrderList,
  PipelineList,
  Portfolio,
  Position,
  PreflightRequest,
  PreflightResponse,
  ReadyResponse,
  RendererList,
  RendererSchema,
  ReplaySession,
  ResearchPresetList,
  ResearchProtocol,
  ResearchVerdicts,
  RiskProfile,
  ScreenerRun,
  ScreenerRunList,
  SimulationScope,
} from './types'

/* ------------------------------------------------------------------------- */
/* Query keys                                                                */
/* ------------------------------------------------------------------------- */

export const queryKeys = {
  health: ['health'] as const,
  ready: ['ready'] as const,
  capabilities: ['capabilities'] as const,
  algorithms: ['algorithms'] as const,
  algorithmCatalog: ['algorithms', 'catalog'] as const,
  marketStatus: ['market', 'status'] as const,
  datasets: ['datasets'] as const,
  datasetCoverage: (manifestId: string) => ['datasets', manifestId, 'coverage'] as const,
  datasetQuality: (manifestId: string) => ['datasets', manifestId, 'quality'] as const,
  instruments: (manifestId: string) => ['datasets', manifestId, 'instruments'] as const,
  marketInstruments: ['market', 'instruments'] as const,
  bars: (manifestId: string, instrumentId: string, interval: number) =>
    ['datasets', manifestId, 'bars', instrumentId, interval] as const,
  indicatorCatalog: ['catalog', 'indicators'] as const,
  indicators: ['datasets', 'indicators'] as const,
  cacheStats: ['cache', 'stats'] as const,
  cacheArtifacts: ['cache', 'artifacts'] as const,
  jobs: ['jobs', 'list'] as const,
  activeJobs: ['jobs', 'active'] as const,
  job: (jobId: string) => ['jobs', jobId] as const,
  jobLogs: (jobId: string) => ['jobs', jobId, 'logs'] as const,
  screenerRuns: ['screeners', 'runs'] as const,
  screenerRun: (runId: string) => ['screeners', 'runs', runId] as const,
  models: ['models'] as const,
  model: (modelId: string) => ['models', modelId] as const,
  experiments: ['experiments'] as const,
  feeProfiles: ['fee-profiles'] as const,
  researchPresets: ['research', 'presets'] as const,
  researchProtocol: ['research', 'protocol'] as const,
  researchVerdicts: ['research', 'verdicts'] as const,
  accounts: ['accounts'] as const,
  account: (accountId: string) => ['accounts', accountId] as const,
  accountSummaries: ['accounts', 'summary'] as const,
  portfolio: (accountId: string) => ['accounts', accountId, 'portfolio'] as const,
  orders: (accountId: string) => ['accounts', accountId, 'orders'] as const,
  ledger: (accountId: string) => ['accounts', accountId, 'ledger'] as const,
  riskProfiles: ['catalog', 'risk-profiles'] as const,
  deployments: ['deployments'] as const,
  replaySessions: ['replay', 'sessions'] as const,
  replaySession: (sessionId: string) => ['replay', 'sessions', sessionId] as const,
  featureGraphPresets: ['feature-graphs', 'presets'] as const,
  featurePipelines: ['feature-pipelines'] as const,
  simulationScope: ['simulations', 'scope'] as const,
  renderers: ['renderers'] as const,
  rendererSchema: (rendererId: string) => ['renderers', rendererId, 'schema'] as const,
} as const

/* ------------------------------------------------------------------------- */
/* Availability helpers                                                      */
/* ------------------------------------------------------------------------- */

/**
 * A contract the current backend snapshot does not publish yet: 404, 405 or
 * 501. Treated as "honestly unavailable", never as an empty success.
 */
export function isContractUnavailable(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false
  if (error.status === 404 || error.status === 405 || error.status === 501) return true
  return error.code === 'not_implemented' || error.code === 'spa_not_built'
}

export function isForbidden(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false
  return error.status === 403
}

export function isProviderUnavailable(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false
  return error.status === 503 || error.code === 'provider_unavailable'
}

/** True when the failure means "no data yet", which deserves an empty state. */
export function isEmptyResult(error: unknown): boolean {
  return error instanceof ApiError && error.isNotFound
}

export type QueryResult<T> = UseQueryReturnType<T, ApiError>

/* ------------------------------------------------------------------------- */
/* System                                                                    */
/* ------------------------------------------------------------------------- */

export function useHealth(options?: { refetchInterval?: number }) {
  return useQuery<HealthResponse, ApiError>({
    queryKey: queryKeys.health,
    queryFn: ({ signal }) => apiGet<HealthResponse>('/health', { signal }),
    refetchInterval: options?.refetchInterval ?? 30_000,
    retry: 1,
    staleTime: 10_000,
  })
}

export function useReady() {
  return useQuery<ReadyResponse, ApiError>({
    queryKey: queryKeys.ready,
    queryFn: ({ signal }) => apiGet<ReadyResponse>('/ready', { signal }),
    refetchInterval: 60_000,
    retry: 1,
    staleTime: 20_000,
  })
}

export function useCapabilities() {
  return useQuery<Capabilities, ApiError>({
    queryKey: queryKeys.capabilities,
    queryFn: ({ signal }) => apiGet<Capabilities>('/api/capabilities', { signal }),
    staleTime: 120_000,
    retry: 1,
  })
}

export function useAlgorithms() {
  return useQuery<AlgorithmEntry[], ApiError>({
    queryKey: queryKeys.algorithms,
    queryFn: ({ signal }) => apiGet<AlgorithmEntry[]>('/api/algorithms', { signal }),
    staleTime: 300_000,
    retry: 1,
  })
}

/**
 * Typed algorithm catalog: task, parameter schema, observation intervals and
 * prediction horizons. The UI renders controls from `param_schema`, so a new
 * backend parameter never needs a hand-written field.
 */
export function useAlgorithmCatalog() {
  return useQuery<AlgorithmCatalog, ApiError>({
    queryKey: queryKeys.algorithmCatalog,
    queryFn: ({ signal }) =>
      apiGet<AlgorithmCatalog>('/api/v1/catalog/algorithm-schemas', { signal }),
    staleTime: 300_000,
    retry: 1,
  })
}

export function useMarketStatus(options?: { refetchInterval?: number }) {
  return useQuery<MarketStatus, ApiError>({
    queryKey: queryKeys.marketStatus,
    queryFn: ({ signal }) => apiGet<MarketStatus>('/api/v1/market/status', { signal }),
    refetchInterval: options?.refetchInterval ?? 60_000,
    staleTime: 20_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Catalogue / datasets                                                      */
/* ------------------------------------------------------------------------- */

export function useDatasets() {
  return useQuery<DatasetManifest[], ApiError>({
    queryKey: queryKeys.datasets,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<DatasetManifest[] | { items?: DatasetManifest[] }>(
        '/api/v1/catalog/datasets',
        { signal, params: { limit: 100 } },
      )
      return unwrapItems(payload)
    },
    staleTime: 60_000,
    retry: 1,
  })
}

export function useDatasetCoverage(manifestId: Ref<string | null>) {
  return useQuery<DatasetCoverage, ApiError>({
    queryKey: computed(() => queryKeys.datasetCoverage(manifestId.value ?? 'none')),
    queryFn: ({ signal }) =>
      apiGet<DatasetCoverage>(
        `/api/datasets/${encodeURIComponent(manifestId.value ?? '')}/coverage`,
        { signal },
      ),
    enabled: computed(() => Boolean(manifestId.value)),
    staleTime: 60_000,
    retry: 1,
  })
}

export function useDatasetQuality(manifestId: Ref<string | null>) {
  return useQuery<DatasetQuality, ApiError>({
    queryKey: computed(() => queryKeys.datasetQuality(manifestId.value ?? 'none')),
    queryFn: ({ signal }) =>
      apiGet<DatasetQuality>(
        `/api/datasets/${encodeURIComponent(manifestId.value ?? '')}/quality`,
        { signal },
      ),
    enabled: computed(() => Boolean(manifestId.value)),
    staleTime: 60_000,
    retry: 1,
  })
}

interface RawDatasetInstrument {
  instrument_id: string
  secid?: string
  short_name?: string
  board?: string
  lot_size?: number
  currency?: string
  trading_status?: string
  bars?: number
  first_ts?: string | null
  last_ts?: string | null
}

/** Dataset instruments mapped to the UI `Instrument` shape (`symbol = secid`). */
export function useInstruments(manifestId: Ref<string | null>) {
  return useQuery<Instrument[], ApiError>({
    queryKey: computed(() => queryKeys.instruments(manifestId.value ?? 'none')),
    queryFn: async ({ signal }) => {
      const payload = await apiGet<{ items?: RawDatasetInstrument[]; total?: number }>(
        `/api/datasets/${encodeURIComponent(manifestId.value ?? '')}/instruments`,
        { signal, params: { limit: 500 } },
      )
      return (payload.items ?? []).map((item) => ({
        instrument_id: item.instrument_id,
        secid: item.secid ?? '',
        symbol: item.secid || item.instrument_id,
        short_name: item.short_name ?? '',
        name: item.short_name ?? item.secid ?? item.instrument_id,
        board: item.board ?? '',
        lot_size: item.lot_size,
        currency: item.currency,
        trading_status: item.trading_status,
        bars: item.bars,
        first_ts: item.first_ts ?? null,
        last_ts: item.last_ts ?? null,
      }))
    },
    enabled: computed(() => Boolean(manifestId.value)),
    staleTime: 120_000,
    retry: 1,
  })
}

interface RawBar {
  ts: string
  available_at?: string
  open: string | number
  high: string | number
  low: string | number
  close: string | number
  volume?: string | number
  value?: string | number
  revision?: number
}

/**
 * Search the discovered MOEX catalogue (all boards), not just the active
 * dataset. The data download form needs the full 500+ instrument list, while
 * the dataset-scoped `useInstruments` only knows the 3 instruments that have
 * bars — that was the reason the picker showed a handful of tickers.
 */
export function useMarketInstruments(query: Ref<string>) {
  return useQuery<{ items: MarketInstrument[]; total: number }, ApiError>({
    queryKey: computed(() => [...queryKeys.marketInstruments, query.value]),
    queryFn: async ({ signal }) => {
      // The picker filters client-side, so load the whole catalogue page by
      // page (3 × 200 for the current 514 instruments). No invented rows.
      const items: MarketInstrument[] = []
      let cursor: string | null = null
      let total = 0
      do {
        const payload: { items?: MarketInstrument[]; total?: number; next_cursor?: string | null } =
          await apiGet<{ items?: MarketInstrument[]; total?: number; next_cursor?: string | null }>(
            '/api/v1/market/instruments',
            { signal, params: { q: query.value, limit: 200, ...(cursor ? { cursor } : {}) } },
          )
        items.push(...(payload.items ?? []))
        total = payload.total ?? items.length
        cursor = payload.next_cursor ?? null
      } while (cursor)
      return { items, total }
    },
    staleTime: 300_000,
    retry: 1,
  })
}

/**
 * Bars with causal filter. The backend returns `{items, returned, total, …}`;
 * this composable maps rows to the chart `Bar` shape (`at = ts`) and exposes the
 * last bar's `available_at` as the freshness timestamp.
 */
export function useBars(
  manifestId: Ref<string | null>,
  instrumentId: Ref<string | null>,
  intervalMin: Ref<number>,
  recentOnly = false,
) {
  return useQuery<BarsResponse, ApiError>({
    queryKey: computed(() =>
      [...queryKeys.bars(manifestId.value ?? 'none', instrumentId.value ?? 'none', intervalMin.value), recentOnly],
    ),
    queryFn: async ({ signal }) => {
      const payload = await apiGet<{
        manifest_id: string
        instrument_id: string
        interval_min: number
        items?: RawBar[]
        next_cursor?: string | null
        returned?: number
        total?: number | null
        cutoff_applied?: boolean
        message?: string
      }>(`/api/datasets/${encodeURIComponent(manifestId.value ?? '')}/bars`, {
        signal,
        params: {
          instrument_id: instrumentId.value ?? '',
          interval_min: intervalMin.value,
          limit: 2000,
          // График показывает *последние* бары: пагинация от начала истории
          // выводила 2024 год вместо текущей сессии.
          latest: true,
          recent_only: recentOnly || undefined,
        },
      })
      const bars: Bar[] = (payload.items ?? []).map((item) => ({
        at: item.ts,
        ts: item.ts,
        available_at: item.available_at,
        open: item.open,
        high: item.high,
        low: item.low,
        close: item.close,
        volume: item.volume,
      }))
      const last = bars[bars.length - 1]
      return {
        manifest_id: payload.manifest_id,
        instrument_id: payload.instrument_id,
        interval_min: payload.interval_min,
        available_at: last?.available_at ?? null,
        bars,
        next_cursor: payload.next_cursor ?? null,
        returned: payload.returned ?? bars.length,
        total: payload.total ?? null,
        cutoff_applied: payload.cutoff_applied,
        message: payload.message ?? '',
      }
    },
    enabled: computed(() => Boolean(manifestId.value && instrumentId.value)),
    staleTime: 30_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Indicators                                                                */
/* ------------------------------------------------------------------------- */

/**
 * Каталог индикаторов: группы, прогресс прогрева, уровни панелей.
 * Строится из одного реестра на бэкенде, поэтому UI не хардкодит список.
 */
export function useIndicatorCatalog() {
  return useQuery<IndicatorCatalog, ApiError>({
    queryKey: queryKeys.indicatorCatalog,
    queryFn: ({ signal }) => apiGet<IndicatorCatalog>('/api/v1/catalog/indicators', { signal }),
    staleTime: 10 * 60_000,
    retry: 1,
  })
}

/**
 * Значения выбранных индикаторов по барам инструмента.
 *
 * Запрос идёт только когда явно выбран хотя бы один индикатор: иначе терминал
 * делал бы лишний запрос на каждый открытый график.
 */
export function useIndicators(
  manifestId: Ref<string | null>,
  instrumentId: Ref<string | null>,
  intervalMin: Ref<number>,
  indicatorIds: Ref<string[]>,
) {
  return useQuery<IndicatorSeriesResponse, ApiError>({
    queryKey: computed(() => [
      ...queryKeys.indicators,
      manifestId.value ?? 'none',
      instrumentId.value ?? 'none',
      intervalMin.value,
      indicatorIds.value.join(','),
    ]),
    queryFn: ({ signal }) =>
      apiGet<IndicatorSeriesResponse>(
        `/api/datasets/${encodeURIComponent(manifestId.value ?? '')}/indicators`,
        {
          signal,
          params: {
            instrument_id: instrumentId.value ?? '',
            interval_min: intervalMin.value,
            indicators: indicatorIds.value.join(','),
            limit: 2000,
          },
        },
      ),
    enabled: computed(
      () => Boolean(manifestId.value && instrumentId.value && indicatorIds.value.length),
    ),
    staleTime: 30_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Cache                                                                     */
/* ------------------------------------------------------------------------- */

export function useCacheStats() {
  return useQuery<CacheStats, ApiError>({
    queryKey: queryKeys.cacheStats,
    queryFn: ({ signal }) => apiGet<CacheStats>('/api/v1/cache/stats', { signal }),
    staleTime: 30_000,
    retry: 1,
  })
}

export function useCacheArtifacts(params?: { kind?: Ref<string | null>; limit?: number }) {
  const limit = params?.limit ?? 100
  const kind = params?.kind
  return useQuery<CacheArtifactList, ApiError>({
    queryKey: computed(() => [...queryKeys.cacheArtifacts, kind?.value ?? 'all', limit]),
    queryFn: ({ signal }) =>
      apiGet<CacheArtifactList>('/api/v1/catalog/cache-artifacts', {
        signal,
        params: { limit, ...(kind?.value ? { kind: kind.value } : {}) },
      }),
    staleTime: 30_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Jobs                                                                      */
/* ------------------------------------------------------------------------- */

export function useJobs(params?: { limit?: number; status?: Ref<string | null>; kind?: Ref<string | null> }) {
  const limit = params?.limit ?? 50
  const status = params?.status
  const kind = params?.kind
  return useQuery<JobList, ApiError>({
    queryKey: computed(() => [...queryKeys.jobs, limit, status?.value ?? 'all', kind?.value ?? 'all']),
    queryFn: ({ signal }) =>
      apiGet<JobList>('/api/v1/jobs', {
        signal,
        params: {
          limit,
          ...(status?.value ? { status: status.value } : {}),
          ...(kind?.value ? { kind: kind.value } : {}),
        },
      }),
    staleTime: 5_000,
    retry: 1,
  })
}

/** `GET /api/v1/jobs/active` returns a bare array; normalised to a page here. */
export function useActiveJobs(options?: { refetchInterval?: number }) {
  return useQuery<JobList, ApiError>({
    queryKey: queryKeys.activeJobs,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<Job[] | { items?: Job[] }>('/api/v1/jobs/active', { signal })
      const items = unwrapItems(payload)
      return { items, total: items.length, next_cursor: null }
    },
    // Polling is the safety net under SSE; the drawer also refetches on demand.
    refetchInterval: options?.refetchInterval ?? 15_000,
    staleTime: 4_000,
    retry: 1,
  })
}

export function useJob(jobId: Ref<string | null>, options?: { refetchInterval?: number }) {
  return useQuery<Job, ApiError>({
    queryKey: computed(() => queryKeys.job(jobId.value ?? 'none')),
    queryFn: ({ signal }) => apiGet<Job>(`/api/v1/jobs/${encodeURIComponent(jobId.value ?? '')}`, { signal }),
    enabled: computed(() => Boolean(jobId.value)),
    refetchInterval: options?.refetchInterval,
    staleTime: 2_000,
    retry: 1,
  })
}

/** `GET /api/v1/jobs/{id}/logs` returns `{job_id, logs:[…]}`; normalised to `{items}`. */
export function useJobLogs(jobId: Ref<string | null>) {
  return useQuery<JobLogs, ApiError>({
    queryKey: computed(() => queryKeys.jobLogs(jobId.value ?? 'none')),
    queryFn: async ({ signal }) => {
      const payload = await apiGet<
        | { has_training_trace?: boolean; job_id?: string; logs?: JobLogs['items']; items?: JobLogs['items'] }
        | JobLogs['items']
      >(`/api/v1/jobs/${encodeURIComponent(jobId.value ?? '')}/logs`, {
        signal,
        params: { limit: 400 },
      })
      const items = Array.isArray(payload) ? payload : (payload.logs ?? payload.items ?? [])
      return { items, has_training_trace: !Array.isArray(payload) && payload.has_training_trace }
    },
    enabled: computed(() => Boolean(jobId.value)),
    staleTime: 3_000,
    refetchInterval: 5000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Screener                                                                  */
/* ------------------------------------------------------------------------- */

export function useScreenerRuns() {
  return useQuery<ScreenerRunList, ApiError>({
    queryKey: queryKeys.screenerRuns,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<
        ScreenerRun[] | { items?: ScreenerRun[]; total?: number; next_cursor?: string | null }
      >('/api/screeners/runs', { signal, params: { limit: 5 } })
      const items = unwrapItems(payload)
      return {
        items,
        total: Array.isArray(payload) ? payload.length : (payload.total ?? items.length),
        next_cursor: Array.isArray(payload) ? null : (payload.next_cursor ?? null),
      }
    },
    staleTime: 15_000,
    retry: 1,
  })
}

/**
 * Poll a screener run while it is queued/running. `refetchInterval` follows the
 * run status (2s live, off when terminal).
 */
export function useScreenerRun(runId: Ref<string | null>) {
  return useQuery<ScreenerRun, ApiError>({
    queryKey: computed(() => queryKeys.screenerRun(runId.value ?? 'none')),
    queryFn: ({ signal }) =>
      apiGet<ScreenerRun>(`/api/screeners/runs/${encodeURIComponent(runId.value ?? '')}`, { signal }),
    enabled: computed(() => Boolean(runId.value)),
    refetchInterval: (query) => {
      const status = query.state.data?.status
      if (!status) return 2_000
      return status === 'queued' || status === 'running' ? 2_000 : false
    },
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Models & experiments                                                      */
/* ------------------------------------------------------------------------- */

export function useModels() {
  return useQuery<ModelList, ApiError>({
    queryKey: queryKeys.models,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<ModelList | Model[]>('/api/models', { signal, params: { limit: 100 } })
      if (Array.isArray(payload)) return { items: payload, total: payload.length, next_cursor: null }
      return {
        items: unwrapItems<Model>(payload),
        total: payload.total ?? 0,
        next_cursor: payload.next_cursor ?? null,
      }
    },
    staleTime: 20_000,
    retry: 1,
  })
}

export function useModel(modelId: Ref<string | null>) {
  return useQuery<Model, ApiError>({
    queryKey: computed(() => queryKeys.model(modelId.value ?? 'none')),
    queryFn: ({ signal }) => apiGet<Model>(`/api/models/${encodeURIComponent(modelId.value ?? '')}`, { signal }),
    enabled: computed(() => Boolean(modelId.value)),
    staleTime: 15_000,
    retry: 1,
  })
}

function numberOrUndefined(value: unknown): number | undefined {
  const numeric = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : NaN
  return Number.isFinite(numeric) ? numeric : undefined
}

function stringOrUndefined(value: unknown): string | undefined {
  return typeof value === 'string' && value !== '' ? value : undefined
}

/** Derive a compact metrics summary from the raw `train_experiment` result. */
function metricsFromResult(result: Record<string, unknown> | null | undefined): ExperimentMetrics {
  if (!result || typeof result !== 'object') return {}
  const test = (result.test ?? null) as Record<string, unknown> | null
  const testMetrics =
    test && test.available === true && test.metrics && typeof test.metrics === 'object'
      ? (test.metrics as Record<string, unknown>)
      : null
  const cv = (result.cv ?? {}) as Record<string, unknown>
  const source = testMetrics ?? cv
  const netPnl = stringOrUndefined(source.net_pnl ?? source.net_pnl_total)
  const drawdown = numberOrUndefined(source.max_drawdown)
  const trades = numberOrUndefined(source.trade_count ?? source.trades)
  const turnover = numberOrUndefined(source.turnover)
  return {
    ...(netPnl !== undefined ? { net_pnl: netPnl } : {}),
    ...(drawdown !== undefined ? { max_drawdown: String(drawdown), max_drawdown_ratio: drawdown } : {}),
    ...(trades !== undefined ? { trades, trade_count: trades } : {}),
    ...(turnover !== undefined ? { turnover: String(turnover) } : {}),
    ...(numberOrUndefined(cv.net_pnl_pct_mean) !== undefined
      ? { net_pnl_pct_mean: numberOrUndefined(cv.net_pnl_pct_mean) }
      : {}),
    ...(testMetrics
      ? {
          validation: cv as Record<string, string | number | null>,
          test: {
            ...(testMetrics as Record<string, unknown>),
            // The measured stress rows live next to the metrics, not inside them.
            ...(Array.isArray(test?.stress) ? { stress: test.stress } : {}),
          },
        }
      : {}),
  }
}

function foldRows(result: Record<string, unknown> | null | undefined): ExperimentFold[] | undefined {
  if (!result || typeof result !== 'object') return undefined
  // Supervised runs return `folds` at the top level; RL runs keep per-fold
  // results inside `cv.folds` (one row per fold and seed). Both are shown.
  const raw = Array.isArray(result.folds)
    ? result.folds
    : Array.isArray((result.cv as Record<string, unknown> | undefined)?.folds)
      ? ((result.cv as Record<string, unknown>).folds as unknown[])
      : undefined
  if (!Array.isArray(raw)) return undefined
  return raw
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => {
      const foldMetrics = (item.metrics ?? {}) as Record<string, unknown>
      return {
        fold: numberOrUndefined(item.fold),
        metrics: foldMetrics as ExperimentMetrics,
        equity_points: numberOrUndefined(item.equity_points),
        trades: numberOrUndefined(item.trades ?? foldMetrics.trade_count),
        n_train: numberOrUndefined(item.n_train ?? foldMetrics.n_train),
        n_validation: numberOrUndefined(item.n_validation ?? foldMetrics.n_validation),
      }
    })
}

function experimentFromJob(job: Job): Experiment {
  const result = (job.result ?? null) as Record<string, unknown> | null
  const request = (job.request ?? {}) as Record<string, unknown>
  const algorithms = request.algorithms
  const algorithm =
    Array.isArray(algorithms) && typeof algorithms[0] === 'string'
      ? algorithms[0]
      : typeof request.algorithm === 'string'
        ? request.algorithm
        : undefined
  const errorMessage =
    job.error && typeof job.error === 'object'
      ? stringOrUndefined((job.error as Record<string, unknown>).message)
      : undefined
  // The held-out test curve is measured by the backtester and returned in the
  // job result. Keep it on the history row so re-opening an experiment shows
  // the real equity/drawdown chart instead of an empty panel.
  const test = (result?.test ?? null) as Record<string, unknown> | null
  const testEquity =
    test && test.available === true && Array.isArray(test.equity)
      ? (test.equity as Array<Record<string, unknown>>)
          .filter((point) => point && typeof point === 'object')
          .map((point, index) => ({
            at: String(point.step ?? index),
            equity: point.equity as string | number,
          }))
      : undefined
  return {
    experiment_id:
      (result && typeof result.experiment_id === 'string' && result.experiment_id) || job.job_id,
    job_id: job.job_id,
    dataset: stringOrUndefined(request.dataset ?? request.manifest_id),
    algorithm,
    status: job.status,
    metrics: metricsFromResult(result),
    equity: testEquity,
    folds: foldRows(result),
    cache_stats: (result?.cache_stats ?? undefined) as Record<string, unknown> | undefined,
    causality: (result?.causality ?? null) as Record<string, unknown> | null,
    error: errorMessage ?? null,
    created_at: job.created_at,
    started_at: job.started_at ?? null,
    finished_at: job.finished_at ?? null,
  }
}

/**
 * Experiment history derived from real research jobs.
 *
 * The backend deliberately exposes no `/api/v1/experiments` list route; the job
 * registry is the single source of truth for what was run. Both supervised
 * (`train_experiment`) and portfolio RL (`rl_train`) runs appear in one list,
 * because they are experiments from the operator's point of view.
 */
export function useExperiments() {
  return useQuery<ExperimentList, ApiError>({
    queryKey: queryKeys.experiments,
    queryFn: async ({ signal }) => {
      // One request, one ordering, one cursor. Fetching the two kinds separately
      // and concatenating them gave a busy UI a cursor that belonged to only one
      // of the streams, so scrolling could skip or repeat experiments.
      const payload = await apiGet<JobList>('/api/v1/jobs', {
        signal,
        params: { kinds: 'train_experiment,rl_train', limit: 100 },
      })
      const items = (payload.items ?? [])
        .map(experimentFromJob)
        .sort((left, right) => String(right.created_at).localeCompare(String(left.created_at)))
      return {
        items,
        total: payload.total ?? items.length,
        next_cursor: payload.next_cursor ?? null,
      }
    },
    staleTime: 15_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Accounts & portfolio                                                      */
/* ------------------------------------------------------------------------- */

export function useAccounts() {
  return useQuery<AccountList, ApiError>({
    queryKey: queryKeys.accounts,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<AccountList | Account[]>('/api/accounts', {
        signal,
        params: { limit: 100 },
      })
      if (Array.isArray(payload)) return { items: payload, total: payload.length, next_cursor: null }
      return {
        items: unwrapItems<Account>(payload),
        total: payload.total ?? 0,
        next_cursor: payload.next_cursor ?? null,
      }
    },
    staleTime: 20_000,
    retry: 1,
  })
}

export function useAccount(accountId: Ref<string | null>) {
  return useQuery<Account, ApiError>({
    queryKey: computed(() => queryKeys.account(accountId.value ?? 'none')),
    queryFn: ({ signal }) =>
      apiGet<Account>(`/api/accounts/${encodeURIComponent(accountId.value ?? '')}`, { signal }),
    enabled: computed(() => Boolean(accountId.value)),
    staleTime: 15_000,
    retry: 1,
  })
}

/**
 * `GET /api/v1/accounts/summary` — cash / equity / positions value per account.
 * The backend never mixes currencies or modes; consumers must respect that.
 */
export function useAccountSummaries() {
  return useQuery<AccountSummaryList, ApiError>({
    queryKey: queryKeys.accountSummaries,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<AccountSummaryList>('/api/v1/accounts/summary', { signal })
      return {
        items: payload.items ?? [],
        currencies: payload.currencies ?? [],
        note: payload.note ?? '',
      }
    },
    staleTime: 15_000,
    retry: 1,
  })
}

interface RawPosition {
  instrument_id: string
  quantity: number
  avg_price: string
  book_value: string
  realized_pnl?: string
  updated_at?: string
}

/**
 * Portfolio built from the two real endpoints the backend exposes:
 * `/api/accounts/{id}/positions` (book value) and `/api/v1/accounts/summary`
 * (cash, equity, positions value). There is no `/portfolio` route and market
 * prices are not invented: `book_value` is the acquisition cost.
 */
export function usePortfolio(accountId: Ref<string | null>) {
  return useQuery<Portfolio, ApiError>({
    queryKey: computed(() => queryKeys.portfolio(accountId.value ?? 'none')),
    queryFn: async ({ signal }) => {
      const id = accountId.value ?? ''
      const [positionPayload, summaryPayload] = await Promise.all([
        apiGet<{
          account_id: string
          items?: RawPosition[]
          book_value_total?: string
          note?: string
        }>(`/api/accounts/${encodeURIComponent(id)}/positions`, { signal }),
        apiGet<AccountSummaryList>('/api/v1/accounts/summary', { signal }),
      ])
      const summary = (summaryPayload.items ?? []).find((item) => item.account_id === id)
      const positions: Position[] = (positionPayload.items ?? []).map((item) => ({
        instrument_id: item.instrument_id,
        symbol: item.instrument_id,
        quantity: Number(item.quantity ?? 0),
        avg_price: item.avg_price,
        book_value: item.book_value,
        realized_pnl: item.realized_pnl,
        updated_at: item.updated_at,
      }))
      return {
        account_id: id,
        as_of: summary?.as_of ?? null,
        cash: summary?.cash,
        equity: summary?.equity,
        positions_value: summary?.positions_value,
        realized_pnl: summary?.realized_pnl,
        positions,
        book_value_total: positionPayload.book_value_total,
        note: positionPayload.note,
      }
    },
    enabled: computed(() => Boolean(accountId.value)),
    staleTime: 10_000,
    retry: 1,
  })
}

export function useAccountOrders(accountId: Ref<string | null>, options?: { refetchInterval?: number }) {
  return useQuery<OrderList, ApiError>({
    queryKey: computed(() => queryKeys.orders(accountId.value ?? 'none')),
    queryFn: async ({ signal }) => {
      const payload = await apiGet<
        OrderList['items'] | { items?: OrderList['items']; total?: number; next_cursor?: string | null }
      >(`/api/accounts/${encodeURIComponent(accountId.value ?? '')}/orders`, {
        signal,
        params: { limit: 200 },
      })
      const items = unwrapItems(payload)
      return {
        items,
        total: Array.isArray(payload) ? items.length : (payload.total ?? items.length),
        next_cursor: Array.isArray(payload) ? null : (payload.next_cursor ?? null),
      }
    },
    enabled: computed(() => Boolean(accountId.value)),
    refetchInterval: options?.refetchInterval,
    staleTime: 5_000,
    retry: 1,
  })
}

export function useAccountLedger(accountId: Ref<string | null>, options?: { limit?: number }) {
  return useQuery<LedgerList, ApiError>({
    queryKey: computed(() => queryKeys.ledger(accountId.value ?? 'none')),
    queryFn: async ({ signal }) => {
      const payload = await apiGet<
        | LedgerList['items']
        | { items?: LedgerList['items']; total?: number; next_cursor?: string | null; note?: string }
      >(`/api/accounts/${encodeURIComponent(accountId.value ?? '')}/ledger`, {
        signal,
        params: { limit: options?.limit ?? 100 },
      })
      return {
        items: unwrapItems(payload),
        total: Array.isArray(payload) ? payload.length : (payload.total ?? 0),
        next_cursor: Array.isArray(payload) ? null : (payload.next_cursor ?? null),
        note: Array.isArray(payload) ? '' : (payload.note ?? ''),
      }
    },
    enabled: computed(() => Boolean(accountId.value)),
    staleTime: 10_000,
    retry: 1,
  })
}

export function useRiskProfiles() {
  return useQuery<RiskProfile[], ApiError>({
    queryKey: queryKeys.riskProfiles,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<RiskProfile[] | { items?: RiskProfile[] }>(
        '/api/v1/catalog/risk-profiles',
        { signal },
      )
      return unwrapItems(payload)
    },
    staleTime: 300_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Deployments                                                               */
/* ------------------------------------------------------------------------- */

export function useDeployments() {
  return useQuery<DeploymentList, ApiError>({
    queryKey: queryKeys.deployments,
    queryFn: ({ signal }) =>
      apiGet<DeploymentList>('/api/v1/deployments', { signal, params: { limit: 100 } }),
    staleTime: 20_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Replay / simulations                                                      */
/* ------------------------------------------------------------------------- */

/** `GET /api/v1/replay/sessions` returns a bare array. */
export function useReplaySessions() {
  return useQuery<{ items: ReplaySession[] }, ApiError>({
    queryKey: queryKeys.replaySessions,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<ReplaySession[] | { items?: ReplaySession[] }>(
        '/api/v1/replay/sessions',
        { signal, params: { limit: 50 } },
      )
      return { items: unwrapItems(payload) }
    },
    staleTime: 10_000,
    retry: 1,
  })
}

export function useReplaySession(sessionId: Ref<string | null>) {
  return useQuery<ReplaySession, ApiError>({
    queryKey: computed(() => queryKeys.replaySession(sessionId.value ?? 'none')),
    queryFn: ({ signal }) =>
      apiGet<ReplaySession>(`/api/v1/replay/${encodeURIComponent(sessionId.value ?? '')}`, {
        signal,
      }),
    enabled: computed(() => Boolean(sessionId.value)),
    refetchInterval: (query) => (query.state.data?.playing ? 1_500 : false),
    retry: 1,
  })
}

/** Scope statement of `GET /api/simulations` (single-instrument only). */
export function useSimulationScope() {
  return useQuery<SimulationScope, ApiError>({
    queryKey: queryKeys.simulationScope,
    queryFn: ({ signal }) => apiGet<SimulationScope>('/api/simulations', { signal }),
    staleTime: 300_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Feature graphs / pipelines                                                */
/* ------------------------------------------------------------------------- */

const PRESET_LABELS: Record<string, string> = {
  basic: 'Базовый',
  technical: 'Технический',
  portfolio: 'Портфельный',
  momentum: 'Моментум',
  mean_reversion: 'Возврат к среднему',
  volatility: 'Волатильность',
  volume: 'Объём',
}

/**
 * Presets come from `GET /api/v1/catalog/features` (`presets: string[]`).
 * There is no `/api/feature-graphs/presets` route on the backend.
 */
export function useFeatureGraphPresets() {
  return useQuery<FeatureGraphPreset[], ApiError>({
    queryKey: queryKeys.featureGraphPresets,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<FeatureCatalog>('/api/v1/catalog/features', { signal })
      const ready = payload.graph_presets ?? []
      if (ready.length > 0) return ready
      return (payload.presets ?? []).map((preset) => ({
        preset_id: preset,
        label: PRESET_LABELS[preset] ?? preset,
      }))
    },
    staleTime: 300_000,
    retry: 1,
  })
}

export function useFeaturePipelines() {
  return useQuery<PipelineList, ApiError>({
    queryKey: queryKeys.featurePipelines,
    queryFn: async ({ signal }) => {
      const payload = await apiGet<
        PipelineList['items'] | { items?: PipelineList['items']; total?: number; next_cursor?: string | null }
      >('/api/v1/feature-pipelines', { signal, params: { limit: 100 } })
      const items = unwrapItems(payload)
      return {
        items,
        total: Array.isArray(payload) ? items.length : (payload.total ?? items.length),
        next_cursor: Array.isArray(payload) ? null : (payload.next_cursor ?? null),
      }
    },
    staleTime: 30_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Preflight (POST but a pure read: safe to dedupe and to re-run)             */
/* ------------------------------------------------------------------------- */

/**
 * `POST /api/v1/research/preflight`.
 *
 * Exposed as a mutation on purpose: the caller must bind `ready` to the hash of
 * the *current* config, so a stale response can never unlock «Начать обучение».
 */
export function usePreflight() {
  const queryClient = useQueryClient()
  return useMutation<PreflightResponse, ApiError, PreflightRequest>({
    mutationKey: ['research', 'preflight'],
    mutationFn: (payload) => apiPost<PreflightResponse>('/api/v1/research/preflight', payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.experiments })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Fee profiles and research presets                                         */
/* ------------------------------------------------------------------------- */

/** `GET /api/v1/fee-profiles` — scenario versions and the active one. */
export function useFeeProfiles() {
  return useQuery<FeeProfileList, ApiError>({
    queryKey: queryKeys.feeProfiles,
    queryFn: ({ signal }) => apiGet<FeeProfileList>('/api/v1/fee-profiles', { signal }),
    staleTime: 60_000,
    retry: 1,
  })
}

/** `GET /api/v1/research/presets` — control plus four research hypotheses. */
export function useResearchPresets() {
  return useQuery<ResearchPresetList, ApiError>({
    queryKey: queryKeys.researchPresets,
    queryFn: ({ signal }) => apiGet<ResearchPresetList>('/api/v1/research/presets', { signal }),
    staleTime: 300_000,
    retry: 1,
  })
}

/** `POST /api/v1/fee-profiles/preview` — cost of one entry and one exit. */
export function useFeePreview() {
  return useMutation<FeePreview, ApiError, FeePreviewRequest>({
    mutationKey: ['fee-profiles', 'preview'],
    mutationFn: (payload) => apiPost<FeePreview>('/api/v1/fee-profiles/preview', payload),
  })
}

/** `POST /api/v1/fee-profiles` — save a new version (never overwrites one). */
export function useSaveFeeProfile() {
  const queryClient = useQueryClient()
  return useMutation<FeeProfile, ApiError, FeeProfileRequest>({
    mutationKey: ['fee-profiles', 'save'],
    mutationFn: (payload) => apiPost<FeeProfile>('/api/v1/fee-profiles', payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.feeProfiles })
    },
  })
}

/** `GET /api/v1/research/protocol` — the programme and its history requirement. */
export function useResearchProtocol() {
  return useQuery<ResearchProtocol, ApiError>({
    queryKey: queryKeys.researchProtocol,
    queryFn: ({ signal }) => apiGet<ResearchProtocol>('/api/v1/research/protocol', { signal }),
    staleTime: 60_000,
    retry: 1,
  })
}

/** `GET /api/v1/research/verdicts` — correctness, goal and paper readiness. */
export function useResearchVerdicts() {
  return useQuery<ResearchVerdicts, ApiError>({
    queryKey: queryKeys.researchVerdicts,
    queryFn: ({ signal }) => apiGet<ResearchVerdicts>('/api/v1/research/verdicts', { signal }),
    staleTime: 60_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Convenience: aggregated "is anything live" for the status bar             */
/* ------------------------------------------------------------------------- */

export function useLiveCounts() {
  const activeJobs = useActiveJobs()
  const running = computed(() => {
    const items = activeJobs.data.value?.items ?? []
    return items.filter((job) => job.status === 'running' || job.status === 'queued').length
  })
  return { activeJobs, running }
}

/* ------------------------------------------------------------------------- */
/* Renderers (read-only catalogue) — optional chart contracts                */
/* ------------------------------------------------------------------------- */

/**
 * `GET /api/renderers` — the fixed catalogue of server-defined renderers.
 * A renderer marked `available: false` is an honest gap, not an empty chart.
 */
export function useRenderers() {
  return useQuery<RendererList, ApiError>({
    queryKey: queryKeys.renderers,
    queryFn: ({ signal }) => apiGet<RendererList>('/api/renderers', { signal }),
    staleTime: 300_000,
    retry: 1,
  })
}

export function useRendererSchema(rendererId: Ref<string | null>) {
  return useQuery<RendererSchema, ApiError>({
    queryKey: computed(() => queryKeys.rendererSchema(rendererId.value ?? 'none')),
    queryFn: ({ signal }) =>
      apiGet<RendererSchema>(
        `/api/renderers/${encodeURIComponent(rendererId.value ?? '')}/schema`,
        { signal },
      ),
    enabled: computed(() => Boolean(rendererId.value)),
    staleTime: 300_000,
    retry: 1,
  })
}

/* ------------------------------------------------------------------------- */
/* Horizon / purge validation (pure read, exposed as a mutation)             */
/* ------------------------------------------------------------------------- */

/**
 * `POST /api/horizons/validate` — computes purge/embargo and fold sizes for a
 * horizon before a training run is queued. Like preflight, the caller binds it
 * to the current config, so it is exposed as a mutation rather than a cached query.
 */
export function useHorizonValidate() {
  return useMutation<HorizonValidateResponse, ApiError, HorizonValidateRequest>({
    mutationKey: ['research', 'horizon-validate'],
    mutationFn: (payload) => apiPost<HorizonValidateResponse>('/api/horizons/validate', payload),
  })
}

/** Re-exported so views can prefill a form from a typed route param. */
export type { ApiPaths }
