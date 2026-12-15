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
import InputNumber from 'primevue/inputnumber'
import DataTable from 'primevue/datatable'
import type { DataTableSortEvent } from 'primevue/datatable'
import Column from 'primevue/column'
import Drawer from 'primevue/drawer'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import {
  Funnel,
  RefreshCw,
  CircleAlert,
  ArrowRight,
  Bookmark,
  Ban,
  Star,
  CirclePlay,
  ChartCandlestick,
} from 'lucide-vue-next'
import CandleChart from '@/components/charts/CandleChart.vue'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import GlassToolbar from '@/components/ui/GlassToolbar.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import PercentText from '@/components/ui/PercentText.vue'
import { useBars, useScreenerRun, useScreenerRuns } from '@/api/queries'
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
import type { ScreenerCandidate, ScreenerHorizon, ScreenerPreset } from '@/api/types'

const router = useRouter()
const context = useContextStore()
const tasks = useTasksStore()

/* --------------------------------------------------------------- options */

const PRESETS: Array<{ label: string; value: ScreenerPreset; hint: string }> = [
  { label: 'Сбалансированный', value: 'balanced', hint: 'Умеренный риск, широкий отбор' },
  {
    label: 'Высокая волатильность',
    value: 'volatile',
    hint: 'Более широкие движения, выше риск',
  },
  { label: 'Ликвидные', value: 'liquid', hint: 'Только высоколиквидные бумаги' },
]

const HORIZONS = ([5, 15, 30, 60, 120, 180, 360] as ScreenerHorizon[]).map((value) => ({
  label: `${value} мин`,
  value,
}))

/** Bar timeframe of the screener. Hourly by default, as the ISS source is 1m. */
const TIMEFRAMES: Array<{ label: string; value: number }> = [
  { label: '1 час', value: 60 },
  { label: '30 мин', value: 30 },
  { label: '15 мин', value: 15 },
  { label: '5 мин', value: 5 },
  { label: '4 часа', value: 120 },
]

/** Human-readable preset name for run metadata (API returns the code). */
function presetLabel(value: string | null | undefined): string {
  const found = PRESETS.find((item) => item.value === value)
  return found?.label ?? value ?? '—'
}

const preset = ref<ScreenerPreset>('balanced')
const interval = ref<number>(60)
const horizon = ref<ScreenerHorizon>(60)
const topN = ref<number | null>(20)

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

const isRunning = computed(
  () =>
    activeRun.data.value?.status === 'running' ||
    activeRun.data.value?.status === 'queued' ||
    startRun.isPending.value,
)

const candidates = computed<ScreenerCandidate[]>(() => activeRun.data.value?.results ?? [])
const runSummary = computed(() => activeRun.data.value ?? null)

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

function launchRun(): void {
  startError.value = null
  const requested = topN.value ?? 20
  const candidatesCount = Math.max(1, Math.min(200, Math.round(requested)))
  const positionsCount = Math.max(1, Math.min(50, Math.min(5, candidatesCount)))
  startRun.mutate(
    {
      preset: preset.value,
      interval_min: interval.value,
      horizon_min: horizon.value,
      positions: positionsCount,
      candidates: candidatesCount,
    },
    {
      onSuccess: (result) => {
        activeRunId.value = result.run_id
        excluded.value = new Set()
        tasks.notifyInfo('Сканирование запущено', 'Результаты появятся, когда прогон завершится.')
        void runs.refetch()
      },
      onError: (error) => {
        startError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
      },
    },
  )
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
          Автоматический отбор по исторической результативности после издержек.
        </p>
      </div>
    </div>

    <!-- ---------------------------------------------------------- toolbar -->
    <GlassToolbar sticky>
      <template #default>
        <div class="screener__toolbar">
          <div class="screener__toolbar-status">
            <StatusIndicator
              :status="isRunning ? 'running' : 'idle'"
              :label="isRunning ? 'Сканирование идёт' : 'Готов к запуску'"
            />
            <span class="u-muted screener__autoscan">{{ autoScanLabel }}</span>
          </div>

          <div class="screener__toolbar-controls">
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

            <div class="screener__control">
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

            <Button
              label="Сканировать сейчас"
              :loading="startRun.isPending.value"
              :disabled="!canLaunch"
              :aria-describedby="launchBlockReason ? 'screener-launch-reason' : undefined"
              @click="launchRun"
            >
              <template #icon><Funnel :size="15" aria-hidden="true" /></template>
            </Button>

            <Button
              aria-label="Обновить список прогонов"
              severity="secondary"
              text
              :loading="runs.isFetching.value"
              @click="runs.refetch()"
            >
              <template #icon><RefreshCw :size="15" aria-hidden="true" /></template>
            </Button>
          </div>
        </div>

        <p v-if="launchBlockReason" id="screener-launch-reason" class="screener__block-reason">
          {{ launchBlockReason }}
        </p>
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
        description="Запустите сканирование: система проверит инструменты MOEX на исторических данных с walk-forward валидацией."
        action-label="Сканировать сейчас"
        :loading="startRun.isPending.value"
        @action="launchRun"
      />

      <template v-else>
        <div class="screener__run-head">
          <div class="screener__run-meta">
            <StatusIndicator :status="runSummary.status" />
            <Tag :value="`пресет: ${presetLabel(runSummary.preset)}`" severity="secondary" />
            <Tag :value="`таймфрейм: ${runSummary.interval_min ?? interval} мин`" severity="secondary" />
            <Tag :value="`горизонт: ${runSummary.horizon_min ?? '—'} мин`" severity="secondary" />
            <FreshnessIndicator :at="runSummary.finished_at" label="завершён" />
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
          <SkeletonBlock :lines="1" />
          <p class="u-muted">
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
    <GlassPanel label="Кандидаты" flush>
      <RetryPanel
        v-if="runs.isError.value && !runSummary"
        :error="runs.error.value"
        compact
        title="История прогонов недоступна"
        @retry="runs.refetch()"
      />

      <EmptyState
        v-else-if="visibleCandidates.length === 0 && !isRunning"
        title="Кандидатов нет"
        :description="
          runSummary
            ? 'Ни один инструмент не прошёл порог ожидаемой доходности. Это нормальный результат: скринер не обязан находить сделки.'
            : 'Запустите сканирование, чтобы получить список инструментов.'
        "
        compact
      />

      <DataTable
        v-else
        :value="visibleCandidates"
        :sort-field="sortField"
        :sort-order="sortOrder"
        :loading="isRunning || activeRun.isPending.value"
        data-key="instrument_id"
        scrollable
        scroll-height="540px"
        removable-sort
        size="small"
        selection-mode="single"
        :selection="selected"
        class="screener__table"
        @sort="onSort"
        @row-click="(event) => openDetails(event.data)"
        @update:selection="(value) => (selected = value)"
      >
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
              aria-label="Открыть детали"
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

      <template #footer>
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
            Набор сохраняется на сервере и передаётся в лабораторию как стартовая вселенная для
            обучения.
          </span>
        </div>
      </template>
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

    <Message severity="warn" :closable="false" class="screener__disclaimer">
      <div class="screener__disclaimer-body">
        <CircleAlert :size="15" aria-hidden="true" />
        <div>
          <strong>Результаты не гарантируют будущую доходность.</strong>
          Скринер ранжирует инструменты по историческим данным MOEX. Прошлые результаты не
          являются обещанием прибыли, а приложение не даёт инвестиционных рекомендаций.
        </div>
      </div>
    </Message>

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
.screener__toolbar {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.screener__toolbar-status {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.screener__autoscan {
  font-size: 10px;
}

.screener__toolbar-controls {
  display: flex;
  align-items: flex-end;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.screener__control {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.screener__label {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.screener__select {
  min-width: 168px;
}

.screener__select--sm {
  min-width: 104px;
}

.screener__number {
  width: 108px;
}

.screener__block-reason {
  font-size: 10px;
  color: var(--warning);
  margin-top: var(--space-1);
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
  padding: var(--space-2) var(--space-3);
}

.screener__footer-note {
  font-size: 10px;
}

.screener__disclaimer {
  font-size: var(--font-12);
}

.screener__disclaimer-body {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  line-height: 1.5;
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
