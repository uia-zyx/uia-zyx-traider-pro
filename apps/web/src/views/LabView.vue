<script setup lang="ts">
/**
 * Lab (лаборатория).
 *
 * Flow: configure → «Подготовить и проверить» (preflight) → «Начать обучение»
 * (job) → progress via polling → results.
 *
 * The safety rule: the launch button unlocks ONLY when preflight `ready` is true
 * AND the validated config still matches what is on screen. Any edit re-arms the
 * check, so a user cannot validate one setup and launch another.
 *
 * Contract notes (verified against the backend):
 * - preflight body is `PreflightRequest` (`dataset`, `algorithms[]`, `preset`,
 *   `n_folds`, `horizon_bars`, `embargo_bars`, `test_fraction`, `risk_profile`,
 *   `capital`, `commission_bps`, `slippage_bps`, `interval_min`); it is advisory
 *   and returns 200 even when `ready` is false.
 * - job body is `POST /api/v1/jobs {kind:'train_experiment', request}`; the
 *   trainer accepts `initial_cash` (not `capital`), `algorithms[]`, `preset`,
 *   `top_k`, `max_trials`, `risk_limits`.
 * - portfolio RL (PPO/SAC/TD3) is not a scorer, so it runs as `kind='rl_train'`
 *   with the same dataset/preset and `total_timesteps`/`seeds`; results carry
 *   `cv` per fold and seed, `test` and an SB3 artifact manifest.
 * - the result carries `cv`, `test {available, metrics, equity}`, `benchmarks`,
 *   `folds` (with `equity_points` count, not the series), `trials`, `cache_stats`.
 *   The only equity series exposed to the UI is the held-out test curve; when it
 *   is absent we say so instead of inventing one.
 * - experiment history is derived from `GET /api/v1/jobs?kind=train_experiment`.
 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Button from 'primevue/button'
import Tabs from 'primevue/tabs'
import TabList from 'primevue/tablist'
import Tab from 'primevue/tab'
import TabPanels from 'primevue/tabpanels'
import TabPanel from 'primevue/tabpanel'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import {
  CircleAlert,
  CircleCheck,
  Play,
  History,
  ShieldCheck,
} from 'lucide-vue-next'
import { defineAsyncComponent } from 'vue'
import TrainingConfigurator, {
  type TrainingConfig,
  defaults as configDefaults,
} from '@/components/domain/TrainingConfigurator.vue'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import MetricCard from '@/components/ui/MetricCard.vue'
import PercentText from '@/components/ui/PercentText.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import JobProgress from '@/components/domain/JobProgress.vue'
import BarChart from '@/components/charts/BarChart.vue'
import DonutChart from '@/components/charts/DonutChart.vue'
import type { FeatureGraph } from '@/api/types'
import { useDatasets, useExperiments, useJob, useFeatureGraphPresets, useJobLogs } from '@/api/queries'
import { usePreflightRun, useSubmitJob } from '@/api/mutations'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import { ApiError } from '@/api/client'
import {
  DASH,
  durationBetween,
  formatBytes,
  formatDateTime,
  formatDuration,
  formatInteger,
  formatMoney,
  formatMultiple,
  formatNumber,
  formatPercent,
  formatRatio,
} from '@/lib/format'
import type { EquityPoint, Experiment, PreflightRequest, PreflightResponse } from '@/api/types'

const EquityChart = defineAsyncComponent(() => import('@/components/charts/EquityChart.vue'))
const DrawdownChart = defineAsyncComponent(() => import('@/components/charts/DrawdownChart.vue'))
const FeatureGraphEditor = defineAsyncComponent(
  () => import('@/components/features/FeatureGraphEditor.vue'),
)

const router = useRouter()
const context = useContextStore()
const tasks = useTasksStore()

/* ------------------------------------------------------------------ state */

const config = ref<TrainingConfig>(configDefaults())
const customGraph = ref<FeatureGraph|null>(null)
const validatedGraph = ref<FeatureGraph|null>(null)
const featurePresets = useFeatureGraphPresets()
const selectedFeaturePreset = computed(()=>featurePresets.data.value?.find(p=>p.preset_id===config.value.preset))
watch(()=>config.value.preset,()=>{customGraph.value=null;validatedGraph.value=null})
function chooseFeatures(preset:string) {
  customGraph.value=null
  config.value={...config.value,preset}
  onConfigChanged()
}
function applyGraph() {
  if (!validatedGraph.value) return
  customGraph.value=validatedGraph.value
  onConfigChanged()
}
const activeResearch = ref(true)

/** Incremented on every config change; the validated revision is tied to it. */
const revision = ref(0)
const validatedRevision = ref(-1)
const preflightResult = ref<PreflightResponse | null>(null)

const activeTab = ref('setup')
const selectedExperimentId = ref<string | null>(null)

const preflightMutation = usePreflightRun()
const submitJob = useSubmitJob()
const datasetsQuery = useDatasets()
const experiments = useExperiments()

const manifest = computed(
  () => (datasetsQuery.data.value ?? []).find((item) => item.manifest_id === context.manifestId) ?? null,
)

/** Interval used for the request: manifest wins, context is the fallback. */
const intervalMin = computed(() => {
  const value = manifest.value?.interval_min ?? context.intervalMin
  return Number.isFinite(value) && value > 0 ? value : 5
})

/* --------------------------------------------------------------- preflight */

/**
 * Independent sides go to the server as basis points; the form holds percents.
 * `Math.round` on a scaled value keeps 0.03 % from becoming 2.9999… bps.
 */
function bpsOf(percent: number): string {
  const value = Number.isFinite(percent) ? percent : 0
  return String(Number((value * 100).toFixed(4)))
}

const preflightPayload = computed<PreflightRequest>(() => ({
  dataset: context.manifestId ?? '',
  algorithms: [config.value.algorithm],
  preset: config.value.preset,
  graph: customGraph.value ?? undefined,
  n_folds: config.value.nFolds,
  horizon_bars: config.value.horizonBars,
  embargo_bars: config.value.embargoBars,
  test_fraction: config.value.testFraction,
  risk_profile: config.value.riskProfile,
  capital: String(config.value.capital),
  // Independent rates: `commission_bps` is deliberately NOT sent, because the
  // server rejects a payload that mixes the two styles.
  buy_bps: bpsOf(config.value.buyPercent),
  sell_bps: bpsOf(config.value.sellPercent),
  slippage_bps: config.value.slippageBps,
  interval_min: intervalMin.value,
  // The research preset is a *constraint*, resolved by the server: it clamps
  // positions, horizon, cadence and turnover and reports what it clamped. The
  // browser states which hypothesis it wants, not which limits it gets.
  active_research: activeResearch.value,
  research_preset: config.value.researchPreset || undefined,
  top_k: config.value.topK,
  params: { ...config.value.params },
}))

/** Preflight still describes what is currently on screen. */
const preflightFresh = computed(
  () => preflightResult.value !== null && validatedRevision.value === revision.value,
)

const ready = computed(() => preflightFresh.value && preflightResult.value?.ready === true)

const preflightErrors = computed(() => preflightResult.value?.errors ?? [])
const preflightWarnings = computed(() => preflightResult.value?.warnings ?? [])
const preflightChecks = computed(() => preflightResult.value?.checks ?? [])

/**
 * What the server narrowed to keep the research preset's promise. Shown inside
 * the preflight panel, because "позиций 99 уменьшено до 8" is part of the
 * verdict — the run is not the configuration the form displays.
 */
const presetClamps = computed<string[]>(
  () => preflightResult.value?.research_preset?.notes ?? [],
)

const presetApplied = computed(() => {
  const applied = preflightResult.value?.research_preset
  if (!applied) return null
  return {
    label: String((applied.preset as { label?: string } | null)?.label ?? applied.preset_id),
    topK: applied.top_k,
    limits: applied.resolved_limits,
  }
})

/** Readable Russian names for the server's preflight check keys. */
const PREFLIGHT_CHECK_LABELS: Record<string, string> = {
  dataset: 'Набор данных',
  feature_graph: 'Признаки',
  folds: 'Разбиение на отрезки',
}

const preflightCheckRows = computed(() =>
  preflightChecks.value.map((check) => {
    const parts = String(check.name ?? '').split(':')
    const key = parts[0] ?? ''
    const algorithm = parts[1] ?? ''
    if (key === 'algorithm') {
      return {
        ...check,
        label: `Алгоритм ${algorithm || ''}`.trim(),
        detailText: check.detail ? 'доступен для обучения' : '',
      }
    }
    return {
      ...check,
      label: PREFLIGHT_CHECK_LABELS[key] ?? 'Проверка',
      detailText: String(check.detail ?? '')
        .replace(/(\d+) инструментов?/g, '$1 инструм.')
        .replace(/(\d+) баров?/g, '$1 свечей')
        .replace(/\bpurge\b/g, 'отступ')
        .replace(/(\d+) фолдов?/g, '$1 отрезков')
        .replace(/(\d+) ошибок?/g, '$1 ошибок')
        .replace(/(\d+) предупреждений?/g, '$1 предупреждений'),
    }
  }),
)

const preflightCheckSegments = computed(() => {
  const passed = preflightChecks.value.filter((check) => check.ok).length
  const failed = preflightChecks.value.length - passed
  return [
    { label: 'Пройдено', value: passed },
    { label: 'Замечания', value: failed },
  ].filter((segment) => segment.value > 0)
})

/** Dependencies the server reports as missing (e.g. optional ML packages). */
const missingDependencies = computed(() =>
  Object.entries(preflightResult.value?.dependencies ?? {})
    .filter(([, available]) => available === false)
    .map(([name]) => name),
)

const cacheEstimate = computed(() => preflightResult.value?.cache_estimate ?? null)
const preflightDataset = computed(() => preflightResult.value?.dataset ?? null)
const effectiveFolds = computed(() => {
  const raw = preflightResult.value?.effective_config?.folds
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
})

const preflightError = computed(() => {
  const error = preflightMutation.error.value
  if (!error) return null
  return error instanceof ApiError ? error : new ApiError({ message: String(error) })
})

function onConfigChanged(): void {
  revision.value += 1
  // A new configuration is a new experiment: drop the selection of a past run.
  selectedExperimentId.value = null
}

function runPreflight(autoLaunch=false): void {
  if (!context.manifestId) return
  const checkedRevision = revision.value
  preflightMutation.mutate(preflightPayload.value, {
    onSuccess: (result) => {
      preflightResult.value = result
      validatedRevision.value = checkedRevision
      if (autoLaunch && result.ready && checkedRevision===revision.value) launchTraining(true)
    },
    onError: () => {
      preflightResult.value = null
      validatedRevision.value = -1
    },
  })
}

/* ------------------------------------------------------------------- job */

const jobId = ref<string | null>(null)
const jobIdRef = computed(() => jobId.value)
const job = useJob(jobIdRef, { refetchInterval: 5000 })
const liveLogs = useJobLogs(jobIdRef)

const jobIsTerminal = computed(
  () =>
    job.data.value?.status === 'succeeded' ||
    job.data.value?.status === 'failed' ||
    job.data.value?.status === 'cancelled' ||
    job.data.value?.status === 'interrupted',
)

const jobRunning = computed(() => jobId.value !== null && !jobIsTerminal.value)

const jobResult = computed<Record<string, unknown> | null>(() => {
  const raw = job.data.value?.result
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
})

const launchBlockReason = computed(() => {
  if (!context.manifestId) return 'Не выбран набор данных — выберите его на экране «Данные»'
  if (preflightMutation.isPending.value) return 'Идёт проверка конфигурации'
  if (!preflightResult.value) return 'При запуске сервер проверит параметры автоматически'
  if (!preflightFresh.value) return 'Конфигурация изменилась — при запуске проверим её заново'
  if (!ready.value) return 'Проверка не пройдена — смотрите ошибки ниже'
  if (jobRunning.value) return 'Обучение уже выполняется'
  if (submitJob.isPending.value) return 'Запуск…'
  return ''
})

const canLaunch = computed(() => launchBlockReason.value === '')

const launchError = computed(() => {
  const error = submitJob.error.value
  if (!error) return null
  return error instanceof ApiError ? error : new ApiError({ message: String(error) })
})

/**
 * Job request for `kind=train_experiment`. Mirrors the validated preflight
 * config (minus the preflight-only `capital` name, which the trainer reads as
 * `initial_cash`).
 */
const isPortfolioTask = computed(() => ['PPO', 'SAC', 'TD3'].includes(config.value.algorithm))

const jobRequestBody = computed<Record<string, unknown>>(() => {
  const request = preflightPayload.value
  const shared = {
    dataset: request.dataset, preset: request.preset, graph: request.graph, n_folds: request.n_folds,
    horizon_bars: request.horizon_bars, test_fraction: request.test_fraction,
    initial_cash: request.capital, buy_bps: request.buy_bps, sell_bps: request.sell_bps,
    slippage_bps: request.slippage_bps, interval_min: request.interval_min,
    active_research: request.active_research, research_preset: request.research_preset,
    top_k: request.top_k, risk_profile: request.risk_profile, params: request.params,
  }
  return isPortfolioTask.value ? {
    ...shared, algorithm: config.value.algorithm,
    seeds: Number(config.value.params.seeds ?? 1),
    total_timesteps: Number(config.value.params.total_timesteps ?? 32768),
  } : {
    ...shared, algorithms: request.algorithms, embargo_bars: request.embargo_bars,
    risk_profile: request.risk_profile, max_trials: config.value.maxTrials,
  }
})

function launchTraining(verified=false): void {
  if ((!verified && !canLaunch.value) || jobRunning.value || submitJob.isPending.value) return
  const portfolio = isPortfolioTask.value
  submitJob.mutate(
    {
      kind: portfolio ? 'rl_train' : 'train_experiment',
      request: jobRequestBody.value,
      priority: 0,
    },
    {
      onSuccess: (created) => {
        jobId.value = created.job_id
        selectedExperimentId.value = null
        tasks.track(created.job_id, created)
        tasks.notifyInfo(
          portfolio ? 'Обучение политики запущено' : 'Обучение запущено',
          'Прогресс появится в панели задач.',
        )
        activeTab.value = 'results'
      },
      onError: (error) => {
        if (error instanceof ApiError && error.isUnavailable) {
          tasks.notifyWarn('Обучение недоступно', 'Сервер сообщил, что этот вид задач выключен.')
        }
      },
    },
  )
}

/* --------------------------------------------------------------- results */

const experimentRows = computed(() => experiments.data.value?.items ?? [])

/** The current job's experiment wins; otherwise the selected history row. */
const latestExperiment = computed<Experiment | null>(() => {
  const items = experimentRows.value
  const currentId = typeof jobResult.value?.experiment_id === 'string' ? jobResult.value.experiment_id : null
  if (currentId) {
    const found = items.find((item) => item.experiment_id === currentId)
    if (found) return found
  }
  if (selectedExperimentId.value) {
    const selected = items.find((item) => item.experiment_id === selectedExperimentId.value)
    if (selected) return selected
  }
  const succeeded = items.find((item) => item.status === 'succeeded')
  return succeeded ?? items[0] ?? null
})

const currentExperimentId = computed(
  () => latestExperiment.value?.experiment_id ?? null,
)

/** Rich result for the run currently on screen (history rows have no equity series). */
const currentResult = computed<Record<string, unknown> | null>(() => {
  if (jobResult.value && latestExperiment.value?.experiment_id === jobResult.value.experiment_id) {
    return jobResult.value
  }
  return null
})

const experimentMetrics = computed(() => latestExperiment.value?.metrics ?? null)

const cvMetrics = computed<Record<string, unknown> | null>(() => {
  const fromResult = currentResult.value?.cv
  if (fromResult && typeof fromResult === 'object') return fromResult as Record<string, unknown>
  const history = experimentMetrics.value as Record<string, unknown> | null
  const fromHistory = history?.validation ?? history?.cv
  return fromHistory && typeof fromHistory === 'object' ? (fromHistory as Record<string, unknown>) : null
})

const testSection = computed<Record<string, unknown> | null>(() => {
  const saved = experimentMetrics.value?.test as Record<string, unknown> | undefined
  const raw = currentResult.value?.test ?? (saved?.metrics ? saved : null)
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
})

/**
 * Stress rows of the *stored* snapshot.
 *
 * Re-opening an experiment from history keeps only the flat test metrics plus the
 * measured stress list, so the section itself (with its ``available`` flag) is
 * gone. Reading stress from the snapshot keeps that panel, while the
 * "test unavailable" banner stays driven by the section — mixing the two shapes
 * made a finished run claim its holdout was missing.
 */
const storedStress = computed<unknown[]>(() => {
  const stored = experimentMetrics.value?.test
  if (!stored || typeof stored !== 'object') return []
  const rows = (stored as Record<string, unknown>).stress
  return Array.isArray(rows) ? rows : []
})

const testAvailable = computed(() => {
  if (testSection.value) return testSection.value.available === true
  // History rows: `validation`/`test` are only populated when the test was available.
  return Boolean(experimentMetrics.value?.test && typeof experimentMetrics.value.test === 'object')
})

const testUnavailableReason = computed(() => {
  if (testSection.value && testSection.value.available !== true) {
    return typeof testSection.value.reason === 'string'
      ? testSection.value.reason
      : 'отложенная выборка недоступна'
  }
  return ''
})

const testMetrics = computed<Record<string, unknown> | null>(() => {
  const raw = testSection.value?.metrics
  if (raw && typeof raw === 'object') return raw as Record<string, unknown>
  const fallback = experimentMetrics.value?.test
  return fallback && typeof fallback === 'object' ? fallback : null
})

/* ------------------------------------------------------- trading report */

/** Server-built report of what the model actually did (see research/report.py). */
const tradingReport = computed<Record<string, any> | null>(() => {
  const live = testSection.value?.report
  if (live && typeof live === 'object') return live as Record<string, any>
  const stored = experimentMetrics.value?.test
  if (stored && typeof stored === 'object') {
    const report = (stored as Record<string, any>).report
    if (report && typeof report === 'object') return report as Record<string, any>
  }
  return null
})

const reportSummaryRows = computed(() => {
  const report = tradingReport.value
  if (!report) return []
  const summary = report.summary ?? {}
  return [
    { key: 'cash', label: 'Стартовый капитал', value: formatMoney(summary.initial_cash, 'RUB', 2) },
    { key: 'final', label: 'Конечная стоимость', value: formatMoney(summary.final_equity, 'RUB', 2) },
    { key: 'pnl', label: 'Чистый результат', value: formatMoney(summary.net_pnl, 'RUB', 2) },
    {
      key: 'pct',
      label: 'Доходность',
      value:
        summary.net_pnl_pct === null || summary.net_pnl_pct === undefined
          ? DASH
          : formatPercent(summary.net_pnl_pct, { decimals: 2 }),
    },
    {
      key: 'dd',
      label: 'Макс. просадка',
      value:
        summary.max_drawdown === null || summary.max_drawdown === undefined
          ? DASH
          : formatPercent(summary.max_drawdown, { decimals: 2 }),
    },
    {
      key: 'turnover',
      label: 'Оборот к капиталу',
      value:
        summary.turnover === null || summary.turnover === undefined
          ? DASH
          : formatMultiple(summary.turnover),
    },
    { key: 'trades', label: 'Исполнений', value: formatInteger(summary.trade_count ?? null) },
    {
      key: 'fillrate',
      label: 'Доля исполнений',
      value:
        summary.fill_rate === null || summary.fill_rate === undefined
          ? DASH
          : formatPercent(summary.fill_rate, { decimals: 1 }),
    },
    { key: 'partial', label: 'Частичных исполнений', value: formatInteger(summary.partial_fills ?? null) },
    { key: 'realized', label: 'Реализованный PnL', value: formatMoney(summary.realized_pnl, 'RUB', 2) },
    { key: 'unrealized', label: 'Открытый PnL', value: formatMoney(summary.unrealized_pnl, 'RUB', 2) },
  ]
})

const reportCostRows = computed(() => {
  const costs = tradingReport.value?.costs
  if (!costs) return []
  return [
    { key: 'commission', label: 'Комиссия брокера', value: formatMoney(costs.commission_rub, 'RUB', 2) },
    { key: 'slippage', label: 'Проскальзывание', value: formatMoney(costs.slippage_rub, 'RUB', 2) },
    { key: 'total', label: 'Всего расходов', value: formatMoney(costs.total_rub, 'RUB', 2) },
    { key: 'turnover', label: 'Оборот', value: formatMoney(costs.turnover_rub, 'RUB', 2) },
    {
      key: 'bps',
      label: 'Расходы к обороту',
      value: costs.total_bps === null ? DASH : `${formatNumber(costs.total_bps, 2)} б.п.`,
    },
  ]
})

const reportBehaviourRows = computed(() => {
  const report = tradingReport.value
  if (!report) return []
  const behaviour = report.behaviour ?? {}
  const holding = behaviour.holding_bars ?? {}
  const rules = report.quality?.trading_rules ?? {}
  return [
    { key: 'days', label: 'Дней со сделками', value: formatInteger(behaviour.days_traded ?? null) },
    {
      key: 'daily',
      label: 'Максимальный оборот за день',
      value:
        behaviour.max_daily_turnover === null || behaviour.max_daily_turnover === undefined
          ? DASH
          : formatMultiple(behaviour.max_daily_turnover),
    },
    {
      key: 'meanfills',
      label: 'Сделок в среднем за день',
      value:
        behaviour.mean_daily_fills === null || behaviour.mean_daily_fills === undefined
          ? DASH
          : formatNumber(behaviour.mean_daily_fills, 2),
    },
    {
      key: 'exposure',
      label: 'Средняя доля в рынке',
      value:
        behaviour.exposure === null || behaviour.exposure === undefined
          ? DASH
          : formatPercent(behaviour.exposure, { decimals: 1 }),
    },
    {
      key: 'hold',
      label: 'Среднее удержание, баров',
      value:
        holding.average_bars === null || holding.average_bars === undefined
          ? DASH
          : formatNumber(holding.average_bars, 1),
    },
    { key: 'closed', label: 'Закрытых позиций', value: formatInteger(holding.closed_trades ?? null) },
    {
      key: 'rebalance',
      label: 'Пересмотр, баров',
      value: rules.rebalance_bars === undefined ? DASH : formatInteger(rules.rebalance_bars),
    },
    {
      key: 'minhold',
      label: 'Минимальное удержание, баров',
      value: rules.min_hold_bars === undefined ? DASH : formatInteger(rules.min_hold_bars),
    },
    {
      key: 'turncap',
      label: 'Лимит оборота за день',
      value:
        rules.turnover_daily_cap === undefined ? DASH : formatMultiple(rules.turnover_daily_cap),
    },
    {
      key: 'blocked',
      label: 'Заблокировано увеличений',
      value: formatInteger(rules.increases_blocked_hold ?? null),
    },
  ]
})

const reportQualityRows = computed(() => {
  const report = tradingReport.value
  if (!report) return []
  const quality = report.quality ?? {}
  return [
    {
      key: 'decisions',
      label: 'Решений принято',
      value: quality.decisions === undefined || quality.decisions === null ? DASH : formatInteger(quality.decisions),
    },
    {
      key: 'evaluations',
      label: 'Проверок на валидации',
      value: quality.evaluations === undefined || quality.evaluations === null ? DASH : formatInteger(quality.evaluations),
    },
    {
      key: 'best',
      label: 'Лучшая модель восстановлена',
      value:
        quality.best_checkpoint_restored === undefined
          ? DASH
          : quality.best_checkpoint_restored
            ? 'да'
            : 'нет',
    },
    {
      key: 'penalty',
      label: 'Штраф за просадку',
      value:
        quality.drawdown_penalty === undefined || quality.drawdown_penalty === null
          ? DASH
          : formatNumber(quality.drawdown_penalty, 5),
    },
    {
      key: 'spearman',
      label: 'Связь сигнала с доходностью',
      value:
        quality.spearman === undefined || quality.spearman === null
          ? DASH
          : formatNumber(quality.spearman, 4),
    },
  ]
})

const REPORT_REASON_LABELS: Record<string, string> = {
  zero_volume: 'Нулевой объём бара',
  insufficient_cash: 'Не хватило денег',
  nothing_to_sell: 'Нечего продавать',
  no_price: 'Нет цены',
  zero_price: 'Нулевая цена',
  below_one_lot: 'Меньше одного лота',
  partial_fill: 'Частичное исполнение',
  unknown: 'Неуказанная причина',
}

const reportReasonRows = computed(() =>
  ((tradingReport.value?.reasons ?? []) as Array<Record<string, any>>).map((row) => ({
    reason: String(row.reason ?? 'unknown'),
    label: REPORT_REASON_LABELS[String(row.reason)] ?? String(row.reason ?? 'Неизвестно'),
    count: row.count,
  })),
)

const reportDayRows = computed(() => tradingReport.value?.per_day ?? [])
const reportInstrumentRows = computed(() => tradingReport.value?.per_instrument ?? [])
const reportFills = computed(() => tradingReport.value?.fills ?? [])
const reportGaps = computed<string[]>(() => tradingReport.value?.gaps ?? [])

function sideLabel(side: unknown): string {
  if (side === 'buy') return 'Покупка'
  if (side === 'sell') return 'Продажа'
  return String(side ?? DASH)
}

/* -------------------------------------------------------------- chart data */

function toEquityPoints(raw: unknown): EquityPoint[] {
  if (!Array.isArray(raw)) return []
  const points: EquityPoint[] = []
  for (const item of raw) {
    if (!item || typeof item !== 'object') continue
    const record = item as Record<string, unknown>
    const equity = record.equity
    if (typeof equity !== 'number' && typeof equity !== 'string') continue
    const step = typeof record.step === 'number' ? record.step : points.length
    points.push({ at: String(step), equity })
  }
  return points
}

const testEquity = computed<EquityPoint[]>(() => {
  const fromResult = toEquityPoints(testSection.value?.equity)
  if (fromResult.length > 0) return fromResult
  // History rows carry the measured test curve from the finished job result;
  // show it instead of an empty panel when re-opening an experiment.
  return toEquityPoints(latestExperiment.value?.equity)
})
const hasTestEquity = computed(() => testEquity.value.length > 0)

function stepLabel(point: EquityPoint): string {
  return `шаг ${point.at}`
}

/* ------------------------------------------------------------- benchmarks */

const benchmarkRows = computed(() => {
  // The test-period comparison lives in `test.benchmarks` (same window, same
  // rules, same costs). Older experiments stored it at the top level, measured on
  // validation steps — those are shown too, but the label says which window.
  const result = currentResult.value
  const fromTest =
    result?.test && typeof result.test === 'object'
      ? (result.test as Record<string, unknown>).benchmarks
      : null
  const raw =
    fromTest && typeof fromTest === 'object' && Object.keys(fromTest as object).length > 0
      ? fromTest
      : result?.benchmarks
  if (!raw || typeof raw !== 'object') return []
  const labels: Record<string, string> = {
    cash: 'Деньги',
    equal: 'Равные веса (ребаланс)',
    equal_buy_hold: 'Купил и держу',
    momentum: 'Моментум',
  }
  return Object.entries(raw as Record<string, unknown>)
    .filter((entry): entry is [string, Record<string, unknown>] => Boolean(entry[1]) && typeof entry[1] === 'object')
    .map(([key, value]) => {
      const metrics = value.metrics && typeof value.metrics === 'object' ? (value.metrics as Record<string, unknown>) : {}
      return {
        key,
        label: labels[key] ?? key,
        netPnl: typeof metrics.net_pnl === 'string' ? metrics.net_pnl : null,
        netPnlPct: typeof metrics.net_pnl_pct === 'number' ? metrics.net_pnl_pct : null,
        tradeCount: typeof metrics.trade_count === 'number' ? metrics.trade_count : null,
        turnover: typeof metrics.turnover === 'number' ? metrics.turnover : null,
        fees: typeof metrics.fees_paid === 'string' ? metrics.fees_paid : null,
      }
    })
})

/** Strategy vs benchmarks on the held-out test, in percent. */
const benchmarkBars = computed(() => {
  const rows = []
  const strategyPct = testMetrics.value?.net_pnl_pct
  if (typeof strategyPct === 'number') {
    rows.push({
      label: 'Стратегия',
      value: Number((strategyPct * 100).toFixed(2)),
      suffix: ' %',
      tone: 'primary' as const,
    })
  }
  for (const row of benchmarkRows.value) {
    if (row.netPnlPct === null) continue
    rows.push({
      label: row.label,
      value: Number((row.netPnlPct * 100).toFixed(2)),
      suffix: ' %',
      tone: 'neutral' as const,
    })
  }
  return rows
})

/* -------------------------------------------------------------- diagnostics */

const runDuration = computed(() => {
  if (typeof currentResult.value?.duration_seconds === 'number') {
    return currentResult.value.duration_seconds as number
  }
  const experiment = latestExperiment.value
  if (!experiment?.started_at) return null
  const delta = durationBetween(experiment.started_at, experiment.finished_at)
  return delta === null ? null : delta.toNumber()
})

const causality = computed<Record<string, unknown> | null>(() => {
  const raw = currentResult.value?.causality ?? latestExperiment.value?.causality ?? null
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
})

const causalityPassed = computed(() => {
  const pass = causality.value?.pass_count
  const fail = causality.value?.fail_count
  const passCount = typeof pass === 'number' ? pass : null
  const failCount = typeof fail === 'number' ? fail : null
  if (passCount === null && failCount === null) return null
  return (failCount ?? 0) === 0 && (passCount ?? 0) > 0
})

const cacheStats = computed<Record<string, unknown> | null>(() => {
  const raw = currentResult.value?.cache_stats ?? latestExperiment.value?.cache_stats ?? null
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
})

const cacheSession = computed<Record<string, unknown> | null>(() => {
  const raw = cacheStats.value?.session
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
})

function numberFrom(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string' && value.trim() !== '') {
    const numeric = Number(value)
    if (Number.isFinite(numeric)) return numeric
  }
  return null
}

const cacheHitRate = computed(() => numberFrom(cacheSession.value?.hit_rate))
const cacheBytes = computed(() => numberFrom(cacheStats.value?.total_bytes))

const warnings = computed<string[]>(() => {
  const raw = currentResult.value?.warnings
  return Array.isArray(raw) ? raw.filter((item): item is string => typeof item === 'string') : []
})

const models = computed<Array<Record<string, unknown>>>(() => {
  const raw = currentResult.value?.models
  return Array.isArray(raw) ? raw.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object') : []
})

const trials = computed<Array<Record<string, unknown>>>(() => {
  const raw = currentResult.value?.trials
  return Array.isArray(raw) ? raw.filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object') : []
})

const folds = computed(() => latestExperiment.value?.folds ?? [])

/** Per-fold net result for the infographic (only folds the server measured). */
const foldResultBars = computed(() =>
  folds.value.flatMap((fold, index) => {
    const value = numberFrom(fold.metrics?.net_pnl)
    if (value === null) return []
    return [
      {
        label: `Отрезок ${fold.fold ?? index + 1}`,
        value: Number(value.toFixed(2)),
        suffix: ' ₽',
        tone: 'neutral' as const,
      },
    ]
  }),
)

/** Share of folds that finished in profit — an honest visual summary. */
const foldOutcomeSegments = computed(() => {
  let positive = 0
  let negative = 0
  for (const row of foldResultBars.value) {
    if (row.value > 0) positive += 1
    else if (row.value < 0) negative += 1
  }
  return [
    { label: 'В плюсе', value: positive },
    { label: 'В минусе', value: negative },
  ].filter((segment) => segment.value > 0)
})

/** History infographic: net result of the latest experiments. */
const historyResultBars = computed(() =>
  experimentRows.value.slice(0, 8).flatMap((experiment) => {
    const value = numberFrom(experiment.metrics?.net_pnl)
    if (value === null) return []
    return [
      {
        label:
          experiment.algorithm && experiment.created_at
            ? `${experiment.algorithm}, ${formatDateTime(experiment.created_at)}`
            : `запуск от ${formatDateTime(experiment.created_at)}`,
        value: Number(value.toFixed(2)),
        suffix: ' ₽',
        tone: 'neutral' as const,
      },
    ]
  }),
)

const trainingReview = computed(()=>{
  const r=testMetrics.value?.curriculum as Record<string,number>|undefined
  if(!r)return ''
  return `Учебный период · Исследование ${r.exploration_steps} шагов · Повтор ${r.correction_steps} шагов · Убыточных сессий до и после ${r.loss_days_before} → ${r.loss_days_after} · Снова убыточных среди повторённых ${r.repeated_losses} из ${r.review_sessions}`
})
const edgeSummary = computed(() => {
  const d = testMetrics.value?.diagnostics as Record<string, unknown> | undefined
  const e = d?.edge_filter as Record<string, unknown> | undefined
  if (!e) return ''
  if (e.status === 'relative_rank') return 'Активный режим · отбор по относительному рангу без порога доходности'
  return e.status === 'active'
    ? `Фильтр входа · допущено групп: ${e.accepted} из 5 · затраты ${e.cost_bps} б.п.`
    : e.status === 'insufficient'
      ? 'Недостаточно данных для оценки преимущества. Новые входы отключены.'
      : 'Прогноз не покрыл расходы и запас. Новые входы отключены.'
})

const runMeta = computed(() => {
  const algorithms = Array.isArray(currentResult.value?.algorithms)
    ? (currentResult.value.algorithms as unknown[]).filter((item): item is string => typeof item === 'string')
    : []
  const experiment = latestExperiment.value
  return {
    algorithm: algorithms[0] ?? experiment?.algorithm ?? DASH,
  }
})

/* ------------------------------------------------------------- formatting */

function formattedTestMetric(key: string, value: unknown): string {
  const numeric = numberFrom(value)
  if (numeric === null) return typeof value === 'string' ? value : DASH
  if (key === 'net_pnl' || key === 'final_equity' || key === 'initial_cash') {
    return formatMoney(value as string | number, 'RUB', 2)
  }
  // Turnover is a multiple of capital, not a share of it: formatting 270.8 as a
  // percent printed «27 080 %» instead of «270,8 ×».
  if (key === 'turnover') return formatMultiple(numeric)
  if (key === 'net_pnl_pct' || key === 'max_drawdown' || key === 'fill_rate') {
    return formatPercent(numeric, { decimals: key === 'fill_rate' ? 1 : 2 })
  }
  if (key === 'trade_count' || key === 'skipped_count' || key === 'steps' || key === 'n_test') {
    return formatInteger(numeric)
  }
  if (key === 'spearman') return formatNumber(numeric, 4)
  if (key === 'diagnostics' || key === 'frozen_rules') return DASH
  return formatNumber(numeric, 4)
}

/** Known test-metric order, so the table is stable and readable. */
const TEST_METRIC_ORDER: Array<[string, string]> = [
  ['net_pnl', 'Чистый результат, ₽'],
  ['net_pnl_pct', 'Доходность'],
  ['max_drawdown', 'Макс. просадка'],
  ['turnover', 'Оборот'],
  ['trade_count', 'Сделок'],
  ['fill_rate', 'Доля исполнения'],
  ['spearman', 'Связь сигнала с доходностью'],
  ['n_test', 'Наблюдений'],
  ['steps', 'Шагов'],
]

const testMetricRows = computed(() => {
  const metrics = testMetrics.value
  if (!metrics) return []
  return TEST_METRIC_ORDER.filter(([key]) => key in metrics).map(([key, label]) => ({
    key,
    label,
    value: formattedTestMetric(key, metrics[key]),
  }))
})

const CV_METRIC_ORDER: Array<[string, string]> = [
  ['fold_count', 'Отрезков'],
  ['net_pnl_pct_mean', 'Доходность, среднее'],
  ['net_pnl_pct_std', 'Разброс доходности'],
  ['spearman_mean', 'Связь сигнала с доходностью, среднее'],
  ['turnover_mean', 'Оборот, среднее'],
  ['fill_rate_mean', 'Доля исполнения, среднее'],
  ['max_drawdown', 'Худшая просадка фолда'],
  ['trade_count', 'Сделок всего'],
  ['net_pnl_total', 'Чистый результат по отрезкам, ₽'],
]

function formatCvValue(key: string, value: unknown): string {
  const numeric = numberFrom(value)
  if (numeric === null) return DASH
  if (key === 'fold_count' || key === 'trade_count') return formatInteger(numeric)
  if (key === 'net_pnl_total') return formatMoney(value as string | number, 'RUB', 2)
  if (key === 'spearman_mean' || key === 'spearman_std') return formatNumber(numeric, 4)
  // Fold turnover is also a multiple of capital.
  if (key === 'turnover_mean') return formatMultiple(numeric)
  return formatPercent(numeric, { decimals: 2 })
}

const cvRows = computed(() => {
  const metrics = cvMetrics.value
  if (!metrics) return []
  return CV_METRIC_ORDER.filter(([key]) => key in metrics).map(([key, label]) => ({
    key,
    label,
    value: formatCvValue(key, metrics[key]),
  }))
})

/**
 * The declared cost shocks, measured on the same frozen weights. Only costs
 * move; the scenario list itself comes from the server's protocol.
 */
const stressRows = computed(() => {
  const fromResult = testSection.value?.stress
  const raw = Array.isArray(fromResult) ? fromResult : storedStress.value
  if (!Array.isArray(raw)) return []
  return raw
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => {
      const status = typeof item.status === 'string' ? item.status : 'unknown'
      const net = numberFrom(item.net_pnl_pct)
      return {
        key: String(item.scenario_id ?? item.label ?? ''),
        label: typeof item.label === 'string' ? item.label : String(item.scenario_id ?? ''),
        measured: status === 'measured',
        detail: typeof item.error === 'string' ? item.error : '',
        value:
          status === 'measured' && net !== null
            ? formatPercent(net, { decimals: 2 })
            : status === 'failed'
              ? 'Не измерено'
              : DASH,
        tone: status !== 'measured' ? 'muted' : (net ?? 0) > 0 ? 'positive' : 'negative',
      }
    })
})

/* ---------------------------------------------------------------- history */

function openHistory(experiment: Experiment): void {
  selectedExperimentId.value = experiment.experiment_id
  if (experiment.job_id) jobId.value = experiment.job_id
  activeTab.value = 'results'
}

function goToModels(): void {
  const id = currentExperimentId.value
  if (!id) return
  router.push({ name: 'models', query: { experiment: id } })
}

function repeatRun(): void {
  selectedExperimentId.value = null
  runPreflight()
}

const showGraph = ref(false)

/* watch the job: when it finishes, refresh the experiment list once. */
watch(jobIsTerminal, (terminal) => {
  if (!terminal) return
  const status = job.data.value?.status
  if (status === 'succeeded') {
    tasks.notifySuccess('Обучение завершено', 'Результаты доступны во вкладке «Результаты».')
    void experiments.refetch()
  } else if (status === 'failed') {
    tasks.notifyError('Обучение завершилось ошибкой', String(job.data.value?.message ?? 'Причина не указана'))
  }
  tasks.untrack(jobId.value ?? '')
})

/** Any context dataset switch invalidates a previous preflight. */
watch(
  () => context.manifestId,
  () => {
    revision.value += 1
    preflightResult.value = null
    validatedRevision.value = -1
  },
)
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Исследования</p>
        <h1>Лаборатория</h1>

      </div>
      <div class="page-head__actions">
        <Button
          label="Обучить модель"
          :loading="submitJob.isPending.value || preflightMutation.isPending.value"
          :disabled="!context.manifestId || jobRunning || submitJob.isPending.value || preflightMutation.isPending.value"
          :aria-describedby="launchBlockReason ? 'lab-launch-reason' : undefined"
          @click="ready ? launchTraining() : runPreflight(true)"
        >
          <template #icon><Play :size="15" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <Tabs v-model:value="activeTab">
      <TabList>
        <Tab value="setup">Настройка</Tab>
        <Tab value="monitor">Обучение</Tab>
        <Tab value="results">Результаты</Tab>
        <Tab value="report">Отчёт о торговле</Tab>
        <Tab value="features">Признаки</Tab>
        <Tab value="history">История</Tab>
      </TabList>

      <TabPanels>
        <!-- ------------------------------------------------------- setup -->
        <TabPanel value="setup">
          <div class="panes-2">
            <div class="u-stack">
              <GlassPanel label="Параметры обучения">
                <label class="u-row">
                  <input v-model="activeResearch" type="checkbox" @change="onConfigChanged">
                  Активное исследование
                </label>
                <p v-if="activeResearch && config.algorithm==='PPO'" class="u-muted">
                  PPO самостоятельно выбирает бумаги, долю денег и удержание позиции. Временная архитектура использует четыре снимка рынка и обучается по этапам.
                </p>
                <p v-else-if="activeResearch" class="u-muted">Пересмотр на каждом баре без лимита оборота. Расходы могут вырасти.</p>
                <TrainingConfigurator v-model="config" @changed="onConfigChanged" />
              </GlassPanel>
            </div>

            <div class="u-stack">
              <!-- preflight -->
              <GlassPanel label="Проверка конфигурации">
                <div class="check__head">
                  <h2>Подготовка</h2>
                  <StatusIndicator
                    :status="
                      preflightMutation.isPending.value
                        ? 'running'
                        : ready
                          ? 'ok'
                          : preflightResult
                            ? 'failed'
                            : 'idle'
                    "
                    :label="
                      preflightMutation.isPending.value
                        ? 'Проверяем'
                        : ready
                          ? 'Готово к запуску'
                          : preflightResult
                            ? 'Есть замечания'
                            : 'Не проверено'
                    "
                  />
                </div>

                <Button
                  label="Проверить параметры"
                  severity="secondary"
                  :loading="preflightMutation.isPending.value"
                  :disabled="!context.manifestId"
                  class="check__button"
                  @click="runPreflight()"
                >
                  <template #icon><ShieldCheck :size="15" aria-hidden="true" /></template>
                </Button>

                <div v-if="preflightError" class="check__alert" role="alert">
                  <Message severity="error" :closable="false">
                    <strong>Проверка не удалась.</strong> {{ preflightError.message }}
                    <ul v-if="preflightError.fieldErrors.length" class="check__field-errors">
                      <li v-for="field in preflightError.fieldErrors" :key="field.field">
                        <code>{{ field.field }}</code> — {{ field.message }}
                      </li>
                    </ul>
                  </Message>
                </div>

                <SkeletonBlock v-else-if="preflightMutation.isPending.value" :lines="3" />

                <template v-else-if="preflightResult">
                  <div
                    :class="['check__verdict', ready ? 'check__verdict--ok' : 'check__verdict--bad']"
                  >
                    <component :is="ready ? CircleCheck : CircleAlert" :size="16" aria-hidden="true" />
                    <div>
                      <strong>{{ ready ? 'Параметры в порядке' : 'Есть что исправить' }}</strong>
                      <p v-if="!preflightFresh" class="check__stale">
                        Настройки изменились после проверки — прогоните проверку заново.
                      </p>
                    </div>
                  </div>

                  <dl class="check__kv">
                    <div v-if="presetApplied" class="check__kv-row">
                      <dt>Исследовательский пресет</dt>
                      <dd class="u-tabular">
                        {{ presetApplied.label }} · {{ presetApplied.topK }} позиц. ·
                        {{ formatPercent(Number(presetApplied.limits.max_gross_exposure ?? 0), { decimals: 0 }) }} всего
                      </dd>
                    </div>
                    <div v-if="preflightDataset?.manifest_id" class="check__kv-row">
                      <dt>Набор данных</dt>
                      <dd class="u-tabular">
                        {{ formatInteger(preflightDataset.instrument_count ?? null) }} инстр. ·
                        {{ formatInteger(preflightDataset.bar_count ?? null) }} баров
                      </dd>
                    </div>
                    <div v-if="effectiveFolds" class="check__kv-row">
                      <dt>Защита от утечки данных</dt>
                      <dd class="u-tabular">
                        {{ formatInteger(effectiveFolds.purge_minutes as number | undefined ?? null) }} /
                        {{ formatInteger(effectiveFolds.embargo_minutes as number | undefined ?? null) }} мин
                      </dd>
                    </div>
                    <div v-if="cacheEstimate" class="check__kv-row">
                      <dt>Оценка кэша</dt>
                      <dd class="u-tabular">
                        {{ formatInteger(cacheEstimate.rows ?? null) }} строк ·
                        {{ formatBytes(cacheEstimate.estimated_bytes ?? null) }}
                      </dd>
                    </div>
                  </dl>

                  <ul v-if="preflightCheckRows.length > 0" class="check__checks">
                    <li
                      v-for="check in preflightCheckRows"
                      :key="`check-${check.name}`"
                      :class="check.ok ? 'check__check--ok' : 'check__check--bad'"
                    >
                      <component :is="check.ok ? CircleCheck : CircleAlert" :size="12" aria-hidden="true" />
                      <span>
                        <strong>{{ check.label }}</strong>
                        <template v-if="check.detailText"> — {{ check.detailText }}</template>
                      </span>
                    </li>
                  </ul>

                  <DonutChart
                    v-if="preflightCheckSegments.length > 0"
                    :segments="preflightCheckSegments"
                    :center-value="`${preflightChecks.length - (preflightCheckSegments[1]?.value ?? 0)} из ${preflightChecks.length}`"
                    center-label="пройдено"
                    :description="'Проверки конфигурации: пройдено и с замечаниями'"
                    :height="120"
                    legend-position="bottom"
                  />
                  <ul v-if="preflightErrors.length > 0" class="check__list check__list--error">
                    <li v-for="(item, index) in preflightErrors" :key="`err-${index}`">
                      <CircleAlert :size="12" aria-hidden="true" />
                      <span>
                        {{ item.message }}
                        <template v-if="item.hint"> — {{ item.hint }}</template>
                      </span>
                    </li>
                  </ul>

                  <ul v-if="preflightWarnings.length > 0" class="check__list check__list--warn">
                    <li v-for="(item, index) in preflightWarnings" :key="`warn-${index}`">
                      <CircleAlert :size="12" aria-hidden="true" />
                      <span>
                        {{ item.message }}
                        <template v-if="item.hint"> — {{ item.hint }}</template>
                      </span>
                    </li>
                  </ul>

                  <ul v-if="presetClamps.length > 0" class="check__list check__list--warn">
                    <li v-for="(note, index) in presetClamps" :key="`clamp-${index}`">
                      <CircleAlert :size="12" aria-hidden="true" />
                      <span>{{ note }}</span>
                    </li>
                  </ul>

                  <p v-if="missingDependencies.length > 0" class="check__missing">
                    Часть алгоритмов недоступна: на сервере не хватает библиотек для их
                    обучения. Остальные алгоритмы работают.
                  </p>
                </template>

                <p v-else class="check__hint u-muted">
                  Проверка убедится, что данных хватает, модель не заглядывает в будущее,
                  а выбранный алгоритм доступен.
                </p>

                <p v-if="launchBlockReason" id="lab-launch-reason" class="check__block-reason">
                  {{ launchBlockReason }}
                </p>

                <div v-if="launchError" class="check__alert" role="alert">
                  <Message severity="error" :closable="false">
                    <strong>Не удалось запустить обучение.</strong> {{ launchError.message }}
                  </Message>
                </div>
              </GlassPanel>

              <!-- job progress -->
              <GlassPanel v-if="jobId" label="Выполнение">
                <div class="job__head">
                  <h2>Обучение</h2>
                  <FreshnessIndicator :at="job.data.value?.heartbeat_at ?? null" label="обновлено" />
                </div>
                <RetryPanel
                  v-if="job.isError.value"
                  :error="job.error.value"
                  compact
                  title="Статус задачи недоступен"
                  @retry="job.refetch()"
                />
                <JobProgress v-else :job="job.data.value ?? null" />
              </GlassPanel>
            </div>
          </div>
        </TabPanel>

        <!-- ----------------------------------------------------- results -->
        <TabPanel value="results">
          <RetryPanel
            v-if="experiments.isError.value"
            :error="experiments.error.value"
            title="Эксперименты недоступны"
            @retry="experiments.refetch()"
          />

          <SkeletonBlock v-else-if="experiments.isPending.value" :lines="6" />

          <EmptyState
            v-else-if="!latestExperiment"
            title="Результатов пока нет"
            description="Настройте параметры и запустите обучение — метрики, кривая капитала и просадка появятся здесь."
            action-label="К настройке"
            @action="activeTab = 'setup'"
          />

          <div v-else class="results">
            <div class="results__head">
              <div class="results__meta">
                <Tag v-if="latestExperiment.status === 'succeeded'" value="Расчёт завершён" severity="secondary" />
                <StatusIndicator v-else :status="latestExperiment.status" />
                <Tag v-if="testMetrics?.net_pnl_pct != null && Number.isFinite(Number(testMetrics.net_pnl_pct))"
                  :severity="Number(testMetrics.net_pnl_pct) < 0 ? 'danger' : Number(testMetrics.net_pnl_pct) > 0 ? 'success' : 'secondary'"
                  :value="Number(testMetrics.net_pnl_pct) < 0 ? 'Убыток' : Number(testMetrics.net_pnl_pct) > 0 ? 'Прибыль' : 'Без прибыли'" />
                <Tag :value="runMeta.algorithm" severity="secondary" />
                <span class="u-muted">{{ formatDateTime(latestExperiment.created_at) }}</span>
                <FreshnessIndicator :at="latestExperiment.finished_at" label="завершён" />
              </div>
              <div class="results__actions">
                <Button label="Повторить проверку" severity="secondary" size="small" @click="repeatRun">
                  <template #icon><ShieldCheck :size="14" aria-hidden="true" /></template>
                </Button>
                <Button
                  label="В модели"
                  severity="secondary"
                  size="small"
                  :disabled="!currentExperimentId"
                  @click="goToModels"
                >
                  <template #icon><History :size="14" aria-hidden="true" /></template>
                </Button>
              </div>
            </div>

            <p v-if="trainingReview" class="u-muted">{{ trainingReview }}</p>
            <p v-if="edgeSummary" class="u-muted">{{ edgeSummary }}</p>
            <div class="results__kpis">
              <MetricCard
                label="Чистый результат"
                :value="testMetrics?.net_pnl !== undefined ? formatMoney(testMetrics.net_pnl as string | number, 'RUB', 2) : null"
                :unavailable-reason="testAvailable ? '' : 'контрольный период не проверялся'"
                hint="после комиссий и проскальзывания"
                size="md"
              />
              <MetricCard
                label="Доходность"
                :value="testMetrics?.net_pnl_pct !== undefined ? formatPercent(testMetrics.net_pnl_pct as string | number, { decimals: 2 }) : null"
                :unavailable-reason="testAvailable ? '' : 'контрольный период не проверялся'"
                hint="от стартового капитала"
                size="md"
              />
              <MetricCard
                label="Макс. просадка"
                :value="testMetrics?.max_drawdown !== undefined ? formatPercent(testMetrics.max_drawdown as string | number, { decimals: 2 }) : null"
                :unavailable-reason="testAvailable ? '' : 'контрольный период не проверялся'"
                hint="худшая точка кривой"
                size="md"
              />
              <MetricCard
                label="Сделок"
                :value="testMetrics?.trade_count !== undefined ? formatInteger(testMetrics.trade_count as number) : null"
                :unavailable-reason="testAvailable ? '' : 'контрольный период не проверялся'"
                size="md"
              />
            </div>

            <Message v-if="!testAvailable" severity="warn" :closable="false">
              <strong>Контрольный период недоступен.</strong>
              {{ testUnavailableReason || 'Сервер не вернул оценку на отложенном периоде — честной оценки у этого прогона нет.' }}
            </Message>

            <div class="results__charts">
              <GlassPanel label="Кривая капитала">
                <EquityChart
                  v-if="hasTestEquity"
                  :points="testEquity"
                  :height="320"
                  :x-label="stepLabel"
                  :show-segments="false"
                  series-label="Стратегия"
                />
                <p v-else class="results__empty u-muted">
                  Кривая капитала строится по контрольному периоду. Для этого прогона
                  сервер её не передал.
                </p>
              </GlassPanel>

              <GlassPanel label="Просадка">
                <DrawdownChart v-if="hasTestEquity" :points="testEquity" :height="200" :x-label="stepLabel" />
                <p v-else class="results__empty u-muted">Просадка рассчитывается по кривой капитала.</p>
              </GlassPanel>
            </div>

            <div class="panes-2">
              <GlassPanel label="Скользящая проверка">
                <p class="results__hint u-muted">
                  Средние по последовательным отрезкам истории. Параметры подбирались
                  на этих же данных, поэтому оценка оптимистична.
                </p>
                <dl v-if="cvRows.length > 0" class="results__kv">
                  <div v-for="row in cvRows" :key="`cv-${row.key}`" class="results__kv-row">
                    <dt>{{ row.label }}</dt>
                    <dd class="u-tabular">{{ row.value }}</dd>
                  </div>
                </dl>
                <p v-else class="results__empty u-muted">Разбивка не передана сервером.</p>
              </GlassPanel>

              <GlassPanel label="Контрольный период">
                <p class="results__hint u-muted">
                  Контрольный период. После подбора настроек по его результатам нужна новая проверка.
                </p>
                <dl v-if="testMetricRows.length > 0" class="results__kv">
                  <div v-for="row in testMetricRows" :key="`test-${row.key}`" class="results__kv-row">
                    <dt>{{ row.label }}</dt>
                    <dd class="u-tabular">{{ row.value }}</dd>
                  </div>
                </dl>
                <p v-else class="results__empty u-muted">Разбивка не передана сервером.</p>
              </GlassPanel>
            </div>

            <GlassPanel v-if="stressRows.length > 0" label="Стресс-сценарии">
              <p class="results__hint u-muted">
                Те же зафиксированные веса под изменённой стоимостью исполнения: проскальзывание,
                задержка, участие в объёме и ставки по сторонам. Риск, состав и сигнал не меняются.
              </p>
              <dl class="results__kv">
                <div v-for="row in stressRows" :key="`stress-${row.key}`" class="results__kv-row">
                  <dt>{{ row.label }}</dt>
                  <dd :class="['u-tabular', `stress--${row.tone}`]">
                    {{ row.value }}
                    <span v-if="row.detail" class="u-muted"> · {{ row.detail }}</span>
                  </dd>
                </div>
              </dl>
            </GlassPanel>

            <GlassPanel v-if="benchmarkRows.length > 0" label="Сравнение с рынком">
              <p class="results__hint u-muted">
                Деньги, равные веса, «купил и держу» и моментум на том же контрольном
                периоде, с теми же издержками и теми же правилами торговли, что и
                стратегия. «Равные веса» пересобирается на каждом шаге, «купил и держу»
                покупает один раз.
              </p>
              <BarChart
                v-if="benchmarkBars.length > 0"
                :items="benchmarkBars"
                :description="'Доходность стратегии и ориентиров на контрольном периоде, %'"
                :height="150"
                signed
              />
              <dl class="results__kv">
                <div v-for="row in benchmarkRows" :key="`bench-${row.key}`" class="results__kv-row">
                  <dt>{{ row.label }}</dt>
                  <dd class="u-tabular">
                    {{ row.netPnl !== null ? formatMoney(row.netPnl, 'RUB', 2) : DASH }}
                    <template v-if="row.netPnlPct !== null">
                      · {{ formatPercent(row.netPnlPct, { decimals: 2 }) }}
                    </template>
                    <template v-if="row.tradeCount !== null">
                      · {{ formatInteger(row.tradeCount) }} сдел.
                    </template>
                    <template v-if="row.turnover !== null">
                      · оборот {{ formatMultiple(row.turnover) }}
                    </template>
                  </dd>
                </div>
              </dl>
              <p class="results__hint u-muted">
                Ориентир без сделок — деньги: он не платит издержек и служит точкой
                отсчёта, а не стратегией.
              </p>
            </GlassPanel>

            <GlassPanel label="Подробности прогона">
              <dl class="results__kv">
                <div class="results__kv-row">
                  <dt>Проверка на заглядывание в будущее</dt>
                  <dd>
                    <StatusIndicator
                      v-if="causalityPassed !== null"
                      :status="causalityPassed ? 'ok' : 'failed'"
                      :label="
                        causalityPassed
                          ? 'пройдена'
                          : 'есть нарушения'
                      "
                      size="sm"
                    />
                    <span v-else class="u-muted">не проверялась</span>
                  </dd>
                </div>
                <div class="results__kv-row">
                  <dt>Данные из кэша</dt>
                  <dd class="u-tabular">{{ cacheHitRate === null ? DASH : formatRatio(cacheHitRate) }}</dd>
                </div>
                <div class="results__kv-row">
                  <dt>Размер кэша</dt>
                  <dd class="u-tabular">{{ formatBytes(cacheBytes) }}</dd>
                </div>
                <div class="results__kv-row">
                  <dt>Длительность</dt>
                  <dd class="u-tabular">{{ runDuration === null ? DASH : formatDuration(runDuration) }}</dd>
                </div>
                <div class="results__kv-row">
                  <dt>Создан</dt>
                  <dd>{{ formatDateTime(latestExperiment.created_at) }}</dd>
                </div>
              </dl>

              <ul v-if="warnings.length > 0" class="check__list check__list--warn">
                <li v-for="(warning, index) in warnings" :key="`warn-run-${index}`">
                  <CircleAlert :size="12" aria-hidden="true" />
                  <span>{{ warning }}</span>
                </li>
              </ul>

              <p v-if="typeof currentResult?.metrics_note === 'string'" class="results__hint u-muted">
                {{ currentResult.metrics_note }}
              </p>

              <Message v-if="latestExperiment.error" severity="error" :closable="false">
                {{
                  typeof latestExperiment.error === 'string'
                    ? latestExperiment.error
                    : latestExperiment.error.message
                }}
              </Message>
            </GlassPanel>

            <div v-if="trials.length > 0 || models.length > 0" class="panes-2">
              <GlassPanel v-if="trials.length > 0" label="Испытания" flush>
                <DataTable :value="trials" size="small" class="results__folds">
                  <Column header="№">
                    <template #body="{ data }">{{ data.trial_number ?? DASH }}</template>
                  </Column>
                  <Column header="Статус">
                    <template #body="{ data }">{{ data.status ?? DASH }}</template>
                  </Column>
                  <Column header="Параметры">
                    <template #body="{ data }">
                      <code class="u-mono results__mono">{{ JSON.stringify(data.params ?? {}) }}</code>
                    </template>
                  </Column>
                </DataTable>
              </GlassPanel>

              <GlassPanel v-if="models.length > 0" label="Модели">
                <dl class="results__kv">
                  <div v-for="(model, index) in models" :key="`model-${index}`" class="results__kv-row">
                    <dt>
                      {{ typeof model.name === 'string' ? model.name : `модель ${index + 1}` }}
                      <span class="u-muted">· {{ model.algorithm ?? DASH }}</span>
                    </dt>
                    <dd>
                      <StatusIndicator
                        :status="typeof model.status === 'string' ? model.status : 'candidate'"
                        size="sm"
                      />
                    </dd>
                  </div>
                </dl>
                <p class="results__hint u-muted">
                  Кандидаты ещё не допущены к торговле — допуск выполняется на экране «Модели».
                </p>
              </GlassPanel>
            </div>

            <div v-if="foldResultBars.length > 0" class="panes-2">
              <GlassPanel label="Результат по отрезкам">
                <BarChart
                  :items="foldResultBars"
                  description="Чистый результат по отрезкам проверки, рубли"
                  :height="170"
                  signed
                />
              </GlassPanel>
              <GlassPanel v-if="foldOutcomeSegments.length > 0" label="Итог по отрезкам">
                <DonutChart
                  :segments="foldOutcomeSegments"
                  :center-value="String(foldOutcomeSegments.reduce((sum, s) => sum + s.value, 0))"
                  center-label="отрезков"
                  description="Сколько отрезков проверки закрылись в плюсе и в минусе"
                  :height="170"
                  legend-position="bottom"
                />
              </GlassPanel>
            </div>

            <GlassPanel label="Отрезки проверки" flush>
              <DataTable
                :value="folds"
                size="small"
                class="results__folds"
                :empty-message="'Разбивка по отрезкам не передана сервером'"
              >
                <Column header="Отрезок">
                  <template #body="{ data }">{{ data.fold ?? DASH }}</template>
                </Column>
                <Column header="Обучение / проверка">
                  <template #body="{ data }">
                    <span class="u-tabular">
                      {{ formatInteger(data.n_train ?? null) }} / {{ formatInteger(data.n_validation ?? null) }} набл.
                    </span>
                  </template>
                </Column>
                <Column header="Точек кривой">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatInteger(data.equity_points ?? null) }}</span>
                  </template>
                </Column>
                <Column header="Чистый результат">
                  <template #body="{ data }">
                    <MoneyText :value="data.metrics?.net_pnl ?? null" size="sm" signed />
                  </template>
                </Column>
                <Column header="Доходность">
                  <template #body="{ data }">
                    <PercentText :value="data.metrics?.net_pnl_pct ?? null" size="sm" signed />
                  </template>
                </Column>
                <Column header="Сделок">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatInteger(data.metrics?.trade_count ?? data.trades ?? null) }}</span>
                  </template>
                </Column>
              </DataTable>
            </GlassPanel>
          </div>
        </TabPanel>

        <!-- ----------------------------------------------------- report -->
        <TabPanel value="report">
          <RetryPanel
            v-if="experiments.isError.value"
            :error="experiments.error.value"
            title="Эксперименты недоступны"
            @retry="experiments.refetch()"
          />
          <SkeletonBlock v-else-if="experiments.isPending.value" :lines="6" />
          <EmptyState
            v-else-if="!tradingReport"
            title="Отчёта о торговле пока нет"
            description="Отчёт строится по фактическим исполнениям контрольного периода. Запустите обучение — здесь появятся расходы, оборот по дням, удержание и журнал сделок."
            action-label="К настройке"
            @action="activeTab = 'setup'"
          />
          <div v-else class="report">
            <p class="report__lead u-muted">
              Все числа ниже выведены из записанных событий исполнения, а не
              пересчитаны из цен. Пропущенное измерение показано как «{{ DASH }}», а не нулём.
            </p>

            <div class="panes-2">
              <GlassPanel label="Итог">
                <dl class="results__kv">
                  <div v-for="row in reportSummaryRows" :key="`rep-${row.key}`" class="results__kv-row">
                    <dt>{{ row.label }}</dt>
                    <dd class="u-tabular">{{ row.value }}</dd>
                  </div>
                </dl>
              </GlassPanel>

              <GlassPanel label="Расходы">
                <dl class="results__kv">
                  <div v-for="row in reportCostRows" :key="`cost-${row.key}`" class="results__kv-row">
                    <dt>{{ row.label }}</dt>
                    <dd class="u-tabular">{{ row.value }}</dd>
                  </div>
                </dl>
                <p class="results__hint u-muted">
                  {{ tradingReport.costs.note }}
                </p>
              </GlassPanel>
            </div>

            <GlassPanel label="Как торговала модель">
              <dl class="results__kv">
                <div v-for="row in reportBehaviourRows" :key="`beh-${row.key}`" class="results__kv-row">
                  <dt>{{ row.label }}</dt>
                  <dd class="u-tabular">{{ row.value }}</dd>
                </div>
              </dl>
            </GlassPanel>

            <GlassPanel v-if="reportDayRows.length > 0" label="Оборот по дням" flush>
              <DataTable :value="reportDayRows" size="small" :rows="15" paginator class="results__folds">
                <Column field="day" header="Сессия" sortable style="min-width: 110px" />
                <Column header="Сделок" sortable field="fills" style="width: 90px">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatInteger(data.fills) }}</span>
                  </template>
                </Column>
                <Column header="Оборот, ₽" sortable field="turnover_rub" style="min-width: 130px">
                  <template #body="{ data }">
                    <MoneyText :value="data.turnover_rub" size="sm" />
                  </template>
                </Column>
                <Column header="Комиссия, ₽" field="commission_rub" style="min-width: 120px">
                  <template #body="{ data }">
                    <MoneyText :value="data.commission_rub" size="sm" />
                  </template>
                </Column>
              </DataTable>
            </GlassPanel>

            <GlassPanel v-if="reportInstrumentRows.length > 0" label="По бумагам" flush>
              <DataTable :value="reportInstrumentRows" size="small" :rows="10" paginator class="results__folds">
                <Column field="label" header="Бумага" sortable style="min-width: 110px" />
                <Column header="Куплено" field="buys" style="min-width: 100px">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatInteger(data.buys) }}</span>
                  </template>
                </Column>
                <Column header="Продано" field="sells" style="min-width: 100px">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatInteger(data.sells) }}</span>
                  </template>
                </Column>
                <Column header="Оборот покупок, ₽" field="bought_rub" style="min-width: 150px">
                  <template #body="{ data }">
                    <MoneyText :value="data.bought_rub" size="sm" />
                  </template>
                </Column>
                <Column header="Комиссия, ₽" field="commission_rub" style="min-width: 120px">
                  <template #body="{ data }">
                    <MoneyText :value="data.commission_rub" size="sm" />
                  </template>
                </Column>
              </DataTable>
            </GlassPanel>

            <GlassPanel v-if="reportReasonRows.length > 0" label="Почему сделок не было">
              <ul class="check__list">
                <li v-for="row in reportReasonRows" :key="`why-${row.reason}`">
                  <CircleAlert :size="12" aria-hidden="true" />
                  <span>{{ row.label }} — {{ formatInteger(row.count) }}</span>
                </li>
              </ul>
            </GlassPanel>

            <GlassPanel v-if="reportFills.length > 0" label="Журнал исполнений" flush>
              <DataTable :value="reportFills" size="small" :rows="25" paginator class="results__folds">
                <Column field="label" header="Бумага" sortable frozen style="min-width: 100px" />
                <Column field="side" header="Сторона" style="width: 90px">
                  <template #body="{ data }">{{ sideLabel(data.side) }}</template>
                </Column>
                <Column header="Штук" field="quantity" style="width: 90px">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatInteger(data.quantity) }}</span>
                  </template>
                </Column>
                <Column header="Цена" field="price" style="min-width: 100px">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ data.price }}</span>
                  </template>
                </Column>
                <Column header="Оборот, ₽" field="notional" style="min-width: 120px">
                  <template #body="{ data }">
                    <MoneyText :value="data.notional" size="sm" />
                  </template>
                </Column>
                <Column header="Комиссия" field="commission" style="min-width: 100px">
                  <template #body="{ data }">
                    <MoneyText :value="data.commission" size="sm" />
                  </template>
                </Column>
                <Column header="Проскальзывание" field="slippage" style="min-width: 130px">
                  <template #body="{ data }">
                    <MoneyText :value="data.slippage" size="sm" />
                  </template>
                </Column>
                <Column field="executed_at" header="Шаг" style="width: 80px" />
                <Column field="reason" header="Причина" style="min-width: 120px" />
              </DataTable>
            </GlassPanel>

            <GlassPanel v-if="reportGaps.length > 0" label="Чего не хватает для полного отчёта">
              <ul class="check__list check__list--warn">
                <li v-for="(gap, index) in reportGaps" :key="`gap-${index}`">
                  <CircleAlert :size="12" aria-hidden="true" />
                  <span>{{ gap }}</span>
                </li>
              </ul>
            </GlassPanel>

            <GlassPanel v-if="reportQualityRows.length > 0" label="Качество и проверки">
              <dl class="results__kv">
                <div v-for="row in reportQualityRows" :key="`q-${row.key}`" class="results__kv-row">
                  <dt>{{ row.label }}</dt>
                  <dd class="u-tabular">{{ row.value }}</dd>
                </div>
              </dl>
            </GlassPanel>
          </div>
        </TabPanel>

        <TabPanel value="monitor">
          <GlassPanel label="Ход обучения">
            <div v-if="job.data.value" class="monitor">
              <strong>{{ job.data.value.message || job.data.value.status }}</strong>
              <progress :value="Number(job.data.value.progress ?? 0)" max="1"/>
              <a v-if="jobIsTerminal && liveLogs.data.value?.has_training_trace" :href="'/api/v1/jobs/'+encodeURIComponent(jobId ?? '')+'/training-trace'" download>Скачать журнал решений и сделок</a>
              <p v-if="liveLogs.isError.value" class="u-muted">Журнал недоступен. <Button label="Обновить" text @click="liveLogs.refetch()"/></p>
              <div v-else class="monitor__logs">
                <p v-for="(entry,i) in liveLogs.data.value?.items ?? []" :key="i"><span class="u-muted">{{ formatDateTime(entry.created_at) }}</span> {{ entry.message }}</p>
              </div>
            </div>
            <p v-else class="u-muted">Запустите эксперимент на вкладке «Настройка».</p>
          </GlassPanel>
        </TabPanel>
        <TabPanel value="features">
          <GlassPanel label="Наборы признаков">
            <p class="u-muted">Выберите набор для следующего обучения. PPO с временной памятью дополнительно обучает веса признаков внутри нейросети.</p>
            <div class="feature-cards">
              <button v-for="preset in featurePresets.data.value ?? []" :key="preset.preset_id" class="feature-card" :aria-pressed="!customGraph && config.preset===preset.preset_id" @click="chooseFeatures(preset.preset_id)">
                <strong>{{ preset.label }}</strong>
                <span>{{ preset.description }}</span>
                <small class="u-muted">{{ preset.feature_ids?.length ?? 0 }} признаков</small>
              </button>
            </div>
            <p v-if="featurePresets.isError.value" class="u-muted">Каталог недоступен. <Button label="Повторить" text @click="featurePresets.refetch()"/></p>
            <p v-if="customGraph">Применён пользовательский граф. <Button label="Вернуть набор" text @click="chooseFeatures(config.preset)"/></p>
            <div v-else-if="selectedFeaturePreset" class="feature-summary">
              <strong>{{ selectedFeaturePreset.label }}</strong>
              <span>{{ selectedFeaturePreset.feature_ids?.join(' · ') }}</span>
            </div>
            <details class="feature-editor" @toggle="showGraph=true">
              <summary>Расширенный редактор</summary>
              <FeatureGraphEditor v-if="showGraph" :manifest-id="context.manifestId" @validated="validatedGraph=$event"/>
              <Button v-if="validatedGraph" label="Применить проверенный граф к обучению" @click="applyGraph()"/>
            </details>
          </GlassPanel>
        </TabPanel>

        <!-- ----------------------------------------------------- history -->
        <TabPanel value="history">
          <RetryPanel
            v-if="experiments.isError.value"
            :error="experiments.error.value"
            title="История недоступна"
            @retry="experiments.refetch()"
          />

          <SkeletonBlock v-else-if="experiments.isPending.value" :lines="6" />

          <EmptyState
            v-else-if="experimentRows.length === 0"
            title="История пуста"
            description="Все запущенные обучения появятся здесь с метриками и статусом."
            compact
          />

          <template v-else>
            <GlassPanel v-if="historyResultBars.length > 0" label="Результаты последних запусков">
              <BarChart
                :items="historyResultBars"
                description="Чистый результат последних запусков, рубли"
                :height="180"
                signed
              />
            </GlassPanel>

            <GlassPanel label="История экспериментов" flush>
            <DataTable :value="experimentRows" size="small" data-key="experiment_id" class="lab__history">
              <Column field="created_at" header="Создан" sortable>
                <template #body="{ data }">
                  <span class="u-tabular">{{ formatDateTime(data.created_at) }}</span>
                </template>
              </Column>
              <Column field="algorithm" header="Алгоритм" sortable />
              <Column field="status" header="Статус" sortable>
                <template #body="{ data }">
                  <StatusIndicator :status="data.status" size="sm" />
                </template>
              </Column>
              <Column header="Чистый результат">
                <template #body="{ data }">
                  <MoneyText :value="data.metrics?.net_pnl ?? null" size="sm" signed />
                </template>
              </Column>
              <Column header="Просадка">
                <template #body="{ data }">
                  <PercentText :value="data.metrics?.max_drawdown ?? null" size="sm" />
                </template>
              </Column>
              <Column header="Сделок">
                <template #body="{ data }">
                  <span class="u-tabular">{{ formatInteger(data.metrics?.trades ?? null) }}</span>
                </template>
              </Column>
              <Column header="">
                <template #body="{ data }">
                  <Button
                    label="Открыть"
                    severity="secondary"
                    text
                    size="small"
                    @click="openHistory(data)"
                  >
                    <template #icon><History :size="13" aria-hidden="true" /></template>
                  </Button>
                </template>
              </Column>
            </DataTable>
          </GlassPanel>
          </template>
        </TabPanel>
      </TabPanels>
    </Tabs>

    <p class="lab__disclaimer-note u-muted">
      Контрольный период нужно отделить от обучения и подбора параметров. Прошлые результаты не гарантируют
      будущую доходность.
    </p>
  </div>
</template>

<style scoped>
.lab__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.lab__title {
  font-size: var(--font-20);
}

.lab__subtitle {
  font-size: var(--font-12);
  max-width: 70ch;
  line-height: 1.5;
  margin-top: 2px;
}

.lab__head-actions {
  display: flex;
  gap: var(--space-2);
}

.check__head,
.job__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.check__button {
  width: 100%;
}

.check__alert {
  margin-block: var(--space-2);
}

.check__field-errors {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
}

.check__verdict {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  font-size: var(--font-12);
  margin-block: var(--space-2);
}

.check__verdict--ok {
  background: var(--positive-soft);
  color: var(--positive);
}

.check__verdict--bad {
  background: var(--warning-soft);
  color: var(--warning);
}

.check__stale {
  font-size: 10px;
  margin-top: 1px;
}

.check__kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.check__kv-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
}

.check__kv-row dt {
  color: var(--muted);
}

.check__kv-row dd {
  margin: 0;
}

.check__details {
  margin-top: var(--space-2);
  font-size: 11px;
}

.check__details summary {
  cursor: pointer;
  color: var(--muted);
}

.check__checks {
  list-style: none;
  margin: var(--space-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
}

.check__checks li {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  line-height: 1.4;
}

.check__check--ok {
  color: var(--positive);
}

.check__check--bad {
  color: var(--negative);
}

.check__list {
  list-style: none;
  margin: var(--space-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
}

.check__list li {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  line-height: 1.4;
}

.check__list--error {
  color: var(--negative);
}

.check__list--warn {
  color: var(--warning);
}

.check__missing {
  font-size: 11px;
  color: var(--warning);
  margin-top: var(--space-2);
  line-height: 1.4;
}

.check__hint {
  font-size: 11px;
  line-height: 1.5;
  margin-top: var(--space-2);
}

.check__block-reason {
  font-size: 10px;
  color: var(--warning);
  margin-top: var(--space-2);
  line-height: 1.4;
}

.job__id {
  font-size: 10px;
  margin-top: var(--space-2);
}

.results {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.results__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.results__meta {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  font-size: 11px;
}

.results__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.results__kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
}

.results__charts {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.results__empty {
  font-size: var(--font-12);
  text-align: center;
  padding: var(--space-6);
}

.results__hint {
  font-size: 10px;
  line-height: 1.45;
}

.report {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.report__lead {
  font-size: 11px;
  line-height: 1.5;
  margin: 0;
}

.results__kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.results__kv-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
  padding-block: 1px;
  border-bottom: 1px solid var(--border);
}

.stress--positive {
  color: var(--positive);
}

.stress--negative {
  color: var(--negative);
}

.stress--muted {
  color: var(--muted);
}

.results__kv-row:last-child {
  border-bottom: 0;
}

.results__kv-row dt {
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
}

.results__kv-row dd {
  margin: 0;
  text-align: right;
}

.results__mono {
  max-width: 26ch;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 10px;
}

.results__folds {
  font-size: 11px;
}

.lab__history {
  font-size: var(--font-12);
}

.lab__features-note {
  font-size: 11px;
  margin-top: var(--space-2);
  line-height: 1.45;
}

.lab__disclaimer-note {
  font-size: 11px;
  line-height: 1.5;
  margin: 0;
}

@media (max-width: 1439px) {
  .results__kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 599px) {
  .results__kpis {
    grid-template-columns: minmax(0, 1fr);
  }
}
.feature-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;margin:12px 0}
.feature-card{text-align:left;color:var(--text);background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:14px;display:grid;gap:6px;cursor:pointer}
.feature-card[aria-pressed=true]{background:var(--selected);border-color:var(--focus)}
.feature-card span,.feature-card small{font-size:12px;line-height:1.45}
.feature-summary{display:grid;gap:6px;background:var(--canvas);padding:12px;border-radius:8px;overflow-wrap:anywhere}
.feature-summary span{font-size:12px;color:var(--muted)}
.feature-editor{margin-top:16px}.feature-editor summary{cursor:pointer;color:var(--muted);padding:8px 0}
.monitor{display:grid;gap:12px}.monitor progress{width:100%;accent-color:var(--focus)}
.monitor__logs{max-height:58vh;overflow:auto}.monitor__logs p{margin:0;padding:7px;border-bottom:1px solid var(--border);overflow-wrap:anywhere;font-size:12px}
</style>
