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
import { useDatasets, useExperiments, useJob } from '@/api/queries'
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

const preflightPayload = computed<PreflightRequest>(() => ({
  dataset: context.manifestId ?? '',
  algorithms: [config.value.algorithm],
  preset: config.value.preset,
  n_folds: config.value.nFolds,
  horizon_bars: config.value.horizonBars,
  embargo_bars: config.value.embargoBars,
  test_fraction: config.value.testFraction,
  risk_profile: config.value.riskProfile,
  capital: String(config.value.capital),
  commission_bps: config.value.commissionBps,
  slippage_bps: config.value.slippageBps,
  interval_min: intervalMin.value,
}))

/** Preflight still describes what is currently on screen. */
const preflightFresh = computed(
  () => preflightResult.value !== null && validatedRevision.value === revision.value,
)

const ready = computed(() => preflightFresh.value && preflightResult.value?.ready === true)

const preflightErrors = computed(() => preflightResult.value?.errors ?? [])
const preflightWarnings = computed(() => preflightResult.value?.warnings ?? [])
const preflightChecks = computed(() => preflightResult.value?.checks ?? [])

/** Dependencies the server reports as missing (e.g. optional ML packages). */
const missingDependencies = computed(() =>
  Object.entries(preflightResult.value?.dependencies ?? {})
    .filter(([, available]) => available === false)
    .map(([name]) => name),
)

const cacheEstimate = computed(() => preflightResult.value?.cache_estimate ?? null)
const cacheByLevel = computed(() => {
  const raw = cacheEstimate.value?.by_level ?? {}
  return Object.entries(raw)
    .filter(([, bytes]) => typeof bytes === 'number' && bytes > 0)
    .map(([level, bytes]) => ({ level, bytes: bytes as number }))
    .sort((a, b) => b.bytes - a.bytes)
})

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

function runPreflight(): void {
  if (!context.manifestId) return
  preflightMutation.mutate(preflightPayload.value, {
    onSuccess: (result) => {
      preflightResult.value = result
      validatedRevision.value = revision.value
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
  if (!preflightResult.value) return 'Сначала подготовьте и проверьте конфигурацию'
  if (!preflightFresh.value) return 'Конфигурация изменилась — проверьте её заново'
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
const jobRequestBody = computed<Record<string, unknown>>(() => ({
  dataset: context.manifestId ?? '',
  algorithms: [config.value.algorithm],
  preset: config.value.preset,
  n_folds: config.value.nFolds,
  horizon_bars: config.value.horizonBars,
  embargo_bars: config.value.embargoBars,
  test_fraction: config.value.testFraction,
  risk_profile: config.value.riskProfile,
  initial_cash: String(config.value.capital),
  commission_bps: config.value.commissionBps,
  slippage_bps: config.value.slippageBps,
  top_k: config.value.topK,
  max_trials: config.value.maxTrials,
  interval_min: intervalMin.value,
}))

function launchTraining(): void {
  if (!canLaunch.value) return
  submitJob.mutate(
    {
      kind: 'train_experiment',
      request: jobRequestBody.value,
      priority: 0,
    },
    {
      onSuccess: (created) => {
        jobId.value = created.job_id
        selectedExperimentId.value = null
        tasks.track(created.job_id, created)
        tasks.notifyInfo('Обучение запущено', 'Прогресс появится в панели задач.')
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
  const fromHistory = experimentMetrics.value?.validation
  return fromHistory && typeof fromHistory === 'object' ? fromHistory : null
})

const testSection = computed<Record<string, unknown> | null>(() => {
  const raw = currentResult.value?.test
  return raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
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
  const raw = currentResult.value?.benchmarks
  if (!raw || typeof raw !== 'object') return []
  const labels: Record<string, string> = {
    cash: 'Деньги',
    equal: 'Равные веса',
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
      }
    })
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

const causalityPassCount = computed(() => {
  const value = causality.value?.pass_count
  return typeof value === 'number' ? value : null
})

const causalityFailCount = computed(() => {
  const value = causality.value?.fail_count
  return typeof value === 'number' ? value : null
})

const causalityPassed = computed(() => {
  if (causalityPassCount.value === null && causalityFailCount.value === null) return null
  return (causalityFailCount.value ?? 0) === 0 && (causalityPassCount.value ?? 0) > 0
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

const runMeta = computed(() => {
  const effective = (currentResult.value?.effective_config ?? null) as Record<string, unknown> | null
  const dataset = typeof currentResult.value?.dataset === 'string' ? currentResult.value.dataset : latestExperiment.value?.dataset ?? null
  const algorithms = Array.isArray(currentResult.value?.algorithms)
    ? (currentResult.value.algorithms as unknown[]).filter((item): item is string => typeof item === 'string')
    : []
  const experiment = latestExperiment.value
  return {
    dataset: dataset ?? context.manifestId ?? DASH,
    algorithm: algorithms[0] ?? experiment?.algorithm ?? DASH,
    graphHash: typeof currentResult.value?.graph_hash === 'string' ? currentResult.value.graph_hash : null,
    datasetHash: typeof currentResult.value?.dataset_hash === 'string' ? currentResult.value.dataset_hash : null,
    seed: effective && typeof effective.seed === 'number' ? effective.seed : null,
  }
})

/* ------------------------------------------------------------- formatting */

function formattedTestMetric(key: string, value: unknown): string {
  const numeric = numberFrom(value)
  if (numeric === null) return typeof value === 'string' ? value : DASH
  if (key === 'net_pnl' || key === 'final_equity' || key === 'initial_cash') {
    return formatMoney(value as string | number, 'RUB', 2)
  }
  if (key === 'net_pnl_pct' || key === 'max_drawdown' || key === 'turnover' || key === 'fill_rate') {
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
  ['net_pnl', 'Net P&L, ₽'],
  ['net_pnl_pct', 'Доходность'],
  ['max_drawdown', 'Макс. просадка'],
  ['turnover', 'Оборот'],
  ['trade_count', 'Сделок'],
  ['fill_rate', 'Доля исполнения'],
  ['spearman', 'IC (Spearman)'],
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
  ['fold_count', 'Фолдов'],
  ['net_pnl_pct_mean', 'Доходность, среднее'],
  ['net_pnl_pct_std', 'Доходность, σ'],
  ['spearman_mean', 'IC, среднее'],
  ['turnover_mean', 'Оборот, среднее'],
  ['fill_rate_mean', 'Доля исполнения, среднее'],
  ['max_drawdown', 'Худшая просадка фолда'],
  ['trade_count', 'Сделок всего'],
  ['net_pnl_total', 'Net P&L по фолдам, ₽'],
]

function formatCvValue(key: string, value: unknown): string {
  const numeric = numberFrom(value)
  if (numeric === null) return DASH
  if (key === 'fold_count' || key === 'trade_count') return formatInteger(numeric)
  if (key === 'net_pnl_total') return formatMoney(value as string | number, 'RUB', 2)
  if (key === 'spearman_mean' || key === 'spearman_std') return formatNumber(numeric, 4)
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

const featuresValidated = ref(false)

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
        <p class="page-head__lead">
          Скользящая проверка на исторических данных MOEX. Проверка на независимом
          тестовом периоде выполняется всегда и не отключается.
        </p>
      </div>
      <div class="page-head__actions">
        <Button
          label="Обучить модель"
          :loading="submitJob.isPending.value"
          :disabled="!canLaunch"
          :aria-describedby="launchBlockReason ? 'lab-launch-reason' : undefined"
          @click="launchTraining"
        >
          <template #icon><Play :size="15" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <Tabs v-model:value="activeTab">
      <TabList>
        <Tab value="setup">Настройка</Tab>
        <Tab value="results">Результаты</Tab>
        <Tab value="features">Признаки</Tab>
        <Tab value="history">История</Tab>
      </TabList>

      <TabPanels>
        <!-- ------------------------------------------------------- setup -->
        <TabPanel value="setup">
          <div class="panes-2">
            <div class="u-stack">
              <GlassPanel label="Параметры обучения">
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
                  label="Подготовить и проверить"
                  severity="secondary"
                  :loading="preflightMutation.isPending.value"
                  :disabled="!context.manifestId"
                  class="check__button"
                  @click="runPreflight"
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
                      <strong>{{ ready ? 'Конфигурация корректна' : 'Требуется исправление' }}</strong>
                      <p v-if="!preflightFresh" class="check__stale">
                        Настройки изменились после проверки — прогоните проверку заново.
                      </p>
                    </div>
                  </div>

                  <dl class="check__kv">
                    <div class="check__kv-row">
                      <dt>Хеш конфигурации</dt>
                      <dd class="u-mono" :title="preflightResult.config_hash">
                        {{ preflightResult.config_hash.slice(0, 16) }}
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
                      <dt>Purge / embargo</dt>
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

                  <details v-if="cacheByLevel.length > 0" class="check__details">
                    <summary>По уровням кэша</summary>
                    <ul class="check__list">
                      <li v-for="row in cacheByLevel" :key="`cache-${row.level}`">
                        <span>{{ row.level }}</span>
                        <span class="u-tabular">{{ formatBytes(row.bytes) }}</span>
                      </li>
                    </ul>
                  </details>

                  <ul v-if="preflightChecks.length > 0" class="check__checks">
                    <li
                      v-for="check in preflightChecks"
                      :key="`check-${check.name}`"
                      :class="check.ok ? 'check__check--ok' : 'check__check--bad'"
                    >
                      <component :is="check.ok ? CircleCheck : CircleAlert" :size="12" aria-hidden="true" />
                      <span>
                        <strong>{{ check.name }}</strong>
                        <template v-if="check.detail"> — {{ check.detail }}</template>
                      </span>
                    </li>
                  </ul>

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

                  <p v-if="missingDependencies.length > 0" class="check__missing">
                    Не установлены пакеты: <code class="u-mono">{{ missingDependencies.join(', ') }}</code>.
                    Соответствующие алгоритмы недоступны на этой сборке.
                  </p>
                </template>

                <p v-else class="check__hint u-muted">
                  Проверка убедится, что данных хватает, purge/embargo защищают от утечки
                  будущего, а алгоритм поддерживается этой сборкой.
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
                  <FreshnessIndicator :at="job.data.value?.heartbeat_at ?? null" label="heartbeat" />
                </div>
                <RetryPanel
                  v-if="job.isError.value"
                  :error="job.error.value"
                  compact
                  title="Статус задачи недоступен"
                  @retry="job.refetch()"
                />
                <JobProgress v-else :job="job.data.value ?? null" />
                <p v-if="jobId" class="job__id u-muted">
                  Задача <code class="u-mono">{{ jobId }}</code>
                </p>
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
                <StatusIndicator :status="latestExperiment.status" />
                <Tag :value="runMeta.algorithm" severity="secondary" />
                <span class="u-muted">Эксперимент {{ latestExperiment.experiment_id.slice(0, 12) }}</span>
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

            <div class="results__kpis">
              <MetricCard
                label="Net P&L на тесте"
                :value="testMetrics?.net_pnl !== undefined ? formatMoney(testMetrics.net_pnl as string | number, 'RUB', 2) : null"
                :unavailable-reason="testAvailable ? '' : 'тест не выполнялся'"
                hint="после комиссий и проскальзывания"
                size="md"
              />
              <MetricCard
                label="Доходность на тесте"
                :value="testMetrics?.net_pnl_pct !== undefined ? formatPercent(testMetrics.net_pnl_pct as string | number, { decimals: 2 }) : null"
                :unavailable-reason="testAvailable ? '' : 'тест не выполнялся'"
                hint="от стартового капитала"
                size="md"
              />
              <MetricCard
                label="Макс. просадка на тесте"
                :value="testMetrics?.max_drawdown !== undefined ? formatPercent(testMetrics.max_drawdown as string | number, { decimals: 2 }) : null"
                :unavailable-reason="testAvailable ? '' : 'тест не выполнялся'"
                hint="худшая точка кривой"
                size="md"
              />
              <MetricCard
                label="Сделок на тесте"
                :value="testMetrics?.trade_count !== undefined ? formatInteger(testMetrics.trade_count as number) : null"
                :unavailable-reason="testAvailable ? '' : 'тест не выполнялся'"
                size="md"
              />
            </div>

            <Message v-if="!testAvailable" severity="warn" :closable="false">
              <strong>Тестовая выборка недоступна.</strong>
              {{ testUnavailableReason || 'Сервер не вернул оценку на отложенном периоде — честной оценки у этого прогона нет.' }}
            </Message>

            <div class="results__charts">
              <GlassPanel label="Кривая капитала (тест)">
                <EquityChart
                  v-if="hasTestEquity"
                  :points="testEquity"
                  :height="320"
                  :x-label="stepLabel"
                  :show-segments="false"
                  series-label="Стратегия (тест)"
                />
                <p v-else class="results__empty u-muted">
                  Кривая капитала строится по отложенной тестовой выборке. Для этого прогона
                  сервер её не передал — фолды содержат только количество точек, а не ряд.
                </p>
              </GlassPanel>

              <GlassPanel label="Просадка (тест)">
                <DrawdownChart v-if="hasTestEquity" :points="testEquity" :height="200" :x-label="stepLabel" />
                <p v-else class="results__empty u-muted">Просадка рассчитывается по кривой капитала.</p>
              </GlassPanel>
            </div>

            <div class="panes-2">
              <GlassPanel label="Кросс-валидация">
                <h2>Walk-forward</h2>
                <p class="results__hint u-muted">
                  Средние по хронологическим фолдам. Параметры подбирались на этих данных,
                  поэтому метрики оптимистичны по определению.
                </p>
                <dl v-if="cvRows.length > 0" class="results__kv">
                  <div v-for="row in cvRows" :key="`cv-${row.key}`" class="results__kv-row">
                    <dt>{{ row.label }}</dt>
                    <dd class="u-tabular">{{ row.value }}</dd>
                  </div>
                </dl>
                <p v-else class="results__empty u-muted">Разбивка не передана сервером.</p>
              </GlassPanel>

              <GlassPanel label="Тест">
                <h2>Отложенная выборка</h2>
                <p class="results__hint u-muted">
                  Независимый период, не участвовавший в обучении. Это и есть честная оценка.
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

            <GlassPanel v-if="benchmarkRows.length > 0" label="Бенчмарки на тесте">
              <h2>Сравнение с бенчмарками</h2>
              <p class="results__hint u-muted">
                Деньги, равные веса и моментум на тех же шагах принятия решений и с теми же
                издержками.
              </p>
              <dl class="results__kv">
                <div v-for="row in benchmarkRows" :key="`bench-${row.key}`" class="results__kv-row">
                  <dt>{{ row.label }}</dt>
                  <dd class="u-tabular">
                    {{ row.netPnl !== null ? formatMoney(row.netPnl, 'RUB', 2) : DASH }}
                    <template v-if="row.netPnlPct !== null">
                      · {{ formatPercent(row.netPnlPct, { decimals: 2 }) }}
                    </template>
                  </dd>
                </div>
              </dl>
            </GlassPanel>

            <GlassPanel label="Диагностика">
              <h2>Диагностика прогона</h2>
              <dl class="results__kv">
                <div class="results__kv-row">
                  <dt>Причинность (заглядывание вперёд)</dt>
                  <dd>
                    <StatusIndicator
                      v-if="causalityPassed !== null"
                      :status="causalityPassed ? 'ok' : 'failed'"
                      :label="
                        causalityPassed
                          ? `пройдена (${causalityPassCount ?? 0} проверок)`
                          : `нарушена (${causalityFailCount ?? 0} провалов)`
                      "
                      size="sm"
                    />
                    <span v-else class="u-muted">не проверялась</span>
                  </dd>
                </div>
                <div class="results__kv-row">
                  <dt>Попадание в кэш</dt>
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
                  <dt>Набор данных</dt>
                  <dd class="u-mono results__mono" :title="runMeta.dataset">{{ runMeta.dataset }}</dd>
                </div>
                <div v-if="runMeta.datasetHash" class="results__kv-row">
                  <dt>Хеш датасета</dt>
                  <dd class="u-mono results__mono" :title="runMeta.datasetHash">
                    {{ runMeta.datasetHash.slice(0, 16) }}
                  </dd>
                </div>
                <div class="results__kv-row">
                  <dt>Создан</dt>
                  <dd>{{ formatDateTime(latestExperiment.created_at) }}</dd>
                </div>
                <div v-if="runMeta.seed !== null" class="results__kv-row">
                  <dt>Seed</dt>
                  <dd class="u-tabular">{{ runMeta.seed }}</dd>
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

              <GlassPanel v-if="models.length > 0" label="Кандидаты моделей">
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

            <GlassPanel label="Фолды" flush>
              <DataTable
                :value="folds"
                size="small"
                class="results__folds"
                :empty-message="'Разбивка по фолдам не передана сервером'"
              >
                <Column header="Фолд">
                  <template #body="{ data }">{{ data.fold ?? DASH }}</template>
                </Column>
                <Column header="Train / Validation">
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
                <Column header="Net P&L">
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

        <!-- ---------------------------------------------------- features -->
        <TabPanel value="features">
          <FeatureGraphEditor
            :manifest-id="context.manifestId"
            @validated="featuresValidated = true"
          />
          <p class="lab__features-note u-muted">
            Здесь можно собрать и проверить собственный граф признаков. Обучение в этой
            вкладке запускается по пресету из настроек: если граф нужен в прогоне, укажите
            его в запросе через API — текущий мастер отправляет `preset`.
          </p>
          <p v-if="featuresValidated" class="lab__features-note u-muted">
            Граф проверен. Проверка графа не меняет конфигурацию обучения ниже.
          </p>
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

          <GlassPanel v-else label="История экспериментов" flush>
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
              <Column header="Net P&L">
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
        </TabPanel>
      </TabPanels>
    </Tabs>

    <Message severity="info" :closable="false" class="lab__disclaimer">
      <div class="lab__disclaimer-body">
        <ShieldCheck :size="15" aria-hidden="true" />
        <div>
          <strong>Метрики на тесте — единственная честная оценка.</strong>
          Валидационный период оптимистичен по определению: параметры подбирались на нём.
          Прошлые результаты не гарантируют будущую доходность.
        </div>
      </div>
    </Message>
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

.lab__disclaimer {
  font-size: var(--font-12);
}

.lab__disclaimer-body {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  line-height: 1.5;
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
</style>
