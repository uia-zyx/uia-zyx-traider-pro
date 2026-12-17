<script setup lang="ts">
/**
 * Models.
 *
 * Comparison and approval. The lifecycle is deliberately strict and is derived
 * from the single `status` field the API exposes:
 *
 *   candidate → (validate) → validated → (approval) →
 *   approved_paper → (paper-champion) → paper_champion → (suspend: reason) → suspended
 *
 * `validate` is a read-like POST that refreshes the model's check report.
 * `approvals`, `paper-champion` and `suspend` change state. This is a single-user
 * local product with no login: approval is one action with no signing fields,
 * operator input, reason prompt or admin token — the server records the entry.
 */
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Button from 'primevue/button'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import Dialog from 'primevue/dialog'
import Select from 'primevue/select'
import Textarea from 'primevue/textarea'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import {
  ShieldCheck,
  ShieldAlert,
  CircleCheck,
  CircleX,
  RefreshCw,
  Trophy,
  Ban,
  GitCompare,
  FileText,
  Info,
} from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import DonutChart from '@/components/charts/DonutChart.vue'
import BarChart from '@/components/charts/BarChart.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import PercentText from '@/components/ui/PercentText.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import EquityChart from '@/components/charts/EquityChart.vue'
import DrawdownChart from '@/components/charts/DrawdownChart.vue'
import { useModel, useModels } from '@/api/queries'
import {
  useApproveModel,
  useSetPaperChampion,
  useSuspendModel,
  useValidateModel,
} from '@/api/mutations'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import { ApiError } from '@/api/client'
import {
  formatDateTime,
  formatInteger,
  formatMoney,
  formatMultiple,
  formatNumber,
  formatPercent,
} from '@/lib/format'
import type { EquityPoint, Model, ModelApproval, ModelValidationReport } from '@/api/types'

const route = useRoute()
const router = useRouter()
const context = useContextStore()
const tasks = useTasksStore()

const models = useModels()

/* ------------------------------------------------------------- selection */

const selectedId = ref<string | null>(null)

watch(
  () => route.query.model,
  (value) => {
    if (typeof value === 'string' && value.length > 0) selectedId.value = value
  },
  { immediate: true },
)

const selectedIdRef = computed(() => selectedId.value)
const selectedModel = useModel(selectedIdRef)

const modelRows = computed(() => models.data.value?.items ?? [])

watch(
  () => models.data.value?.items,
  (items) => {
    if (!items || items.length === 0) return
    if (selectedId.value && items.some((model) => model.model_id === selectedId.value)) return
    const champion = items.find((model) => model.status === 'paper_champion')
    const candidate = items.find(
      (model) => model.status === 'candidate' || model.status === 'validated',
    )
    selectedId.value = champion?.model_id ?? candidate?.model_id ?? items[0]?.model_id ?? null
  },
  { immediate: true },
)

const selectedRow = computed(
  () =>
    modelRows.value.find((model) => model.model_id === selectedId.value) ??
    selectedModel.data.value ??
    null,
)

function selectModel(modelId: string): void {
  selectedId.value = modelId
  context.setPendingModel(modelId)
  void router.replace({ name: 'models', query: { model: modelId } })
}

/* ---------------------------------------------------------- infographics */

const statusSegments = computed(() => {
  const counts = new Map<string, number>()
  for (const model of modelRows.value) {
    const status = model.status || 'unknown'
    counts.set(status, (counts.get(status) ?? 0) + 1)
  }
  return [...counts.entries()].map(([status, value]) => ({
    label: statusLabel(status),
    value,
  }))
})

/** Short chart label: the model name, without technical identifiers. */
function modelShortName(name: string): string {
  return name
}

/** Test net P&L per model, sorted best-first, for a quick quality read. */
const pnlBars = computed(() =>
  modelRows.value
    .map((model) => {
      const raw = metricMoney(model, 'net_pnl')
      const numeric = raw === null ? null : Number(raw)
      return {
        label: modelShortName(model.name),
        value: numeric !== null && Number.isFinite(numeric) ? numeric : null,
        suffix: ' ₽',
        tone: 'neutral' as const,
      }
    })
    .filter((row): row is typeof row & { value: number } => row.value !== null && row.value !== 0)
    .sort((a, b) => b.value - a.value)
    .slice(0, 8),
)

/* ---------------------------------------------------------------- filter */

const STATUS_OPTIONS = [
  { label: 'Все статусы', value: null as string | null },
  { label: 'Кандидат', value: 'candidate' },
  { label: 'Проверена', value: 'validated' },
  { label: 'Отклонена', value: 'rejected' },
  { label: 'Допущена к виртуальной торговле', value: 'approved_paper' },
  { label: 'Ведущая модель', value: 'paper_champion' },
  { label: 'Приостановлена', value: 'suspended' },
]

const statusFilter = ref<string | null>(null)

const filteredRows = computed(() => {
  const items = modelRows.value
  if (!statusFilter.value) return items
  return items.filter((model) => model.status === statusFilter.value)
})

/* ------------------------------------------------------- lifecycle derived */

const STATUS_LABELS: Record<string, string> = {
  candidate: 'кандидат',
  validated: 'проверена',
  rejected: 'отклонена',
  approved_paper: 'допущена к виртуальной торговле',
  paper_champion: 'ведущая модель',
  suspended: 'приостановлена',
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status
}

/** `exact` is the backend's checkpoint kind, not a user-facing English term. */
const CHECKPOINT_LABELS: Record<string, string> = {
  exact: 'точная',
  approximate: 'приближённая',
}

function isChampion(model: Model | null): boolean {
  return model?.status === 'paper_champion'
}

/** Algorithm plus dataset name, unless the dataset is an internal code. */
function modelMeta(model: Model): string {
  const parts = [model.algorithm]
  if (model.dataset && !/^(ds_|manifest_)/i.test(model.dataset)) parts.push(model.dataset)
  return parts.filter(Boolean).join(' · ')
}

/** Russian names for approval log kinds. */
const APPROVAL_KIND_LABELS: Record<string, string> = {
  approve: 'допуск',
  approval: 'допуск',
  champion: 'ведущая модель',
  paper_champion: 'ведущая модель',
  suspend: 'приостановка',
  reject: 'отклонение',
  validate: 'проверка',
}

function isApproved(model: Model | null): boolean {
  return model?.status === 'approved_paper' || model?.status === 'paper_champion'
}

function isSuspended(model: Model | null): boolean {
  return model?.status === 'suspended'
}

const isChampionSelected = computed(() => isChampion(selectedRow.value))
const isSuspendedSelected = computed(() => isSuspended(selectedRow.value))
const isApprovedSelected = computed(() => isApproved(selectedRow.value))

/** Latest suspend decision from the approval log (status has no reason field). */
function latestSuspendReason(model: Model | null): string | null {
  if (!model) return null
  const suspends = (model.approvals ?? [])
    .filter((entry) => entry.kind === 'suspend' && entry.approved === false)
    .sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
  return suspends[0]?.reason ?? null
}

const selectedSuspendReason = computed(() => latestSuspendReason(selectedRow.value))

/** Real test equity curve stored with the model's metrics (no fabrication). */
const testEquity = computed<EquityPoint[]>(() => {
  const raw = testBlock(selectedRow.value as Model).equity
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
})

/* -------------------------------------------------------- metric extraction */

type MetricSource = 'test' | 'cv' | 'none'

interface MetricPair {
  source: MetricSource
  /** Test split was evaluated but declared unavailable (reason why). */
  testReason: string
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : {}
}

function numeric(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value)
    return Number.isFinite(parsed) ? parsed : null
  }
  return null
}

function textValue(value: unknown): string | null {
  if (value === null || value === undefined || value === '') return null
  return String(value)
}

/** The test block is `{available, metrics, equity}` — never rename its keys. */
function testBlock(model: Model): Record<string, unknown> {
  return asRecord(model.metrics?.test)
}

function testMetrics(model: Model): Record<string, unknown> {
  const block = testBlock(model)
  if (block.available === false) return {}
  return asRecord(block.metrics)
}

function testAvailable(model: Model): boolean {
  return testBlock(model).available !== false
}

function cvMetrics(model: Model): Record<string, unknown> {
  return asRecord(model.metrics?.cv)
}

const metricPair = computed<MetricPair>(() => {
  const model = selectedRow.value
  if (!model) return { source: 'none', testReason: '' }
  if (testAvailable(model) && Object.keys(testMetrics(model)).length > 0) {
    return { source: 'test', testReason: '' }
  }
  const block = testBlock(model)
  return {
    source: Object.keys(cvMetrics(model)).length > 0 ? 'cv' : 'none',
    testReason: textValue(block.reason) ?? '',
  }
})

/** Read a metric from test metrics first, falling back to the CV aggregate. */
function metricNumber(model: Model, key: string): number | null {
  const test = testMetrics(model)
  const fromTest = numeric(test[key])
  if (fromTest !== null) return fromTest
  const cv = cvMetrics(model)
  const fallbacks: Record<string, string> = {
    net_pnl: 'net_pnl_total',
    net_pnl_pct: 'net_pnl_pct_mean',
    turnover: 'turnover_mean',
    fill_rate: 'fill_rate_mean',
    spearman: 'spearman_mean',
    trade_count: 'trade_count',
    max_drawdown: 'max_drawdown',
  }
  const fallbackKey = fallbacks[key]
  return fallbackKey ? numeric(cv[fallbackKey]) : null
}

function metricMoney(model: Model, key: string): string | null {
  const test = testMetrics(model)
  const direct = textValue(test[key])
  if (direct !== null) return direct
  return textValue(cvMetrics(model).net_pnl_total)
}

const COMPARE_METRICS: Array<{
  key: string
  label: string
  format: 'money' | 'percent' | 'number' | 'multiple' | 'count'
}> = [
  { key: 'net_pnl', label: 'Чистый P&L', format: 'money' },
  { key: 'net_pnl_pct', label: 'Доходность', format: 'percent' },
  { key: 'max_drawdown', label: 'Макс. просадка', format: 'percent' },
  // Turnover is a multiple of capital: a percent formatter printed 270.8× as
  // «27 080 %», overstating it a hundredfold in the comparison table.
  { key: 'turnover', label: 'Оборот', format: 'multiple' },
  { key: 'fill_rate', label: 'Доля исполнения', format: 'percent' },
  { key: 'trade_count', label: 'Сделок', format: 'count' },
  { key: 'spearman', label: 'Корреляция Спирмена', format: 'number' },
]

/* CV aggregate rows (cv_metrics has different names than test metrics). */
const CV_ROWS: Array<{
  key: string
  label: string
  kind: 'money' | 'percent' | 'number' | 'multiple'
}> = [
  { key: 'net_pnl_total', label: 'Чистый результат за проверки', kind: 'money' },
  { key: 'net_pnl_pct_mean', label: 'Доходность, среднее', kind: 'percent' },
  { key: 'spearman_mean', label: 'Корреляция Спирмена, среднее', kind: 'number' },
  { key: 'turnover_mean', label: 'Оборот, среднее', kind: 'multiple' },
  { key: 'fill_rate_mean', label: 'Доля исполнения, среднее', kind: 'percent' },
  { key: 'max_drawdown', label: 'Макс. просадка', kind: 'percent' },
  { key: 'trade_count', label: 'Сделок', kind: 'number' },
  { key: 'fold_count', label: 'Проверок', kind: 'number' },
]

const cvRows = computed(() => {
  const model = selectedRow.value
  if (!model) return []
  const cv = cvMetrics(model)
  if (Object.keys(cv).length === 0) return []
  return CV_ROWS.map((row) => ({
    ...row,
    value: numeric(cv[row.key]),
  })).filter((row) => row.value !== null)
})

function cvMoney(key: string): string | null {
  const model = selectedRow.value
  if (!model) return null
  if (key === 'net_pnl_total') return textValue(cvMetrics(model).net_pnl_total)
  return null
}

/* -------------------------------------------------------------- mutations */

const validateModel = useValidateModel()
const approveModel = useApproveModel()
const setChampion = useSetPaperChampion()
const suspendModel = useSuspendModel()

const actionError = ref<ApiError | null>(null)
const validationReport = ref<ModelValidationReport | null>(null)
const actionNotice = ref('')

function handleActionError(error: unknown): void {
  actionError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
}

function runValidate(): void {
  const id = selectedId.value
  if (!id) return
  actionError.value = null
  actionNotice.value = ''
  validateModel.mutate(
    { modelId: id },
    {
      onSuccess: (report) => {
        validationReport.value = report
        if (!report.passed) {
          tasks.notifyWarn('Проверка не пройдена', 'Смотрите список проверок ниже.')
        } else {
          tasks.notifySuccess('Модель проверена', 'Отчёт о проверке обновлён.')
        }
      },
      onError: (error) => handleActionError(error),
    },
  )
}

function runApprove(): void {
  const id = selectedId.value
  if (!id) return
  actionError.value = null
  actionNotice.value = ''
  approveModel.mutate(
    {
      modelId: id,
    },
    {
      onSuccess: () => {
        actionNotice.value = 'Модель допущена к виртуальной торговле; запись добавлена в журнал решений.'
        tasks.notifySuccess('Модель допущена к виртуальной торговле', 'Запись добавлена в журнал решений.')
      },
      onError: (error) => handleActionError(error),
    },
  )
}

function runSetChampion(): void {
  const id = selectedId.value
  if (!id) return
  actionError.value = null
  actionNotice.value = ''
  setChampion.mutate(
    { modelId: id },
    {
      onSuccess: () => {
  actionNotice.value = 'Модель назначена ведущей; предыдущая ведущая снята с роли.'
  tasks.notifySuccess('Модель назначена ведущей', 'Новые виртуальные заявки идут через неё.')
      },
      onError: (error) => handleActionError(error),
    },
  )
}

/* ------------------------------------------------------------- suspend dialog */

const suspendOpen = ref(false)
const suspendReason = ref('')
const suspendError = computed(() => {
  if (suspendReason.value.trim().length >= 8) return ''
  return 'Причина приостановки обязательна (минимум 8 символов).'
})

function openSuspend(): void {
  suspendReason.value = ''
  suspendOpen.value = true
}

function confirmSuspend(): void {
  const id = selectedId.value
  if (!id || suspendError.value) return
  actionError.value = null
  actionNotice.value = ''
  suspendModel.mutate(
    { modelId: id, reason: suspendReason.value.trim() },
    {
      onSuccess: () => {
        suspendOpen.value = false
        actionNotice.value = 'Модель приостановлена; она больше не участвует в виртуальной торговле.'
        tasks.notifyWarn('Модель приостановлена', 'Она больше не участвует в виртуальной торговле.')
      },
      onError: (error) => {
        handleActionError(error)
        suspendOpen.value = false
      },
    },
  )
}

/* ------------------------------------------------------------- derived ---- */

const approvalHistory = computed<ModelApproval[]>(() => {
  const list = selectedRow.value?.approvals ?? []
  return [...list].sort((a, b) => (a.created_at < b.created_at ? 1 : -1))
})

const checks = computed(() => validationReport.value?.checks ?? [])
const reportBlockers = computed(() => validationReport.value?.blockers ?? [])
const reportWarnings = computed(() => validationReport.value?.warnings ?? [])
const selectedWarnings = computed(() => selectedRow.value?.warnings ?? [])

/** Full trading report of the selected model's held-out window, when stored. */
const selectedReport = computed<Record<string, any> | null>(() => {
  const metrics = selectedRow.value?.metrics as Record<string, any> | undefined
  const test = metrics?.test
  if (!test || typeof test !== 'object') return null
  const report = (test as Record<string, any>).report
  return report && typeof report === 'object' ? (report as Record<string, any>) : null
})

const canValidate = computed(
  () =>
    Boolean(selectedId.value) &&
    !validateModel.isPending.value &&
    !isSuspendedSelected.value,
)
const canApprove = computed(
  () =>
    Boolean(selectedId.value) &&
    !approveModel.isPending.value &&
    !isSuspendedSelected.value &&
    selectedRow.value?.status !== 'paper_champion',
)
const canChampion = computed(
  () =>
    Boolean(selectedId.value) &&
    isApprovedSelected.value &&
    !isChampionSelected.value &&
    !isSuspendedSelected.value &&
    !setChampion.isPending.value,
)

const approveBlockReason = computed(() => {
  const model = selectedRow.value
  if (!model) return 'Модель не выбрана'
  if (isSuspended(model)) return 'Приостановленную модель нельзя допустить повторно'
    if (model.status === 'paper_champion') return 'Модель уже ведущая'
  return ''
})

const validateBlockReason = computed(() => {
  if (!selectedId.value) return 'Модель не выбрана'
  if (isSuspendedSelected.value) return 'Приостановленную модель не проверяют'
  return ''
})

const championBlockReason = computed(() => {
  const model = selectedRow.value
  if (!model) return 'Модель не выбрана'
  if (isChampionSelected.value) return 'Модель уже является ведущей'
  if (isSuspendedSelected.value) return 'Приостановленную модель нельзя назначить ведущей'
  if (!isApprovedSelected.value) return 'Сначала допустите модель к виртуальной торговле'
  return ''
})

const suspendBlockReason = computed(() => {
  const model = selectedRow.value
  if (!model) return 'Модель не выбрана'
  if (isSuspendedSelected.value) return 'Модель уже приостановлена'
  if (model.status === 'candidate') return 'Кандидат ещё не допущен — приостанавливать нечего'
  return ''
})

function refreshAll(): void {
  void models.refetch()
  void selectedModel.refetch()
}

watch(selectedId, () => {
  actionError.value = null
  actionNotice.value = ''
  validationReport.value = null
  suspendOpen.value = false
})
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Исследования</p>
        <h1>Модели</h1>
        <p class="page-head__lead">
          Сравнение обученных моделей и управление допуском. Допуск открывает только
          виртуальную торговлю; причина приостановки берётся из журнала решений.
        </p>
      </div>
      <div class="page-head__actions">
        <Select
          v-model="statusFilter"
          :options="STATUS_OPTIONS"
          option-label="label"
          option-value="value"
          :aria-label="'Фильтр по статусу модели'"
          class="models__filter"
        />
        <Button
          :aria-label="'Обновить список моделей'"
          severity="secondary"
          size="small"
          :loading="models.isFetching.value"
          @click="refreshAll"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <RetryPanel
      v-if="models.isError.value"
      :error="models.error.value"
      title="Каталог моделей недоступен"
      @retry="models.refetch()"
    />

    <SkeletonBlock v-else-if="models.isPending.value" :lines="6" />

    <EmptyState
      v-else-if="modelRows.length === 0"
      title="Моделей пока нет"
      description="Обучите первую модель в лаборатории: после успешного эксперимента модель появится здесь как кандидат."
      action-label="В лабораторию"
      @action="router.push({ name: 'lab' })"
    />

    <template v-else>
      <!-- ------------------------------------------------ infographics -->
      <div class="models__visuals">
        <GlassPanel label="Статусы моделей">
          <DonutChart
            :segments="statusSegments"
            :center-value="String(modelRows.length)"
            center-label="моделей"
            :description="'Распределение моделей по статусам'"
            :height="144"
          />
        </GlassPanel>
        <GlassPanel label="Чистый P&amp;L по моделям">
          <BarChart
            v-if="pnlBars.length > 0"
            :items="pnlBars"
            :description="'Чистый результат моделей за контрольный период, ₽'"
            :height="160"
            :label-width="150"
            signed
          />
          <p v-else class="u-muted models__visual-note">
            Метрики P&amp;L пока не рассчитаны ни для одной модели.
          </p>
        </GlassPanel>
      </div>

      <!-- -------------------------------------------------- comparison -->
      <GlassPanel label="Сравнение моделей" flush>
        <div class="models__table-head">
          <p class="u-muted models__table-caption">
            Метрики — контрольный период, если он рассчитан; иначе средние по проверкам.
            Источник указан в карточке модели.
          </p>
          <Tag
            :value="`${filteredRows.length} из ${modelRows.length}`"
            severity="secondary"
          />
        </div>

        <EmptyState
          v-if="filteredRows.length === 0"
          title="Под фильтр не попала ни одна модель"
          description="Сбросьте фильтр по статусу, чтобы увидеть все модели."
          compact
        />

        <DataTable
          v-else
          :value="filteredRows"
          size="small"
          data-key="model_id"
          scrollable
          scroll-height="380px"
          class="models__table"
          selection-mode="single"
          :selection="selectedRow"
          @update:selection="(value) => value && selectModel(value.model_id)"
        >
          <Column frozen header="Модель" style="min-width: 210px">
            <template #body="{ data }">
              <div class="models__name-cell">
                <button type="button" class="models__name" @click="selectModel(data.model_id)">
                  {{ data.name }}
                </button>
                <span class="u-muted models__algo">
                  {{ modelMeta(data) }}
                </span>
              </div>
            </template>
          </Column>

          <Column header="Статус" style="min-width: 150px">
            <template #body="{ data }">
              <div class="models__status">
                <StatusIndicator :status="data.status" size="sm" />
                <Tag v-if="isChampion(data)" value="ведущая" severity="success" />
              </div>
            </template>
          </Column>

          <Column
            v-for="metric in COMPARE_METRICS"
            :key="metric.key"
            :header="metric.label"
            style="min-width: 118px"
          >
            <template #body="{ data }">
              <template v-if="metric.format === 'money'">
                <MoneyText :value="metricMoney(data, metric.key)" size="sm" signed />
              </template>
              <template v-else-if="metric.format === 'percent'">
                <PercentText :value="metricNumber(data, metric.key)" size="sm" :tone="false" />
              </template>
              <template v-else-if="metric.format === 'multiple'">
                <span class="u-tabular">
                  {{
                    metricNumber(data, metric.key) === null
                      ? '—'
                      : formatMultiple(Number(metricNumber(data, metric.key)))
                  }}
                </span>
              </template>
              <template v-else-if="metric.format === 'count'">
                <span class="u-tabular">
                  {{
                    metricNumber(data, metric.key) === null
                      ? '—'
                      : formatInteger(Number(metricNumber(data, metric.key)))
                  }}
                </span>
              </template>
              <template v-else>
                <span class="u-tabular">
                  {{
                    metricNumber(data, metric.key) === null
                      ? '—'
                      : formatNumber(Number(metricNumber(data, metric.key)), 3)
                  }}
                </span>
              </template>
            </template>
          </Column>

          <Column header="Создана" style="min-width: 150px">
            <template #body="{ data }">
              <FreshnessIndicator :at="data.created_at" compact />
            </template>
          </Column>
        </DataTable>
      </GlassPanel>

      <!-- --------------------------------------------------- detail pane -->
      <div class="panes-2">
        <div class="u-stack">
          <GlassPanel label="Выбранная модель">
            <RetryPanel
              v-if="selectedModel.isError.value"
              :error="selectedModel.error.value"
              compact
              title="Детали модели недоступны"
              @retry="selectedModel.refetch()"
            />
            <SkeletonBlock v-else-if="selectedModel.isPending.value" :lines="5" />

            <template v-else-if="selectedRow">
              <div class="detail__head">
                <div>
                  <h2 class="detail__name">{{ selectedRow.name }}</h2>
                  <p class="u-muted detail__meta">
                    {{ modelMeta(selectedRow) }}
                  </p>
                </div>
                <StatusIndicator
                  :status="selectedRow.status"
                  :label="statusLabel(selectedRow.status)"
                />
              </div>

              <div class="detail__badges">
                <Tag
                  v-if="selectedRow.checkpoint_kind"
                  :value="`вид сохранения: ${CHECKPOINT_LABELS[selectedRow.checkpoint_kind] ?? 'обычное'}`"
                  severity="secondary"
                />
                <Tag
                  :value="`метрики: ${metricPair.source === 'test' ? 'контрольный период' : metricPair.source === 'cv' ? 'среднее по проверкам' : 'нет'}`"
                  severity="secondary"
                />
              </div>

              <p v-if="selectedSuspendReason" class="detail__suspend">
                <ShieldAlert :size="14" aria-hidden="true" />
                <span>Причина приостановки: {{ selectedSuspendReason }}</span>
              </p>

              <div class="detail__kpis">
                <div class="detail__kpi">
                  <span class="u-muted">
                    Чистый P&amp;L ({{ metricPair.source === 'test' ? 'контрольный период' : 'среднее по проверкам' }})
                  </span>
                  <MoneyText :value="metricMoney(selectedRow, 'net_pnl')" size="md" signed />
                </div>
                <div class="detail__kpi">
                  <span class="u-muted">Макс. просадка</span>
                  <PercentText :value="metricNumber(selectedRow, 'max_drawdown')" size="md" />
                </div>
                <div class="detail__kpi">
                  <span class="u-muted">Корреляция Спирмена</span>
                  <span class="u-tabular detail__kpi-num">
                    {{
                      metricNumber(selectedRow, 'spearman') === null
                        ? '—'
                        : formatNumber(Number(metricNumber(selectedRow, 'spearman')), 3)
                    }}
                  </span>
                </div>
                <div class="detail__kpi">
                  <span class="u-muted">Сделок</span>
                  <span class="u-tabular detail__kpi-num">
                    {{ metricNumber(selectedRow, 'trade_count') ?? '—' }}
                  </span>
                </div>
              </div>

              <div v-if="testEquity.length > 0" class="detail__chart">
                <h3 class="detail__chart-title">Кривая капитала за контрольный период</h3>
                <EquityChart
                  :points="testEquity"
                  :height="220"
                  :show-benchmark="false"
                  :show-segments="false"
                  :x-label="(point) => `шаг ${point.at}`"
                />
                <DrawdownChart :points="testEquity" :height="140" :x-label="(point) => `шаг ${point.at}`" />
              </div>

              <div v-if="selectedReport" class="detail__report">
                <h3 class="detail__chart-title">Как торговала модель</h3>
                <dl class="detail__kv">
                  <div class="detail__kv-row">
                    <dt>Комиссия брокера</dt>
                    <dd class="u-tabular">
                      {{ formatMoney(selectedReport.costs?.commission_rub, 'RUB', 2) }}
                      <span class="u-muted">· {{ formatNumber(Number(selectedReport.costs?.commission_bps ?? 0), 2) }} б.п.</span>
                    </dd>
                  </div>
                  <div class="detail__kv-row">
                    <dt>Проскальзывание</dt>
                    <dd class="u-tabular">
                      {{ formatMoney(selectedReport.costs?.slippage_rub, 'RUB', 2) }}
                      <span class="u-muted">· {{ formatNumber(Number(selectedReport.costs?.slippage_bps ?? 0), 2) }} б.п.</span>
                    </dd>
                  </div>
                  <div class="detail__kv-row">
                    <dt>Всего расходов</dt>
                    <dd class="u-tabular">{{ formatMoney(selectedReport.costs?.total_rub, 'RUB', 2) }}</dd>
                  </div>
                  <div class="detail__kv-row">
                    <dt>Оборот к капиталу</dt>
                    <dd class="u-tabular">
                      {{ selectedReport.summary?.turnover == null ? '—' : formatMultiple(Number(selectedReport.summary.turnover)) }}
                    </dd>
                  </div>
                  <div class="detail__kv-row">
                    <dt>Дней со сделками</dt>
                    <dd class="u-tabular">{{ selectedReport.behaviour?.days_traded ?? '—' }}</dd>
                  </div>
                  <div class="detail__kv-row">
                    <dt>Среднее удержание, баров</dt>
                    <dd class="u-tabular">
                      {{
                        selectedReport.behaviour?.holding_bars?.average_bars == null
                          ? '—'
                          : formatNumber(
                              Number(selectedReport.behaviour.holding_bars.average_bars),
                              1,
                            )
                      }}
                    </dd>
                  </div>
                  <div class="detail__kv-row">
                    <dt>Средняя доля в рынке</dt>
                    <dd class="u-tabular">
                      {{
                        selectedReport.behaviour?.exposure == null
                          ? '—'
                          : formatPercent(selectedReport.behaviour.exposure, { decimals: 1 })
                      }}
                    </dd>
                  </div>
                </dl>

                <ul v-if="(selectedReport.gaps ?? []).length > 0" class="check__list check__list--warn">
                  <li v-for="(gap, index) in selectedReport.gaps" :key="`gap-${index}`">{{ gap }}</li>
                </ul>
              </div>

              <Message v-if="!testAvailable(selectedRow)" severity="info" :closable="false">
                Контрольный период не рассчитан{{ metricPair.testReason ? `: ${metricPair.testReason}` : '' }}.
                Показаны средние по проверкам — это менее строгая оценка, чем контрольный период.
              </Message>

              <Message
                v-for="(warning, index) in selectedWarnings"
                :key="`model-warn-${index}`"
                severity="warn"
                :closable="false"
              >
                {{ warning }}
              </Message>

              <dl class="detail__kv">
                <div class="detail__kv-row">
                  <dt>Обучена</dt>
                  <dd>{{ formatDateTime(selectedRow.created_at) }}</dd>
                </div>
                <div class="detail__kv-row">
                  <dt>Обновлена</dt>
                  <dd>{{ formatDateTime(selectedRow.updated_at) }}</dd>
                </div>
                <div class="detail__kv-row">
                  <dt>Признаков в сохранённой модели</dt>
                  <dd class="u-tabular">{{ selectedRow.checkpoint?.features?.length ?? 0 }}</dd>
                </div>
                <div class="detail__kv-row">
                  <dt>Веса сохранены</dt>
                  <dd>{{ selectedRow.checkpoint?.has_weights ? 'да' : 'нет' }}</dd>
                </div>
              </dl>

              <p v-if="selectedRow.checkpoint?.note" class="u-muted detail__note">
                {{ selectedRow.checkpoint.note }}
              </p>

              <div class="detail__actions">
                <Button
                  label="Проверить модель"
                  severity="secondary"
                  size="small"
                  :loading="validateModel.isPending.value"
                  :disabled="!canValidate"
                  :aria-describedby="validateBlockReason ? 'validate-block-reason' : undefined"
                  @click="runValidate"
                >
                  <template #icon><ShieldCheck :size="14" aria-hidden="true" /></template>
                </Button>
                <Button
                  label="Сравнить в лаборатории"
                  severity="secondary"
                  text
                  size="small"
                  @click="router.push({ name: 'lab' })"
                >
                  <template #icon><GitCompare :size="14" aria-hidden="true" /></template>
                </Button>
                <Button
                  label="Приостановить"
                  severity="danger"
                  outlined
                  size="small"
                  :loading="suspendModel.isPending.value"
                  :disabled="Boolean(suspendBlockReason) || suspendModel.isPending.value"
                  :aria-describedby="suspendBlockReason ? 'suspend-block-reason' : undefined"
                  @click="openSuspend"
                >
                  <template #icon><Ban :size="14" aria-hidden="true" /></template>
                </Button>
              </div>
              <p v-if="validateBlockReason" id="validate-block-reason" class="approve__block-reason">
                {{ validateBlockReason }}
              </p>
              <p v-if="suspendBlockReason" id="suspend-block-reason" class="approve__block-reason">
                {{ suspendBlockReason }}
              </p>
            </template>

            <EmptyState
              v-else
              title="Модель не выбрана"
              description="Выберите строку в таблице сравнения."
              compact
            />
          </GlassPanel>

          <!-- CV aggregate -->
          <GlassPanel v-if="cvRows.length > 0" label="Средние по проверкам">
            <dl class="cv">
              <div v-for="row in cvRows" :key="row.key" class="cv__row">
                <dt>{{ row.label }}</dt>
                <dd>
                  <MoneyText
                    v-if="row.kind === 'money'"
                    :value="cvMoney(row.key)"
                    size="sm"
                    signed
                  />
                  <PercentText
                    v-else-if="row.kind === 'percent'"
                    :value="row.value"
                    size="sm"
                    :tone="false"
                  />
                  <span v-else-if="row.kind === 'multiple'" class="u-tabular">
                    {{ formatMultiple(row.value) }}
                  </span>
                  <span v-else class="u-tabular">{{ formatNumber(row.value, 3) }}</span>
                </dd>
              </div>
            </dl>
            <p class="u-muted detail__note">
              Средние по проверкам, худшая просадка — среди проверок. Это не то же
              самое, что контрольный период.
            </p>
          </GlassPanel>

          <!-- validation report -->
          <GlassPanel v-if="validationReport" label="Отчёт о проверке">
            <div class="report__head">
              <StatusIndicator
                :status="validationReport.passed ? 'ok' : 'failed'"
                :label="validationReport.passed ? 'Проверка пройдена' : 'Проверка не пройдена'"
              />
              <FreshnessIndicator :at="validationReport.validated_at" label="проверено" compact />
            </div>

            <ul v-if="checks.length > 0" class="report__list">
              <li v-for="check in checks" :key="check.name" class="report__item">
                <component
                  :is="check.passed ? CircleCheck : CircleX"
                  :size="13"
                  :class="check.passed ? 'u-positive' : 'u-negative'"
                  aria-hidden="true"
                />
                <span class="report__name">{{ check.name }}</span>
                <span v-if="check.detail" class="u-muted report__detail">{{ check.detail }}</span>
              </li>
            </ul>
            <p v-else class="u-muted report__empty">Сервер не вернул отдельные проверки.</p>

            <div v-if="reportBlockers.length > 0" class="report__section">
              <h3 class="report__section-title">
                <CircleX :size="13" aria-hidden="true" class="u-negative" /> Блокеры
              </h3>
              <ul class="report__bullets">
                <li v-for="(item, index) in reportBlockers" :key="`blocker-${index}`">{{ item }}</li>
              </ul>
            </div>

            <div v-if="reportWarnings.length > 0" class="report__section">
              <h3 class="report__section-title">
                <Info :size="13" aria-hidden="true" class="u-muted" /> Предупреждения
              </h3>
              <ul class="report__bullets">
                <li v-for="(item, index) in reportWarnings" :key="`warning-${index}`">{{ item }}</li>
              </ul>
            </div>

            <p v-if="validationReport.note" class="u-muted report__empty">
              {{ validationReport.note }}
            </p>
          </GlassPanel>
        </div>

        <div class="u-stack">
          <!-- approval -->
          <GlassPanel label="Допуск к виртуальной торговле">
            <p class="approve__hint u-muted">
              Допуск открывает модели виртуальную торговлю. Живая торговля этим
              действием не открывается.
            </p>

            <div v-if="!selectedRow" class="u-muted approve__empty">
              Выберите модель, чтобы допустить её.
            </div>

            <template v-else>
              <div v-if="selectedRow.status === 'candidate'" class="approve__note">
                <ShieldCheck :size="14" aria-hidden="true" />
                <span>
                  Модель ещё не проверена. Нажмите «Проверить модель» перед допуском — так
                  в журнале появится отчёт.
                </span>
              </div>

              <div
                v-else-if="selectedRow.status === 'rejected'"
                class="approve__note approve__note--danger"
              >
                <ShieldAlert :size="14" aria-hidden="true" />
                <span>
                  Модель отклонена проверкой: сервер не позволит допустить её без повторной
                  проверки.
                </span>
              </div>

              <div class="approve__actions">
                <Button
                  label="Допустить"
                  :loading="approveModel.isPending.value"
                  :disabled="!canApprove"
                  :aria-describedby="approveBlockReason ? 'approve-block-reason' : undefined"
                  @click="runApprove"
                >
                  <template #icon><ShieldCheck :size="14" aria-hidden="true" /></template>
                </Button>
                <Button
      label="Назначить ведущей"
                  severity="secondary"
                  :loading="setChampion.isPending.value"
                  :disabled="!canChampion"
                  :aria-describedby="championBlockReason ? 'champion-block-reason' : undefined"
                  @click="runSetChampion"
                >
                  <template #icon><Trophy :size="14" aria-hidden="true" /></template>
                </Button>
              </div>

              <p v-if="approveBlockReason" id="approve-block-reason" class="approve__block-reason">
                {{ approveBlockReason }}
              </p>
              <p v-if="championBlockReason" id="champion-block-reason" class="approve__block-reason">
                {{ championBlockReason }}
              </p>
            </template>

            <div v-if="actionError" class="approve__alert" role="alert">
              <Message severity="error" :closable="false">
                <strong>Действие не выполнено.</strong> {{ actionError.message }}
                <ul v-if="actionError.fieldErrors.length" class="approve__field-errors">
                  <li v-for="field in actionError.fieldErrors" :key="field.field">
                    <code>{{ field.field }}</code> — {{ field.message }}
                  </li>
                </ul>
              </Message>
            </div>

            <Message v-if="actionNotice" severity="success" :closable="false" class="approve__notice">
              {{ actionNotice }}
            </Message>
          </GlassPanel>

          <!-- approval history -->
          <GlassPanel label="Журнал допусков">
            <div class="u-row u-row--nowrap">
              <h2 class="u-grow">История допусков</h2>
              <FileText :size="14" aria-hidden="true" class="u-muted" />
            </div>

            <EmptyState
              v-if="approvalHistory.length === 0"
              title="Допусков ещё не было"
              description="Допуски, назначения чемпионом и приостановки появятся здесь."
              compact
            />

            <ul v-else class="history">
              <li
                v-for="entry in approvalHistory"
                :key="entry.approval_id ?? `${entry.created_at}-${entry.actor}`"
                class="history__item"
              >
                <div class="history__head">
                  <StatusIndicator
                    :status="entry.approved ? 'ok' : 'failed'"
                    :label="
                      entry.approved
                        ? 'одобрено'
                        : entry.kind === 'suspend'
                          ? 'приостановка'
                          : 'отклонено'
                    "
                    size="sm"
                  />
                  <Tag v-if="entry.kind" :value="APPROVAL_KIND_LABELS[entry.kind] ?? 'решение'" severity="secondary" />
                  <span class="u-muted history__time">{{ formatDateTime(entry.created_at) }}</span>
                </div>
              </li>
            </ul>
          </GlassPanel>
        </div>
      </div>
    </template>

    <!-- --------------------------------------------------- suspend dialog -->
    <Dialog
      v-model:visible="suspendOpen"
      modal
      header="Приостановить модель"
      :style="{ width: 'min(460px, 94vw)' }"
    >
      <div class="suspend">
        <p class="u-muted">
          Модель перестанет участвовать в виртуальной торговле. Уже открытые позиции не
          закрываются автоматически — проверьте портфель в терминале.
        </p>
        <label class="approve__label" for="suspend-reason">Причина приостановки</label>
        <Textarea
          id="suspend-reason"
          v-model="suspendReason"
          rows="3"
          maxlength="500"
          placeholder="Например: просадка превысила допустимый уровень"
          :invalid="Boolean(suspendError)"
          aria-describedby="suspend-reason-hint"
          class="approve__control"
        />
        <p id="suspend-reason-hint" class="approve__hint u-muted">
          Обязательное поле: без причины приостановка не отправится.
        </p>
        <p v-if="suspendError" class="approve__error">{{ suspendError }}</p>
      </div>

      <template #footer>
        <Button label="Отмена" severity="secondary" text @click="suspendOpen = false" />
        <Button
          label="Приостановить"
          severity="danger"
          :loading="suspendModel.isPending.value"
          :disabled="Boolean(suspendError)"
          @click="confirmSuspend"
        >
          <template #icon><Ban :size="14" aria-hidden="true" /></template>
        </Button>
      </template>
    </Dialog>
  </div>
</template>

<style scoped>
.models__visuals {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.25fr);
  gap: 12px;
  align-items: stretch;
}

.models__visual-note {
  font-size: 11px;
  line-height: 1.5;
  margin: 0;
}

@media (max-width: 1023px) {
  .models__visuals {
    grid-template-columns: minmax(0, 1fr);
  }
}
.models__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.models__head-actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.models__filter {
  min-width: 170px;
}

.models__title {
  font-size: var(--font-20);
}

.models__subtitle {
  font-size: var(--font-12);
  max-width: 78ch;
  line-height: 1.5;
  margin-top: 2px;
}

.models__table-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
  padding: var(--space-3) var(--space-4) var(--space-2);
}

.models__table-caption {
  font-size: 11px;
  line-height: 1.4;
  max-width: 72ch;
}

.models__table {
  font-size: var(--font-12);
}

.models__table :deep(.p-datatable-tbody > tr) {
  cursor: pointer;
}

.models__name-cell {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
}

.models__name {
  background: none;
  border: 0;
  padding: 0;
  font: inherit;
  font-weight: 600;
  color: var(--text);
  cursor: pointer;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.models__name:hover {
  color: var(--primary);
  text-decoration: underline;
}

.models__algo {
  font-size: 10px;
}

.models__status {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}

.detail__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.detail__name {
  font-size: var(--font-16);
}

.detail__meta {
  font-size: 11px;
  margin-top: 2px;
  overflow-wrap: anywhere;
}

.detail__badges {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.detail__suspend {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  font-size: 11px;
  color: var(--negative);
  background: var(--negative-soft);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  line-height: 1.45;
}

.detail__kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
  padding: var(--space-2) 0;
  border-top: 1px solid var(--border);
  border-bottom: 1px solid var(--border);
}

.detail__kpi {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
  min-width: 0;
}

.detail__chart {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.detail__chart-title {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.detail__kpi-num {
  font-size: var(--font-16);
  font-weight: 600;
}

.detail__kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.detail__kv-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
}

.detail__kv-row dt {
  color: var(--muted);
}

.detail__kv-row dd {
  margin: 0;
  text-align: right;
  overflow-wrap: anywhere;
}

.detail__note {
  font-size: 10px;
  line-height: 1.45;
}

.detail__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.cv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.cv__row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
  padding-block: 1px;
  border-bottom: 1px dashed var(--border);
}

.cv__row:last-child {
  border-bottom: 0;
}

.cv__row dt {
  color: var(--muted);
}

.cv__row dd {
  margin: 0;
  text-align: right;
  overflow-wrap: anywhere;
}

.report__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin-bottom: var(--space-2);
}

.report__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
}

.report__item {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  padding-block: 1px;
  min-width: 0;
}

.report__name {
  font-weight: 500;
}

.report__detail {
  margin-inline-start: auto;
  text-align: right;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 55%;
}

.report__empty {
  font-size: 11px;
}

.report__section {
  margin-top: var(--space-2);
}

.report__section-title {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  font-weight: 600;
  margin-bottom: 2px;
}

.report__bullets {
  margin: 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
  line-height: 1.45;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.approve__hint {
  font-size: 10px;
  line-height: 1.45;
  margin-top: 1px;
}

.approve__empty {
  font-size: 11px;
}

.approve__field {
  display: flex;
  flex-direction: column;
  gap: 2px;
  margin-bottom: var(--space-3);
}

.approve__label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.approve__control {
  width: 100%;
}

.approve__error {
  font-size: 11px;
  color: var(--negative);
  line-height: 1.4;
}

.approve__note {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  background: var(--warning-soft);
  color: var(--warning);
  font-size: 11px;
  line-height: 1.45;
  margin-bottom: var(--space-2);
}

.approve__note--danger {
  background: var(--negative-soft);
  color: var(--negative);
}

.approve__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.approve__block-reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.4;
  margin-top: var(--space-2);
}

.approve__alert {
  margin-top: var(--space-3);
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.approve__notice {
  margin-top: var(--space-3);
}

.approve__field-errors {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
}

.history {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.history__item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  font-size: 11px;
}

.history__head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.history__time {
  margin-inline-start: auto;
  font-size: 10px;
}

.suspend {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.suspend > p {
  font-size: var(--font-12);
  line-height: 1.5;
}

@media (max-width: 599px) {
  .detail__kpis {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
