/**
 * Vue Query mutations.
 *
 * Rules enforced here (spec §15):
 * - every mutation that the backend protects gets a fresh `Idempotency-Key`
 *   generated at call time (`crypto.randomUUID`), never reused across payloads;
 * - mutations are never auto-retried — a retry needs an explicit user action;
 * - after a server-confirmed success only the *related* queries are invalidated;
 * - an order can only be sent with the `preview_id` returned by a preview built
 *   from the identical payload (the caller owns that binding, see OrderTicket).
 *
 * Request bodies are strict on the backend (`extra="forbid"`): only the fields
 * present in `src/api/types.ts` are sent.
 */

import { useMutation, useQueryClient, type QueryClient } from '@tanstack/vue-query'
import { apiDelete, apiGet, apiPost, downloadFile, newIdempotencyKey, type RequestOptions } from './client'
import { queryKeys } from './queries'
import type {
  Account,
  CacheGcPreview,
  CacheGcResult,
  CacheVerifyResult,
  ChampionInfo,
  CreateAccountRequest,
  Deployment,
  FeatureGraph,
  FeatureGraphValidation,
  GraphRunResponse,
  Job,
  JobSubmitRequest,
  KillSwitchResult,
  LedgerVerifyResult,
  ModelApproval,
  ModelValidationReport,
  Order,
  OrderPreview,
  OrderPreviewRequest,
  OrderSubmitRequest,
  Pipeline,
  PreflightRequest,
  PreflightResponse,
  ReconcileReport,
  ReplayControlRequest,
  ReplayControlResponse,
  ReplayCreateRequest,
  ReplaySession,
  ResumeResponse,
  ScreenerRunRequest,
  ScreenerRunStarted,
  SimulationRequest,
  SimulationResponse,
  SuspendInfo,
  Universe,
  UniverseBuildRequest,
} from './types'

/* ------------------------------------------------------------------------- */
/* Shared helpers                                                            */
/* ------------------------------------------------------------------------- */

/** `Idempotency-Key` header for a single logical action. */
export function idempotencyHeaders(extra?: Record<string, string>): Record<string, string> {
  return { 'Idempotency-Key': newIdempotencyKey(), ...extra }
}

function useClient(): QueryClient {
  return useQueryClient()
}

/* ------------------------------------------------------------------------- */
/* Jobs                                                                      */
/* ------------------------------------------------------------------------- */

export function useSubmitJob() {
  const queryClient = useClient()
  return useMutation<Job, Error, JobSubmitRequest>({
    mutationFn: (payload) => apiPost<Job>('/api/v1/jobs', payload, { headers: idempotencyHeaders() }),
    onSuccess: (job) => {
      queryClient.setQueryData(queryKeys.job(job.job_id), job)
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
    },
  })
}

export function useCancelJob() {
  const queryClient = useClient()
  return useMutation<Job, Error, { jobId: string; reason?: string }>({
    mutationFn: ({ jobId }) => apiPost<Job>(`/api/v1/jobs/${encodeURIComponent(jobId)}/cancel`),
    onSuccess: (_job, variables) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.job(variables.jobId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
    },
  })
}

/** `POST /api/v1/jobs/{id}/resume` returns `{job, resumed_from, note}` (a full repeat). */
export function useResumeJob() {
  const queryClient = useClient()
  return useMutation<ResumeResponse, Error, { jobId: string }>({
    mutationFn: ({ jobId }) =>
      apiPost<ResumeResponse>(`/api/v1/jobs/${encodeURIComponent(jobId)}/resume`, undefined, {
        headers: idempotencyHeaders(),
      }),
    onSuccess: (result) => {
      queryClient.setQueryData(queryKeys.job(result.job.job_id), result.job)
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
    },
  })
}

export function useDeleteJob() {
  const queryClient = useClient()
  return useMutation<void, Error, { jobId: string }>({
    mutationFn: ({ jobId }) => apiDelete<void>(`/api/v1/jobs/${encodeURIComponent(jobId)}`),
    onSuccess: (_data, variables) => {
      queryClient.removeQueries({ queryKey: queryKeys.job(variables.jobId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Screener                                                                  */
/* ------------------------------------------------------------------------- */

/** 202: the run is queued; poll `GET /api/screeners/runs/{run_id}` afterwards. */
export function useStartScreenerRun() {
  const queryClient = useClient()
  return useMutation<ScreenerRunStarted, Error, ScreenerRunRequest>({
    mutationFn: (payload) =>
      apiPost<ScreenerRunStarted>('/api/screeners/runs', payload, {
        headers: idempotencyHeaders(),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.screenerRuns })
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
    },
  })
}

/** Materialise the selected candidates as a saved universe (real POST `/api/universes/build`). */
export function useBuildUniverse() {
  const queryClient = useClient()
  return useMutation<Universe, Error, UniverseBuildRequest>({
    mutationFn: (payload) =>
      apiPost<Universe>('/api/universes/build', payload, { headers: idempotencyHeaders() }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.screenerRuns })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Research                                                                  */
/* ------------------------------------------------------------------------- */

export function usePreflightRun() {
  return useMutation<PreflightResponse, Error, PreflightRequest>({
    mutationFn: (payload) => apiPost<PreflightResponse>('/api/v1/research/preflight', payload),
  })
}

/** `POST /api/feature-graphs/validate` body is `{graph}`; response is `GraphValidationDto` (`ok`). */
export function useFeatureGraphValidate() {
  return useMutation<FeatureGraphValidation, Error, FeatureGraph>({
    mutationFn: (graph) =>
      apiPost<FeatureGraphValidation>('/api/feature-graphs/validate', { graph }, {
        headers: idempotencyHeaders(),
      }),
  })
}

/**
 * Persist a graph as a feature pipeline version.
 * There is no `POST /api/feature-graphs`; real persistence is
 * `POST /api/v1/feature-pipelines {name, graph, preset}`.
 */
export function useFeatureGraphSave() {
  const queryClient = useClient()
  return useMutation<Pipeline, Error, { name: string; graph: FeatureGraph; preset?: string }>({
    mutationFn: ({ name, graph, preset }) =>
      apiPost<Pipeline>(
        '/api/v1/feature-pipelines',
        { name, graph, preset: preset ?? graph.preset ?? 'technical' },
        { headers: idempotencyHeaders() },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.featurePipelines })
    },
  })
}

/** Append a new version to an existing pipeline. */
export function useFeaturePipelineVersion() {
  const queryClient = useClient()
  return useMutation<Pipeline, Error, { pipelineId: string; graph: FeatureGraph; note?: string }>({
    mutationFn: ({ pipelineId, graph, note }) =>
      apiPost<Pipeline>(
        `/api/v1/feature-pipelines/${encodeURIComponent(pipelineId)}/versions`,
        { graph, note: note ?? '' },
        { headers: idempotencyHeaders() },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.featurePipelines })
    },
  })
}

/**
 * `POST /api/datasets/{id}/feature-graphs/run` is synchronous and returns the
 * real output shape (`rows`, `warmup`, `feature_ids`, `preview`, `cache`).
 */
export function useFeatureGraphRun() {
  const queryClient = useClient()
  return useMutation<
    GraphRunResponse,
    Error,
    {
      manifestId: string
      graph?: FeatureGraph | null
      preset?: string
      horizonBars?: number
      previewRows?: number
    }
  >({
    mutationFn: ({ manifestId, graph, preset, horizonBars, previewRows }) =>
      apiPost<GraphRunResponse>(
        `/api/datasets/${encodeURIComponent(manifestId)}/feature-graphs/run`,
        {
          ...(graph ? { graph } : {}),
          preset: preset ?? graph?.preset ?? 'technical',
          horizon_bars: horizonBars ?? 3,
          preview_rows: previewRows ?? 50,
        },
        { headers: idempotencyHeaders() },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.cacheStats })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Models                                                                    */
/* ------------------------------------------------------------------------- */

/** Invalidate both the single model and the list after a state transition. */
function invalidateModel(queryClient: QueryClient, modelId: string): void {
  void queryClient.invalidateQueries({ queryKey: queryKeys.model(modelId) })
  void queryClient.invalidateQueries({ queryKey: queryKeys.models })
}

/** `POST /api/models/{id}/validate` → `ValidationResultDto` (`passed`, `validated_at`). */
export function useValidateModel() {
  const queryClient = useClient()
  return useMutation<ModelValidationReport, Error, { modelId: string }>({
    mutationFn: ({ modelId }) =>
      apiPost<ModelValidationReport>(`/api/models/${encodeURIComponent(modelId)}/validate`),
    onSuccess: (_report, variables) => invalidateModel(queryClient, variables.modelId),
  })
}

/**
 * Paper approval. Body is `{kind: 'paper', actor, reason}`. There is no login
 * and no admin token in this product: the local single-user service trusts the
 * caller once the same-origin check passes.
 */
export function useApproveModel() {
  const queryClient = useClient()
  return useMutation<ModelApproval, Error, { modelId: string; actor: string; reason: string }>({
    mutationFn: ({ modelId, actor, reason }) =>
      apiPost<ModelApproval>(`/api/models/${encodeURIComponent(modelId)}/approvals`, {
        kind: 'paper',
        actor,
        reason,
      }),
    onSuccess: (_approval, variables) => invalidateModel(queryClient, variables.modelId),
  })
}

/** `POST /api/models/{id}/paper-champion` takes NO body and returns `ChampionDto`. */
export function useSetPaperChampion() {
  const queryClient = useClient()
  return useMutation<ChampionInfo, Error, { modelId: string }>({
    mutationFn: ({ modelId }) =>
      apiPost<ChampionInfo>(`/api/models/${encodeURIComponent(modelId)}/paper-champion`),
    onSuccess: (_champion, variables) => invalidateModel(queryClient, variables.modelId),
  })
}

/** `POST /api/models/{id}/suspend` body is `{reason}` only and returns `SuspendDto`. */
export function useSuspendModel() {
  const queryClient = useClient()
  return useMutation<SuspendInfo, Error, { modelId: string; reason: string }>({
    mutationFn: ({ modelId, reason }) =>
      apiPost<SuspendInfo>(`/api/models/${encodeURIComponent(modelId)}/suspend`, { reason }),
    onSuccess: (_result, variables) => invalidateModel(queryClient, variables.modelId),
  })
}

/* ------------------------------------------------------------------------- */
/* Accounts                                                                  */
/* ------------------------------------------------------------------------- */

export function useCreateAccount() {
  const queryClient = useClient()
  return useMutation<Account, Error, CreateAccountRequest>({
    mutationFn: (payload) =>
      apiPost<Account>('/api/accounts', payload, { headers: idempotencyHeaders() }),
    onSuccess: (account) => {
      queryClient.setQueryData(queryKeys.account(account.account_id), account)
      void queryClient.invalidateQueries({ queryKey: queryKeys.accounts })
      void queryClient.invalidateQueries({ queryKey: queryKeys.accountSummaries })
    },
  })
}

export function useVerifyLedger() {
  const queryClient = useClient()
  return useMutation<LedgerVerifyResult, Error, { accountId: string }>({
    mutationFn: ({ accountId }) =>
      apiGet<LedgerVerifyResult>(`/api/accounts/${encodeURIComponent(accountId)}/ledger/verify`),
    onSuccess: (_result, variables) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.account(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.portfolio(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.accountSummaries })
    },
  })
}

export function useReconcileAccount() {
  const queryClient = useClient()
  return useMutation<ReconcileReport, Error, { accountId: string }>({
    mutationFn: ({ accountId }) =>
      apiGet<ReconcileReport>(`/api/accounts/${encodeURIComponent(accountId)}/reconcile`),
    onSuccess: (_report, variables) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.account(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.portfolio(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.accountSummaries })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Trading                                                                   */
/* ------------------------------------------------------------------------- */

export function usePreviewOrder() {
  return useMutation<OrderPreview, Error, OrderPreviewRequest>({
    mutationFn: (payload) => apiPost<OrderPreview>('/api/accounts/orders/preview', payload),
  })
}

/** Variables for {@link useSubmitOrder}. */
export interface SubmitOrderVariables {
  payload: OrderSubmitRequest
  accountId: string
  /** Reuse one key across retries of the same logical submission. */
  idempotencyKey?: string
}

/**
 * Submit an order.
 *
 * The caller MUST pass the `preview_id` of a preview built from an identical
 * payload; `OrderTicket` enforces that by resetting the preview on every field
 * change. The server re-computes the preview fingerprint from the submitted
 * fields and answers 409 `preview_stale` when anything differs — so
 * `client_order_id` is required and every field (including `reference_price`)
 * must match what was previewed.
 *
 * `idempotencyKey` is optional but strongly recommended: the component keeps one
 * key per *logical submission*, so a retry after a network failure reuses it and
 * the server can dedupe instead of double-filling.
 */
export function useSubmitOrder() {
  const queryClient = useClient()
  return useMutation<Order, Error, SubmitOrderVariables>({
    mutationFn: ({ payload, idempotencyKey }) =>
      apiPost<Order>('/api/accounts/orders', payload, {
        headers: { 'Idempotency-Key': idempotencyKey ?? newIdempotencyKey() },
      }),
    onSuccess: (_order, variables) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.orders(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.portfolio(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.account(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.accountSummaries })
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
    },
  })
}

export function useCancelOrder() {
  const queryClient = useClient()
  return useMutation<Order, Error, { orderId: string; accountId: string; reason?: string }>({
    mutationFn: ({ orderId, reason }) =>
      apiPost<Order>(
        `/api/orders/${encodeURIComponent(orderId)}/cancel`,
        reason ? { reason } : undefined,
      ),
    onSuccess: (_order, variables) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.orders(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.portfolio(variables.accountId) })
      void queryClient.invalidateQueries({ queryKey: queryKeys.accountSummaries })
    },
  })
}

/** `POST /api/risk/kill-switch` body `{account_id?, reason, scope?}` → `KillSwitchDto`. */
export function useKillSwitch() {
  const queryClient = useClient()
  return useMutation<KillSwitchResult, Error, { accountId?: string; reason: string }>({
    mutationFn: (payload) =>
      apiPost<KillSwitchResult>(
        '/api/risk/kill-switch',
        { ...(payload.accountId ? { account_id: payload.accountId } : {}), reason: payload.reason },
        { headers: idempotencyHeaders() },
      ),
    onSuccess: (_result, variables) => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.accounts })
      if (variables.accountId) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.orders(variables.accountId) })
        void queryClient.invalidateQueries({ queryKey: queryKeys.portfolio(variables.accountId) })
        void queryClient.invalidateQueries({ queryKey: queryKeys.accountSummaries })
      }
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Cache                                                                     */
/* ------------------------------------------------------------------------- */

export function useVerifyCache() {
  const queryClient = useClient()
  return useMutation<CacheVerifyResult, Error, void>({
    mutationFn: () => apiGet<CacheVerifyResult>('/api/v1/cache/verify'),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.cacheStats })
    },
  })
}

export function useCacheGcPreview() {
  return useMutation<CacheGcPreview, Error, void>({
    mutationFn: () => apiGet<CacheGcPreview>('/api/v1/cache/gc/preview'),
  })
}

/**
 * Destructive: `artifact_ids` is a **JSON query parameter**, not a body — an
 * empty selection means "all removable". There is no admin token in this
 * product; the same-origin check is the only gate, so the UI must still show a
 * preview and require an explicit confirmation.
 */
export function useCacheGc() {
  const queryClient = useClient()
  return useMutation<CacheGcResult, Error, { artifactIds?: string[] }>({
    mutationFn: ({ artifactIds }) =>
      apiPost<CacheGcResult>('/api/v1/cache/gc', undefined, {
        ...(artifactIds && artifactIds.length > 0
          ? { params: { artifact_ids: JSON.stringify(artifactIds) } }
          : {}),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.cacheStats })
      void queryClient.invalidateQueries({ queryKey: queryKeys.cacheArtifacts })
      void queryClient.invalidateQueries({ queryKey: queryKeys.datasets })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* MOEX download / market sync                                               */
/* ------------------------------------------------------------------------- */

export interface MoexDownloadRequest {
  instrument_ids?: string[]
  board?: string
  interval_min: number
  start_at?: string
  end_at?: string
  days?: number
  mode?: 'incremental' | 'full'
  name?: string
}

export interface MoexDownloadResponse {
  dataset_id: string
  manifest_id: string
  job_id: string
  status: string
  interval_min: number
  start_day: string
  end_day: string
  instruments: number
  events_url: string
  message: string
}

/**
 * `POST /api/providers/moex-iss/datasets` — the product's primary data-entry
 * action. Requires an `Idempotency-Key`, returns 202 with a job handle and a
 * manifest id (row created as `preparing`, filled by the sync job).
 */
export function useMoexDownload() {
  const queryClient = useClient()
  return useMutation<MoexDownloadResponse, Error, MoexDownloadRequest>({
    mutationFn: (payload) =>
      apiPost<MoexDownloadResponse>('/api/providers/moex-iss/datasets', payload, {
        headers: idempotencyHeaders(),
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.datasets })
    },
  })
}

export interface MarketSyncRequest {
  interval_min?: number
  start_day?: string
  end_day?: string
  days?: number
  instrument_ids?: string[]
  force?: boolean
  max_pages?: number
}

/** `POST /api/v1/market/sync` — incremental bar sync job (202 + JobDto). */
export function useMarketSync() {
  const queryClient = useClient()
  return useMutation<Job, Error, MarketSyncRequest>({
    mutationFn: (payload) =>
      apiPost<Job>('/api/v1/market/sync', payload, { headers: idempotencyHeaders() }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.marketStatus })
      void queryClient.invalidateQueries({ queryKey: queryKeys.datasets })
    },
  })
}

/** `POST /api/v1/market/discovery` — refresh the instrument catalogue (202 + JobDto). */
export function useMarketDiscovery() {
  const queryClient = useClient()
  return useMutation<Job, Error, { boards?: string[]; force?: boolean } | void>({
    mutationFn: (payload) =>
      apiPost<Job>('/api/v1/market/discovery', payload ?? {}, { headers: idempotencyHeaders() }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.activeJobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.jobs })
      void queryClient.invalidateQueries({ queryKey: queryKeys.marketStatus })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Replay / simulations                                                      */
/* ------------------------------------------------------------------------- */

export function useCreateReplaySession() {
  const queryClient = useClient()
  return useMutation<ReplaySession, Error, ReplayCreateRequest>({
    mutationFn: (payload) =>
      apiPost<ReplaySession>('/api/v1/replay/sessions', payload, {
        headers: idempotencyHeaders(),
      }),
    onSuccess: (session) => {
      queryClient.setQueryData(queryKeys.replaySession(session.session_id), session)
      void queryClient.invalidateQueries({ queryKey: queryKeys.replaySessions })
    },
  })
}

/** Control response wraps the session plus the bars now visible. */
export function useReplayControl() {
  const queryClient = useClient()
  return useMutation<ReplayControlResponse, Error, { sessionId: string; control: ReplayControlRequest }>({
    mutationFn: ({ sessionId, control }) =>
      apiPost<ReplayControlResponse>(
        `/api/v1/replay/${encodeURIComponent(sessionId)}/control`,
        control,
      ),
    onSuccess: (result) => {
      queryClient.setQueryData(queryKeys.replaySession(result.session.session_id), result.session)
      void queryClient.invalidateQueries({ queryKey: queryKeys.replaySessions })
    },
  })
}

/** `POST /api/simulations` — single-instrument what-if run (201, synchronous). */
export function useRunSimulation() {
  return useMutation<SimulationResponse, Error, SimulationRequest>({
    mutationFn: (payload) => apiPost<SimulationResponse>('/api/simulations', payload),
  })
}

/* ------------------------------------------------------------------------- */
/* Deployments                                                               */
/* ------------------------------------------------------------------------- */

export function useDeploymentAction() {
  const queryClient = useClient()
  return useMutation<
    Deployment,
    Error,
    { deploymentId: string; action: 'start' | 'pause' | 'stop' }
  >({
    mutationFn: ({ deploymentId, action }) =>
      apiPost<Deployment>(`/api/v1/deployments/${encodeURIComponent(deploymentId)}/${action}`),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: queryKeys.deployments })
    },
  })
}

/* ------------------------------------------------------------------------- */
/* Report download                                                           */
/* ------------------------------------------------------------------------- */

/**
 * Generic binary download helper.
 *
 * NOTE: the backend contract has no `/api/experiments/{id}/report` route, so
 * callers must not point this at it; the Lab screen marks the report action as
 * unavailable instead of pretending it downloads anything.
 */
export function useDownloadReport() {
  return useMutation<void, Error, { path: string; filename: string; headers?: Record<string, string> }>({
    mutationFn: ({ path, filename, headers }) =>
      downloadFile(path, filename, { headers } satisfies RequestOptions | undefined),
  })
}

export type { RequestOptions }
