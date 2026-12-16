<script setup lang="ts">
/**
 * Data.
 *
 * Everything on this screen is about getting real MOEX history onto the disk and
 * keeping the derived cache healthy.
 *
 * Honesty rules for this screen:
 * - every number comes from the API: no local "success" is ever claimed before
 *   the server confirms it;
 * - the MOEX download calls `POST /api/providers/moex-iss/datasets` through
 *   `useMoexDownload` (the composable owns the `Idempotency-Key` header) and only
 *   reports what the 202 response actually contains;
 * - coverage, quality and the instrument list are measured by separate server
 *   endpoints; a manifest that is still `preparing` shows its real zeroes plus the
 *   measured data once the job finishes;
 * - cache garbage collection always previews first; the server never deletes
 *   protected artifacts (pinned or leased), and the UI only offers removable
 *   entries and never fakes a successful removal. The product is a local
 *   single-user service without authentication, so GC is a normal action gated
 *   by an explicit preview and confirmation — no token prompt.
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import Button from 'primevue/button'
import Select from 'primevue/select'
import MultiSelect from 'primevue/multiselect'
import InputText from 'primevue/inputtext'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import Dialog from 'primevue/dialog'
import Message from 'primevue/message'
import Tabs from 'primevue/tabs'
import TabList from 'primevue/tablist'
import Tab from 'primevue/tab'
import TabPanels from 'primevue/tabpanels'
import TabPanel from 'primevue/tabpanel'
import {
  Database,
  RefreshCw,
  Download,
  Trash2,
  ShieldCheck,
  ShieldAlert,
  CircleAlert,
  Search,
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
import {
  useCacheArtifacts,
  useCacheStats,
  useDatasetCoverage,
  useDatasetQuality,
  useDatasets,
  useInstruments,
  useMarketStatus,
  useMarketInstruments,
} from '@/api/queries'
import {
  useCacheGc,
  useCacheGcPreview,
  useMarketDiscovery,
  useMarketSync,
  useMoexDownload,
  useVerifyCache,
} from '@/api/mutations'
import type { MarketSyncRequest, MoexDownloadResponse } from '@/api/mutations'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import { ApiError } from '@/api/client'
import {
  formatBytes,
  formatDate,
  formatDateTime,
  formatDuration,
  formatInteger,
  formatNumber,
  formatPercent,
} from '@/lib/format'
import type {
  CacheGcPreview,
  CacheGcResult,
  CacheVerifyResult,
  DatasetManifest,
} from '@/api/types'

const context = useContextStore()
const tasks = useTasksStore()

/* ------------------------------------------------------------- queries */

const datasets = useDatasets()
const market = useMarketStatus({ refetchInterval: 60_000 })
const cache = useCacheStats()
/** Empty string means "all levels" so the Select never binds to a null value. */
const cacheKind = ref('')
const cacheKindParam = computed<string | null>(() => cacheKind.value || null)
const artifacts = useCacheArtifacts({ kind: cacheKindParam, limit: 100 })

const manifestId = computed(() => context.manifestId)
const coverage = useDatasetCoverage(manifestId)
const quality = useDatasetQuality(manifestId)
const instruments = useInstruments(manifestId)
/** Full MOEX catalogue for the download form (514 instruments, not 3). */
const catalogQuery = useMarketInstruments(ref(''))

/* ----------------------------------------------------------- mutations */

const moexDownload = useMoexDownload()
const marketSync = useMarketSync()
const marketDiscovery = useMarketDiscovery()
const verifyCache = useVerifyCache()
const gcPreview = useCacheGcPreview()
const gc = useCacheGc()

const activeTab = ref('datasets')

/** Normalise anything thrown by a mutation into the typed error the UI renders. */
function normalizeApiError(error: unknown): ApiError {
  if (error instanceof ApiError) return error
  if (error instanceof Error) return new ApiError({ message: error.message || 'Неизвестная ошибка' })
  return new ApiError({ message: 'Неизвестная ошибка' })
}

/* ---------------------------------------------------- market & auto sync */

const marketStatus = computed(() => market.data.value ?? null)
const marketReasons = computed(() => marketStatus.value?.reasons ?? [])
const marketWarnings = computed(() => marketStatus.value?.warnings ?? [])
const catalogCount = computed(() => marketStatus.value?.catalog.instruments ?? 0)
const catalogEmpty = computed(() => catalogCount.value === 0)
const canSync = computed(() => catalogCount.value > 0)

const marketStatusKey = computed(() => (marketStatus.value?.status === 'ok' ? 'ready' : 'degraded'))
const marketStatusLabel = computed(() =>
  marketStatus.value?.status === 'ok' ? 'Рынок в норме' : 'Требует внимания',
)
const autoRefreshLabel = computed(() =>
  marketStatus.value?.auto_refresh_enabled ? 'включено' : 'выключено',
)

/** Reasons and server warnings stay available as a tooltip, not as banner noise. */
const marketDiagnostics = computed(() =>
  [...marketReasons.value, ...marketWarnings.value].join('; ') || undefined,
)

/** The server's own plan for the next incremental sync (or null when none). */
interface PendingSyncView {
  intervalMin: number
  startDay: string
  endDay: string
  instrumentIds: string[]
  reason: string
}

const pendingSync = computed<PendingSyncView | null>(() => {
  const raw = marketStatus.value?.pending_sync
  if (!raw || typeof raw !== 'object') return null
  const value = raw as Record<string, unknown>
  const intervalMin = typeof value.interval_min === 'number' ? value.interval_min : 5
  const startDay = typeof value.start_day === 'string' ? value.start_day : ''
  const endDay = typeof value.end_day === 'string' ? value.end_day : ''
  const instrumentIds = Array.isArray(value.instrument_ids)
    ? value.instrument_ids.filter((item): item is string => typeof item === 'string')
    : []
  const reason = typeof value.reason === 'string' ? value.reason : ''
  return { intervalMin, startDay, endDay, instrumentIds, reason }
})

/** Sync payload: the server's pending plan when it exists, otherwise a short default. */
const syncPayload = computed<MarketSyncRequest>(() => {
  const pending = pendingSync.value
  if (!pending) return { interval_min: 5, days: 5 }
  return {
    interval_min: pending.intervalMin,
    ...(pending.startDay ? { start_day: pending.startDay } : {}),
    ...(pending.endDay ? { end_day: pending.endDay } : {}),
    ...(pending.instrumentIds.length > 0 ? { instrument_ids: pending.instrumentIds } : {}),
  }
})

const syncError = ref<ApiError | null>(null)
const discoveryError = ref<ApiError | null>(null)

function runDiscovery(): void {
  if (marketDiscovery.isPending.value) return
  discoveryError.value = null
  marketDiscovery.mutate(
    { force: false },
    {
      onSuccess: (job) => {
        tasks.track(job.job_id, job)
        tasks.notifyInfo(
          'Обновление справочника запущено',
          'Прогресс — в панели задач.',
        )
      },
      onError: (error) => {
        discoveryError.value = normalizeApiError(error)
      },
    },
  )
}

function runSync(): void {
  if (!canSync.value || marketSync.isPending.value) return
  syncError.value = null
  marketSync.mutate(syncPayload.value, {
    onSuccess: (job) => {
      tasks.track(job.job_id, job)
      tasks.notifyInfo(
        'Догрузка истории запущена',
        'Прогресс — в панели задач.',
      )
    },
    onError: (error) => {
      syncError.value = normalizeApiError(error)
    },
  })
}

/* ------------------------------------------------------------- datasets */

const datasetRows = computed(() => datasets.data.value ?? [])

const datasetOptions = computed(() =>
  datasetRows.value.map((dataset) => ({
    label: dataset.name || `${formatDateTime(dataset.updated_at)} · ${dataset.interval_min} мин`,
    value: dataset.manifest_id,
    hint: `${dataset.interval_min} мин · ${formatInteger(dataset.bar_count)} бар. · ${formatDateTime(dataset.updated_at)}`,
  })),
)

const selectedDataset = computed<DatasetManifest | null>(
  () => datasetRows.value.find((dataset) => dataset.manifest_id === manifestId.value) ?? null,
)

function selectDataset(value: string | null): void {
  if (!value) return
  context.setManifestId(value)
  tasks.notifyInfo('Набор выбран', 'Он используется в терминале, скринере и лаборатории.')
}

interface AvailabilityView {
  status: string
  label: string
  tone: 'positive' | 'warning' | 'neutral'
}

function availabilityView(value: string): AvailabilityView {
  switch (value) {
    case 'verified':
      return { status: 'ready', label: 'Проверен', tone: 'positive' }
    case 'unverified':
      return { status: 'unverified', label: 'Не проверен', tone: 'warning' }
    case 'preparing':
      return { status: 'pending', label: 'Подготовка', tone: 'neutral' }
    case 'unavailable':
      return { status: 'unavailable', label: 'Недоступен', tone: 'warning' }
    default:
      return { status: 'unknown', label: value || 'Неизвестно', tone: 'neutral' }
  }
}

const selectedAvailability = computed<AvailabilityView>(() =>
  availabilityView(selectedDataset.value?.availability ?? ''),
)

/** Manifest `quality` blob is free-form; only read the keys the backend writes. */
const manifestQuality = computed<Record<string, unknown>>(
  () => selectedDataset.value?.quality ?? {},
)

const manifestQualityStatus = computed(() => {
  const value = manifestQuality.value.status
  return typeof value === 'string' ? value : ''
})

const MANIFEST_STATUS_LABELS: Record<string, string> = {
  preparing: 'Подготовка — данные ещё загружаются',
  complete: 'Загрузка завершена',
  partial: 'Загрузка завершена частично',
  failed: 'Загрузка не удалась',
  up_to_date: 'Данные уже актуальны',
  empty: 'Нет инструментов для загрузки',
}

const manifestStatusLabel = computed(
  () => MANIFEST_STATUS_LABELS[manifestQualityStatus.value] ?? manifestQualityStatus.value,
)

const manifestGapDays = computed(() => {
  const value = manifestQuality.value.gap_days
  return typeof value === 'number' ? value : null
})

const manifestBarsWritten = computed(() => {
  const value = manifestQuality.value.bars_written
  return typeof value === 'number' ? value : null
})

/* -------------------------------------------------- coverage and quality */

const coverageData = computed(() => coverage.data.value ?? null)

const qualityData = computed(() => quality.data.value ?? null)

const QUALITY_CHECK_LABELS: Record<string, string> = {
  bars_present: 'Бары присутствуют',
  available_at_present: 'Причинная отметка available_at',
  close_positive: 'Цены закрытия положительны',
  timestamps_unique: 'Уникальность (инструмент, время)',
}

interface QualityCheckRow {
  key: string
  label: string
  passed: boolean
  detail: string
}

const qualityChecks = computed<QualityCheckRow[]>(() =>
  (qualityData.value?.checks ?? []).map((raw, index) => {
    const name = typeof raw.name === 'string' ? raw.name : ''
    return {
      key: `${index}-${name || 'check'}`,
      label: QUALITY_CHECK_LABELS[name] ?? (name || 'Проверка'),
      passed: raw.passed === true,
      detail: typeof raw.detail === 'string' ? raw.detail : '',
    }
  }),
)

const instrumentsData = computed(() => instruments.data.value ?? null)

/** Quality checks as a pass/fail donut — instantly readable at a glance. */
const qualityPassedCount = computed(
  () => qualityChecks.value.filter((check) => check.passed).length,
)
const qualitySegments = computed(() => {
  const passed = qualityPassedCount.value
  const failed = qualityChecks.value.length - passed
  return [
    { label: 'Пройдено', value: passed },
    { label: 'Замечания', value: failed },
  ].filter((segment) => segment.value > 0)
})

/* ----------------------------------------------------------- MOEX download */

const downloadForm = ref({
  intervalMin: 15,
  startAt: '',
  endAt: '',
  name: '',
  instrumentIds: [] as string[],
})

/** Only intervals on the product grid are accepted by the provider (see backend). */
const INTERVALS = [1, 5, 10, 15, 30, 60, 120, 180, 360].map((value) => ({
  label: value >= 60 ? `${value} мин (${value / 60} ч)` : `${value} мин`,
  value,
}))

/** Provider rejects a window wider than 366 days (`(end_day - start_day).days > 366`). */
const MAX_WINDOW_DAYS = 366

function isoDay(date: Date): string {
  const year = date.getFullYear()
  const month = String(date.getMonth() + 1).padStart(2, '0')
  const day = String(date.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

/** Default the period to the last 30 days when the user opens the form. */
function prefillPeriod(): void {
  if (downloadForm.value.startAt && downloadForm.value.endAt) return
  const end = new Date()
  const start = new Date(end.getTime() - 29 * 86_400_000)
  downloadForm.value.startAt = isoDay(start)
  downloadForm.value.endAt = isoDay(end)
}

prefillPeriod()

const downloadBlockReason = computed(() => {
  const form = downloadForm.value
  if (!form.startAt) return 'Укажите начало периода'
  if (!form.endAt) return 'Укажите конец периода'
  if (form.startAt > form.endAt) return 'Начало периода должно быть раньше окончания'
  const spanDays =
    (Date.parse(`${form.endAt}T00:00:00Z`) - Date.parse(`${form.startAt}T00:00:00Z`)) / 86_400_000
  if (!Number.isFinite(spanDays)) return 'Проверьте даты периода'
  if (spanDays > MAX_WINDOW_DAYS) {
    return `Разница дат — не более ${MAX_WINDOW_DAYS} дней: разделите загрузку на несколько задач`
  }
  return ''
})

const canDownload = computed(
  () => downloadBlockReason.value === '' && !moexDownload.isPending.value,
)

/** Labels carried over from the screener for instruments the catalogue may not know yet. */
const instrumentLabels = ref<Record<string, string>>({})

/** Optional restriction to any instrument of the discovered MOEX catalogue. */
const instrumentOptions = computed(() => {
  const options = (catalogQuery.data.value?.items ?? []).map((instrument) => ({
    label: instrument.short_name
      ? `${instrument.secid} · ${instrument.short_name}`
      : instrument.secid || instrument.instrument_id,
    value: instrument.instrument_id,
  }))
  const known = new Set(options.map((option) => option.value))
  for (const [id, label] of Object.entries(instrumentLabels.value)) {
    if (!known.has(id)) options.push({ label, value: id })
  }
  return options
})

const downloadError = ref<ApiError | null>(null)
const downloadResult = ref<MoexDownloadResponse | null>(null)

function submitDownload(): void {
  if (downloadBlockReason.value || moexDownload.isPending.value) return
  downloadError.value = null
  downloadResult.value = null
  const form = downloadForm.value
  const name = form.name.trim()
  moexDownload.mutate(
    {
      interval_min: form.intervalMin,
      start_at: `${form.startAt}T00:00:00Z`,
      end_at: `${form.endAt}T23:59:59Z`,
      ...(form.instrumentIds.length > 0 ? { instrument_ids: [...form.instrumentIds] } : {}),
      ...(name ? { name } : {}),
    },
    {
      onSuccess: (result) => {
        downloadResult.value = result
        tasks.track(result.job_id)
        tasks.notifyInfo(
          'Загрузка MOEX запущена',
          'Набор данных создаётся, прогресс — в панели задач.',
        )
        // The manifest row already exists as `preparing`; make it the active set.
        context.setManifestId(result.manifest_id)
        void datasets.refetch()
      },
      onError: (error) => {
        downloadError.value = normalizeApiError(error)
      },
    },
  )
}

/* ------------------------------------------------------------------ cache */

const cacheStats = computed(() => cache.data.value ?? null)
const artifactRows = computed(() => artifacts.data.value?.items ?? [])
const artifactTotal = computed(() => artifacts.data.value?.total ?? artifactRows.value.length)

const CACHE_LEVEL_LABELS: Record<string, string> = {
  raw: 'исходные данные',
  bars: 'свечи',
  feature: 'признаки',
  split: 'разбиения',
  scaler: 'масштабирование',
  tensor: 'тензоры',
}

function cacheLevelLabel(level: string): string {
  return CACHE_LEVEL_LABELS[level] ?? level
}

const cacheLevels = computed(() => {
  const levels = new Set<string>()
  for (const level of cache.data.value?.levels ?? []) levels.add(level)
  for (const level of artifacts.data.value?.levels ?? []) levels.add(level)
  return [...levels]
})

const cacheKindOptions = computed(() => [
  { label: 'Все уровни', value: '' },
  ...cacheLevels.value.map((level) => ({ label: cacheLevelLabel(level), value: level })),
])

const byLevel = computed<Array<[string, number]>>(() =>
  Object.entries(cache.data.value?.by_level ?? {}).sort((a, b) => b[1] - a[1]),
)

/** Cache size by level in MiB; levels without bytes are omitted. */
const cacheLevelBars = computed(() =>
  byLevel.value
    .filter(([, bytes]) => bytes > 0)
    .map(([level, bytes]) => ({
      label: cacheLevelLabel(level),
      value: Math.round((bytes / (1024 * 1024)) * 100) / 100,
      suffix: ' МБ',
      tone: 'primary' as const,
    })),
)

/* ---- cache verification ---- */

const verifyResult = ref<CacheVerifyResult | null>(null)
const verifyError = ref<ApiError | null>(null)

interface IssueRow {
  artifactId: string
  kind: string
}

function issueRows(items: Array<Record<string, unknown>>): IssueRow[] {
  return items.map((item) => ({
    artifactId: typeof item.artifact_id === 'string' ? item.artifact_id : '—',
    kind: typeof item.kind === 'string' ? item.kind : '',
  }))
}

const verifyCorrupt = computed<IssueRow[]>(() => issueRows(verifyResult.value?.corrupt ?? []))
const verifyMissing = computed<IssueRow[]>(() => issueRows(verifyResult.value?.missing ?? []))

function runVerifyCache(): void {
  if (verifyCache.isPending.value) return
  verifyError.value = null
  verifyResult.value = null
  verifyCache.mutate(undefined, {
    onSuccess: (result) => {
      verifyResult.value = result
      void artifacts.refetch()
      if (result.ok) {
        tasks.notifySuccess('Кэш цел', `Проверено файлов: ${result.checked}`)
      } else {
        tasks.notifyWarn(
          'Обнаружены проблемы кэша',
          `повреждено: ${result.corrupt.length}, отсутствует: ${result.missing.length}`,
        )
      }
    },
    onError: (error) => {
      verifyError.value = normalizeApiError(error)
    },
  })
}

/* ---- cache garbage collection ---- */

const previewResult = ref<CacheGcPreview | null>(null)
const previewError = ref<ApiError | null>(null)
const gcResult = ref<CacheGcResult | null>(null)
const gcError = ref<ApiError | null>(null)
const gcDialogOpen = ref(false)
const selectedIds = ref<string[]>([])

const removableEntries = computed(() => previewResult.value?.removable ?? [])
const protectedEntries = computed(() => previewResult.value?.protected ?? [])

/** Selected ids re-filtered against the current preview so stale ids never leak. */
const selectedArtifactIds = computed(() => {
  const selected = new Set(selectedIds.value)
  return removableEntries.value
    .filter((item) => selected.has(item.artifact_id))
    .map((item) => item.artifact_id)
})

const gcReclaimable = computed(() => {
  if (selectedArtifactIds.value.length > 0) {
    const selected = new Set(selectedArtifactIds.value)
    return removableEntries.value
      .filter((item) => selected.has(item.artifact_id))
      .reduce((sum, item) => sum + item.size_bytes, 0)
  }
  return previewResult.value?.reclaimable_bytes ?? 0
})

const GC_REASON_LABELS: Record<string, string> = {
  pinned: 'закреплён',
  leased: 'арендован активной задачей',
  recent: 'недавний',
}

function gcReasons(reasons: string[]): string {
  return reasons.length > 0
    ? reasons.map((reason) => GC_REASON_LABELS[reason] ?? reason).join(', ')
    : 'защищён'
}

const gcBlockReason = computed(() => {
  if (!previewResult.value) {
    return 'Сначала выполните предпросмотр: без него очистка недоступна.'
  }
  if (removableEntries.value.length === 0) {
    return 'Удаляемых файлов нет — все файлы защищены.'
  }
  return ''
})

const canGc = computed(() => gcBlockReason.value === '' && !gc.isPending.value)

const gcResultSeverity = computed<'success' | 'warn'>(() =>
  gcResult.value && gcResult.value.removed > 0 ? 'success' : 'warn',
)

const gcResultMessage = computed(() => {
  const result = gcResult.value
  if (!result) return ''
  if (result.removed === 0) {
    return `Ничего не удалено: запрошенные файлы защищены или уже отсутствуют. Защищено сервером: ${result.protected}.`
  }
  const requested = result.requested > 0 ? ` из ${result.requested} запрошенных` : ''
  return `Удалено файлов: ${result.removed}${requested}. Защищённые файлы не тронуты (${result.protected}).`
})

function isSelected(artifactId: string): boolean {
  return selectedIds.value.includes(artifactId)
}

function toggleSelected(artifactId: string, checked: boolean): void {
  const next = new Set(selectedIds.value)
  if (checked) next.add(artifactId)
  else next.delete(artifactId)
  selectedIds.value = [...next]
}

function onToggleTarget(artifactId: string, event: Event): void {
  const target = event.target as HTMLInputElement | null
  toggleSelected(artifactId, Boolean(target?.checked))
}

function selectAllRemovable(): void {
  selectedIds.value = removableEntries.value.map((item) => item.artifact_id)
}

function clearSelection(): void {
  selectedIds.value = []
}

function loadPreview(): void {
  previewError.value = null
  gcError.value = null
  previewResult.value = null
  selectedIds.value = []
  gcPreview.mutate(undefined, {
    onSuccess: (result) => {
      previewResult.value = result
      const removableIds = new Set(result.removable.map((item) => item.artifact_id))
      selectedIds.value = selectedIds.value.filter((id) => removableIds.has(id))
    },
    onError: (error) => {
      previewError.value = normalizeApiError(error)
    },
  })
}

function onPreviewClick(): void {
  gcResult.value = null
  loadPreview()
}

function askGc(): void {
  if (!canGc.value) return
  gcDialogOpen.value = true
}

function confirmGc(): void {
  if (!canGc.value || gc.isPending.value) return
  gcError.value = null
  const ids = selectedArtifactIds.value
  gc.mutate(
    { ...(ids.length > 0 ? { artifactIds: ids } : {}) },
    {
      onSuccess: (result) => {
        gcResult.value = result
        gcDialogOpen.value = false
        if (result.removed > 0) {
          tasks.notifySuccess('Кэш очищен', `Удалено файлов: ${result.removed}`)
        } else {
          tasks.notifyWarn(
            'Ничего не удалено',
            'Запрошенные файлы защищены или уже отсутствуют.',
          )
        }
        selectedIds.value = []
        void cache.refetch()
        void artifacts.refetch()
        // Refresh the preview so the screen reflects what is actually left.
        loadPreview()
      },
      onError: (error) => {
        gcDialogOpen.value = false
        gcError.value = normalizeApiError(error)
      },
    },
  )
}

/* ------------------------------------------------------------- lifecycle */

/** Instruments handed over by the screener land in the download form. */
function applyPendingDataInstruments(): void {
  const pending = context.consumePendingDataInstruments()
  if (pending.ids.length === 0) return
  activeTab.value = 'download'
  downloadForm.value.instrumentIds = pending.ids
  const labels = pending.labels
  for (const [id, label] of Object.entries(labels)) {
    if (!instrumentLabels.value[id]) instrumentLabels.value[id] = label
  }
}

applyPendingDataInstruments()

/* Drop any selection on unmount. */
onBeforeUnmount(() => {
  selectedIds.value = []
})

/* Instrument options belong to the selected dataset — clear the restriction on switch. */
watch(manifestId, () => {
  downloadForm.value.instrumentIds = []
})

function refresh(): void {
  void datasets.refetch()
  void cache.refetch()
  void artifacts.refetch()
  void market.refetch()
  if (manifestId.value) {
    void coverage.refetch()
    void quality.refetch()
    void instruments.refetch()
  }
}
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Система</p>
        <h1>Данные</h1>
        <p class="page-head__lead">
          Загрузка истории MOEX, покрытие по инструментам и состояние локального кэша.
          Данные хранятся на этой машине.
        </p>
      </div>
      <div class="page-head__actions">
      <Button
        :aria-label="'Обновить состояние данных'"
        severity="secondary"
        size="small"
        :loading="
          datasets.isFetching.value ||
          cache.isFetching.value ||
          market.isFetching.value ||
          artifacts.isFetching.value
        "
        @click="refresh"
      >
        <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
      </Button>
      </div>
    </div>

    <!-- --------------------------------------------- market & auto sync -->
    <GlassPanel label="Рынок и автосинхронизация">
      <RetryPanel
        v-if="market.isError.value"
        :error="market.error.value"
        compact
        title="Статус рынка недоступен"
        @retry="market.refetch()"
      />

      <SkeletonBlock v-else-if="market.isPending.value" :lines="4" />

      <div v-else-if="marketStatus" class="sync">
        <div class="sync__head">
          <StatusIndicator
            :status="marketStatusKey"
            :label="marketStatusLabel"
            :title="marketDiagnostics"
          />
          <FreshnessIndicator
            label="Последний закрытый бар"
            :at="marketStatus.last_closed_bar_at ?? null"
            :warm-sec="900"
            :stale-sec="3600"
          />
          <span class="sync__meta u-muted" :title="marketDiagnostics">
            Источник: <span class="u-mono">{{ marketStatus.source }}</span> · задержка
            {{ formatDuration(marketStatus.source_delay_seconds) }} · автообновление
            {{ autoRefreshLabel }}
          </span>
          <span class="sync__actions">
            <Button
              label="Обновить справочник"
              severity="secondary"
              size="small"
              :loading="marketDiscovery.isPending.value"
              @click="runDiscovery"
            >
              <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
            </Button>
            <Button
              label="Догрузить историю"
              severity="secondary"
              size="small"
              :loading="marketSync.isPending.value"
              :disabled="!canSync"
              @click="runSync"
            >
              <template #icon><Download :size="14" aria-hidden="true" /></template>
            </Button>
          </span>
        </div>

        <dl class="sync__stats">
          <div class="sync__stat">
            <dt>Инструментов</dt>
            <dd class="u-tabular">{{ formatInteger(catalogCount) }}</dd>
          </div>
          <div class="sync__stat">
            <dt>Баров в покрытии</dt>
            <dd class="u-tabular">{{ formatInteger(marketStatus.coverage.bars) }}</dd>
          </div>
          <div class="sync__stat">
            <dt>Период покрытия</dt>
            <dd class="u-tabular">
              {{ formatDate(marketStatus.coverage.first_day) }} —
              {{ formatDate(marketStatus.coverage.last_day) }}
            </dd>
          </div>
          <div class="sync__stat">
            <dt>Файлы данных</dt>
            <dd class="u-tabular">
              {{ formatInteger(marketStatus.coverage.partitions) }}
              <span class="u-muted sync__sub">
                · частей: {{ formatInteger(marketStatus.coverage.parquet_partitions) }}
              </span>
            </dd>
          </div>
          <div class="sync__stat">
            <dt>Справочник обновлён</dt>
            <dd>
              <FreshnessIndicator
                :at="marketStatus.catalog.updated_at ?? null"
                :warm-sec="1800"
                :stale-sec="marketStatus.catalog.max_age_seconds"
                compact
              />
            </dd>
          </div>
          <div class="sync__stat">
            <dt>Допустимый возраст справочника</dt>
            <dd class="u-tabular">{{ formatDuration(marketStatus.catalog.max_age_seconds) }}</dd>
          </div>
          <div class="sync__stat">
            <dt>Покрытие проверено</dt>
            <dd class="u-tabular">{{ formatDateTime(marketStatus.coverage.checked_at) }}</dd>
          </div>
          <div class="sync__stat">
            <dt>Догрузка</dt>
            <dd>
              <span v-if="catalogEmpty" class="sync__block-reason">
                Справочник пуст — сначала обновите справочник рынка.
              </span>
              <span v-else class="sync__plan" :title="pendingSync?.reason || undefined">
                <template v-if="pendingSync">
                  <span class="u-tabular">
                    {{ formatDate(pendingSync.startDay) }} — {{ formatDate(pendingSync.endDay) }}
                  </span>
                  <span class="u-muted">
                    · {{ pendingSync.intervalMin }} мин · инструментов:
                    {{ formatInteger(pendingSync.instrumentIds.length) }}
                  </span>
                </template>
                <span v-else class="u-muted">
                  по плану сервера · {{ syncPayload.interval_min }} мин · последние 5 дней
                </span>
              </span>
            </dd>
          </div>
        </dl>

        <Message v-if="syncError" severity="error" :closable="false" class="sync__msg">
          <strong>Догрузка не запущена.</strong> {{ syncError.displayMessage }}
          <ul v-if="syncError.fieldErrors.length" class="dl__field-errors">
            <li v-for="(field, index) in syncError.fieldErrors" :key="`sync-fe-${index}`">
              <code>{{ field.field || '—' }}</code> — {{ field.message }}
            </li>
          </ul>
        </Message>

        <Message v-if="discoveryError" severity="error" :closable="false" class="sync__msg">
          <strong>Обновление справочника не запущено.</strong> {{ discoveryError.displayMessage }}
        </Message>

        <p class="sync__hint u-muted">
          Расписание на сервере: справочник — каждые 30 минут, догрузка свечей — каждые 5 минут
          после закрытия бара. Прогресс — в панели задач.
        </p>
      </div>
    </GlassPanel>

    <Tabs v-model:value="activeTab">
      <TabList>
        <Tab value="datasets">Наборы и покрытие</Tab>
        <Tab value="download">Загрузка MOEX</Tab>
        <Tab value="cache">Кэш</Tab>
      </TabList>

      <TabPanels>
        <!-- ------------------------------------------------- datasets -->
        <TabPanel value="datasets">
          <RetryPanel
            v-if="datasets.isError.value"
            :error="datasets.error.value"
            title="Наборы данных недоступны"
            @retry="datasets.refetch()"
          />

          <SkeletonBlock v-else-if="datasets.isPending.value" :lines="4" />

          <EmptyState
            v-else-if="datasetRows.length === 0"
            title="Наборов данных нет"
            description="Загрузка с MOEX ISS создаст первый набор: свечи, справочник инструментов и сведения о наборе."
            action-label="Открыть загрузку"
            compact
            @action="activeTab = 'download'"
          />

          <template v-else>
            <GlassPanel label="Выбор набора">
              <div class="ds__select-row">
                <div class="ds__select-field">
                  <label class="ds__label" for="data-dataset">Активный набор данных</label>
                  <Select
                    id="data-dataset"
                    :model-value="manifestId"
                    :options="datasetOptions"
                    option-label="label"
                    option-value="value"
                    placeholder="Выберите набор"
                    class="ds__select"
                    @update:model-value="selectDataset"
                  >
                    <template #option="slotProps">
                      <div class="ds__option">
                        <span>{{ slotProps.option.label }}</span>
                        <span class="ds__option-hint">{{ slotProps.option.hint }}</span>
                      </div>
                    </template>
                  </Select>
                </div>
                <Button
                  label="Загрузить ещё"
                  severity="secondary"
                  size="small"
                  @click="activeTab = 'download'"
                >
                  <template #icon><Download :size="14" aria-hidden="true" /></template>
                </Button>
              </div>

              <p v-if="!manifestId" class="ds__hint u-muted">
                Выберите набор — он станет источником данных для терминала, скринера и
                лаборатории.
              </p>

              <Message
                v-if="manifestId && !selectedDataset && !datasets.isFetching.value"
                severity="warn"
                :closable="false"
                class="ds__hint-message"
              >
                <div class="ds__warning">
                  <CircleAlert :size="14" aria-hidden="true" />
                  <span>
                    Активный набор не найден в каталоге. Выберите другой набор или обновите
                    список.
                  </span>
                </div>
              </Message>
            </GlassPanel>

            <GlassPanel v-if="selectedDataset" label="Сведения о наборе">
              <Message
                v-if="manifestQualityStatus === 'preparing'"
                severity="info"
                :closable="false"
                class="ds__hint-message"
              >
                Набор создан, данные ещё загружаются. Счётчики обновятся после
                завершения задачи; измеренные значения — в разделах «Покрытие» и «Качество».
              </Message>

              <div class="ds__metrics">
                <MetricCard
                  label="Баров в наборе"
                  :value="formatInteger(selectedDataset.bar_count)"
                  hint="по сведениям о наборе"
                />
                <MetricCard
                  label="Инструментов"
                  :value="formatInteger(selectedDataset.instruments.length)"
                  hint="в наборе"
                />
                <MetricCard
                  label="Интервал"
                  :value="`${selectedDataset.interval_min} мин`"
                />
                <MetricCard label="Доступность" :value="selectedAvailability.label" />
              </div>

              <dl class="ds__kv">
                <div class="ds__kv-row">
                  <dt>Название</dt>
                  <dd>{{ selectedDataset.name || '—' }}</dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Символ</dt>
                  <dd class="u-mono">{{ selectedDataset.symbol || '—' }}</dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Источник</dt>
                  <dd class="u-mono">{{ selectedDataset.source || '—' }}</dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Период</dt>
                  <dd class="u-tabular">
                    {{ formatDateTime(selectedDataset.start_at) }} —
                    {{ formatDateTime(selectedDataset.end_at) }}
                  </dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Создан</dt>
                  <dd class="u-tabular">{{ formatDateTime(selectedDataset.created_at) }}</dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Обновлён</dt>
                  <dd class="u-tabular">{{ formatDateTime(selectedDataset.updated_at) }}</dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Доступность</dt>
                  <dd>
                    <StatusIndicator
                      :status="selectedAvailability.status"
                      :label="selectedAvailability.label"
                      :tone="selectedAvailability.tone"
                      size="sm"
                    />
                  </dd>
                </div>
                <div v-if="manifestStatusLabel" class="ds__kv-row">
                  <dt>Статус последней загрузки</dt>
                  <dd>{{ manifestStatusLabel }}</dd>
                </div>
                <div v-if="manifestBarsWritten !== null" class="ds__kv-row">
                  <dt>Записано баров за последнюю загрузку</dt>
                  <dd class="u-tabular">{{ formatInteger(manifestBarsWritten) }}</dd>
                </div>
                <div v-if="manifestGapDays !== null" class="ds__kv-row">
                  <dt>Дней с пробелами за последнюю загрузку</dt>
                  <dd class="u-tabular">{{ formatInteger(manifestGapDays) }}</dd>
                </div>
              </dl>
            </GlassPanel>

            <!-- coverage -->
            <GlassPanel v-if="manifestId" label="Покрытие набора">
              <RetryPanel
                v-if="coverage.isError.value"
                :error="coverage.error.value"
                compact
                title="Покрытие недоступно"
                @retry="coverage.refetch()"
              />
              <SkeletonBlock v-else-if="coverage.isPending.value" :lines="4" />

              <template v-else-if="coverageData">
                <Message
                  v-if="coverageData.unavailable_reason"
                  severity="warn"
                  :closable="false"
                  class="ds__hint-message"
                >
                  <div class="ds__warning">
                    <CircleAlert :size="14" aria-hidden="true" />
                    <span>{{ coverageData.unavailable_reason }}</span>
                  </div>
                </Message>

                <div class="ds__metrics">
                  <MetricCard
                    label="Баров"
                    :value="formatInteger(coverageData.bars)"
                    hint="измерено по частям"
                  />
                  <MetricCard
                    label="Инструментов"
                    :value="formatInteger(coverageData.instruments)"
                    hint="в частях"
                  />
                  <MetricCard
                    label="Частей"
                    :value="formatInteger(coverageData.partitions)"
                    hint="файлы данных"
                  />
                  <MetricCard
                    label="Дней с пробелами"
                    :value="formatInteger(coverageData.gap_days)"
                    hint="журнал покрытия"
                  />
                </div>

                <dl class="ds__kv">
                  <div class="ds__kv-row">
                    <dt>Первый бар</dt>
                    <dd class="u-tabular">{{ formatDateTime(coverageData.first_ts) }}</dd>
                  </div>
                  <div class="ds__kv-row">
                    <dt>Последний бар</dt>
                    <dd class="u-tabular">{{ formatDateTime(coverageData.last_ts) }}</dd>
                  </div>
                  <div class="ds__kv-row">
                    <dt>Интервал</dt>
                    <dd class="u-tabular">{{ coverageData.interval_min }} мин</dd>
                  </div>
                  <div class="ds__kv-row">
                    <dt>Размер на диске</dt>
                    <dd class="u-tabular">{{ formatBytes(coverageData.bytes) }}</dd>
                  </div>
                  <div class="ds__kv-row">
                    <dt>Строк журнала покрытия</dt>
                    <dd class="u-tabular">{{ formatInteger(coverageData.coverage_rows) }}</dd>
                  </div>
                </dl>
              </template>
            </GlassPanel>

            <!-- quality -->
            <GlassPanel v-if="manifestId" label="Качество набора">
              <RetryPanel
                v-if="quality.isError.value"
                :error="quality.error.value"
                compact
                title="Отчёт о качестве недоступен"
                @retry="quality.refetch()"
              />
              <SkeletonBlock v-else-if="quality.isPending.value" :lines="4" />

              <template v-else-if="qualityData">
                <div class="qa__head">
                  <StatusIndicator
                    :status="qualityData.quality_ok ? 'ready' : 'degraded'"
                    :label="qualityData.quality_ok ? 'Проверки пройдены' : 'Есть замечания'"
                  />
                  <span class="u-muted qa__generated">
                    Измерено: {{ formatDateTime(qualityData.generated_at) }}
                  </span>
                </div>

                <div class="ds__metrics">
                  <MetricCard
                    label="Баров"
                    :value="formatInteger(qualityData.bar_count)"
                    hint="измерено по данным"
                  />
                  <MetricCard
                    label="Инструментов"
                    :value="formatInteger(qualityData.instrument_count)"
                  />
                  <MetricCard
                    label="Минимум баров на инструмент"
                    :value="formatInteger(qualityData.min_bars_per_instrument)"
                  />
                  <MetricCard
                    label="Интервал"
                    :value="`${qualityData.interval_min} мин`"
                  />
                </div>

                <dl class="ds__kv">
                  <div class="ds__kv-row">
                    <dt>Период измеренных данных</dt>
                    <dd class="u-tabular">
                      {{ formatDateTime(qualityData.first_ts) }} —
                      {{ formatDateTime(qualityData.last_ts) }}
                    </dd>
                  </div>
                </dl>

                <div v-if="qualityChecks.length > 0" class="qa__visuals">
                  <DonutChart
                    :segments="qualitySegments"
                    :center-value="`${qualityPassedCount} из ${qualityChecks.length}`"
                    center-label="пройдено"
                    :description="'Проверки качества: пройдено и с замечаниями'"
                    :height="128"
                  />
                  <ul class="qa__checks">
                    <li
                      v-for="check in qualityChecks"
                      :key="check.key"
                      class="qa__check"
                    >
                      <StatusIndicator
                        :status="check.passed ? 'ready' : 'unavailable'"
                        :label="check.passed ? 'Пройдено' : 'Замечание'"
                        size="sm"
                      />
                      <span class="qa__check-text">
                        <strong>{{ check.label }}</strong>
                        <span v-if="check.detail" class="u-muted"> — {{ check.detail }}</span>
                      </span>
                    </li>
                  </ul>
                </div>

                <Message
                  v-if="qualityData.warnings.length > 0"
                  severity="warn"
                  :closable="false"
                  class="ds__hint-message"
                >
                  <div class="qa__warnings">
                    <p class="qa__warnings-title">Предупреждения о качестве</p>
                    <ul class="qa__warnings-list">
                      <li v-for="(warning, index) in qualityData.warnings" :key="`q-warn-${index}`">
                        {{ warning }}
                      </li>
                    </ul>
                  </div>
                </Message>
              </template>
            </GlassPanel>

            <!-- instruments -->
            <GlassPanel v-if="manifestId" label="Инструменты набора">
              <RetryPanel
                v-if="instruments.isError.value"
                :error="instruments.error.value"
                compact
                title="Инструменты набора недоступны"
                @retry="instruments.refetch()"
              />
              <SkeletonBlock v-else-if="instruments.isPending.value" :lines="4" />

              <EmptyState
                v-else-if="(instrumentsData ?? []).length === 0"
                title="В наборе нет инструментов"
                description="Инструменты появятся после загрузки истории по выбранному набору."
                compact
              />

              <template v-else>
                <p class="ds__hint u-muted">
                  Показаны загруженные инструменты набора: {{ formatInteger((instrumentsData ?? []).length) }}.
                </p>
                <DataTable
                  :value="instrumentsData ?? []"
                  size="small"
                  scrollable
                  scroll-height="360px"
                  class="ds__table"
                >
                  <Column field="symbol" header="Тикер" sortable>
                    <template #body="{ data }">
                      <span class="u-mono">{{ data.symbol || data.short_name || '—' }}</span>
                    </template>
                  </Column>
                  <Column field="short_name" header="Название" sortable>
                    <template #body="{ data }">
                      <span>{{ data.short_name || '—' }}</span>
                    </template>
                  </Column>
                  <Column field="board" header="Площадка" sortable>
                    <template #body="{ data }">
                      <span class="u-mono">{{ data.board || '—' }}</span>
                    </template>
                  </Column>
                  <Column field="bars" header="Баров" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatInteger(data.bars ?? null) }}</span>
                    </template>
                  </Column>
                  <Column field="first_ts" header="Первый бар" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(data.first_ts) }}</span>
                    </template>
                  </Column>
                  <Column field="last_ts" header="Последний бар" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(data.last_ts) }}</span>
                    </template>
                  </Column>
                </DataTable>
              </template>
            </GlassPanel>
          </template>
        </TabPanel>

        <!-- ------------------------------------------------- download -->
        <TabPanel value="download">
          <GlassPanel label="Загрузка с MOEX ISS">
            <h2>Загрузка истории</h2>
            <p class="dl__hint u-muted">
              Данные запрашиваются у публичного MOEX ISS и сохраняются локально. Сервер
              создаёт набор в состоянии подготовки и ставит задачу в очередь:
              прогресс виден в панели задач, а измеренные бары появятся после её завершения.
            </p>

            <div class="dl__grid">
              <div class="dl__field">
                <label class="dl__label" for="dl-interval">Интервал</label>
                <Select
                  id="dl-interval"
                  v-model="downloadForm.intervalMin"
                  :options="INTERVALS"
                  option-label="label"
                  option-value="value"
                  class="dl__control"
                />
              </div>

              <div class="dl__field">
                <label class="dl__label" for="dl-start">Начало периода</label>
                <InputText
                  id="dl-start"
                  v-model="downloadForm.startAt"
                  type="date"
                  class="dl__control"
                />
              </div>

              <div class="dl__field">
                <label class="dl__label" for="dl-end">Конец периода</label>
                <InputText
                  id="dl-end"
                  v-model="downloadForm.endAt"
                  type="date"
                  class="dl__control"
                />
              </div>

              <div class="dl__field dl__field--wide">
                <label class="dl__label" for="dl-name">Название набора (необязательно)</label>
                <InputText
                  id="dl-name"
                  v-model="downloadForm.name"
                  maxlength="120"
                  placeholder="Например, «Акции MOEX, 15 мин»"
                  class="dl__control"
                />
                <p class="dl__hint-inline u-muted">
                  Если не указать — сервер назовёт набор по периоду загрузки.
                </p>
              </div>

              <div class="dl__field dl__field--wide">
                <label class="dl__label" for="dl-instruments">
                  Ограничить инструментами (необязательно)
                </label>
                <MultiSelect
                  id="dl-instruments"
                  v-model="downloadForm.instrumentIds"
                  :options="instrumentOptions"
                  option-label="label"
                  option-value="value"
                  display="chip"
                  filter
                  :max-selected-labels="3"
                  :loading="catalogQuery.isPending.value"
                  :disabled="instrumentOptions.length === 0"
                  placeholder="Поиск по тикеру или названию — все инструменты MOEX"
                  class="dl__control"
                />
                <p v-if="catalogQuery.isError.value" class="dl__hint-inline u-muted">
                  Справочник MOEX сейчас недоступен — можно загрузить все торгуемые инструменты.
                </p>
                <p v-else class="dl__hint-inline u-muted">
                  <template v-if="downloadForm.instrumentIds.length > 0">
                    Выбрано инструментов: {{ downloadForm.instrumentIds.length }} — будут загружены
                    только они. Снимите выбор, чтобы загрузить все торгуемые инструменты.
                  </template>
                  <template v-else>
                    Поиск по всему справочнику MOEX: {{ catalogQuery.data.value?.total ?? 0 }} инструментов.
                    Ничего не выбрано — загрузятся все.
                  </template>
                </p>
              </div>
            </div>

            <p v-if="downloadBlockReason" class="dl__block-reason">{{ downloadBlockReason }}</p>

            <div class="dl__actions">
              <Button
                label="Загрузить данные"
                :loading="moexDownload.isPending.value"
                :disabled="!canDownload"
                @click="submitDownload"
              >
                <template #icon><Download :size="15" aria-hidden="true" /></template>
              </Button>
              <span class="u-muted dl__note">
                Задача выполняется в фоне; набор станет активным после постановки в очередь.
              </span>
            </div>

            <Message v-if="downloadError" severity="error" :closable="false" class="dl__error">
              <strong>Загрузка не запущена.</strong> {{ downloadError.displayMessage }}
              <ul v-if="downloadError.fieldErrors.length" class="dl__field-errors">
                <li
                  v-for="(field, index) in downloadError.fieldErrors"
                  :key="`dl-fe-${index}`"
                >
                  <code>{{ field.field || '—' }}</code> — {{ field.message }}
                </li>
              </ul>

              <div v-if="downloadError.code === 'catalog_empty'" class="dl__catalog-hint">
                <p>
                  Справочник инструментов пуст. Сначала обновите справочник рынка — после
                  этого загрузка станет доступна.
                </p>
                <Button
                  label="Обновить справочник"
                  severity="secondary"
                  size="small"
                  :loading="marketDiscovery.isPending.value"
                  @click="runDiscovery"
                >
                  <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
                </Button>
              </div>
            </Message>

            <p class="dl__note u-muted">
              Загружаются все торгуемые инструменты справочника за выбранный период: выбор
              площадки и режима торгов не применяется.
            </p>

            <div v-if="downloadResult" class="dl__result" aria-live="polite">
              <hr class="u-divider" />
              <h3 class="dl__sub">Задача загрузки создана</h3>
              <dl class="ds__kv">
                <div class="ds__kv-row">
                  <dt>Статус</dt>
                  <dd><StatusIndicator :status="downloadResult.status" size="sm" /></dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Период</dt>
                  <dd class="u-tabular">
                    {{ formatDate(downloadResult.start_day) }} —
                    {{ formatDate(downloadResult.end_day) }}
                  </dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Интервал</dt>
                  <dd class="u-tabular">{{ downloadResult.interval_min }} мин</dd>
                </div>
                <div class="ds__kv-row">
                  <dt>Инструменты</dt>
                  <dd>
                    {{
                      downloadResult.instruments > 0
                        ? formatInteger(downloadResult.instruments)
                        : 'все торгуемые'
                    }}
                  </dd>
                </div>
              </dl>
              <Message severity="info" :closable="false" class="dl__message">
                {{ downloadResult.message }}
              </Message>
              <div class="dl__actions">
                <Button
                  label="К покрытию набора"
                  severity="secondary"
                  size="small"
                  @click="activeTab = 'datasets'"
                />
              </div>
            </div>
          </GlassPanel>
        </TabPanel>

        <!-- ---------------------------------------------------- cache -->
        <TabPanel value="cache">
          <RetryPanel
            v-if="cache.isError.value"
            :error="cache.error.value"
            title="Статистика кэша недоступна"
            @retry="cache.refetch()"
          />

          <SkeletonBlock v-else-if="cache.isPending.value" :lines="4" />

          <template v-else-if="cacheStats">
            <div class="cache__kpis">
              <MetricCard
                label="Размер кэша"
                :value="formatBytes(cacheStats.total_bytes)"
                hint="на диске"
              />
              <MetricCard
                label="Файлов кэша"
                :value="formatInteger(cacheStats.total_artifacts)"
                hint="в списке"
              />
              <MetricCard
                label="Доля попаданий"
                :value="formatPercent(cacheStats.hit_rate)"
                hint="за сеанс"
              />
              <MetricCard
                label="Закреплено"
                :value="formatInteger(cacheStats.pins)"
                hint="сумма закреплений"
              />
              <MetricCard label="Попаданий" :value="formatInteger(cacheStats.hits)" hint="за сеанс" />
              <MetricCard label="Промахов" :value="formatInteger(cacheStats.misses)" hint="за сеанс" />
              <MetricCard
                label="Время сборки"
                :value="formatNumber(cacheStats.build_seconds, 1) + ' с'"
                hint="за сеанс"
              />
              <MetricCard
                label="Статистика обновлена"
                :value="formatDateTime(cacheStats.generated_at)"
              />
            </div>

            <div v-if="byLevel.length > 0" class="cache__levels">
              <span class="cache__levels-title">По уровням</span>
              <span
                v-for="entry in byLevel"
                :key="entry[0]"
                class="cache__level-chip"
              >
                {{ cacheLevelLabel(entry[0]) }}:
                <strong class="u-tabular">{{ formatInteger(entry[1]) }}</strong>
              </span>
            </div>

            <GlassPanel v-if="cacheLevelBars.length > 0" label="Размер кэша по уровням">
              <BarChart
                :items="cacheLevelBars"
                :description="'Размер кэша по уровням, МБ'"
                :height="140"
              />
            </GlassPanel>

            <GlassPanel label="Файлы кэша">
              <div class="cache__list-head">
                <div class="cache__filter">
                  <label class="cache__label" for="cache-kind">Уровень кэша</label>
                  <Select
                    id="cache-kind"
                    v-model="cacheKind"
                    :options="cacheKindOptions"
                    option-label="label"
                    option-value="value"
                    class="cache__filter-select"
                  />
                </div>
                <p class="u-muted cache__list-count">
                  Показано {{ formatInteger(artifactRows.length) }} из
                  {{ formatInteger(artifactTotal) }}
                </p>
              </div>

              <RetryPanel
                v-if="artifacts.isError.value"
                :error="artifacts.error.value"
                compact
                title="Список файлов кэша недоступен"
                @retry="artifacts.refetch()"
              />
              <SkeletonBlock v-else-if="artifacts.isPending.value" :lines="4" />

              <EmptyState
                v-else-if="artifactRows.length === 0"
                :title="
                  cacheKind ? 'На выбранном уровне файлов нет' : 'Кэш пуст'
                "
                :aria-label="
                  cacheKind
                    ? 'Попробуйте выбрать другой уровень кэша.'
                    : 'Файлы появятся после первых расчётов признаков или обучения.'
                "
                compact
              />

              <template v-else>
                <DataTable
                  :value="artifactRows"
                  size="small"
                  scrollable
                  scroll-height="360px"
                  class="ds__table"
                >
                  <Column field="kind" header="Уровень" sortable>
                    <template #body="{ data }">
                      <span>{{ cacheLevelLabel(data.kind) }}</span>
                    </template>
                  </Column>
                  <Column field="size_bytes" header="Размер" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatBytes(data.size_bytes ?? null) }}</span>
                    </template>
                  </Column>
                  <Column field="hits" header="Использований" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatInteger(data.hits ?? null) }}</span>
                    </template>
                  </Column>
                  <Column field="pins" header="Закреплений" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatInteger(data.pins ?? null) }}</span>
                    </template>
                  </Column>
                  <Column field="created_at" header="Создан" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(data.created_at) }}</span>
                    </template>
                  </Column>
                  <Column field="verified_at" header="Проверен" sortable>
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(data.verified_at) }}</span>
                    </template>
                  </Column>
                </DataTable>
                <p v-if="artifactTotal > artifactRows.length" class="u-muted cache__paging">
                  Сервер вернул последние {{ formatInteger(artifactRows.length) }} из
                  {{ formatInteger(artifactTotal) }} файлов (лимит страницы — 100).
                </p>
              </template>
            </GlassPanel>

            <div class="panes-2">
              <!-- verify -->
              <GlassPanel label="Проверка целостности">
                <h2>Проверить кэш</h2>
                <p class="cache__hint u-muted">
                  Сервер пересчитает контрольные суммы файлов кэша и найдёт повреждённые или
                  отсутствующие файлы. Проверка только читает.
                </p>

                <Button
                  label="Проверить целостность"
                  severity="secondary"
                  size="small"
                  :loading="verifyCache.isPending.value"
                  :disabled="verifyCache.isPending.value"
                  @click="runVerifyCache"
                >
                  <template #icon><ShieldCheck :size="14" aria-hidden="true" /></template>
                </Button>

                <Message v-if="verifyError" severity="error" :closable="false" class="cache__alert">
                  <strong>Проверка не выполнена.</strong> {{ verifyError.displayMessage }}
                </Message>

                <div v-if="verifyResult" class="cache__result" aria-live="polite">
                  <div
                    :class="[
                      'cache__verdict',
                      verifyResult.ok ? 'cache__verdict--ok' : 'cache__verdict--bad',
                    ]"
                  >
                    <component
                      :is="verifyResult.ok ? ShieldCheck : ShieldAlert"
                      :size="15"
                      aria-hidden="true"
                    />
                    <strong>{{ verifyResult.ok ? 'Кэш цел' : 'Есть проблемы' }}</strong>
                    <span class="u-muted">проверено: {{ formatInteger(verifyResult.checked) }}</span>
                  </div>

                  <p v-if="verifyResult.ok" class="u-muted cache__hint">
                    Повреждённых и отсутствующих файлов не найдено.
                  </p>

                  <div v-if="verifyCorrupt.length > 0" class="cache__issues-block">
                    <p class="cache__issues-title">
                      Повреждённые файлы ({{ formatInteger(verifyCorrupt.length) }})
                    </p>
                    <ul class="cache__list cache__list--scroll">
                      <li v-for="(item, index) in verifyCorrupt" :key="`corrupt-${index}`">
                        <span>{{ cacheLevelLabel(item.kind) }}</span>
                        <span class="u-muted">повреждён</span>
                      </li>
                    </ul>
                  </div>

                  <div v-if="verifyMissing.length > 0" class="cache__issues-block">
                    <p class="cache__issues-title">
                      Отсутствующие файлы ({{ formatInteger(verifyMissing.length) }})
                    </p>
                    <ul class="cache__list cache__list--scroll">
                      <li v-for="(item, index) in verifyMissing" :key="`missing-${index}`">
                        <span>{{ cacheLevelLabel(item.kind) }}</span>
                        <span class="u-muted">отсутствует</span>
                      </li>
                    </ul>
                  </div>
                </div>
              </GlassPanel>

              <!-- gc -->
              <GlassPanel label="Очистка кэша">
                <div class="u-row u-row--nowrap">
                  <h2 class="u-grow">Очистка</h2>
                </div>
                <p class="cache__hint u-muted">
                  Очистка удаляет только производные файлы кэша. Исходные свечи и журналы
                  операций не затрагиваются. Сервер никогда не удаляет защищённые файлы
                  (закреплённые или используемые активной задачей). Сначала выполните
                  предпросмотр: он показывает, что будет удалено, а что защищено.
                </p>

                <div class="cache__actions">
                  <Button
                    label="Предпросмотр"
                    severity="secondary"
                    size="small"
                    :loading="gcPreview.isPending.value"
                    :disabled="gcPreview.isPending.value"
                    @click="onPreviewClick"
                  >
                    <template #icon><Search :size="14" aria-hidden="true" /></template>
                  </Button>
                  <Button
                    label="Очистить"
                    severity="danger"
                    outlined
                    size="small"
                    :loading="gc.isPending.value"
                    :disabled="!canGc"
                    :aria-describedby="gcBlockReason ? 'cache-gc-reason' : undefined"
                    @click="askGc"
                  >
                    <template #icon><Trash2 :size="14" aria-hidden="true" /></template>
                  </Button>
                </div>

                <p v-if="gcBlockReason" id="cache-gc-reason" class="cache__block-reason">
                  {{ gcBlockReason }}
                </p>

                <Message v-if="previewError" severity="error" :closable="false" class="cache__alert">
                  <strong>Предпросмотр не выполнен.</strong> {{ previewError.displayMessage }}
                </Message>

                <div v-if="previewResult" class="cache__preview">
                  <dl class="cache__preview-kv">
                    <div>
                      <dt>К удалению</dt>
                      <dd class="u-tabular">{{ formatInteger(removableEntries.length) }}</dd>
                    </div>
                    <div>
                      <dt>Защищено</dt>
                      <dd class="u-tabular">{{ formatInteger(protectedEntries.length) }}</dd>
                    </div>
                    <div>
                      <dt>Освободит</dt>
                      <dd class="u-tabular">{{ formatBytes(previewResult.reclaimable_bytes) }}</dd>
                    </div>
                  </dl>

                  <template v-if="removableEntries.length > 0">
                    <div class="cache__preview-head">
                      <p class="cache__protected-title">
                        Удаляемые файлы ({{ formatInteger(removableEntries.length) }})
                      </p>
                      <div class="cache__select-actions">
                        <Button
                          label="Отметить все"
                          severity="secondary"
                          text
                          size="small"
                          @click="selectAllRemovable"
                        />
                        <Button
                          v-if="selectedIds.length > 0"
                          label="Снять выбор"
                          severity="secondary"
                          text
                          size="small"
                          @click="clearSelection"
                        />
                      </div>
                    </div>
                    <p class="cache__hint u-muted">
                      Отметьте конкретные файлы, чтобы удалить только их. Если ничего не
                      отмечено — будут удалены все перечисленные файлы.
                    </p>
                    <ul class="cache__list cache__list--scroll">
                      <li
                        v-for="(item, index) in removableEntries"
                        :key="item.artifact_id"
                      >
                        <label class="cache__target" :for="`gc-target-${index}`">
                          <input
                            :id="`gc-target-${index}`"
                            type="checkbox"
                            :checked="isSelected(item.artifact_id)"
                            @change="onToggleTarget(item.artifact_id, $event)"
                          />
                          <span>{{ cacheLevelLabel(item.kind) }}</span>
                        </label>
                        <span class="u-muted">
                          создан {{ formatDateTime(item.created_at) }} · {{ formatBytes(item.size_bytes) }}
                        </span>
                      </li>
                    </ul>
                  </template>
                  <p v-else class="cache__hint u-muted">
                    Удаляемых файлов нет: все файлы защищены.
                  </p>

                  <div v-if="protectedEntries.length > 0" class="cache__protected">
                    <p class="cache__protected-title">
                      Защищённые файлы ({{ formatInteger(protectedEntries.length) }})
                    </p>
                    <ul class="cache__list cache__list--scroll">
                      <li v-for="item in protectedEntries" :key="item.artifact_id">
                        <span>{{ cacheLevelLabel(item.kind) }}</span>
                        <span class="u-muted">
                          {{ gcReasons(item.reasons) }} · {{ formatBytes(item.size_bytes) }}
                        </span>
                      </li>
                    </ul>
                  </div>
                </div>

                <Message
                  v-if="gcResult"
                  :severity="gcResultSeverity"
                  :closable="false"
                  class="cache__alert"
                  aria-live="polite"
                >
                  {{ gcResultMessage }}
                </Message>

                <Message v-if="gcError" severity="error" :closable="false" class="cache__alert">
                  <strong>Очистка не выполнена.</strong> {{ gcError.displayMessage }}
                  <ul v-if="gcError.fieldErrors.length" class="dl__field-errors">
                    <li v-for="(field, index) in gcError.fieldErrors" :key="`gc-fe-${index}`">
                      <code>{{ field.field || '—' }}</code> — {{ field.message }}
                    </li>
                  </ul>
                </Message>
              </GlassPanel>
            </div>
          </template>
        </TabPanel>
      </TabPanels>
    </Tabs>

    <Message severity="info" :closable="false" class="data__note">
      <div class="data__note-body">
        <Database :size="15" aria-hidden="true" />
        <div>
          <strong>Данные локальные.</strong> Свечи и справочник загружаются с публичного
          MOEX ISS и никуда не отправляются. Очистка кэша удаляет только производные
          файлы — исходные свечи и журналы операций остаются на месте. Список
          инструментов и разбивка по ним строятся по реально загруженным частям.
        </div>
      </div>
    </Message>

    <!-- ------------------------------------------------------- gc confirm -->
    <Dialog
      v-model:visible="gcDialogOpen"
      modal
      header="Очистить кэш"
      :style="{ width: 'min(460px, 94vw)' }"
    >
      <div class="gc">
        <p v-if="selectedArtifactIds.length > 0">
          Будут удалены только отмеченные файлы:
          <strong>{{ formatInteger(selectedArtifactIds.length) }}</strong>.
        </p>
        <p v-else>
          Будут удалены все файлы к удалению:
          <strong>{{ formatInteger(removableEntries.length) }}</strong>.
        </p>
        <p>
          Защищённые файлы ({{ formatInteger(protectedEntries.length) }}) и исходные
          данные останутся на месте.
        </p>
        <p class="u-muted">
          Освободится примерно {{ formatBytes(gcReclaimable) }}. Действие необратимо:
          удалённые файлы будут пересчитаны при следующем обращении.
        </p>
      </div>

      <template #footer>
        <Button
          label="Отмена"
          severity="secondary"
          text
          :disabled="gc.isPending.value"
          @click="gcDialogOpen = false"
        />
        <Button
          label="Удалить файлы"
          severity="danger"
          :loading="gc.isPending.value"
          :disabled="gc.isPending.value"
          @click="confirmGc"
        >
          <template #icon><Trash2 :size="14" aria-hidden="true" /></template>
        </Button>
      </template>
    </Dialog>
  </div>
</template>

<style scoped>
.data__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.data__title {
  font-size: var(--font-20);
}

.data__subtitle {
  font-size: var(--font-12);
  max-width: 72ch;
  line-height: 1.5;
  margin-top: 2px;
}

/* ------------------------------------------------------------- market */

.sync {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.sync__head {
  display: flex;
  align-items: center;
  gap: var(--space-2) var(--space-3);
  flex-wrap: wrap;
}

.sync__meta {
  font-size: 11px;
  line-height: 1.4;
  flex: 1 1 260px;
  min-width: 0;
}

.sync__actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin-inline-start: auto;
}

/* Compact stat strip, as in the Obsidian Pro overview: one row of dense
   cells, no repeated cards. */
.sync__stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: inset 0 1px 0 var(--glass-rim);
  overflow: hidden;
  margin: 0;
}

.sync__stat {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  padding: 10px 14px;
  font-size: 10px;
}

.sync__stat + .sync__stat {
  border-left: 1px solid var(--border);
}

.sync__stat dt {
  color: var(--muted);
  line-height: 1.35;
}

.sync__stat dd {
  margin: 0;
  font-size: var(--font-12);
  font-weight: 600;
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.sync__sub {
  font-size: 10px;
  font-weight: 400;
}

.sync__plan {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 2px 6px;
  font-weight: 500;
}

.sync__msg {
  font-size: 11px;
}

.sync__block-reason {
  font-size: 11px;
  color: var(--warning);
  font-weight: 400;
}

.sync__hint {
  font-size: 11px;
  line-height: 1.45;
}

/* ----------------------------------------------------------- datasets */

.ds__select-row {
  display: flex;
  align-items: flex-end;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.ds__select-field {
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1 1 260px;
  min-width: 0;
}

.ds__label,
.dl__label,
.cache__label {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.ds__select {
  width: 100%;
}

.ds__option {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.ds__option-hint {
  font-size: 10px;
  color: var(--muted);
}

.ds__hint {
  font-size: 11px;
  line-height: 1.45;
}

.ds__hint-message {
  font-size: 11px;
  margin-bottom: var(--space-2);
}

.ds__warning {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  line-height: 1.5;
}

.ds__metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
  margin-bottom: var(--space-3);
}

.ds__kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.ds__kv-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
  padding-block: 1px;
  border-bottom: 1px solid var(--border);
}

.ds__kv-row:last-child {
  border-bottom: 0;
}

.ds__kv-row dt {
  color: var(--muted);
  flex-shrink: 0;
}

.ds__kv-row dd {
  margin: 0;
  text-align: right;
  overflow-wrap: anywhere;
}

.ds__table {
  font-size: var(--font-12);
}

.ds__artifact {
  font-size: 10px;
  overflow-wrap: anywhere;
}

/* ------------------------------------------------------------ quality */

.qa__visuals {
  display: grid;
  grid-template-columns: minmax(0, 200px) minmax(0, 1fr);
  gap: var(--space-3);
  align-items: center;
}

@media (max-width: 767px) {
  .qa__visuals {
    grid-template-columns: minmax(0, 1fr);
  }
}

.qa__head {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
  margin-bottom: var(--space-2);
}

.qa__generated {
  font-size: 11px;
}

.qa__checks {
  list-style: none;
  margin: var(--space-2) 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.qa__check {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  font-size: 11px;
  line-height: 1.45;
  padding-block: 1px;
  border-bottom: 1px solid var(--border);
}

.qa__check:last-child {
  border-bottom: 0;
}

.qa__check-text {
  min-width: 0;
  overflow-wrap: anywhere;
}

.qa__warnings {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.qa__warnings-title {
  margin: 0;
  font-weight: 700;
}

.qa__warnings-list {
  margin: 0;
  padding-inline-start: var(--space-4);
  line-height: 1.5;
}

/* ----------------------------------------------------------- download */

.dl__hint {
  font-size: var(--font-12);
  line-height: 1.5;
  margin-bottom: var(--space-3);
}

.dl__hint-inline {
  font-size: 10px;
  line-height: 1.4;
  margin: 0;
}

.dl__grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-3);
}

.dl__field {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.dl__field--wide {
  grid-column: 1 / -1;
}

.dl__control {
  width: 100%;
}

.dl__block-reason {
  font-size: 10px;
  color: var(--warning);
  margin-top: var(--space-2);
}

.dl__actions {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  flex-wrap: wrap;
  margin-top: var(--space-3);
}

.dl__note {
  font-size: 10px;
  line-height: 1.45;
}

.dl__error {
  margin-top: var(--space-3);
  font-size: 11px;
}

.dl__field-errors {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
}

.dl__catalog-hint {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: var(--space-2);
  margin-top: var(--space-2);
}

.dl__catalog-hint p {
  margin: 0;
  line-height: 1.5;
}

.dl__result {
  margin-top: var(--space-3);
}

.dl__message {
  margin-top: var(--space-2);
  font-size: 11px;
}

.dl__sub {
  font-size: var(--font-12);
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--muted);
  margin-bottom: var(--space-2);
}

/* -------------------------------------------------------------- cache */

.cache__kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
  margin-bottom: var(--space-3);
}

.cache__levels {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin-bottom: var(--space-3);
  font-size: 10px;
}

.cache__levels-title {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.cache__level-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border: 1px solid var(--border);
  border-radius: 999px;
  white-space: nowrap;
}

.cache__list-head {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.cache__filter {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 200px;
  flex: 0 1 280px;
}

.cache__filter-select {
  width: 100%;
}

.cache__list-count {
  font-size: 11px;
  margin: 0;
}

.cache__paging {
  font-size: 10px;
  margin: var(--space-2) 0 0;
  line-height: 1.45;
}

.cache__hint {
  font-size: 11px;
  line-height: 1.5;
  margin-bottom: var(--space-2);
}

.cache__alert {
  margin-top: var(--space-2);
  font-size: 11px;
}

.cache__result {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  margin-top: var(--space-3);
}

.cache__verdict {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  font-size: var(--font-12);
  flex-wrap: wrap;
}

.cache__verdict--ok {
  background: var(--positive-soft);
  color: var(--positive);
}

.cache__verdict--bad {
  background: var(--negative-soft);
  color: var(--negative);
}

.cache__issues-block {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.cache__issues-title {
  margin: 0;
  font-size: 11px;
  font-weight: 700;
  color: var(--negative);
}

.cache__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
  align-items: center;
}

.cache__block-reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.4;
  margin-top: var(--space-2);
}

.cache__preview {
  margin-top: var(--space-3);
  padding: var(--space-3);
  background: var(--canvas);
  border-radius: var(--radius-sm);
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.cache__preview-kv {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-2);
  margin: 0;
}

.cache__preview-kv > div {
  display: flex;
  flex-direction: column;
  gap: 1px;
  font-size: 10px;
}

.cache__preview-kv dt {
  color: var(--muted);
}

.cache__preview-kv dd {
  margin: 0;
  font-size: var(--font-14);
  font-weight: 600;
}

.cache__preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.cache__select-actions {
  display: flex;
  align-items: center;
  gap: 2px;
}

.cache__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
}

.cache__list--scroll {
  max-height: 220px;
  overflow-y: auto;
  padding-right: 2px;
}

.cache__list li {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  line-height: 1.4;
}

.cache__target {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  cursor: pointer;
  min-width: 0;
  overflow-wrap: anywhere;
}

.cache__target input {
  flex-shrink: 0;
  accent-color: var(--primary);
}

.cache__protected {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.cache__protected-title {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
  margin: 0 0 2px;
}

/* --------------------------------------------------------------- misc */

.data__note {
  font-size: var(--font-12);
}

.data__note-body {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  line-height: 1.5;
}

.gc {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  font-size: var(--font-12);
  line-height: 1.5;
}

@media (max-width: 1279px) {
  .dl__grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .sync__stats,
  .ds__metrics,
  .cache__kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .sync__stat:nth-child(2n) {
    border-left: 0;
  }

  .sync__stat:nth-child(n + 3) {
    border-top: 1px solid var(--border);
  }
}

@media (max-width: 767px) {
  .sync__stats,
  .dl__grid,
  .ds__metrics,
  .cache__kpis {
    grid-template-columns: minmax(0, 1fr);
  }

  .sync__stat,
  .sync__stat:nth-child(2n) {
    border-left: 0;
  }

  .sync__stat + .sync__stat {
    border-top: 1px solid var(--border);
  }

  .cache__preview-kv {
    grid-template-columns: minmax(0, 1fr);
  }

  .ds__kv-row {
    flex-direction: column;
    align-items: flex-start;
    gap: 0;
  }

  .ds__kv-row dd {
    text-align: left;
  }
}
</style>
