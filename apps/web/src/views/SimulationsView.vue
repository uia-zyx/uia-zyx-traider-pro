<script setup lang="ts">
/**
 * Simulations (Симуляции).
 *
 * Two independent, honest surfaces:
 *
 * 1. **Replay** — a virtual clock that only ever sees bars whose `available_at`
 *    is at or before the clock (`available_at <= virtual_clock`). Sessions are
 *    real rows (`/api/v1/replay/sessions`), controls are real
 *    (`/api/v1/replay/{id}/control`). Because the backend's `play` only flips
 *    the transport state, this screen advances a playing session with the real
 *    `replay_session` job ticks. The replay API exposes **no trades or fills**:
 *    that panel is an explicit "unavailable" state, never fabricated rows.
 * 2. **Быстрый прогон** — `POST /api/simulations` for ONE instrument at a time,
 *    with real costs, trades and an equity curve. The response itself states
 *    `scope: "single_instrument"`; portfolio simulation is not claimed.
 */
import { computed, defineAsyncComponent, onBeforeUnmount, ref, watch } from 'vue'
import { useQueryClient } from '@tanstack/vue-query'
import Button from 'primevue/button'
import Select from 'primevue/select'
import MultiSelect from 'primevue/multiselect'
import InputText from 'primevue/inputtext'
import InputNumber from 'primevue/inputnumber'
import Tabs from 'primevue/tabs'
import TabList from 'primevue/tablist'
import Tab from 'primevue/tab'
import TabPanels from 'primevue/tabpanels'
import TabPanel from 'primevue/tabpanel'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import ProgressBar from 'primevue/progressbar'
import {
  CirclePlay,
  Play,
  Pause,
  SkipForward,
  RotateCcw,
  Square,
  RefreshCw,
  Clock,
  CircleAlert,
  Activity,
  History,
  ChartCandlestick,
  Target,
  Info,
} from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import DonutChart from '@/components/charts/DonutChart.vue'
import BarChart from '@/components/charts/BarChart.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import MetricCard from '@/components/ui/MetricCard.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import JobProgress from '@/components/domain/JobProgress.vue'
import {
  queryKeys,
  useAccounts,
  useDatasets,
  useInstruments,
  useJob,
  useModels,
  useReplaySession,
  useReplaySessions,
  useSimulationScope,
} from '@/api/queries'
import {
  useCreateReplaySession,
  useReplayControl,
  useRunSimulation,
  useSubmitJob,
} from '@/api/mutations'
import { apiGet, apiPost, ApiError, newIdempotencyKey } from '@/api/client'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import {
  formatDateTime,
  formatInteger,
  formatMoney,
  formatPercent,
  formatRatio,
} from '@/lib/format'
import type {
  EquityPoint,
  Job,
  ReplayAction,
  ReplayControlRequest,
  ReplayControlResponse,
  ReplayCreateRequest,
  ReplaySession,
  SimulationRequest,
  SimulationResponse,
} from '@/api/types'

const context = useContextStore()
const tasks = useTasksStore()
const queryClient = useQueryClient()

/** ECharts is heavy — load the charts only when a simulation result exists. */
const EquityChart = defineAsyncComponent(() => import('@/components/charts/EquityChart.vue'))
const DrawdownChart = defineAsyncComponent(() => import('@/components/charts/DrawdownChart.vue'))

const activeTab = ref('replay')

/* ========================================================================= */
/* Replay — sessions & transport                                             */
/* ========================================================================= */

const SPEEDS = [0.5, 1, 2, 4, 8, 16] as const
const SPEED_OPTIONS = SPEEDS.map((value) => ({ label: `×${value}`, value }))
const INTERVAL_OPTIONS = [5, 10, 15, 30, 60].map((value) => ({
  label: `${value} мин`,
  value,
}))

const datasets = useDatasets()
const accounts = useAccounts()
const models = useModels()

const datasetOptions = computed(() =>
  (datasets.data.value ?? []).map((dataset) => ({
    label: dataset.name || `${formatDateTime(dataset.updated_at)} · ${dataset.interval_min} мин`,
    value: dataset.manifest_id,
  })),
)

const accountOptions = computed(() =>
  (accounts.data.value?.items ?? [])
    .filter((account) => account.kind === 'paper' && account.status !== 'closed')
    .map((account) => ({ label: account.name, value: account.account_id })),
)

const modelOptions = computed(() =>
  (models.data.value?.items ?? []).map((model) => ({
    label: `${model.name} · ${model.algorithm}`,
    value: model.model_id,
  })),
)

const replaySessions = useReplaySessions()

const selectedSessionId = ref<string | null>(null)
const selectedSessionIdRef = computed(() => selectedSessionId.value)
const session = useReplaySession(selectedSessionIdRef)

const createForm = ref({
  dataset: '',
  start: '',
  end: '',
  intervalMin: 5,
  speed: 1,
  instrumentIds: [] as string[],
  modelId: null as string | null,
  accountId: null as string | null,
})

const createDatasetRef = computed(() => createForm.value.dataset || null)
const createInstruments = useInstruments(createDatasetRef)
const createInstrumentOptions = computed(() =>
  (createInstruments.data.value ?? []).map((instrument) => ({
    label: `${instrument.symbol ?? instrument.instrument_id} — ${instrument.short_name ?? ''}`.trim(),
    value: instrument.instrument_id,
  })),
)

/** Format an ISO instant as a Moscow `datetime-local` input value. */
function isoToMskInput(iso?: string | null): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const formatted = new Intl.DateTimeFormat('sv-SE', {
    timeZone: 'Europe/Moscow',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(date)
  return formatted.replace(' ', 'T')
}

/** Interpret a `datetime-local` value as Moscow time and return UTC ISO. */
function mskInputToIso(value: string): string | null {
  if (!value) return null
  const date = new Date(`${value}:00+03:00`)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}

const createStartIso = computed(() => mskInputToIso(createForm.value.start))
const createEndIso = computed(() => mskInputToIso(createForm.value.end))

function applyDatasetWindow(): void {
  const dataset = (datasets.data.value ?? []).find(
    (item) => item.manifest_id === createForm.value.dataset,
  )
  if (!dataset) return
  if (dataset.start_at && dataset.end_at) {
    createForm.value.start = isoToMskInput(dataset.start_at)
    createForm.value.end = isoToMskInput(dataset.end_at)
    return
  }
  const end = new Date()
  const start = new Date(end.getTime() - 7 * 24 * 60 * 60 * 1000)
  createForm.value.end = isoToMskInput(end.toISOString())
  createForm.value.start = isoToMskInput(start.toISOString())
}

watch(
  () => createForm.value.dataset,
  () => applyDatasetWindow(),
)

watch(
  () => datasets.data.value,
  (items) => {
    if (!items || items.length === 0) return
    if (!createForm.value.dataset) {
      const preferred = items.find((item) => item.manifest_id === context.manifestId)
      createForm.value.dataset = preferred?.manifest_id ?? items[0]?.manifest_id ?? ''
    }
  },
  { immediate: true },
)

const createBlockReason = computed(() => {
  if (!createForm.value.dataset) return 'Выберите набор данных'
  if (!createStartIso.value || !createEndIso.value) return 'Укажите начало и окончание окна'
  if (createStartIso.value >= createEndIso.value) return 'Окончание должно быть позже начала'
  if (!SPEEDS.includes(createForm.value.speed as (typeof SPEEDS)[number])) {
    return 'Недопустимая скорость'
  }
  if (!INTERVAL_OPTIONS.some((item) => item.value === createForm.value.intervalMin)) {
    return 'Недопустимый интервал'
  }
  return ''
})

const createReplay = useCreateReplaySession()
const createError = ref<ApiError | null>(null)

function submitCreate(): void {
  if (createBlockReason.value || createReplay.isPending.value) return
  createError.value = null
  const payload: ReplayCreateRequest = {
    dataset: createForm.value.dataset,
    start: createStartIso.value ?? '',
    end: createEndIso.value ?? '',
    interval_min: createForm.value.intervalMin,
    speed: createForm.value.speed,
    ...(createForm.value.modelId ? { model_id: createForm.value.modelId } : {}),
    ...(createForm.value.accountId ? { account_id: createForm.value.accountId } : {}),
    ...(createForm.value.instrumentIds.length > 0
      ? { instrument_ids: [...createForm.value.instrumentIds] }
      : {}),
  }
  createReplay.mutate(payload, {
    onSuccess: (created) => {
      selectedSessionId.value = created.session_id
      lastControl.value = null
      controlError.value = null
      queryClient.setQueryData(queryKeys.replaySession(created.session_id), created)
      tasks.notifySuccess(
        'Повтор истории создан',
        'Часы стоят в начале окна: будущие бары скрыты до сдвига виртуального времени.',
      )
      void replaySessions.refetch()
    },
    onError: (error) => {
      createError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
    },
  })
}

watch(
  () => replaySessions.data.value?.items,
  (items) => {
    if (!items || items.length === 0) return
    if (selectedSessionId.value && items.some((item) => item.session_id === selectedSessionId.value)) {
      return
    }
    selectedSessionId.value = items[0]?.session_id ?? null
  },
  { immediate: true },
)

const selectedSessionRow = computed<ReplaySession | null>(
  () =>
    session.data.value ??
    replaySessions.data.value?.items.find((item) => item.session_id === selectedSessionId.value) ??
    null,
)

/** Instruments of the open replay's dataset, used to show tickers of visible bars. */
const sessionManifestRef = computed(() => selectedSessionRow.value?.manifest_id ?? null)
const sessionInstruments = useInstruments(sessionManifestRef)

function openSession(id: string): void {
  if (selectedSessionId.value === id) return
  cancelLoop()
  lastControl.value = null
  controlError.value = null
  tickError.value = null
  selectedSessionId.value = id
}

const replayControl = useReplayControl()
const controlError = ref<ApiError | null>(null)
const tickError = ref<string | null>(null)
const lastControl = ref<ReplayControlResponse | null>(null)

/* ---- transport state -------------------------------------------------- */

const sessionStatus = computed(() => selectedSessionRow.value?.status ?? 'created')
const isPlaying = computed(() => selectedSessionRow.value?.playing === true)
const isFinished = computed(() => sessionStatus.value === 'finished')
const isStopped = computed(() => sessionStatus.value === 'stopped')
const canPlay = computed(
  () => Boolean(selectedSessionRow.value) && !isPlaying.value && !isFinished.value && !replayControl.isPending.value,
)
const canPause = computed(() => isPlaying.value && !replayControl.isPending.value)
const canStep = computed(
  () =>
    Boolean(selectedSessionRow.value) &&
    !isPlaying.value &&
    !isFinished.value &&
    !replayControl.isPending.value,
)
const canReset = computed(
  () => Boolean(selectedSessionRow.value) && !replayControl.isPending.value,
)
const canStop = computed(
  () =>
    Boolean(selectedSessionRow.value) &&
    !isStopped.value &&
    !replayControl.isPending.value,
)

function controlBlockReason(action: ReplayAction): string {
  if (!selectedSessionRow.value) return 'Повтор не выбран'
  if (replayControl.isPending.value) return 'Выполняется управляющее действие'
  if (action === 'play' && isFinished.value) return 'Повтор истории завершён — вернитесь к началу'
  if (action === 'play' && isPlaying.value) return 'Уже выполняется'
  if (action === 'pause' && !isPlaying.value) return 'Пауза доступна только во время повтора'
  if (action === 'step' && isPlaying.value) return 'Сначала поставьте на паузу'
  if (action === 'step' && isFinished.value) return 'Повтор истории завершён — вернитесь к началу'
  if (action === 'stop' && isStopped.value) return 'Уже остановлено'
  return ''
}

function sendControl(action: ReplayAction, speed?: number): void {
  const current = selectedSessionRow.value
  if (!current) return
  const block = controlBlockReason(action)
  if (block) return
  controlError.value = null
  tickError.value = null
  if (action !== 'speed') cancelLoop()
  const request: ReplayControlRequest =
    speed === undefined ? { action } : { action, speed }
  replayControl.mutate(
    { sessionId: current.session_id, control: request },
    {
      onSuccess: (result) => {
        lastControl.value = result
        queryClient.setQueryData(queryKeys.replaySession(current.session_id), result.session)
        if (result.session.playing) {
          ensureLoop()
        } else {
          cancelLoop()
          void replaySessions.refetch()
        }
      },
      onError: (error) => {
        controlError.value =
          error instanceof ApiError ? error : new ApiError({ message: String(error) })
        // A 409 means the server state moved on; re-read it instead of guessing.
        void session.refetch()
        void replaySessions.refetch()
      },
    },
  )
}

function changeSpeed(value: number): void {
  if (value === selectedSessionRow.value?.speed) return
  sendControl('speed', value)
}

/* ---- advancing a playing session -------------------------------------- *
 * `POST /control {action:"play"}` only flips the transport switch; the clock
 * advances through the registered `replay_session` job (one tick per job) or
 * synchronously through `{action:"step"}`. While playing, this screen submits
 * tick jobs at a cadence derived from the chosen replay speed.
 * ------------------------------------------------------------------------ */

interface TickResult {
  session?: ReplaySession
  advanced?: boolean
  ticks?: number
  visible?: { count?: number; withheld?: number }
  rule?: string
  reason?: string
}

let loopSeq = 0
let activeLoop = 0
let unmounted = false

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

function cancelLoop(): void {
  loopSeq += 1
  activeLoop = 0
}

async function waitForJob(jobId: string): Promise<Job | null> {
  for (let attempt = 0; attempt < 120; attempt += 1) {
    await sleep(250)
    if (unmounted) return null
    try {
      const job = await apiGet<Job>(`/api/v1/jobs/${encodeURIComponent(jobId)}`)
      if (job.terminal) return job
    } catch {
      return null
    }
  }
  return null
}

async function playbackLoop(token: number): Promise<void> {
  while (!unmounted && token === loopSeq) {
    const current = selectedSessionRow.value
    if (!current || !current.playing) break
    const startedAt = Date.now()
    try {
      const job = await apiPost<Job>(
        '/api/v1/jobs',
        { kind: 'replay_session', request: { session_id: current.session_id, ticks: 1 } },
        { headers: { 'Idempotency-Key': newIdempotencyKey() } },
      )
      const done = await waitForJob(job.job_id)
      if (token !== loopSeq) break
      if (!done || done.status !== 'succeeded') {
        tickError.value =
          done?.status === 'failed'
            ? 'Очередной шаг повтора завершился ошибкой — повтор остановлен.'
            : 'Не удалось выполнить шаг повтора — повтор остановлен.'
        break
      }
      const result = (done.result ?? {}) as TickResult
      if (result.session) {
        queryClient.setQueryData(queryKeys.replaySession(current.session_id), result.session)
      }
      const nextSession = result.session
      // The tick job advances the clock but returns only counts, not rows. Read
      // the visible rows with a non-advancing control call (setting the same
      // speed returns the bars at the current clock without moving it).
      let rowsSnapshot: ReplayControlResponse | null = null
      try {
        rowsSnapshot = await apiPost<ReplayControlResponse>(
          `/api/v1/replay/${encodeURIComponent(current.session_id)}/control`,
          { action: 'speed', speed: nextSession?.speed ?? current.speed },
        )
      } catch {
        rowsSnapshot = null
      }
      if (token !== loopSeq) break
      if (rowsSnapshot) {
        lastControl.value = rowsSnapshot
        queryClient.setQueryData(
          queryKeys.replaySession(current.session_id),
          rowsSnapshot.session,
        )
      } else if (result.visible) {
        lastControl.value = {
          session: nextSession ?? current,
          bars: {
            rows: lastControl.value?.bars.rows ?? [],
            count: Number(result.visible.count ?? 0),
            withheld: Number(result.visible.withheld ?? 0),
          },
          rule: result.rule ?? 'available_at <= virtual_clock',
        }
      }
      if (
        result.advanced === false ||
        nextSession?.status === 'finished' ||
        nextSession?.status === 'stopped' ||
        nextSession?.playing === false
      ) {
        break
      }
      await session.refetch()
    } catch (error) {
      if (token === loopSeq) {
        tickError.value =
          error instanceof ApiError
            ? `Шаг повтора не выполнен: ${error.message}`
            : 'Шаг повтора не выполнен.'
      }
      break
    }
    const speed = Math.max(0.5, selectedSessionRow.value?.speed ?? current.speed ?? 1)
    const delay = Math.max(250, 1500 / speed - (Date.now() - startedAt))
    await sleep(delay)
    if (token !== loopSeq) break
    await session.refetch()
  }
  if (token === loopSeq) {
    activeLoop = 0
    await session.refetch()
    void replaySessions.refetch()
  }
}

function ensureLoop(): void {
  if (activeLoop !== 0) return
  const token = loopSeq + 1
  loopSeq = token
  activeLoop = token
  void playbackLoop(token)
}

watch(
  () => selectedSessionRow.value?.playing ?? false,
  (playing) => {
    if (playing) ensureLoop()
    else cancelLoop()
  },
)

watch(
  () => selectedSessionRow.value?.session_id,
  () => {
    cancelLoop()
    lastControl.value = null
    controlError.value = null
    tickError.value = null
  },
)

/* ---- timeline ---------------------------------------------------------- */

function parseMs(value: string | null | undefined): number | null {
  if (!value) return null
  const parsed = new Date(value).getTime()
  return Number.isFinite(parsed) ? parsed : null
}

const timelinePercent = computed(() => {
  const current = selectedSessionRow.value
  if (!current) return 0
  const start = parseMs(current.start)
  const end = parseMs(current.end)
  const clock = parseMs(current.clock)
  if (start === null || end === null || clock === null || end <= start) return 0
  return Math.min(100, Math.max(0, ((clock - start) / (end - start)) * 100))
})

const lastBars = computed(() => lastControl.value?.bars.rows ?? [])
const lastBarsCount = computed(() => lastControl.value?.bars.count ?? null)
const lastBarsWithheld = computed(() => lastControl.value?.bars.withheld ?? null)

function barCell(row: Record<string, unknown>, key: string): string {
  const value = row[key]
  if (value === null || value === undefined || value === '') return '—'
  return typeof value === 'number' ? String(value) : String(value)
}

/** Ticker of a visible bar row, never the internal instrument key. */
function barInstrumentLabel(row: Record<string, unknown>): string {
  const id = row.instrument_id
  const found = (sessionInstruments.data.value ?? []).find(
    (instrument) => instrument.instrument_id === id,
  )
  if (found) return found.symbol ?? found.secid ?? '—'
  const ticker = row.symbol ?? row.secid
  if (ticker !== null && ticker !== undefined && ticker !== '') return String(ticker)
  return '—'
}

/* ========================================================================= */
/* Quick run — POST /api/simulations                                         */
/* ========================================================================= */

const simulationScope = useSimulationScope()

const simDatasets = datasets
const simDataset = ref('')
const simInstrumentId = ref<string | null>(null)
const simDatasetRef = computed(() => simDataset.value || null)
const simInstruments = useInstruments(simDatasetRef)
const simInstrumentOptions = computed(() =>
  (simInstruments.data.value ?? []).map((instrument) => ({
    label: `${instrument.symbol ?? instrument.instrument_id} — ${instrument.short_name ?? ''}`.trim(),
    value: instrument.instrument_id,
  })),
)



watch(
  () => datasets.data.value,
  (items) => {
    if (!items || items.length === 0) return
    if (!simDataset.value) {
      const preferred = items.find((item) => item.manifest_id === context.manifestId)
      simDataset.value = preferred?.manifest_id ?? items[0]?.manifest_id ?? ''
    }
  },
  { immediate: true },
)

watch(
  () => simInstruments.data.value,
  (items) => {
    if (!items) return
    const current = simInstrumentId.value
    if (current && items.some((item) => item.instrument_id === current)) return
    const preferred = items.find((item) => item.instrument_id === context.instrumentId)
    simInstrumentId.value = preferred?.instrument_id ?? items[0]?.instrument_id ?? null
  },
)

const simCapital = ref<number | null>(100_000)
const simCommissionBps = ref<number | null>(5)
const simSlippageBps = ref<number | null>(2)
const simMaxParticipation = ref<number | null>(0.1)
const simLot = ref<number | null>(1)
const simStopLossPct = ref<number | null>(0)
const simTakeProfitPct = ref<number | null>(0)
const simEntryThreshold = ref<number | null>(0)

const simBlockReason = computed(() => {
  if (!simDataset.value) return 'Выберите набор данных'
  if (!simInstrumentId.value) return 'Выберите инструмент'
  if ((simCapital.value ?? 0) <= 0) return 'Капитал должен быть больше нуля'
  if ((simCommissionBps.value ?? 0) < 0) return 'Комиссия не может быть отрицательной'
  if ((simSlippageBps.value ?? 0) < 0) return 'Проскальзывание не может быть отрицательным'
  if ((simMaxParticipation.value ?? 0) <= 0 || (simMaxParticipation.value ?? 0) > 1) {
    return 'Максимальная доля участия — от 0 до 1'
  }
  if ((simLot.value ?? 0) < 1) return 'Лот — целое число не меньше 1'
  if ((simStopLossPct.value ?? 0) < 0 || (simTakeProfitPct.value ?? 0) < 0) {
    return 'Стоп-лосс и тейк-профит не могут быть отрицательными'
  }
  return ''
})

const runSimulation = useRunSimulation()
const simResult = ref<SimulationResponse | null>(null)
const simError = ref<ApiError | null>(null)

/** Ticker for the run result — never the internal instrument key. */
const simInstrumentLabel = computed(() => {
  const found = (simInstruments.data.value ?? []).find(
    (instrument) => instrument.instrument_id === simResult.value?.instrument_id,
  )
  if (found) return found.symbol ?? found.secid ?? found.short_name ?? '—'
  return '—'
})

function simulationRequest(): SimulationRequest | null {
  if (simBlockReason.value || !simInstrumentId.value) return null
  return {
    instrument_id: simInstrumentId.value,
    dataset: simDataset.value,
    entry_threshold: simEntryThreshold.value ?? 0,
    capital: String(simCapital.value ?? 0),
    commission_bps: simCommissionBps.value ?? 0,
    slippage_bps: simSlippageBps.value ?? 0,
    max_participation: simMaxParticipation.value ?? 0.1,
    lot: simLot.value ?? 1,
    stop_loss_pct: simStopLossPct.value ?? 0,
    take_profit_pct: simTakeProfitPct.value ?? 0,
  }
}

function submitSimulation(): void {
  const payload = simulationRequest()
  if (!payload || runSimulation.isPending.value) return
  simError.value = null
  runSimulation.mutate(payload, {
    onSuccess: (result) => {
      simResult.value = result
      tasks.notifySuccess(
        'Симуляция выполнена',
        `${result.bars} баров, ${result.trades.length} сделок.`,
      )
    },
    onError: (error) => {
      simError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
    },
  })
}

/* ---- optional background run (job kind `simulate`) --------------------- */

const submitJob = useSubmitJob()
const backgroundJobId = ref<string | null>(null)
const backgroundJobIdRef = computed(() => backgroundJobId.value)
const backgroundJob = useJob(backgroundJobIdRef, { refetchInterval: 1_500 })

watch(
  () => backgroundJob.data.value?.status,
  (status) => {
    const job = backgroundJob.data.value
    if (!job || !status) return
    if (status === 'succeeded') {
      const result = job.result as unknown as SimulationResponse | null
      if (result && result.metrics) {
        simResult.value = result
        simError.value = null
        tasks.notifySuccess('Фоновый прогон завершён', 'Результат показан на экране.')
      }
      tasks.untrack(job.job_id)
      backgroundJobId.value = null
    } else if (status === 'failed') {
      const message =
        job.error && typeof job.error === 'object' && typeof job.error.message === 'string'
          ? job.error.message
          : 'Причина не указана'
      simError.value = new ApiError({ message: `Фоновый прогон завершился ошибкой: ${message}` })
      tasks.notifyError('Фоновый прогон завершился ошибкой', message)
      tasks.untrack(job.job_id)
      backgroundJobId.value = null
    } else if (status === 'cancelled' || status === 'interrupted') {
      tasks.untrack(job.job_id)
      backgroundJobId.value = null
    }
  },
)

function submitBackgroundSimulation(): void {
  const payload = simulationRequest()
  if (!payload || submitJob.isPending.value || backgroundJobId.value) return
  simError.value = null
  submitJob.mutate(
    {
      kind: 'simulate',
      request: { ...payload },
      priority: 50,
    },
    {
      onSuccess: (created) => {
        backgroundJobId.value = created.job_id
        tasks.track(created.job_id, created)
        tasks.notifyInfo('Фоновый прогон запущен', 'Прогресс виден в панели задач.')
      },
      onError: (error) => {
        simError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
      },
    },
  )
}

/* ---- result view helpers ---------------------------------------------- */

function stepLabel(point: EquityPoint): string {
  return point.at ? `бар ${point.at}` : '—'
}

const simEquityPoints = computed<EquityPoint[]>(() => {
  const result = simResult.value
  if (!result) return []
  return (result.equity ?? []).map((point) => ({
    at: String(point.step ?? ''),
    equity: point.equity ?? 0,
  }))
})

const simDrawdownPoints = computed<EquityPoint[]>(() => {
  const result = simResult.value
  if (!result) return []
  return (result.drawdown ?? []).map((point) => ({
    at: String(point.step ?? ''),
    equity: point.equity ?? 0,
    drawdown: point.drawdown ?? 0,
  }))
})

const simTradeCount = computed(() => simResult.value?.trades.length ?? 0)

/** Buys vs sells among executed trades. */
const simSideSegments = computed(() => {
  let buys = 0
  let sells = 0
  for (const trade of simResult.value?.trades ?? []) {
    if (trade.side === 'buy') buys += 1
    else if (trade.side === 'sell') sells += 1
  }
  return [
    { label: 'Покупки', value: buys },
    { label: 'Продажи', value: sells },
  ].filter((segment) => segment.value > 0)
})

/** Cost items as a bar chart (numeric ones only). */
const simCostBars = computed(() => {
  const costs = simResult.value?.costs
  if (!costs) return []
  return SIM_COST_KEYS.flatMap((item) => {
    const raw = costs[item.key]
    const numeric = typeof raw === 'number' ? raw : Number(raw)
    if (!Number.isFinite(numeric)) return []
    return [{ label: item.label, value: numeric, tone: 'neutral' as const }]
  })
})

function tradeSideLabel(side: string): string {
  if (side === 'buy') return 'Покупка'
  if (side === 'sell') return 'Продажа'
  return side || '—'
}

function tradeReasonLabel(reason: string): string {
  const labels: Record<string, string> = {
    exit: 'Выход по сигналу',
    stop_loss: 'Стоп-лосс',
    take_profit: 'Тейк-профит',
    rebalance: 'Ребалансировка',
    universe_exit: 'Выход из вселенной',
  }
  return labels[reason] ?? reason ?? '—'
}

const SIM_COST_KEYS: Array<{ key: string; label: string }> = [
  { key: 'commission_bps', label: 'Комиссия, б.п.' },
  { key: 'slippage_bps', label: 'Проскальзывание, б.п.' },
  { key: 'max_participation', label: 'Макс. доля участия' },
  { key: 'initial_cash', label: 'Начальный капитал' },
  { key: 'round_trip_cost', label: 'Круговые издержки' },
]

function costValue(key: string): string {
  const costs = simResult.value?.costs
  if (!costs) return '—'
  const value = costs[key]
  if (value === null || value === undefined || value === '') return '—'
  return String(value)
}

/* ---- lifecycle --------------------------------------------------------- */

onBeforeUnmount(() => {
  unmounted = true
  cancelLoop()
})
</script>

<template>
  <div class="workspace sims">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Исследования</p>
        <h1>Симуляции</h1>
        <p class="page-head__lead">
          Повтор истории с виртуальными часами, которые не видят будущих баров, и
          быстрый прогон одного инструмента с реальными издержками.
        </p>
      </div>
    </div>

    <Tabs v-model:value="activeTab">
      <TabList>
        <Tab value="replay">Повтор истории</Tab>
        <Tab value="quick">Быстрый прогон</Tab>
      </TabList>

      <TabPanels>
        <!-- ======================================================= replay -->
        <TabPanel value="replay">
          <div class="sims__grid">
            <!-- sessions -->
            <div class="u-stack">
              <GlassPanel label="Повторы истории">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Повторы истории</h2>
                  <Button
                    aria-label="Обновить список повторов"
                    severity="secondary"
                    text
                    size="small"
                    :loading="replaySessions.isFetching.value"
                    @click="replaySessions.refetch()"
                  >
                    <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
                  </Button>
                </div>

                <RetryPanel
                  v-if="replaySessions.isError.value"
                  :error="replaySessions.error.value"
                  compact
                  title="Повторы истории недоступны"
                  @retry="replaySessions.refetch()"
                />
                <SkeletonBlock v-else-if="replaySessions.isPending.value" :lines="4" />
                <EmptyState
                  v-else-if="(replaySessions.data.value?.items ?? []).length === 0"
                  title="Повторов истории ещё нет"
                  description="Создайте повтор справа: виртуальные часы начнутся с выбранного момента и не откроют будущие бары."
                  compact
                />
                <DataTable
                  v-else
                  :value="replaySessions.data.value?.items ?? []"
                  size="small"
                  data-key="session_id"
                  class="sims__table"
                  responsive-layout="scroll"
                >
                  <Column header="Повтор" style="min-width: 150px">
                    <template #body="{ data }">
                      <div class="sims__cell">
                        <span>с {{ formatDateTime(data.start) }}</span>
                        <span class="u-muted sims__cell-sub">
                          по {{ formatDateTime(data.end) }}
                        </span>
                      </div>
                    </template>
                  </Column>
                  <Column header="Статус" style="min-width: 110px">
                    <template #body="{ data }">
                      <StatusIndicator :status="data.playing ? 'running' : data.status" size="sm" />
                    </template>
                  </Column>
                  <Column header="Часы" style="min-width: 150px">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(data.clock) }}</span>
                    </template>
                  </Column>
                  <Column header="Интервал" style="min-width: 80px">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ data.interval_min }} мин</span>
                    </template>
                  </Column>
                  <Column header="×" style="min-width: 56px">
                    <template #body="{ data }">
                      <span class="u-tabular">×{{ data.speed }}</span>
                    </template>
                  </Column>
                  <Column header="">
                    <template #body="{ data }">
                      <Button
                        label="Открыть"
                        size="small"
                        :severity="data.session_id === selectedSessionId ? 'primary' : 'secondary'"
                        :text="data.session_id !== selectedSessionId"
                        @click="openSession(data.session_id)"
                      />
                    </template>
                  </Column>
                </DataTable>
              </GlassPanel>

              <!-- create -->
              <GlassPanel label="Новый повтор истории">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Создать повтор</h2>
                  <CirclePlay :size="15" aria-hidden="true" class="u-muted" />
                </div>

                <div class="sims__form">
                  <div class="sims__field">
                    <label class="sims__label" for="replay-dataset">Набор данных</label>
                    <Select
                      id="replay-dataset"
                      v-model="createForm.dataset"
                      :options="datasetOptions"
                      option-label="label"
                      option-value="value"
                      :loading="datasets.isPending.value"
                      placeholder="Выберите набор"
                      class="sims__control"
                    />
                  </div>

                  <div class="sims__row">
                    <div class="sims__field">
                      <label class="sims__label" for="replay-start">Начало (МСК)</label>
                      <InputText
                        id="replay-start"
                        v-model="createForm.start"
                        type="datetime-local"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="replay-end">Окончание (МСК)</label>
                      <InputText
                        id="replay-end"
                        v-model="createForm.end"
                        type="datetime-local"
                        class="sims__control"
                      />
                    </div>
                  </div>

                  <div class="sims__row sims__row--3">
                    <div class="sims__field">
                      <label class="sims__label" for="replay-interval">Интервал</label>
                      <Select
                        id="replay-interval"
                        v-model="createForm.intervalMin"
                        :options="INTERVAL_OPTIONS"
                        option-label="label"
                        option-value="value"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="replay-speed">Скорость</label>
                      <Select
                        id="replay-speed"
                        v-model="createForm.speed"
                        :options="SPEED_OPTIONS"
                        option-label="label"
                        option-value="value"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="replay-model">Модель (необязательно)</label>
                      <Select
                        id="replay-model"
                        v-model="createForm.modelId"
                        :options="modelOptions"
                        option-label="label"
                        option-value="value"
                        show-clear
                        :loading="models.isPending.value"
                        placeholder="Без модели"
                        class="sims__control"
                      />
                    </div>
                  </div>

                  <div class="sims__row">
                    <div class="sims__field">
                      <label class="sims__label" for="replay-account">Счёт (необязательно)</label>
                      <Select
                        id="replay-account"
                        v-model="createForm.accountId"
                        :options="accountOptions"
                        option-label="label"
                        option-value="value"
                        show-clear
                        :loading="accounts.isPending.value"
                        placeholder="Без привязки к счёту"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="replay-instruments">Инструменты (необязательно)</label>
                      <MultiSelect
                        id="replay-instruments"
                        v-model="createForm.instrumentIds"
                        :options="createInstrumentOptions"
                        option-label="label"
                        option-value="value"
                        display="chip"
                        filter
                        :max-selected-labels="2"
                        :loading="createInstruments.isPending.value"
                        placeholder="Все инструменты набора"
                        class="sims__control"
                      />
                    </div>
                  </div>
                </div>

                <Message v-if="createError" severity="error" :closable="false">
                  Не удалось создать повтор: {{ createError.message }}
                  <ul v-if="createError.fieldErrors.length" class="sims__field-errors">
                    <li v-for="field in createError.fieldErrors" :key="field.field">
                      <code>{{ field.field }}</code> — {{ field.message }}
                    </li>
                  </ul>
                </Message>

                <p v-if="createBlockReason" class="sims__block-reason">{{ createBlockReason }}</p>

                <div class="sims__actions">
                  <Button
                    label="Создать повтор"
                    :loading="createReplay.isPending.value"
                    :disabled="Boolean(createBlockReason) || createReplay.isPending.value"
                    @click="submitCreate"
                  >
                    <template #icon><CirclePlay :size="15" aria-hidden="true" /></template>
                  </Button>
                </div>
              </GlassPanel>
            </div>

            <!-- active session -->
            <div class="u-stack">
              <GlassPanel label="Управление повтором">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Виртуальные часы</h2>
                  <Clock :size="15" aria-hidden="true" class="u-muted" />
                </div>

                <RetryPanel
                  v-if="session.isError.value"
                  :error="session.error.value"
                  compact
                  title="Повтор недоступен"
                  @retry="session.refetch()"
                />
                <SkeletonBlock v-else-if="session.isPending.value && selectedSessionId" :lines="5" />

                <EmptyState
                  v-else-if="!selectedSessionRow"
                  title="Повтор не выбран"
                  description="Создайте повтор истории или откройте существующий из списка слева."
                  compact
                />

                <template v-else>
                  <div class="replay__head">
                    <div class="replay__head-meta">
                      <StatusIndicator :status="isPlaying ? 'running' : sessionStatus" />
                      <Tag :value="`×${selectedSessionRow.speed}`" severity="secondary" />
                      <Tag :value="`${selectedSessionRow.interval_min} мин`" severity="secondary" />
                      <FreshnessIndicator :at="selectedSessionRow.updated_at" label="обновлено" />
                    </div>
                  </div>

                  <dl class="replay__kv">
                    <div>
                      <dt>Виртуальные часы</dt>
                      <dd class="u-tabular">{{ formatDateTime(selectedSessionRow.clock) }}</dd>
                    </div>
                    <div>
                      <dt>Видимых баров</dt>
                      <dd class="u-tabular">
                        {{ lastBarsCount !== null ? formatInteger(lastBarsCount) : '—' }}
                      </dd>
                    </div>
                    <div>
                      <dt>Начало</dt>
                      <dd class="u-tabular">{{ formatDateTime(selectedSessionRow.start) }}</dd>
                    </div>
                    <div>
                      <dt>Окончание</dt>
                      <dd class="u-tabular">{{ formatDateTime(selectedSessionRow.end) }}</dd>
                    </div>
                  </dl>

                  <div class="replay__timeline" role="group" aria-label="Положение виртуальных часов">
                    <ProgressBar
                      :value="timelinePercent"
                      :show-value="false"
                      class="replay__progress"
                    />
                    <div class="replay__timeline-labels">
                      <span class="u-muted">{{ formatDateTime(selectedSessionRow.start) }}</span>
                      <span class="u-tabular">{{ timelinePercent.toFixed(1) }} %</span>
                      <span class="u-muted">{{ formatDateTime(selectedSessionRow.end) }}</span>
                    </div>
                  </div>

                  <Message v-if="controlError" severity="error" :closable="false">
                    {{ controlError.message }}
                  </Message>
                  <Message v-if="tickError" severity="warn" :closable="false">
                    {{ tickError }}
                  </Message>

                  <div class="replay__controls">
                    <Button
                      v-if="!isPlaying"
                      label="Запустить повтор"
                      :loading="replayControl.isPending.value"
                      :disabled="!canPlay"
                      :aria-describedby="controlBlockReason('play') ? 'replay-play-reason' : undefined"
                      @click="sendControl('play')"
                    >
                      <template #icon><Play :size="15" aria-hidden="true" /></template>
                    </Button>
                    <Button
                      v-else
                      label="Пауза"
                      severity="secondary"
                      :loading="replayControl.isPending.value"
                      :disabled="!canPause"
                      @click="sendControl('pause')"
                    >
                      <template #icon><Pause :size="15" aria-hidden="true" /></template>
                    </Button>
                    <Button
                      label="Шаг"
                      severity="secondary"
                      :loading="replayControl.isPending.value"
                      :disabled="!canStep"
                      :aria-describedby="controlBlockReason('step') ? 'replay-step-reason' : undefined"
                      @click="sendControl('step')"
                    >
                      <template #icon><SkipForward :size="15" aria-hidden="true" /></template>
                    </Button>
                    <Button
                      label="Вернуть к началу"
                      severity="secondary"
                      :loading="replayControl.isPending.value"
                      :disabled="!canReset"
                      @click="sendControl('reset')"
                    >
                      <template #icon><RotateCcw :size="15" aria-hidden="true" /></template>
                    </Button>
                    <Button
                      label="Стоп"
                      severity="danger"
                      outlined
                      :loading="replayControl.isPending.value"
                      :disabled="!canStop"
                      @click="sendControl('stop')"
                    >
                      <template #icon><Square :size="14" aria-hidden="true" /></template>
                    </Button>
                  </div>

                  <div class="replay__speed">
                    <span class="sims__label">Скорость</span>
                    <Select
                      :model-value="selectedSessionRow.speed"
                      :options="SPEED_OPTIONS"
                      option-label="label"
                      option-value="value"
                      :disabled="replayControl.isPending.value || isFinished"
                      aria-label="Скорость повтора"
                      class="replay__speed-select"
                      @update:model-value="(value) => changeSpeed(Number(value))"
                    />
                    <p class="u-muted replay__speed-hint">
                      Пока повтор идёт, часы двигаются только вперёд — по одному шагу за раз.
                    </p>
                  </div>

                  <p v-if="controlBlockReason('play') && !isPlaying" class="sims__block-reason">
                    {{ controlBlockReason('play') }}
                  </p>
                  <p v-if="controlBlockReason('step') && isPlaying" class="sims__block-reason">
                    {{ controlBlockReason('step') }}
                  </p>
                </template>
              </GlassPanel>

              <!-- visible bars -->
              <GlassPanel label="Видимые бары" flush>
                <div class="replay__bars-head">
                  <h2>Видимые бары</h2>
                  <Tag
                    :value="'только уже доступные данные'"
                    severity="secondary"
                    class="replay__rule-tag"
                  />
                </div>
                <div class="replay__bars-meta">
                  <span v-if="lastBarsCount !== null" class="u-muted">
                    Видно: <strong class="u-tabular">{{ formatInteger(lastBarsCount) }}</strong>
                  </span>
                  <span v-if="lastBarsWithheld !== null" class="u-muted">
                    Скрыто: <strong class="u-tabular">{{ formatInteger(lastBarsWithheld) }}</strong>
                  </span>
                </div>

                <Message
                  v-if="lastControl?.bars.warning"
                  severity="warn"
                  :closable="false"
                  class="replay__bars-warning"
                >
                  {{ lastControl.bars.warning }}
                </Message>

                <DataTable
                  v-if="lastBars.length > 0"
                  :value="lastBars"
                  size="small"
                  class="sims__table"
                  responsive-layout="scroll"
                  :paginator="lastBars.length > 15"
                  :rows="15"
                >
                  <Column header="Бар" style="min-width: 150px">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(barCell(data, 'ts')) }}</span>
                    </template>
                  </Column>
                  <Column header="Стал доступен" style="min-width: 150px">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(barCell(data, 'available_at')) }}</span>
                    </template>
                  </Column>
                  <Column header="Инструмент" style="min-width: 120px">
                    <template #body="{ data }">
                      <span class="u-mono">{{ barInstrumentLabel(data) }}</span>
                    </template>
                  </Column>
                  <Column header="Цена закрытия" style="min-width: 90px">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ barCell(data, 'close') }}</span>
                    </template>
                  </Column>
                  <Column header="Объём" style="min-width: 90px">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ barCell(data, 'volume') }}</span>
                    </template>
                  </Column>
                </DataTable>
                <p v-else class="replay__bars-empty u-muted">
                  Бары появятся после шага или запуска повтора: экран показывает только то, что
                  вернул сервер.
                </p>
                <p v-if="lastControl?.bars.truncated" class="replay__bars-empty u-muted">
                  Сервер вернул сокращённую выборку (до 500 строк).
                </p>
              </GlassPanel>

              <!-- trades unavailable -->
              <GlassPanel label="Сделки при повторе">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Сделки и исполнения</h2>
                  <CircleAlert :size="15" aria-hidden="true" class="u-muted" />
                </div>
                <EmptyState
                  title="Повтор истории не показывает сделки"
                  description="Повтор хранит виртуальные часы и видимые бары; журнала сделок и исполнений у него нет. Экран не придумывает сделки: для исполнений используйте виртуальный счёт в «Терминале» или быстрый прогон."
                  tone="warning"
                  compact
                >
                  <Button
                    label="Открыть быстрый прогон"
                    severity="secondary"
                    size="small"
                    @click="activeTab = 'quick'"
                  >
                    <template #icon><Activity :size="14" aria-hidden="true" /></template>
                  </Button>
                </EmptyState>
              </GlassPanel>
            </div>
          </div>
        </TabPanel>

        <!-- ==================================================== quick run -->
        <TabPanel value="quick">
          <div class="sims__grid">
            <!-- form -->
            <div class="u-stack">
              <GlassPanel label="Параметры прогона">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Один инструмент</h2>
                  <Target :size="15" aria-hidden="true" class="u-muted" />
                </div>

                <div class="sims__form">
                  <div class="sims__field">
                    <label class="sims__label" for="sim-dataset">Набор данных</label>
                    <Select
                      id="sim-dataset"
                      v-model="simDataset"
                      :options="datasetOptions"
                      option-label="label"
                      option-value="value"
                      :loading="simDatasets.isPending.value"
                      placeholder="Выберите набор"
                      class="sims__control"
                    />
                  </div>
                  <div class="sims__field">
                    <label class="sims__label" for="sim-instrument">Инструмент</label>
                    <Select
                      id="sim-instrument"
                      v-model="simInstrumentId"
                      :options="simInstrumentOptions"
                      option-label="label"
                      option-value="value"
                      :loading="simInstruments.isPending.value"
                      :disabled="!simDataset"
                      placeholder="Выберите инструмент"
                      class="sims__control"
                    />
                  </div>

                  <div class="sims__row">
                    <div class="sims__field">
                      <label class="sims__label" for="sim-capital">Капитал, ₽</label>
                      <InputNumber
                        id="sim-capital"
                        v-model="simCapital"
                        :min="1"
                        :max="1_000_000_000"
                        :step="10_000"
                        :max-fraction-digits="2"
                        show-buttons
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="sim-lot">Лот</label>
                      <InputNumber
                        id="sim-lot"
                        v-model="simLot"
                        :min="1"
                        :max="100_000"
                        :step="1"
                        :max-fraction-digits="0"
                        show-buttons
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                  </div>

                  <div class="sims__row sims__row--3">
                    <div class="sims__field">
                      <label class="sims__label" for="sim-commission">Комиссия, б.п.</label>
                      <InputNumber
                        id="sim-commission"
                        v-model="simCommissionBps"
                        :min="0"
                        :max="1000"
                        :step="0.5"
                        :max-fraction-digits="2"
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="sim-slippage">Проскальзывание, б.п.</label>
                      <InputNumber
                        id="sim-slippage"
                        v-model="simSlippageBps"
                        :min="0"
                        :max="1000"
                        :step="0.5"
                        :max-fraction-digits="2"
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="sim-participation">Макс. доля участия</label>
                      <InputNumber
                        id="sim-participation"
                        v-model="simMaxParticipation"
                        :min="0.0001"
                        :max="1"
                        :step="0.01"
                        :max-fraction-digits="4"
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                  </div>

                  <div class="sims__row sims__row--3">
                    <div class="sims__field">
                      <label class="sims__label" for="sim-stop">Стоп-лосс (доля)</label>
                      <InputNumber
                        id="sim-stop"
                        v-model="simStopLossPct"
                        :min="0"
                        :max="1"
                        :step="0.01"
                        :max-fraction-digits="4"
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="sim-take">Тейк-профит (доля)</label>
                      <InputNumber
                        id="sim-take"
                        v-model="simTakeProfitPct"
                        :min="0"
                        :max="10"
                        :step="0.01"
                        :max-fraction-digits="4"
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                    <div class="sims__field">
                      <label class="sims__label" for="sim-threshold">Порог сигнала</label>
                      <InputNumber
                        id="sim-threshold"
                        v-model="simEntryThreshold"
                        :min="-1"
                        :max="1"
                        :step="0.001"
                        :max-fraction-digits="4"
                        :allow-empty="false"
                        class="sims__control"
                      />
                    </div>
                  </div>
                </div>

                <p class="u-muted sims__hint">
                  Сигнал по умолчанию — следование за предыдущим движением цены: его знак
                  сравнивается с порогом. Сделки исполняются по следующей доступной цене,
                  с явными комиссией и проскальзыванием. Короткие позиции не открываются.
                </p>

                <Message v-if="simError" severity="error" :closable="false">
                  {{ simError.message }}
                </Message>

                <p v-if="simBlockReason" class="sims__block-reason">{{ simBlockReason }}</p>

                <div class="sims__actions">
                  <Button
                    label="Запустить прогон"
                    :loading="runSimulation.isPending.value"
                    :disabled="Boolean(simBlockReason) || runSimulation.isPending.value"
                    @click="submitSimulation"
                  >
                    <template #icon><Activity :size="15" aria-hidden="true" /></template>
                  </Button>
                  <Button
                    label="Запустить в фоне"
                    severity="secondary"
                    :loading="submitJob.isPending.value || Boolean(backgroundJobId)"
                    :disabled="Boolean(simBlockReason) || Boolean(backgroundJobId) || submitJob.isPending.value"
                    @click="submitBackgroundSimulation"
                  >
                    <template #icon><History :size="14" aria-hidden="true" /></template>
                  </Button>
                </div>

                <div v-if="backgroundJobId" class="sims__bg-job">
                  <p class="sims__label">Фоновая задача</p>
                  <JobProgress v-if="backgroundJob.data.value" :job="backgroundJob.data.value" compact />
                  <SkeletonBlock v-else :lines="1" />
                </div>
              </GlassPanel>

              <GlassPanel v-if="simulationScope.data.value" label="Область применимости">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Что умеет симуляция</h2>
                  <Info :size="15" aria-hidden="true" class="u-muted" />
                </div>
                <p class="u-muted sims__hint">
                  За один прогон проверяется <strong>{{ simulationScope.data.value.supported_instruments }}</strong>
                  инструмент. Портфельная симуляция по нескольким инструментам:
                  <strong>{{ simulationScope.data.value.multi_instrument.supported ? 'да' : 'нет' }}</strong>.
                  {{ simulationScope.data.value.multi_instrument.reason }}
                </p>
                <p class="u-muted sims__hint">
                  Если стоп-лосс и тейк-профит срабатывают одновременно, приоритет задан
                  правилом сервера.
                </p>
              </GlassPanel>
            </div>

            <!-- result -->
            <div class="u-stack">
              <GlassPanel label="Результат">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Итог симуляции</h2>
                  <ChartCandlestick :size="15" aria-hidden="true" class="u-muted" />
                </div>

                <SkeletonBlock v-if="runSimulation.isPending.value" :lines="5" />

                <EmptyState
                  v-else-if="!simResult"
                  title="Прогонов ещё не было"
                  description="Выберите инструмент и запустите прогон: экран покажет метрики, кривую капитала, просадку и сделки по реальным барам выбранного набора."
                  compact
                />

                <template v-else>
                  <div class="sims__result-head">
                    <div class="sims__result-meta">
                      <StatusIndicator status="ok" label="прогон выполнен" size="sm" />
                      <Tag :value="simInstrumentLabel" severity="secondary" />
                      <Tag :value="`${simResult.bars} баров`" severity="secondary" />
                      <FreshnessIndicator :at="simResult.generated_at" label="расчёт" />
                    </div>
                  </div>

                  <div class="sims__kpis">
                    <MetricCard
                      label="Начальный капитал"
                      :value="formatMoney(simResult.metrics.initial_cash)"
                      size="sm"
                    />
                    <MetricCard
                      label="Итоговый капитал"
                      :value="formatMoney(simResult.metrics.final_equity)"
                      size="sm"
                    />
                    <MetricCard
                      label="Чистый результат"
                      :value="formatMoney(simResult.metrics.net_pnl)"
                      :delta="formatPercent(simResult.metrics.net_pnl_pct)"
                      :delta-tone="simResult.metrics.net_pnl_pct > 0 ? 'positive' : simResult.metrics.net_pnl_pct < 0 ? 'negative' : 'neutral'"
                      size="sm"
                    />
                    <MetricCard
                      label="Макс. просадка"
                      :value="formatPercent(simResult.metrics.max_drawdown)"
                      size="sm"
                    />
                    <MetricCard
                      label="Оборот"
                      :value="formatRatio(simResult.metrics.turnover)"
                      hint="объём сделок к капиталу"
                      size="sm"
                    />
                    <MetricCard
                      label="Сделок"
                      :value="String(simResult.metrics.trade_count)"
                      :secondary="`пропущено сигналов: ${simResult.metrics.skipped_count}`"
                      size="sm"
                    />
                    <MetricCard
                      label="Доля исполнения"
                      :value="formatPercent(simResult.metrics.fill_rate)"
                      :secondary="`шагов: ${simResult.metrics.steps}`"
                      size="sm"
                    />
                  </div>

                  <Message v-for="(warning, index) in simResult.warnings" :key="`warn-${index}`" severity="warn" :closable="false">
                    {{ warning }}
                  </Message>

                  <p class="u-muted sims__hint">
                    Метрики — результат одного инструмента на исторических барах. Прошлые
                    результаты не гарантируют будущую доходность.
                  </p>
                </template>
              </GlassPanel>

              <template v-if="simResult">
                <div class="sims__charts">
                  <GlassPanel label="Кривая капитала">
                    <Activity :size="15" aria-hidden="true" class="u-muted" />
                    <template v-if="simEquityPoints.length > 0">
                      <EquityChart
                        :points="simEquityPoints"
                        :x-label="stepLabel"
                        :show-benchmark="false"
                        :show-segments="false"
                        :height="280"
                      />
                    </template>
                    <p v-else class="sims__empty-chart u-muted">
                      Сервер не вернул кривую капитала для этого прогона.
                    </p>
                  </GlassPanel>

                  <GlassPanel label="Просадка">
                    <template v-if="simDrawdownPoints.length > 0">
                      <DrawdownChart
                        :points="simDrawdownPoints"
                        :x-label="stepLabel"
                        :height="200"
                      />
                    </template>
                    <p v-else class="sims__empty-chart u-muted">
                      Сервер не вернул ряд просадки.
                    </p>
                  </GlassPanel>
                </div>

                <GlassPanel label="Сделки" flush>
                  <div class="sims__trades-head">
                    <h2>Сделки</h2>
                    <Tag :value="`${simTradeCount} шт.`" severity="secondary" />
                  </div>
                  <EmptyState
                    v-if="simResult.trades.length === 0"
                    title="Сделок не было"
                    description="Сигналы не сформировали ни одной исполненной сделки. Это честный результат прогона, а не ошибка."
                    compact
                  />
                  <DataTable
                    v-else
                    :value="simResult.trades"
                    size="small"
                    class="sims__table"
                    responsive-layout="scroll"
                    :paginator="simResult.trades.length > 15"
                    :rows="15"
                  >
                    <Column header="Время исполнения" style="min-width: 160px">
                      <template #body="{ data }">
                        <span class="u-tabular">{{ formatDateTime(data.executed_at) }}</span>
                      </template>
                    </Column>
                    <Column header="Сторона" style="min-width: 100px">
                      <template #body="{ data }">
                        <Tag
                          :value="tradeSideLabel(data.side)"
                          :severity="data.side === 'buy' ? 'info' : 'warn'"
                        />
                      </template>
                    </Column>
                    <Column header="Кол-во" style="min-width: 80px">
                      <template #body="{ data }">
                        <span class="u-tabular">{{ formatInteger(data.quantity) }}</span>
                      </template>
                    </Column>
                    <Column header="Цена" style="min-width: 110px">
                      <template #body="{ data }">
                        <MoneyText :value="data.price" size="sm" :tone="false" />
                      </template>
                    </Column>
                    <Column header="Объём" style="min-width: 110px">
                      <template #body="{ data }">
                        <MoneyText :value="data.notional" size="sm" :tone="false" />
                      </template>
                    </Column>
                    <Column header="Издержки" style="min-width: 100px">
                      <template #body="{ data }">
                        <MoneyText :value="data.cost" size="sm" :tone="false" />
                      </template>
                    </Column>
                    <Column header="Причина" style="min-width: 140px">
                      <template #body="{ data }">
                        <span>{{ tradeReasonLabel(data.reason) }}</span>
                      </template>
                    </Column>
                  </DataTable>
                </GlassPanel>

                <GlassPanel label="Издержки">
                  <dl class="sims__costs">
                    <div v-for="item in SIM_COST_KEYS" :key="item.key">
                      <dt>{{ item.label }}</dt>
                      <dd class="u-tabular">{{ costValue(item.key) }}</dd>
                    </div>
                  </dl>
                  <div v-if="simSideSegments.length > 0 || simCostBars.length > 0" class="sims__visuals">
                    <div v-if="simSideSegments.length > 0" class="sims__visual">
                      <h3>Сделки по сторонам</h3>
                      <DonutChart
                        :segments="simSideSegments"
                        :center-value="String(simTradeCount)"
                        center-label="сделок"
                        :description="'Покупки и продажи в прогоне'"
                        :height="120"
                        legend-position="bottom"
                      />
                    </div>
                    <div v-if="simCostBars.length > 0" class="sims__visual">
                      <h3>Параметры издержек</h3>
                      <BarChart
                        :items="simCostBars"
                        :description="'Параметры издержек прогона'"
                        :height="140"
                      />
                    </div>
                  </div>
                  <p v-if="simResult.skipped.length > 0" class="u-muted sims__hint">
                    Пропущено сигналов: {{ simResult.skipped.length }} (причины — в ответе
                    сервера; экран не выдумывает исполнения).
                  </p>
                </GlassPanel>
              </template>
            </div>
          </div>
        </TabPanel>
      </TabPanels>
    </Tabs>
  </div>
</template>

<style scoped>
.sims__visuals {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: var(--space-3);
  align-items: start;
  margin-top: var(--space-2);
}

.sims__visual {
  min-width: 0;
}

.sims__visual h3 {
  margin: 0 0 var(--space-2);
  font-size: 10px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

@media (max-width: 767px) {
  .sims__visuals {
    grid-template-columns: minmax(0, 1fr);
  }
}

.sims__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.sims__title {
  font-size: var(--font-20);
}

.sims__subtitle {
  font-size: var(--font-12);
  max-width: 78ch;
  line-height: 1.5;
  margin-top: 2px;
}

.sims__grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--space-3);
  align-items: start;
}

@media (min-width: 1024px) {
  .sims__grid {
    grid-template-columns: minmax(0, 0.95fr) minmax(0, 1.05fr);
  }
}

.sims__table {
  width: 100%;
}

.sims__cell {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.sims__cell-sub {
  font-size: 10px;
}

.sims__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.sims__row {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-2);
}

.sims__row--3 {
  grid-template-columns: repeat(3, minmax(0, 1fr));
}

@media (max-width: 599px) {
  .sims__row,
  .sims__row--3 {
    grid-template-columns: minmax(0, 1fr);
  }
}

.sims__field {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.sims__label {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.sims__control {
  width: 100%;
}

.sims__block-reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.4;
}

.sims__hint {
  font-size: 11px;
  line-height: 1.5;
}

.sims__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.sims__field-errors {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
}

.sims__bg-job {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
}

.replay__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.replay__head-meta {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.replay__kv {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: var(--space-2);
  margin: 0;
}

.replay__kv div {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.replay__kv dt {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.replay__kv dd {
  margin: 0;
  font-size: var(--font-14);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.replay__timeline {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.replay__progress {
  height: 8px;
}

.replay__timeline-labels {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 10px;
}

.replay__controls {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
  align-items: center;
}

.replay__speed {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.replay__speed-select {
  max-width: 140px;
}

.replay__speed-hint {
  font-size: 10px;
  line-height: 1.4;
}

.replay__bars-head,
.sims__trades-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
  padding: var(--space-3) var(--space-4) 0;
}

.replay__bars-meta {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
  font-size: 11px;
  padding: 0 var(--space-4);
}

.replay__bars-warning {
  margin: 0 var(--space-4);
}

.replay__bars-empty {
  font-size: 11px;
  line-height: 1.5;
  padding: var(--space-3) var(--space-4) var(--space-4);
}

.replay__rule-tag {
  font-size: 10px;
}

.sims__result-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.sims__result-meta {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.sims__kpis {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: var(--space-3);
}

.sims__charts {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--space-3);
}

.sims__empty-chart {
  font-size: 11px;
  padding: var(--space-3);
  text-align: center;
}

.sims__costs {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: var(--space-2);
  margin: 0;
}

.sims__costs div {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.sims__costs dt {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.sims__costs dd {
  margin: 0;
  font-size: var(--font-12);
  font-weight: 600;
}
</style>
