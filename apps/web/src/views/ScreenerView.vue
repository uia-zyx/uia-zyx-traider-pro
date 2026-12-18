<script setup lang="ts">
/**
 * Screener.
 *
 * The screener is a *research* tool: it ranks instruments by a walk-forward
 * validated expectancy. It never claims a guaranteed profit — the disclaimer is
 * part of the component, not an afterthought of the layout.
 *
 * A run is asynchronous: `POST /api/screeners/runs` returns a run id which is
 * then polled/streamed until it finishes. The table only renders finished runs.
 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Button from 'primevue/button'
import Select from 'primevue/select'
import SelectButton from 'primevue/selectbutton'
import InputNumber from 'primevue/inputnumber'
import InputText from 'primevue/inputtext'
import DataTable from 'primevue/datatable'
import type { DataTableSortEvent } from 'primevue/datatable'
import Column from 'primevue/column'
import Drawer from 'primevue/drawer'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import {
  Funnel,
  RefreshCw,
  ArrowRight,
  Bookmark,
  Ban,
  Star,
  CirclePlay,
  ChartCandlestick,
  Search,
  Download,
} from 'lucide-vue-next'
import ActivityBoard from '@/components/domain/ActivityBoard.vue'
import CandleChart from '@/components/charts/CandleChart.vue'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import GlassToolbar from '@/components/ui/GlassToolbar.vue'
import BarChart from '@/components/charts/BarChart.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import JobProgress from '@/components/domain/JobProgress.vue'
import HorizonMatrix from '@/components/domain/HorizonMatrix.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import PercentText from '@/components/ui/PercentText.vue'
import {
  useBars,
  useJob,
  useMarketInstruments,
  useScreenerRun,
  useScreenerRuns,
} from '@/api/queries'
import { useBuildUniverse, useStartScreenerRun } from '@/api/mutations'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import { ApiError } from '@/api/client'
import {
  durationBetween,
  formatBps,
  formatDateTime,
  formatDuration,
  formatInteger,
  formatNumber,
  formatRatio,
} from '@/lib/format'
import type {
  MarketInstrument,
  ScreenerCandidate,
  ScreenerHorizon,
  ScreenerPreset,
} from '@/api/types'

const router = useRouter()
const context = useContextStore()
const tasks = useTasksStore()

/* --------------------------------------------------------------- options */

const PRESETS: Array<{ label: string; value: string; hint: string }> = [
  { label: 'Сбалансированный', value: 'balanced', hint: 'Умеренный риск, широкий отбор' },
  {
    label: 'Высокая волатильность',
    value: 'volatile',
    hint: 'Более широкие движения, выше риск',
  },
  { label: 'Ликвидные', value: 'liquid', hint: 'Только высоколиквидные бумаги' },
  {
    label: 'Внутридневной',
    value: 'intraday',
    hint: 'Удержание в пределах сессии, ниже участие в объёме',
  },
  {
    label: 'Скальп',
    value: 'scalp',
    hint: 'Короткие входы 15–60 минут, самое строгое участие в объёме',
  },
]

/** Holding grid for intraday mode: 15 minutes .. one trading session. */
const INTRADAY_HORIZONS: Array<{ label: string; value: number }> = [
  { label: '15 мин', value: 15 },
  { label: '30 мин', value: 30 },
  { label: '1 час', value: 60 },
  { label: '2 часа', value: 120 },
  { label: '3 часа', value: 180 },
  { label: '4 часа', value: 240 },
  { label: '5 часов', value: 300 },
  { label: '6 часов', value: 360 },
]

const HORIZONS = ([1, 3, 5, 10, 20, 30] as ScreenerHorizon[]).map((value) => ({
  label: value === 1 ? '1 день' : `${value} дн.`,
  value,
}))

/** Bar timeframe of the screener. Hourly by default, as the ISS source is 1m. */
const TIMEFRAMES: Array<{ label: string; value: number }> = [
  { label: '1 час', value: 60 },
  { label: '30 мин', value: 30 },
  { label: '15 мин', value: 15 },
  { label: '5 мин', value: 5 },
  { label: '2 часа', value: 120 },
  { label: '3 часа', value: 180 },
  { label: '6 часов', value: 360 },
]

/** Human-readable preset name for run metadata (API returns the code). */
function presetLabel(value: string | null | undefined): string {
  const found = PRESETS.find((item) => item.value === value)
  return found?.label ?? value ?? '—'
}

function timeframeLabel(minutes: number | null | undefined): string {
  const found = TIMEFRAMES.find((item) => item.value === minutes)
  return found?.label ?? (minutes ? `${minutes} мин` : '—')
}

/** Horizon label: days for new runs, minutes for legacy runs without days. */
function horizonLabel(
  days: number | null | undefined,
  minutes: number | null | undefined,
): string {
  if (typeof days === 'number' && days > 0) {
    return days === 1 ? '1 день' : `${days} дн.`
  }
  if (typeof minutes === 'number' && minutes > 0) return `${minutes} мин`
  return '—'
}

const preset = ref<ScreenerPreset>('balanced')
const interval = ref<number>(60)
const horizon = ref<ScreenerHorizon>(5)
const topN = ref<number | null>(20)

/* --------------------------------------------------- режим и удержание */

/**
 * `daily` — прежний режим (горизонт в днях). `intraday` — удержание внутри
 * сессии: сетка 15…360 минут, позиция принудительно закрывается до конца дня.
 */
const runMode = ref<'daily' | 'intraday'>('daily')
const intradayHorizon = ref<number>(60)

const MODE_OPTIONS: Array<{ label: string; value: 'daily' | 'intraday' }> = [
  { label: 'Дневной', value: 'daily' },
  { label: 'Внутридневной', value: 'intraday' },
]

/** Universe: stored history, whole catalogue by turnover, or the third echelon. */
const universe = ref<'history' | 'all' | 'echelon3'>('history')
const UNIVERSES: Array<{ label: string; value: 'history' | 'all' | 'echelon3'; hint: string }> = [
  {
    label: 'С накопленной историей',
    value: 'history',
    hint: 'Только инструменты, по которым уже есть бары: быстрый и предсказуемый прогон',
  },
  {
    label: 'Топ-50 по обороту',
    value: 'all',
    hint: 'Оборот последней доступной сессии, для текущего дня — данные биржи',
  },
  {
    label: 'Третий эшелон',
    value: 'echelon3',
    hint: 'Торгуемые бумаги вне верхушки по обороту: больше волатильности, меньше ликвидности',
  },
]

/**
 * Rule filter. Empty means "every rule"; picking a subset is how a user narrows
 * the search without inventing new thresholds in the browser.
 */
const ALL_STRATEGIES = [
  { label: 'Пробой диапазона', value: 'breakout' },
  { label: 'Импульс', value: 'momentum' },
  { label: 'Возврат к средней', value: 'mean_reversion' },
  { label: 'Возврат к VWAP', value: 'vwap_reversion' },
  { label: 'Пробой открытия (ORB)', value: 'orb' },
  { label: 'Возврат над VWAP', value: 'vwap_reclaim' },
  { label: 'Поджиг импульса', value: 'momentum_ignition' },
  { label: 'Откат к EMA в тренде', value: 'pullback_trend' },
  { label: 'Расширение после сжатия', value: 'squeeze_expansion' },
]
const pickedStrategies = ref<string[]>([])

const effectivePreset = computed(() =>
  runMode.value === 'intraday' && preset.value === 'balanced' ? 'intraday' : preset.value,
)

function toggleStrategy(value: string): void {
  const next = new Set(pickedStrategies.value)
  if (next.has(value)) next.delete(value)
  else next.add(value)
  pickedStrategies.value = [...next]
}

/* ----------------------------------------------------- API stock search */
/**
 * Step 1 of the flow: find MOEX stocks through the real catalogue API
 * (`GET /api/v1/market/instruments?q=`), then hand them to the Data screen
 * («Добавить в данные»), where their history can be downloaded. This list is
 * independent of the screener run below: the run ranks history already stored.
 */
const marketSearch = ref('')
const marketQuery = computed(() => marketSearch.value.trim())
const marketInstruments = useMarketInstruments(marketQuery)

const marketFound = computed<MarketInstrument[]>(() => marketInstruments.data.value?.items ?? [])
const marketTotal = computed(() => marketInstruments.data.value?.total ?? marketFound.value.length)

const pickedInstruments = ref<string[]>([])
const pickedLabelById = ref<Record<string, string>>({})

const pickedLabels = computed(() => {
  const labels: Record<string, string> = {}
  for (const id of pickedInstruments.value) {
    labels[id] = pickedLabelById.value[id] ?? id
  }
  return labels
})

function labelOfInstrument(instrument: MarketInstrument): string {
  if (!instrument.secid) return instrument.instrument_id
  return instrument.short_name
    ? `${instrument.secid} · ${instrument.short_name}`
    : instrument.secid
}

function togglePick(instrument: MarketInstrument): void {
  const id = instrument.instrument_id
  if (pickedInstruments.value.includes(id)) {
    pickedInstruments.value = pickedInstruments.value.filter((value) => value !== id)
    return
  }
  pickedInstruments.value = [...pickedInstruments.value, id]
  pickedLabelById.value = { ...pickedLabelById.value, [id]: labelOfInstrument(instrument) }
}

function pickActivity(id:string,ticker:string){
  pickedInstruments.value=pickedInstruments.value.includes(id)
    ? pickedInstruments.value.filter(key=>key!==id)
    : [...pickedInstruments.value,id]
  pickedLabelById.value[id]=ticker
}

function toggleCandidatePick(candidate: ScreenerCandidate): void {
  const id = candidate.instrument_id
  if (pickedInstruments.value.includes(id)) {
    pickedInstruments.value = pickedInstruments.value.filter((value) => value !== id)
    return
  }
  pickedInstruments.value = [...pickedInstruments.value, id]
  pickedLabelById.value = { ...pickedLabelById.value, [id]: tickerOf(candidate) }
}

function pickAllVisible(): void {
  const next = [...pickedInstruments.value]
  const nextLabels = { ...pickedLabelById.value }
  for (const item of marketFound.value) {
    if (!next.includes(item.instrument_id)) next.push(item.instrument_id)
    nextLabels[item.instrument_id] = labelOfInstrument(item)
  }
  pickedInstruments.value = next
  pickedLabelById.value = nextLabels
}

function clearPicked(): void {
  pickedInstruments.value = []
}

const canAddToData = computed(() => pickedInstruments.value.length > 0)

/**
 * «Добавить в данные»: carry the picked instruments into the Data screen's
 * download form, switch it to the download tab, and let the user start the
 * download there from the server's real period/provider defaults.
 */
function addToData(): void {
  if (!canAddToData.value) return
  const labels = pickedLabels.value
  const count = Object.keys(labels).length
  context.setPendingDataInstruments(pickedInstruments.value, labels)
  pickedInstruments.value = []
  pickedLabelById.value = {}
  tasks.notifyInfo(
    'Инструменты добавлены в данные',
    count === 1
      ? 'Выбран 1 инструмент — выберите период и нажмите «Загрузить данные».'
      : `Выбрано инструментов: ${count} — выберите период и нажмите «Загрузить данные».`,
  )
  void router.push({ name: 'data' })
}

const runs = useScreenerRuns()
const startRun = useStartScreenerRun()
const buildUniverse = useBuildUniverse()

/* ------------------------------------------------------------ active run */

const activeRunId = ref<string | null>(null)

/** Terminal screener statuses (`complete` with rows, `empty` with none). */
const isFinishedStatus = (status: string | undefined): boolean =>
  status === 'complete' || status === 'empty'

/**
 * Prefer the newest finished run; fall back to anything in flight so the user
 * sees progress even on first load.
 */
watch(
  () => runs.data.value?.items,
  (items) => {
    if (activeRunId.value || !items || items.length === 0) return
    const running = items.find((item) => item.status === 'running' || item.status === 'queued')
    const finished = items.find((item) => isFinishedStatus(item.status))
    activeRunId.value = running?.run_id ?? finished?.run_id ?? items[0]?.run_id ?? null
  },
  { immediate: true },
)

const activeRunIdRef = computed(() => activeRunId.value)
const activeRun = useScreenerRun(activeRunIdRef)
const activeJobId = computed(() => {
  const status = activeRun.data.value?.status
  if (status !== 'running' && status !== 'queued') return null
  return activeRun.data.value?.job_id ?? null
})
const activeJob = useJob(activeJobId, { refetchInterval: 1_500 })

const isRunning = computed(
  () =>
    activeRun.data.value?.status === 'running' ||
    activeRun.data.value?.status === 'queued' ||
    startRun.isPending.value,
)
const activeJobData = computed(() => activeJob.data.value ?? null)

const candidates = computed<ScreenerCandidate[]>(() => activeRun.data.value?.results ?? [])
const runSummary = computed(() => activeRun.data.value ?? null)

/**
 * Rule × holding matrix of the newest run.
 *
 * It exists only for intraday runs: a daily run has one horizon per candidate,
 * so a matrix there would be a table with a single column pretending to be a
 * comparison.
 */
const horizonTable = computed(() => {
  const table = runSummary.value?.horizon_table
  if (!table || typeof table !== 'object') return null
  return table as Record<string, Record<string, Record<string, unknown>>>
})

const horizonMatrixCaption = computed(() => {
  const run = runSummary.value
  if (!run) return ''
  const minutes = Object.keys(horizonTable.value ?? {}).length
  const rules = Object.values(horizonTable.value ?? {}).reduce(
    (count, perRule) => count + Object.keys(perRule).length,
    0,
  )
  return (
    `Проверено пар «правило × удержание»: ${rules} на ${minutes} правилах. ` +
    `Решение принимается по проверочной выборке, контрольная показана справочно.`
  )
})

/**
 * Freshness thresholds for a historical screener run. A candidate's last bar
 * is compared with the run's decision moment (`as_of`), not with the wall
 * clock: a month-old run must not mark every row as stale. The tolerance
 * scales with the bar timeframe and the run's own max staleness setting.
 */
const screenerFreshness = computed(() => {
  const run = runSummary.value
  const barMinutes = Math.max(1, Number(run?.interval_min ?? interval.value ?? 60))
  const rawStale = Number(
    (run?.params as Record<string, unknown> | undefined)?.max_staleness_minutes ?? 0,
  )
  const staleMinutes = Math.max(
    barMinutes,
    Number.isFinite(rawStale) && rawStale > 0 ? rawStale : barMinutes * 2,
  )
  return { warmSec: barMinutes * 60, staleSec: staleMinutes * 60 }
})

/** A completed run is an event, not a market quote: never label it stale. */
const RUN_EVENT_NEVER_STALE_SEC = 10 * 365 * 24 * 3600

/* Sorting/filtering state is local UI state only. */
const sortField = ref<string>('score')
const sortOrder = ref<number>(-1)

function onSort(event: DataTableSortEvent): void {
  sortField.value = typeof event.sortField === 'string' ? event.sortField : 'score'
  sortOrder.value = event.sortOrder ?? -1
}

const sortedCandidates = computed(() => {
  const list = [...candidates.value]
  const field = sortField.value
  const direction = sortOrder.value === 1 ? 1 : -1
  return list.sort((a, b) => {
    const left = numericField(a, field)
    const right = numericField(b, field)
    if (left === null && right === null) return 0
    if (left === null) return 1
    if (right === null) return -1
    return (left - right) * direction
  })
})

function numericField(candidate: ScreenerCandidate, field: string): number | null {
  const raw = (candidate as unknown as Record<string, unknown>)[field]
  if (raw === null || raw === undefined) return null
  const numeric = Number(raw)
  return Number.isFinite(numeric) ? numeric : null
}

/* --------------------------------------------------------------- actions */

const startError = ref<ApiError | null>(null)

const excluded = ref(new Set<string>())

/**
 * Start a screener run. Without `instrumentIds` the server itself prepares
 * history and picks the top candidates (автоотбор); with them it ranks only the
 * stocks the user picked.
 */
function launchRun(
  instrumentIds?: string[],
  target: 'history' | 'all' | 'echelon3' = 'history',
): void {
  startError.value = null
  const requested = topN.value ?? 20
  const candidatesCount = Math.max(1, Math.min(200, Math.round(requested)))
  const positionsCount = Math.max(1, Math.min(50, Math.min(5, candidatesCount)))
  const ids = instrumentIds?.filter(Boolean) ?? []
  const chosen = ids.length > 0
  const intraday = runMode.value === 'intraday'
  // Внутридневной прогон проверяет всю сетку 15…360: отчёт показывает, какое
  // удержание сработало, вместо того чтобы угадывать его заранее.
  const horizonsMin = INTRADAY_HORIZONS.map((item) => item.value)
  startRun.mutate(
    {
      preset: effectivePreset.value,
      interval_min: interval.value,
      ...(intraday
        ? {
            mode: 'intraday' as const,
            horizon_min: intradayHorizon.value,
            horizons_min: horizonsMin,
            force_session_close: true,
            horizon_days: null,
          }
        : {
            mode: 'daily' as const,
            horizon_min: horizon.value * 520,
            horizon_days: horizon.value,
            horizons_days: [horizon.value],
          }),
      positions: positionsCount,
      candidates: candidatesCount,
      ...(chosen ? { instrument_ids: ids } : { universe: target }),
      ...(pickedStrategies.value.length ? { strategies: pickedStrategies.value } : {}),
    },
    {
      onSuccess: (result) => {
        activeRunId.value = result.run_id
        excluded.value = new Set()
        const scope =
          target === 'all'
            ? 'Сканируем весь MOEX'
            : target === 'echelon3'
              ? 'Сканируем третий эшелон'
              : 'Автоотбор запущен'
        tasks.notifyInfo(
          chosen ? 'Проверяем выбранные акции' : scope,
          chosen
            ? `Проверяется инструментов: ${ids.length}. Таблица появится, когда отбор завершится.`
            : target === 'all'
              ? 'Сервер берёт самые ликвидные бумаги по данным MOEX, догрузит историю и выберет лучших кандидатов.'
              : target === 'echelon3'
                ? 'Сервер берёт торгуемые бумаги вне верхушки по обороту: волатильность выше, ликвидность ниже.'
                : 'Сервер сам обновит данные и выберет лучших кандидатов.',
        )
        void runs.refetch()
      },
      onError: (error) => {
        startError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
      },
    },
  )
}

function scanPicked(): void {
  if (pickedInstruments.value.length === 0) return
  launchRun(pickedInstruments.value, universe.value)
}

function scanWholeMarket(): void {
  launchRun(undefined, universe.value === 'history' ? 'all' : universe.value)
}

/* ----------------------------------------------------------- row details */

const selected = ref<ScreenerCandidate | null>(null)
const detailsOpen = ref(false)

/** Display ticker: MOEX secid, falling back to the short name / instrument id. */
function tickerOf(candidate: ScreenerCandidate | null | undefined): string {
  if (!candidate) return ''
  return candidate.secid || candidate.short_name || candidate.instrument_id
}

function openDetails(candidate: ScreenerCandidate): void {
  selected.value = candidate
  detailsOpen.value = true
}

const selectedBars = useBars(
  computed(() => context.manifestId),
  computed(() => selected.value?.instrument_id ?? null),
  computed(() => interval.value),
)

function sendToLab(): void {
  if (!selected.value) return
  context.selectInstrument(selected.value.instrument_id, tickerOf(selected.value))
  context.setPendingModel(null)
  context.setPendingUniverse([selected.value.instrument_id])
  detailsOpen.value = false
  void router.push({ name: 'lab' })
}

function saveSelection(): void {
  const runId = activeRunId.value
  if (!runId || candidates.value.length === 0) return
  buildUniverse.mutate(
    { run_id: runId, exclude: [...excluded.value] },
    {
      onSuccess: (universe) => {
        const ids = universe.members.map((member) => member.instrument_id)
        context.setPendingUniverse(ids)
        tasks.notifySuccess('Набор сохранён', `${ids.length} инструмент(ов) передано в лабораторию.`)
      },
      onError: (error) => {
        tasks.notifyError('Не удалось сохранить набор', error instanceof Error ? error.message : String(error))
      },
    },
  )
}

function excludeSelected(): void {
  if (!selected.value) return
  excluded.value.add(selected.value.instrument_id)
  detailsOpen.value = false
  tasks.notifyInfo('Инструмент исключён', 'Он скрыт из таблицы до следующего прогона.')
}

function addToWatchlist(): void {
  if (!selected.value) return
  const ticker = tickerOf(selected.value)
  context.selectInstrument(selected.value.instrument_id, ticker)
  detailsOpen.value = false
  tasks.notifyInfo('Добавлено в наблюдение', ticker || selected.value.instrument_id)
}

const visibleCandidates = computed(() =>
  sortedCandidates.value.filter((candidate) => !excluded.value.has(candidate.instrument_id)),
)

/* ---------------------------------------------------------- infographics */

const expectancyBars = computed(() =>
  visibleCandidates.value
    .filter((candidate) => typeof candidate.net_expectancy === 'number')
    .slice()
    .sort((a, b) => Number(b.net_expectancy ?? 0) - Number(a.net_expectancy ?? 0))
    .slice(0, 10)
    .map((candidate) => ({
      label: tickerOf(candidate),
      value: Number((Number(candidate.net_expectancy ?? 0) * 100).toFixed(3)),
      suffix: ' %',
      tone: 'neutral' as const,
    })),
)

/* -------------------------------------------------------------- helpers */

function reasonOf(candidate: ScreenerCandidate): string {
  return candidate.selection_reason || '—'
}

/** Share of positive walk-forward windows (fraction), with ranked component fallback. */
function stabilityOf(candidate: ScreenerCandidate): number | null {
  if (typeof candidate.share_positive_windows === 'number') {
    return candidate.share_positive_windows
  }
  const raw = candidate.score_components?.stability
  return typeof raw === 'number' ? raw : null
}

/** `net_expectancy` is a per-trade return fraction; show it as basis points. */
function expectancyBps(candidate: ScreenerCandidate): number | null {
  return typeof candidate.net_expectancy === 'number' ? candidate.net_expectancy * 10_000 : null
}

/** `excluded` rows are `{instrument_id, secid, reason, detail}` records. */
const excludedRows = computed(() => {
  const rows = runSummary.value?.excluded ?? []
  return rows.map((item) => ({
    instrument_id: typeof item.instrument_id === 'string' ? item.instrument_id : '',
    secid: typeof item.secid === 'string' ? item.secid : '',
    reason: typeof item.reason === 'string' ? item.reason : 'причина не указана',
  }))
})

/**
 * Grouped exclusions: 500 instruments without history would otherwise flood
 * the screen with identical rows. The count per reason keeps the information
 * exact and the screen readable.
 */
const excludedGroups = computed(() => {
  const groups = new Map<string, { reason: string; count: number; examples: string[] }>()
  for (const row of excludedRows.value) {
    const group = groups.get(row.reason) ?? { reason: row.reason, count: 0, examples: [] }
    group.count += 1
    if (group.examples.length < 6) group.examples.push(row.secid || row.instrument_id)
    groups.set(row.reason, group)
  }
  return [...groups.values()].sort((a, b) => b.count - a.count)
})

/** Seconds between two ISO timestamps, or null when either is missing. */
function durationSeconds(start: string | null | undefined, end: string | null | undefined): number | null {
  const delta = durationBetween(start, end)
  return delta === null ? null : delta.toNumber()
}

const autoScanLabel = computed(() => {
  const last = runs.data.value?.items?.find((item) => isFinishedStatus(item.status))
  if (!last?.finished_at) return 'Автосканирование ещё не выполнялось'
  return `Последний успешный прогон: ${formatDateTime(last.finished_at)}`
})

const canLaunch = computed(() => !isRunning.value)

const launchBlockReason = computed(() => {
  if (isRunning.value) return 'Прогон уже выполняется'
  return ''
})
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Исследования</p>
        <h1>Скринер MOEX</h1>
        <p class="page-head__lead">
          Найдите акции вручную или запустите автоотбор — затем отметьте кандидатов
          и отправьте их в загрузку данных.
        </p>
      </div>
    </div>

    <ActivityBoard v-if="context.manifestId" :manifest="context.manifestId" :picked="pickedInstruments" @pick="pickActivity" />
    <GlassPanel label="Поиск акций MOEX">
      <div class="screener__search-row">
        <div class="screener__search-field">
          <label class="screener__label" for="screener-market-search">Тикер или название</label>
          <div class="screener__search-input">
            <InputText
              id="screener-market-search"
              v-model="marketSearch"
              placeholder="Например, SBER или Газпром"
              aria-label="Поиск акций MOEX по тикеру или названию"
              class="screener__search-text"
            />
            <Button
              :aria-label="'Найти акции MOEX'"
              severity="secondary"
              :loading="marketInstruments.isFetching.value"
              @click="marketInstruments.refetch()"
            >
              <template #icon><Search :size="15" aria-hidden="true" /></template>
            </Button>
          </div>
        </div>

        <div class="screener__search-buttons">
          <Button
            label="Просканировать выбранные"
            severity="secondary"
            :loading="startRun.isPending.value"
            :disabled="!canAddToData || !canLaunch"
            :aria-describedby="!canAddToData ? 'screener-add-data-reason' : undefined"
            @click="scanPicked"
          >
            <template #icon><Funnel :size="15" aria-hidden="true" /></template>
          </Button>

          <Button
            class="scan-primary"
            :label="universe==='echelon3'?'Сканировать третий эшелон':'Топ-50 по обороту'"
            :loading="startRun.isPending.value"
            :disabled="!canLaunch"
            @click="scanWholeMarket"
          >
            <template #icon><Funnel :size="15" aria-hidden="true" /></template>
          </Button>
        </div>
      </div>

      <p v-if="!canAddToData" id="screener-add-data-reason" class="u-muted screener__search-note">
        «Топ-50 по обороту» использует доступные на дату отбора данные, догружает историю
        и выбирает лучших кандидатов. Для своего списка отметьте акции и нажмите
        «Просканировать выбранные».
      </p>
      <p v-else class="u-muted screener__search-note">
        Выбрано инструментов: {{ pickedInstruments.length }}. Кнопка «Добавить в данные» внизу
        перенесёт их в форму загрузки.
      </p>

      <Message v-if="marketInstruments.isError.value" severity="error" :closable="false">
        <strong>Поиск по справочнику MOEX не выполнен.</strong>
        {{ marketInstruments.error.value?.displayMessage ?? 'Справочник недоступен.' }}
      </Message>

      <SkeletonBlock v-else-if="marketInstruments.isPending.value" :lines="2" />

      <template v-else-if="marketQuery.length > 0 && marketFound.length > 0">
        <div class="screener__search-head">
          <span class="u-muted">
            Найдено по запросу «{{ marketQuery }}»: {{ marketTotal }}
            <template v-if="marketFound.length < marketTotal"> (показано {{ marketFound.length }})</template>
          </span>
          <div class="screener__search-actions">
            <Button label="Выбрать все" severity="secondary" text size="small" @click="pickAllVisible" />
            <Button
              label="Снять выбор"
              severity="secondary"
              text
              size="small"
              :disabled="pickedInstruments.length === 0"
              @click="clearPicked"
            />
          </div>
        </div>

        <DataTable
          :value="marketFound"
          data-key="instrument_id"
          size="small"
          scrollable
          scroll-height="260px"
          class="screener__search-table"
          aria-label="Найденные акции MOEX"
        >
          <Column header="Выбор" style="width: 56px">
            <template #body="{ data }">
              <input
                type="checkbox"
                :checked="pickedInstruments.includes(data.instrument_id)"
                :aria-label="`Выбрать ${data.secid}`"
                @change="togglePick(data)"
              />
            </template>
          </Column>
          <Column field="secid" header="Тикер" sortable style="min-width: 76px">
            <template #body="{ data }">
              <span class="u-mono">{{ data.secid }}</span>
            </template>
          </Column>
          <Column field="short_name" header="Название" sortable style="min-width: 160px">
            <template #body="{ data }">
              <span class="u-truncate">{{ data.short_name }}</span>
            </template>
          </Column>
          <Column header="История" style="min-width: 110px">
            <template #body="{ data }">
              <Tag
                v-if="data.has_bars"
                value="история есть"
                severity="success"
                class="screener__search-tag"
              />
              <Tag v-else value="истории нет" severity="secondary" class="screener__search-tag" />
            </template>
          </Column>
        </DataTable>
      </template>

      <p v-else-if="marketQuery.length > 0" class="u-muted screener__search-note">
        По запросу «{{ marketQuery }}» акции не найдены. Попробуйте другой тикер или название.
      </p>
    </GlassPanel>

    <!-- ---------------------------------------------------------- toolbar -->
    <GlassToolbar sticky>
      <template #default>
        <div class="screener__toolbar">
          <div class="screener__toolbar-status">
            <div class="screener__status-line">
              <StatusIndicator
                :status="isRunning ? 'running' : 'idle'"
                :label="isRunning ? 'Сканирование идёт' : 'Готов к запуску'"
              />
              <span v-if="launchBlockReason" id="screener-launch-reason" class="screener__block-reason">
                {{ launchBlockReason }}
              </span>
            </div>
            <span class="u-muted screener__autoscan">{{ autoScanLabel }}</span>
          </div>

          <div class="screener__toolbar-controls">
            <div class="screener__control">
              <span class="screener__label">Режим</span>
              <SelectButton
                v-model="runMode"
                :options="MODE_OPTIONS"
                option-label="label"
                option-value="value"
                :allow-empty="false"
                :disabled="isRunning"
                aria-label="Режим удержания"
                class="screener__modes"
              />
            </div>

            <div class="screener__control">
              <label class="screener__label" for="screener-preset">Пресет</label>
              <Select
                id="screener-preset"
                v-model="preset"
                :options="PRESETS"
                option-label="label"
                option-value="value"
                :disabled="isRunning"
                class="screener__select"
              />
            </div>

            <div class="screener__control">
              <label class="screener__label" for="screener-interval">Таймфрейм</label>
              <Select
                id="screener-interval"
                v-model="interval"
                :options="TIMEFRAMES"
                option-label="label"
                option-value="value"
                :disabled="isRunning"
                class="screener__select screener__select--sm"
              />
            </div>

            <div v-if="runMode === 'intraday'" class="screener__control">
              <label class="screener__label" for="screener-intraday-horizon">Удержание</label>
              <Select
                id="screener-intraday-horizon"
                v-model="intradayHorizon"
                :options="INTRADAY_HORIZONS"
                option-label="label"
                option-value="value"
                :disabled="isRunning"
                class="screener__select screener__select--sm"
              />
            </div>

            <div v-else class="screener__control">
              <label class="screener__label" for="screener-horizon">Горизонт</label>
              <Select
                id="screener-horizon"
                v-model="horizon"
                :options="HORIZONS"
                option-label="label"
                option-value="value"
                :disabled="isRunning"
                class="screener__select screener__select--sm"
              />
            </div>

            <div class="screener__control">
              <label class="screener__label" for="screener-universe">Вселенная</label>
              <Select
                id="screener-universe"
                v-model="universe"
                :options="UNIVERSES"
                option-label="label"
                option-value="value"
                :disabled="isRunning"
                class="screener__select"
              />
            </div>

            <div class="screener__control">
              <label class="screener__label" for="screener-topn">Кандидатов</label>
              <InputNumber
                id="screener-topn"
                v-model="topN"
                :min="1"
                :max="200"
                :step="5"
                show-buttons
                :disabled="isRunning"
                class="screener__number"
              />
            </div>

            <div class="screener__control screener__control--refresh">
              <span class="screener__label screener__label--spacer" aria-hidden="true">Обновить</span>
              <Button
                :aria-label="'Обновить список прогонов'"
                severity="secondary"
                text
                :loading="runs.isFetching.value"
                @click="runs.refetch()"
              >
                <template #icon><RefreshCw :size="15" aria-hidden="true" /></template>
              </Button>
            </div>
          </div>

          <details class="screener__rules">
            <summary class="screener__rules-summary">
              Правила:
              {{ pickedStrategies.length ? pickedStrategies.length : 'все' }}
              <span class="u-muted">({{ ALL_STRATEGIES.length }})</span>
            </summary>
            <div class="screener__rules-list">
              <label v-for="rule in ALL_STRATEGIES" :key="rule.value" class="screener__rule">
                <input
                  type="checkbox"
                  :checked="pickedStrategies.includes(rule.value)"
                  :disabled="isRunning"
                  @change="toggleStrategy(rule.value)"
                />
                <span>{{ rule.label }}</span>
              </label>
              <Button
                label="Все правила"
                severity="secondary"
                text
                size="small"
                :disabled="isRunning || pickedStrategies.length === 0"
                @click="pickedStrategies = []"
              />
            </div>
          </details>
        </div>
      </template>
    </GlassToolbar>

    <div v-if="startError" class="screener__alert" role="alert">
      <Message severity="error" :closable="false">
        <strong>Не удалось запустить сканирование.</strong> {{ startError.message }}
        <ul v-if="startError.fieldErrors.length" class="screener__field-errors">
          <li v-for="field in startError.fieldErrors" :key="field.field">
            <code>{{ field.field }}</code> — {{ field.message }}
          </li>
        </ul>
      </Message>
    </div>

    <!-- ------------------------------------------------------ run overview -->
    <GlassPanel label="Прогон скрининга">
      <RetryPanel
        v-if="activeRun.isError.value"
        :error="activeRun.error.value"
        compact
        title="Результаты прогона недоступны"
        @retry="activeRun.refetch()"
      />

      <SkeletonBlock v-else-if="activeRun.isPending.value" :lines="4" />

      <EmptyState
        v-else-if="!runSummary"
        title="Прогонов ещё не было"
        description="Нажмите «Топ-50 по обороту»: сервер сам найдёт ликвидные бумаги, подготовит данные и выберет лучших кандидатов."
        action-:label="universe==='echelon3'?'Сканировать третий эшелон':'Топ-50 по обороту'"
        :loading="startRun.isPending.value"
        @action="scanWholeMarket"
      />

      <template v-else>
        <div class="screener__run-head">
          <div class="screener__run-meta">
            <StatusIndicator :status="runSummary.status" />
            <Tag :value="`пресет: ${presetLabel(runSummary.preset)}`" severity="secondary" />
            <Tag :value="`таймфрейм: ${timeframeLabel(runSummary.interval_min ?? interval)}`" severity="secondary" />
            <Tag
              :value="`горизонт: ${horizonLabel(runSummary.horizon_days, runSummary.horizon_min)}`"
              severity="secondary"
            />
            <FreshnessIndicator
              v-if="runSummary.finished_at"
              :at="runSummary.finished_at"
              :warm-sec="0"
              :stale-sec="RUN_EVENT_NEVER_STALE_SEC"
              label="завершён"
            />
          </div>
          <div class="screener__run-figures">
            <span class="u-muted">
              Отобрано: <strong class="u-tabular">{{ candidates.length }}</strong>
            </span>
            <span v-if="(runSummary.excluded ?? []).length > 0" class="u-muted">
              Исключено: <strong class="u-tabular">{{ (runSummary.excluded ?? []).length }}</strong>
            </span>
            <span v-if="runSummary.finished_at && runSummary.created_at" class="u-muted">
              Длительность:
              <strong class="u-tabular">
                {{ formatDuration(durationSeconds(runSummary.created_at, runSummary.finished_at)) }}
              </strong>
            </span>
          </div>
        </div>

        <div v-if="isRunning" class="screener__progress" role="status" aria-live="polite">
          <JobProgress v-if="activeJobData" :job="activeJobData" />
          <p v-else class="u-muted">Задача поставлена в очередь — данные прогресса появятся через секунду.</p>
          <p class="u-muted screener__progress-note">
            Идёт сканирование. Таблица обновится автоматически по завершении — страницу
            можно не закрывать.
          </p>
        </div>

        <Message v-if="runSummary.error" severity="error" :closable="false">
          Прогон завершился с ошибкой: {{ runSummary.error }}
        </Message>
      </template>
    </GlassPanel>

    <!-- ------------------------------------------------------------ table -->
    <GlassPanel
      v-if="horizonTable && Object.keys(horizonTable).length"
      label="Удержание и правило"
    >
      <HorizonMatrix :table="horizonTable" :caption="horizonMatrixCaption" />
    </GlassPanel>

    <GlassPanel v-if="expectancyBars.length > 0" label="Ожидание по кандидатам">
      <BarChart
        :items="expectancyBars"
        :description="'Ожидаемая доходность кандидатов за сделку, %'"
        :height="170"
        signed
      />
    </GlassPanel>

    <GlassPanel label="Кандидаты" flush>
      <RetryPanel
        v-if="runs.isError.value && !runSummary"
        :error="runs.error.value"
        compact
        title="История прогонов недоступна"
        @retry="runs.refetch()"
      />

      <div v-else-if="visibleCandidates.length === 0 && isRunning" class="screener__table-skeleton" role="status" aria-live="polite">
        <SkeletonBlock :lines="6" />
      </div>

      <EmptyState
        v-else-if="visibleCandidates.length === 0"
        title="Кандидатов нет"
        :aria-label="
          runSummary
            ? 'Ни один инструмент не прошёл порог ожидаемой доходности. Это нормальный результат: скринер не обязан находить сделки.'
            : 'Запустите автоотбор, чтобы получить список кандидатов.'
        "
        compact
      />

      <DataTable
        v-else
        :value="visibleCandidates"
        :sort-field="sortField"
        :sort-order="sortOrder"
        :loading="activeRun.isPending.value"
        data-key="instrument_id"
        scrollable
        scroll-height="540px"
        removable-sort
        size="small"
        class="screener__table"
        @sort="onSort"
      >
        <Column header="Выбор" style="width: 56px">
          <template #body="{ data }">
            <input
              type="checkbox"
              :checked="pickedInstruments.includes(data.instrument_id)"
              :aria-label="`Выбрать ${tickerOf(data)}`"
              @change="toggleCandidatePick(data)"
            />
          </template>
        </Column>

        <Column field="secid" header="Тикер" sortable frozen style="min-width: 76px">
          <template #body="{ data }">
            <span class="screener__symbol u-mono">{{ tickerOf(data) }}</span>
          </template>
        </Column>

        <Column field="score" header="Оценка" sortable style="min-width: 74px">
          <template #body="{ data }">
            <span class="u-tabular">{{ formatNumber(data.score, 2) }}</span>
          </template>
        </Column>

        <Column field="net_expectancy" header="Ожидание" sortable style="min-width: 104px">
          <template #body="{ data }">
            <PercentText :value="data.net_expectancy ?? null" size="sm" signed :decimals="3" />
          </template>
        </Column>

        <Column field="trade_count" header="Сделок" sortable style="min-width: 72px">
          <template #body="{ data }">
            <span class="u-tabular">{{ formatInteger(data.trade_count ?? null) }}</span>
          </template>
        </Column>

        <Column field="max_drawdown" header="Просадка" sortable style="min-width: 88px">
          <template #body="{ data }">
            <PercentText :value="data.max_drawdown ?? null" size="sm" />
          </template>
        </Column>

        <Column field="turnover" header="Оборот" sortable style="min-width: 88px">
          <template #body="{ data }">
            <MoneyText :value="data.turnover ?? null" size="sm" compact :tone="false" />
          </template>
        </Column>

        <Column field="share_positive_windows" header="Стабильность" sortable style="min-width: 96px">
          <template #body="{ data }">
            <span v-if="stabilityOf(data) === null" class="u-muted">—</span>
            <span v-else class="u-tabular">{{ formatRatio(stabilityOf(data)) }}</span>
          </template>
        </Column>

        <Column field="freshness" header="Свежесть" style="min-width: 104px">
          <template #body="{ data }">
            <FreshnessIndicator
              :at="data.freshness?.last_available_at ?? data.freshness?.last_ts ?? null"
              :reference="runSummary?.as_of ?? null"
              :warm-sec="screenerFreshness.warmSec"
              :stale-sec="screenerFreshness.staleSec"
              :live="false"
              compact
            />
          </template>
        </Column>

        <Column header="Причина отбора" style="min-width: 150px">
          <template #body="{ data }">
            <span class="screener__reason" :title="reasonOf(data)">{{ reasonOf(data) }}</span>
          </template>
        </Column>

        <Column header="" style="min-width: 40px">
          <template #body="{ data }">
            <Button
              :aria-label="'Открыть детали'"
              severity="secondary"
              text
              size="small"
              @click.stop="openDetails(data)"
            >
              <template #icon><ArrowRight :size="14" aria-hidden="true" /></template>
            </Button>
          </template>
        </Column>
      </DataTable>

      <div class="screener__footer" v-if="visibleCandidates.length > 0">
          <Button
            label="Сохранить набор"
            severity="secondary"
            size="small"
            :loading="buildUniverse.isPending.value"
            :disabled="candidates.length === 0 || !activeRunId"
            @click="saveSelection"
          >
            <template #icon><Bookmark :size="14" aria-hidden="true" /></template>
          </Button>
          <span class="u-muted screener__footer-note">
            Отметьте строки в таблице, затем нажмите «Добавить в данные» внизу страницы —
            инструменты перейдут в форму загрузки истории.
          </span>
      </div>
    </GlassPanel>

    <!-- ---------------------------------------------------------- excluded -->
    <GlassPanel v-if="excludedGroups.length > 0" label="Исключённые инструменты" flush>
      <DataTable :value="excludedGroups" size="small" data-key="reason" class="screener__excluded-table">
        <Column header="Причина" style="min-width: 260px">
          <template #body="{ data }">
            <span>{{ data.reason }}</span>
          </template>
        </Column>
        <Column header="Инструментов" style="min-width: 110px">
          <template #body="{ data }">
            <span class="u-tabular">{{ formatInteger(data.count) }}</span>
          </template>
        </Column>
        <Column header="Примеры" style="min-width: 200px">
          <template #body="{ data }">
            <span class="u-mono screener__excluded-examples">{{ data.examples.join(', ') }}</span>
          </template>
        </Column>
      </DataTable>
    </GlassPanel>

    <p class="screener__disclaimer-note u-muted">
      Результаты не гарантируют будущую доходность. Скринер ранжирует инструменты по
      историческим данным MOEX; приложение не даёт инвестиционных рекомендаций.
    </p>

    <!-- -------------------------------------------------- bottom action bar -->
    <div class="screener__bottom-actions">
      <span class="u-muted screener__bottom-note" role="status">
        <template v-if="canAddToData">
          Выбрано инструментов: <strong class="u-tabular">{{ pickedInstruments.length }}</strong>
        </template>
        <template v-else>
          Отметьте акции в результатах поиска или в таблице кандидатов.
        </template>
      </span>
      <Button
        label="Добавить в данные"
        :disabled="!canAddToData"
        :aria-describedby="!canAddToData ? 'screener-add-data-reason' : undefined"
        @click="addToData"
      >
        <template #icon><Download :size="15" aria-hidden="true" /></template>
      </Button>
    </div>

    <!-- ---------------------------------------------------- details drawer -->
    <Drawer
      v-model:visible="detailsOpen"
      position="right"
      :style="{ width: 'min(560px, 96vw)' }"
      :header="tickerOf(selected) || 'Инструмент'"
    >
      <div v-if="selected" class="details">
        <dl class="details__grid">
          <div class="details__item">
            <dt>Оценка</dt>
            <dd class="u-tabular">{{ formatNumber(selected.score, 2) }}</dd>
          </div>
          <div class="details__item">
            <dt>Горизонт</dt>
            <dd class="u-tabular">{{ horizonLabel(selected.horizon_days, selected.horizon_min) }}</dd>
          </div>
          <div class="details__item">
            <dt>Ожидание за сделку</dt>
            <dd><PercentText :value="selected.net_expectancy ?? null" size="sm" signed :decimals="3" /></dd>
          </div>
          <div class="details__item">
            <dt>Сделок</dt>
            <dd class="u-tabular">{{ formatInteger(selected.trade_count ?? null) }}</dd>
          </div>
          <div class="details__item">
            <dt>Макс. просадка</dt>
            <dd><PercentText :value="selected.max_drawdown ?? null" size="sm" /></dd>
          </div>
          <div class="details__item">
            <dt>Оборот</dt>
            <dd><MoneyText :value="selected.turnover ?? null" size="sm" :tone="false" /></dd>
          </div>
          <div class="details__item">
            <dt>Стабильность</dt>
            <dd class="u-tabular">
              {{ stabilityOf(selected) === null ? '—' : formatRatio(stabilityOf(selected)) }}
            </dd>
          </div>
          <div class="details__item">
            <dt>Ожидание, б.п.</dt>
            <dd class="u-tabular">
              {{ expectancyBps(selected) === null ? '—' : formatBps(expectancyBps(selected) as number) }}
            </dd>
          </div>
          <div class="details__item">
            <dt>Данные на</dt>
            <dd>{{ formatDateTime(selected.freshness?.last_available_at ?? selected.freshness?.last_ts) }}</dd>
          </div>
        </dl>

        <GlassPanel label="Причина отбора" flush>
          <p class="details__reason">{{ reasonOf(selected) }}</p>
        </GlassPanel>

        <GlassPanel label="Свечи" flush>
          <RetryPanel
            v-if="selectedBars.isError.value"
            :error="selectedBars.error.value"
            compact
            title="Свечи недоступны"
            @retry="selectedBars.refetch()"
          />
          <SkeletonBlock v-else-if="selectedBars.isPending.value" :lines="6" />
          <CandleChart
            v-else-if="(selectedBars.data.value?.bars ?? []).length > 0"
            :bars="selectedBars.data.value?.bars ?? []"
            :symbol="tickerOf(selected)"
            :height="260"
            :show-volume="false"
          />
          <p v-else class="details__empty u-muted">
            В наборе нет свечей по этому инструменту.
          </p>
        </GlassPanel>

        <GlassPanel label="Доступность данных" flush>
          <dl class="details__availability">
            <div class="details__item">
              <dt>Свежесть цен</dt>
              <dd>{{ formatDateTime(selected.freshness?.last_ts) }}</dd>
            </div>
            <div class="details__item">
              <dt>Данные доступны с</dt>
              <dd>{{ formatDateTime(selected.freshness?.last_available_at) }}</dd>
            </div>
          </dl>
          <p class="details__hint u-muted">
            Разбивка по walk-forward фолдам рассчитывается в лаборатории: откройте
            инструмент в «Лаборатории», чтобы увидеть полную метрику по фолдам.
          </p>
        </GlassPanel>

        <div class="details__actions">
          <Button label="В лабораторию" size="small" @click="sendToLab">
            <template #icon><CirclePlay :size="14" aria-hidden="true" /></template>
          </Button>
          <Button label="Добавить в наблюдение" severity="secondary" size="small" @click="addToWatchlist">
            <template #icon><Star :size="14" aria-hidden="true" /></template>
          </Button>
          <Button label="Исключить" severity="secondary" text size="small" @click="excludeSelected">
            <template #icon><Ban :size="14" aria-hidden="true" /></template>
          </Button>
          <Button
            label="Терминал"
            severity="secondary"
            text
            size="small"
            @click="context.selectInstrument(selected.instrument_id, tickerOf(selected)); detailsOpen = false; router.push({ name: 'terminal' })"
          >
            <template #icon><ChartCandlestick :size="14" aria-hidden="true" /></template>
          </Button>
        </div>
      </div>
    </Drawer>
  </div>
</template>

<style scoped>
.scan-primary {color:var(--on-primary) !important}
.screener__search-row {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.screener__search-buttons {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.screener__search-field {
  display: flex;
  flex-direction: column;
  gap: 3px;
  flex: 1 1 320px;
  min-width: 0;
}

.screener__search-input {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}

.screener__search-text {
  width: 100%;
  min-width: 0;
}

.screener__search-note {
  font-size: 11px;
  line-height: 1.5;
  margin: 0;
}

.screener__search-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
  font-size: 11px;
}

.screener__search-actions {
  display: flex;
  align-items: center;
  gap: var(--space-1);
}

.screener__search-tag {
  flex-shrink: 0;
  font-size: 10px;
}

.screener__toolbar {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: var(--space-3);
  width: 100%;
  min-width: 0;
}

.screener__toolbar-status {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.screener__status-line {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  min-width: 0;
}

.screener__autoscan {
  font-size: 10px;
}

.screener__toolbar-controls {
  display: flex;
  align-items: flex-end;
  gap: var(--space-3);
  flex-wrap: wrap;
  min-width: 0;
}

.screener__control {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.screener__label {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.screener__label--spacer {
  visibility: hidden;
}

.screener__select {
  width: 212px;
  min-width: 0;
}

.screener__select--sm {
  width: 112px;
  min-width: 0;
}

.screener__number {
  width: 124px;
}

.screener__number :deep(.p-inputnumber-input) {
  width: 68px;
  min-width: 0;
}

.screener__control--refresh :deep(.btn) {
  min-width: var(--control-md);
}

.screener__block-reason {
  font-size: 11px;
  color: var(--warning);
}

.screener__alert {
  margin-bottom: var(--space-2);
}

.screener__field-errors {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
}

.screener__run-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.screener__run-meta,
.screener__run-figures {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  font-size: 11px;
}

.screener__progress {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  font-size: 11px;
  margin-top: var(--space-2);
}

.screener__progress-note {
  font-size: 11px;
  margin: 0;
}

.screener__table-skeleton {
  padding: var(--space-4);
}

.screener__table {
  font-size: var(--font-12);
}

.screener__table :deep(.p-datatable-table) {
  width: 100%;
  min-width: 860px;
}

.screener__table :deep(.p-datatable-header-cell) {
  white-space: nowrap;
}

.screener__table :deep(.p-datatable-tbody > tr) {
  cursor: pointer;
}

.screener__symbol {
  font-weight: 600;
  font-size: var(--font-12);
}

.screener__reason {
  display: block;
  font-size: 11px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.screener__excluded-examples {
  font-size: var(--font-12);
  color: var(--muted);
}

.screener__footer {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  padding: var(--space-3) var(--space-4);
  border-top: 1px solid var(--border);
  background: var(--surface);
}

.screener__footer-note {
  font-size: 10px;
}

.screener__disclaimer-note {
  font-size: 11px;
  line-height: 1.5;
  margin: 0;
}

.screener__bottom-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
  padding: var(--space-3) var(--space-4);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg, 14px);
  background: var(--glass);
  backdrop-filter: blur(24px) saturate(115%);
  -webkit-backdrop-filter: blur(24px) saturate(115%);
  box-shadow: inset 0 1px 0 var(--glass-rim);
}

.screener__bottom-note {
  font-size: 12px;
  flex: 1 1 240px;
  min-width: 0;
  text-align: left;
}

@media (max-width: 640px) {
  .screener__toolbar-controls {
    gap: var(--space-2);
  }

  .screener__control {
    flex: 1 1 140px;
  }

  .screener__select,
  .screener__select--sm,
  .screener__number {
    width: 100%;
  }

  .screener__bottom-actions {
    flex-direction: column;
    align-items: stretch;
    text-align: left;
  }

  .screener__bottom-actions :deep(.btn) {
    width: 100%;
  }
}

.details {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.details__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-2);
  margin: 0;
}

.details__item {
  display: flex;
  flex-direction: column;
  gap: 1px;
  padding: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  font-size: var(--font-12);
}

.details__item dt {
  color: var(--muted);
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.details__item dd {
  margin: 0;
  font-weight: 600;
}

.details__reason {
  padding: var(--space-3);
  font-size: var(--font-12);
  line-height: 1.5;
}

.details__empty {
  padding: var(--space-4);
  font-size: var(--font-12);
  text-align: center;
}

.details__folds {
  font-size: 11px;
}

.details__availability {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-2);
  margin: 0;
  padding: var(--space-3);
}

.details__hint {
  font-size: 11px;
  line-height: 1.45;
  padding: 0 var(--space-3) var(--space-3);
}

.details__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

@media (max-width: 767px) {
  .details__grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
