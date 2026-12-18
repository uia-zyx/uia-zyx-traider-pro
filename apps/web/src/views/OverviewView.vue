<script setup lang="ts">
/**
 * Overview.
 *
 * Every widget loads independently: one failing endpoint must never blank the
 * whole page (spec §"Обзор": «независимые ошибки виджетов»). Each card owns its
 * own skeleton, error and retry.
 */
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import Button from 'primevue/button'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import {
  ArrowRight,
  FlaskConical,
  Funnel,
  ChartCandlestick,
  Database,
  RefreshCw,
  Clock,
} from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import DonutChart from '@/components/charts/DonutChart.vue'
import BarChart from '@/components/charts/BarChart.vue'
import MetricCard from '@/components/ui/MetricCard.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import JobProgress from '@/components/domain/JobProgress.vue'
import { jobKindLabel } from '@/lib/jobKinds'
import {
  useAccounts,
  useAccountSummaries,
  useActiveJobs,
  useCacheStats,
  useMarketStatus,
  useModels,
  useResearchProtocol,
  useResearchVerdicts,
  useScreenerRuns,
} from '@/api/queries'
import { useContextStore } from '@/stores/context'
import {
  formatBytes,
  formatDateTime,
  formatInteger,
  formatMoney,
  formatRatio,
} from '@/lib/format'

const router = useRouter()
const context = useContextStore()

const market = useMarketStatus({ refetchInterval: 60_000 })
const jobs = useActiveJobs({ refetchInterval: 15_000 })
const models = useModels()
const accounts = useAccounts()
const summaries = useAccountSummaries()
const cache = useCacheStats()
const screener = useScreenerRuns()

/* ---- market ---------------------------------------------------------- */

const marketStatus = computed(() => market.data.value?.status ?? 'неизвестно')
const marketStatusLabel = computed(() => {
  if (marketStatus.value === 'ok') return 'данные актуальны'
  if (marketStatus.value === 'stale') return 'данные устарели'
  return marketStatus.value === 'неизвестно' ? 'неизвестно' : 'есть замечания'
})

/** Russian names for screener presets (the server returns a code). */
const SCREENER_PRESET_LABELS: Record<string, string> = {
  balanced: 'Сбалансированный',
  volatile: 'Высокая волатильность',
  liquid: 'Ликвидные',
  intraday: 'Внутридневной',
  scalp: 'Скальпинг',
}

function presetLabel(value: string | null | undefined): string {
  if (!value) return '—'
  return SCREENER_PRESET_LABELS[value] ?? '—'
}
const marketReasons = computed(() => market.data.value?.reasons ?? [])
const lastClosedBarAt = computed(() => market.data.value?.last_closed_bar_at ?? null)
const catalogUpdatedAt = computed(() => market.data.value?.catalog.updated_at ?? null)
const instrumentsCount = computed(() => market.data.value?.catalog.instruments ?? null)
const coverageLastDay = computed(() => market.data.value?.coverage.last_day ?? null)
const sourceDelay = computed(() => market.data.value?.source_delay_seconds ?? null)
const autoRefresh = computed(() => market.data.value?.auto_refresh_enabled ?? false)
const pendingSync = computed(() => market.data.value?.pending_sync ?? null)

/* ---- jobs ------------------------------------------------------------ */

const activeJobs = computed(() => jobs.data.value?.items ?? [])
const runningJobs = computed(() =>
  activeJobs.value.filter((job) => job.status === 'running' || job.status === 'queued'),
)

/* ---- models ---------------------------------------------------------- */

const modelItems = computed(() => models.data.value?.items ?? [])
const approvedModels = computed(() =>
  modelItems.value.filter(
    (model) => model.status === 'approved_paper' || model.status === 'paper_champion',
  ),
)
const championModel = computed(
  () => modelItems.value.find((model) => model.status === 'paper_champion') ?? null,
)

/* ---- accounts -------------------------------------------------------- */

const accountItems = computed(() => accounts.data.value?.items ?? [])
const paperAccounts = computed(() => accountItems.value.filter((account) => account.kind === 'paper'))
const summaryItems = computed(() => summaries.data.value?.items ?? [])
const summaryByAccount = computed(() => {
  const map = new Map<string, (typeof summaryItems.value)[number]>()
  for (const item of summaryItems.value) map.set(item.account_id, item)
  return map
})

/**
 * One working virtual account. Prefer the context choice; otherwise the
 * canonical «Виртуальный счёт», otherwise the first paper account. The screen
 * never sums several accounts into one capital figure.
 */
const selectedAccount = computed(() => {
  const papers = paperAccounts.value
  if (papers.length === 0) return null
  return (
    papers.find((account) => account.name === 'Виртуальный счёт') ??
    papers.find((account) => account.account_id === context.accountId) ??
    papers[0] ??
    null
  )
})

const primaryEquity = computed(() => {
  const account = selectedAccount.value
  if (!account) return null
  const summary = summaryByAccount.value.get(account.account_id)
  if (!summary) return null
  const numeric = Number(summary.equity)
  if (!Number.isFinite(numeric)) return null
  return { currency: summary.currency || account.currency || 'RUB', total: numeric, count: 1 }
})

const equityUnavailableReason = computed(() => {
  if (summaries.isError.value) return 'Сводка по счёту недоступна'
  if (paperAccounts.value.length === 0) return 'Виртуальный счёт ещё не создан'
  if (primaryEquity.value === null) return 'Нет рассчитанного капитала'
  return undefined
})

function accountEquity(accountId: string, fallbackCash: string): string {
  return summaryByAccount.value.get(accountId)?.equity ?? fallbackCash
}

/* ---- research protocol / verdicts ------------------------------------ */

const protocol = useResearchProtocol()
const verdicts = useResearchVerdicts()

const historyAssessment = computed(() => protocol.data.value?.history ?? null)
const protocolAttempts = computed(() => protocol.data.value?.attempts ?? null)
const verdictBlocks = computed(() => {
  const data = verdicts.data.value
  if (!data) return []
  return [
    { key: 'correctness', title: 'Корректность расчёта', block: data.correctness },
    { key: 'goal', title: 'Цель за период', block: data.goal },
    { key: 'paper', title: 'Готовность к бумажной торговле', block: data.paper_readiness },
  ]
})

/** Verdict tone: a pass is positive, a fail is negative, unknown is neutral. */
function verdictTone(verdict: string | undefined): string {
  if (verdict === 'pass') return 'positive'
  if (verdict === 'fail') return 'negative'
  return 'warning'
}

const goalTargetLabel = computed(() => {
  const goal = verdicts.data.value?.target
  if (!goal) return 'более 100 % за 6 месяцев'
  return `более ${Math.round(goal.return_fraction * 100)} % за ${goal.months} мес.`
})

const netResultLabel = computed(() => {
  const value = verdicts.data.value?.net_pnl_pct
  if (value === null || value === undefined) return '—'
  return `${(value * 100).toFixed(2)} %`
})

/* ---- cache ----------------------------------------------------------- */

const cacheTotal = computed(() => cache.data.value?.total_bytes ?? null)
const cacheHitRate = computed(() => cache.data.value?.hit_rate ?? null)
const cacheHits = computed(() => cache.data.value?.hits ?? 0)
const cacheMisses = computed(() => cache.data.value?.misses ?? 0)

/* ---- screener -------------------------------------------------------- */

const lastScreenerRun = computed(() => screener.data.value?.items?.[0] ?? null)
const screenerCandidates = computed(() => lastScreenerRun.value?.results ?? [])
const screenerError = computed(() => lastScreenerRun.value?.error ?? null)

function candidateLabel(candidate: { secid?: string; instrument_id: string }): string {
  return candidate.secid || candidate.instrument_id
}

/* ---- infographics ---------------------------------------------------- */

const modelStatusSegments = computed(() => {
  const counts = new Map<string, number>()
  for (const model of modelItems.value) {
    const status = model.status || 'unknown'
    counts.set(status, (counts.get(status) ?? 0) + 1)
  }
  return [...counts.entries()].map(([status, value]) => ({
    label: statusLabel(status),
    value,
  }))
})

function statusLabel(status: string): string {
  const labels: Record<string, string> = {
    candidate: 'Кандидат',
    validated: 'Проверена',
    approved_paper: 'Допущена к виртуальной торговле',
    paper_champion: 'Ведущая модель',
    rejected: 'Отклонена',
    suspended: 'Приостановлена',
    draft: 'Черновик',
  }
  return labels[status] ?? status
}

const candidateBars = computed(() =>
  screenerCandidates.value
    .slice()
    .sort((a, b) => {
      const left = Number(a.net_expectancy ?? 0)
      const right = Number(b.net_expectancy ?? 0)
      return right - left
    })
    .slice(0, 6)
    .map((candidate) => ({
      label: candidateLabel(candidate),
      value: Number(((Number(candidate.net_expectancy ?? 0)) * 100).toFixed(3)),
      suffix: ' %',
      tone: 'neutral' as const,
    })),
)

/* ---- hand-off actions ------------------------------------------------ */

function goToLab(): void {
  void router.push({ name: 'lab' })
}

function goToScreener(): void {
  void router.push({ name: 'screener' })
}

function goToTerminal(): void {
  void router.push({ name: 'terminal' })
}

function goToData(): void {
  void router.push({ name: 'data' })
}

function goToModels(): void {
  void router.push({ name: 'models' })
}

function openModel(modelId: string): void {
  context.setPendingModel(modelId)
  void router.push({ name: 'models', query: { model: modelId } })
}

/** Refresh every widget that can refresh; each keeps its own error state. */
function refreshAll(): void {
  market.refetch()
  jobs.refetch()
  models.refetch()
  accounts.refetch()
  summaries.refetch()
  cache.refetch()
  screener.refetch()
}

const anyPending = computed(
  () =>
    market.isPending.value ||
    jobs.isPending.value ||
    models.isPending.value ||
    accounts.isPending.value ||
    summaries.isPending.value,
)
</script>

<template>
  <div class="workspace">
    <!-- ------------------------------------------------------- page head -->
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Рабочее пространство</p>
        <h1>Обзор</h1>
        <p class="page-head__lead">Рынок, исследования и капитал.</p>
      </div>
      <div class="page-head__actions">
        <FreshnessIndicator
          v-if="catalogUpdatedAt"
          :at="catalogUpdatedAt"
          label="каталог"
          :warm-sec="300"
          :stale-sec="1800"
        />
        <Button
          label="Обновить"
          severity="secondary"
          size="small"
          :loading="anyPending"
          @click="refreshAll"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
        <Button label="Новый эксперимент" size="small" @click="goToLab">
          <template #icon><FlaskConical :size="15" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <!-- ----------------------------------------------------- stats strip -->
    <div class="stats-strip">
      <div class="overview__stat">
        <MetricCard
          label="Капитал виртуального счёта"
          :value="primaryEquity === null ? null : formatMoney(primaryEquity.total, primaryEquity.currency)"
          :loading="accounts.isPending.value || summaries.isPending.value"
          :unavailable-reason="equityUnavailableReason"
          :hint="
            primaryEquity
              ? `Виртуальный счёт, ${primaryEquity.currency}`
              : 'Виртуальный счёт'
          "
          size="md"
        />
      </div>

      <div class="overview__stat">
        <MetricCard
          label="Активные задачи"
          :value="String(runningJobs.length)"
          :loading="jobs.isPending.value"
          :unavailable-reason="jobs.isError.value ? 'Очередь недоступна' : undefined"
          :hint="runningJobs.length > 0 ? 'Идёт выполнение' : 'Очередь пуста'"
        />
      </div>

      <div class="overview__stat">
        <MetricCard
          label="Модели"
          :value="String(modelItems.length)"
          :loading="models.isPending.value"
          :unavailable-reason="models.isError.value ? 'Каталог моделей недоступен' : undefined"
          :secondary="`допущено к виртуальной торговле: ${approvedModels.length}`"
          secondary-label="из них"
        />
      </div>

      <div class="overview__stat">
        <MetricCard
          label="Кэш файлов"
          :value="cacheTotal === null ? null : formatBytes(cacheTotal)"
          :loading="cache.isPending.value"
          :unavailable-reason="cache.isError.value ? 'Статистика кэша недоступна' : undefined"
          :secondary="cacheHitRate === null ? undefined : formatRatio(cacheHitRate)"
          secondary-label="попаданий"
        />
      </div>
    </div>

    <!-- ------------------------------------------------- research verdicts -->
    <GlassPanel label="Проверка цели">
      <div class="widget__head">
        <h2>Чистая доходность строго выше 100 % за шесть месяцев</h2>
        <StatusIndicator
          v-if="verdicts.data.value"
          :status="verdictTone(verdicts.data.value.goal.verdict)"
          :label="verdicts.data.value.goal.label"
        />
      </div>

      <RetryPanel
        v-if="verdicts.isError.value"
        :error="verdicts.error.value"
        compact
        title="Вердикты недоступны"
        @retry="verdicts.refetch()"
      />
      <SkeletonBlock v-else-if="verdicts.isPending.value" :lines="3" />

      <template v-else-if="verdicts.data.value">
        <div class="verdicts">
          <div v-for="item in verdictBlocks" :key="item.key" class="verdicts__item">
            <p class="verdicts__title">{{ item.title }}</p>
            <p :class="['verdicts__value', `verdicts__value--${verdictTone(item.block.verdict)}`]">
              {{ item.block.label }}
            </p>
            <p class="verdicts__reason u-muted">
              {{ item.block.reason ?? (item.block.reasons ?? []).join(' · ') }}
            </p>
          </div>
        </div>

        <dl class="verdicts__facts">
          <div>
            <dt>Цель</dt>
            <dd>{{ goalTargetLabel }}</dd>
          </div>
          <div>
            <dt>Измеренный результат</dt>
            <dd class="u-tabular">{{ netResultLabel }}</dd>
          </div>
          <div v-if="protocolAttempts">
            <dt>Бюджет попыток</dt>
            <dd class="u-tabular">
              {{ protocolAttempts.used }} из {{ protocolAttempts.limit }}
            </dd>
          </div>
        </dl>

        <div v-if="historyAssessment" class="history">
          <StatusIndicator
            :status="historyAssessment.sufficient ? 'ok' : 'warning'"
            size="sm"
            :label="historyAssessment.sufficient ? 'Истории достаточно' : 'Истории недостаточно'"
          />
          <p class="u-muted">{{ historyAssessment.message }}</p>
          <ul v-if="historyAssessment.next_steps.length" class="history__steps">
            <li v-for="step in historyAssessment.next_steps" :key="step">{{ step }}</li>
          </ul>
        </div>

        <p class="verdicts__note u-muted">{{ verdicts.data.value.note }}</p>
      </template>
    </GlassPanel>

    <!-- ------------------------------------------ market + quick actions -->
    <div class="overview__layout">
      <GlassPanel glass label="Состояние рынка">
        <div class="widget__head">
          <h2>Рынок MOEX</h2>
          <StatusIndicator
            :status="market.isError.value ? 'unavailable' : marketStatus === 'ok' ? 'ok' : marketStatus"
          />
        </div>

        <RetryPanel
          v-if="market.isError.value"
          :error="market.error.value"
          compact
          title="Статус рынка недоступен"
          @retry="market.refetch()"
        />
        <SkeletonBlock v-else-if="market.isPending.value" :lines="4" />
        <dl v-else class="kv">
          <div class="kv__row">
            <dt>Статус рыночных данных</dt>
            <dd>
              {{ marketStatusLabel }}
              <span v-if="sourceDelay !== null" class="u-muted">
                · задержка источника {{ sourceDelay }} с
              </span>
            </dd>
          </div>
          <div class="kv__row">
            <dt>Инструментов в справочнике</dt>
            <dd class="u-tabular">{{ instrumentsCount === null ? '—' : formatInteger(instrumentsCount) }}</dd>
          </div>
          <div class="kv__row">
            <dt>Последний закрытый бар</dt>
            <dd class="u-tabular">{{ formatDateTime(lastClosedBarAt) }}</dd>
          </div>
          <div class="kv__row">
            <dt>Покрытие до</dt>
            <dd class="u-tabular">{{ coverageLastDay ?? '—' }}</dd>
          </div>
          <div class="kv__row">
            <dt>Каталог обновлён</dt>
            <dd class="u-tabular">{{ formatDateTime(catalogUpdatedAt) }}</dd>
          </div>
          <div class="kv__row">
            <dt>Автообновление</dt>
            <dd>{{ autoRefresh ? 'включено' : 'выключено' }}</dd>
          </div>
          <div v-if="pendingSync" class="kv__row">
            <dt>Синхронизация</dt>
            <dd>ожидает выполнения</dd>
          </div>
          <div v-if="marketReasons.length > 0" class="kv__row">
            <dt>Причины</dt>
            <dd>{{ marketReasons.join('; ') }}</dd>
          </div>
        </dl>
        <Button label="Открыть терминал" severity="secondary" text size="small" @click="goToTerminal">
          <template #icon><ChartCandlestick :size="14" aria-hidden="true" /></template>
        </Button>
      </GlassPanel>

      <GlassPanel glass label="Быстрые действия">
        <div class="widget__head">
          <h2>Быстрые действия</h2>
        </div>
        <div class="quick">
          <button type="button" class="quick__item" @click="goToScreener">
            <Funnel :size="16" aria-hidden="true" />
            <span class="quick__label">Найти акции</span>
            <span class="quick__hint u-muted">Отбор по ожидаемой доходности</span>
            <ArrowRight :size="14" aria-hidden="true" class="quick__arrow" />
          </button>
          <button type="button" class="quick__item" @click="goToLab">
            <FlaskConical :size="16" aria-hidden="true" />
            <span class="quick__label">Обучить модель</span>
            <span class="quick__hint u-muted">Скользящая проверка на независимом периоде</span>
            <ArrowRight :size="14" aria-hidden="true" class="quick__arrow" />
          </button>
          <button type="button" class="quick__item" @click="goToTerminal">
            <ChartCandlestick :size="16" aria-hidden="true" />
            <span class="quick__label">Открыть терминал</span>
            <span class="quick__hint u-muted">График и виртуальные заявки</span>
            <ArrowRight :size="14" aria-hidden="true" class="quick__arrow" />
          </button>
          <button type="button" class="quick__item" @click="goToData">
            <Database :size="16" aria-hidden="true" />
            <span class="quick__label">Подготовить рынок</span>
            <span class="quick__hint u-muted">MOEX ISS: свечи и справочник</span>
            <ArrowRight :size="14" aria-hidden="true" class="quick__arrow" />
          </button>
        </div>
        <p class="quick__foot u-muted">
          <Clock :size="12" aria-hidden="true" />
          Все фоновые задачи выполняются локально. Реальная торговля отключена.
        </p>
      </GlassPanel>
    </div>

    <div class="overview__grid">
      <!-- ------------------------------------------------------- jobs ---- -->
      <GlassPanel label="Активные задачи">
        <div class="widget__head">
          <h2>Задачи</h2>
          <Button
            label="Все"
            severity="secondary"
            text
            size="small"
            @click="router.push({ name: 'jobs' })"
          />
        </div>

        <RetryPanel
          v-if="jobs.isError.value"
          :error="jobs.error.value"
          compact
          title="Очередь задач недоступна"
          @retry="jobs.refetch()"
        />
        <SkeletonBlock v-else-if="jobs.isPending.value" :lines="3" />

        <EmptyState
          v-else-if="runningJobs.length === 0"
          title="Активных задач нет"
          description="Обучение, скрининг и загрузка данных появятся здесь, пока выполняются."
          action-label="Открыть лабораторию"
          compact
          @action="goToLab"
        />

        <ul v-else class="jobs">
          <li v-for="job in runningJobs.slice(0, 4)" :key="job.job_id" class="jobs__item">
            <div class="jobs__head">
              <strong class="jobs__kind">{{ jobKindLabel(job.kind) }}</strong>
              <StatusIndicator :status="job.status" size="sm" />
            </div>
            <JobProgress :job="job" compact />
          </li>
        </ul>
      </GlassPanel>

      <!-- ----------------------------------------------------- models --- -->
      <GlassPanel label="Модели">
        <div class="widget__head">
          <h2>Модели</h2>
          <Button label="Все" severity="secondary" text size="small" @click="goToModels" />
        </div>

        <RetryPanel
          v-if="models.isError.value"
          :error="models.error.value"
          compact
          title="Каталог моделей недоступен"
          @retry="models.refetch()"
        />
        <SkeletonBlock v-else-if="models.isPending.value" :lines="3" />

        <EmptyState
          v-else-if="modelItems.length === 0"
          title="Моделей пока нет"
          description="Обучите первую модель в лаборатории — она появится здесь с метриками и статусом."
          action-label="Обучить модель"
          compact
          @action="goToLab"
        />

        <template v-else>
          <div v-if="championModel" class="champion">
            <Tag value="ведущая модель" severity="success" />
            <button type="button" class="champion__name" @click="openModel(championModel.model_id)">
              {{ championModel.name }}
            </button>
            <span class="u-muted">{{ championModel.algorithm }}</span>
          </div>

          <DonutChart
            :segments="modelStatusSegments"
            :center-value="String(modelItems.length)"
            center-label="моделей"
            :description="'Распределение моделей по статусам'"
            :height="132"
          />

          <ul class="models">
            <li v-for="model in modelItems.slice(0, 5)" :key="model.model_id" class="models__item">
              <button type="button" class="models__button" @click="openModel(model.model_id)">
                <span class="models__name u-truncate">{{ model.name }}</span>
                <span class="models__algo u-muted">{{ model.algorithm }}</span>
                <StatusIndicator :status="model.status" size="sm" />
              </button>
            </li>
          </ul>
        </template>
      </GlassPanel>

      <!-- ---------------------------------------------------- accounts -- -->
      <GlassPanel label="Счета">
        <div class="widget__head">
          <h2>Счета</h2>
          <Button
            label="Все"
            severity="secondary"
            text
            size="small"
            @click="router.push({ name: 'accounts' })"
          />
        </div>

        <RetryPanel
          v-if="accounts.isError.value"
          :error="accounts.error.value"
          compact
          title="Счета недоступны"
          @retry="accounts.refetch()"
        />
        <SkeletonBlock v-else-if="accounts.isPending.value" :lines="3" />

        <EmptyState
          v-else-if="paperAccounts.length === 0"
          title="Виртуального счёта нет"
          description="Сервер создаёт один виртуальный счёт при запуске. Если его нет — перезапустите приложение."
          action-label="Открыть счета"
          compact
          @action="router.push({ name: 'accounts' })"
        />

        <div v-else-if="selectedAccount" class="account-card">
          <div class="account-card__top">
            <span class="account-card__name u-truncate">{{ selectedAccount.name }}</span>
            <StatusIndicator :status="selectedAccount.status" size="sm" />
          </div>
          <MoneyText
            :value="accountEquity(selectedAccount.account_id, selectedAccount.cash)"
            :currency="selectedAccount.currency"
            size="md"
            :tone="false"
          />
          <FreshnessIndicator
            v-if="summaryByAccount.get(selectedAccount.account_id)?.as_of"
            :at="summaryByAccount.get(selectedAccount.account_id)?.as_of ?? null"
            label="сводка"
            compact
          />
          <div class="account-card__actions">
            <Button
              label="В терминал"
              severity="secondary"
              size="small"
              @click="goToTerminal"
            >
              <template #icon><ChartCandlestick :size="14" aria-hidden="true" /></template>
            </Button>
            <Button
              label="Все счета"
              severity="secondary"
              text
              size="small"
              @click="router.push({ name: 'accounts' })"
            />
          </div>
        </div>
      </GlassPanel>

      <!-- ---------------------------------------------------- screener -- -->
      <GlassPanel label="Скринер">
        <div class="widget__head">
          <h2>Скринер</h2>
          <Button
            label="Открыть"
            severity="secondary"
            text
            size="small"
            @click="goToScreener"
          />
        </div>

        <RetryPanel
          v-if="screener.isError.value"
          :error="screener.error.value"
          compact
          title="Результаты скрининга недоступны"
          @retry="screener.refetch()"
        />
        <SkeletonBlock v-else-if="screener.isPending.value" :lines="3" />

        <EmptyState
          v-else-if="!lastScreenerRun"
          title="Скрининг ещё не запускался"
          description="Запустите отбор, чтобы увидеть инструменты с положительной ожидаемой доходностью."
          action-label="Открыть скринер"
          compact
          @action="goToScreener"
        />

        <template v-else>
          <div class="screener__head">
            <StatusIndicator :status="lastScreenerRun.status" size="sm" />
            <span class="u-muted">
              режим {{ presetLabel(lastScreenerRun.preset) }} · горизонт
              {{ lastScreenerRun.horizon_min ?? '—' }} мин
            </span>
            <FreshnessIndicator :at="lastScreenerRun.finished_at ?? lastScreenerRun.created_at" compact />
          </div>
          <Message v-if="screenerError" severity="warn" :closable="false">
            Скрининг завершился с ошибкой: {{ screenerError }}
          </Message>
          <p class="screener__count">
            Кандидатов: <strong class="u-tabular">{{ screenerCandidates.length }}</strong>
          </p>
          <BarChart
            v-if="candidateBars.length > 0"
            :items="candidateBars"
            :description="'Ожидаемая доходность кандидатов, %'"
            :height="140"
            signed
          />
          <ul v-if="screenerCandidates.length > 0" class="candidates">
            <li
              v-for="candidate in screenerCandidates.slice(0, 5)"
              :key="candidate.instrument_id"
              class="candidates__item"
            >
              <span class="candidates__symbol">{{ candidateLabel(candidate) }}</span>
              <MoneyText :value="candidate.net_expectancy ?? null" size="sm" signed />
              <span class="u-muted u-tabular">{{ candidate.trade_count ?? 0 }} сделок</span>
            </li>
          </ul>
          <p v-else class="u-muted screener__count">Кандидатов нет — смотрите причины в скринере.</p>
          <p class="disclaimer">
            Прошлые результаты не гарантируют будущую доходность. Система не даёт
            инвестиционных рекомендаций.
          </p>
        </template>
      </GlassPanel>

      <!-- -------------------------------------------------------- data --- -->
      <GlassPanel label="Данные и кэш">
        <div class="widget__head">
          <h2>Данные</h2>
          <Button label="Открыть" severity="secondary" text size="small" @click="goToData" />
        </div>

        <RetryPanel
          v-if="cache.isError.value"
          :error="cache.error.value"
          compact
          title="Кэш недоступен"
          @retry="cache.refetch()"
        />
        <SkeletonBlock v-else-if="cache.isPending.value" :lines="3" />
        <dl v-else class="kv">
          <div class="kv__row">
            <dt>Размер кэша</dt>
            <dd class="u-tabular">{{ cacheTotal === null ? '—' : formatBytes(cacheTotal) }}</dd>
          </div>
          <div class="kv__row">
            <dt>Попаданий</dt>
            <dd class="u-tabular">{{ cacheHits }} из {{ cacheHits + cacheMisses }}</dd>
          </div>
          <div class="kv__row">
            <dt>Файлов кэша</dt>
            <dd class="u-tabular">{{ cache.data.value?.total_artifacts ?? 0 }}</dd>
          </div>
          <div class="kv__row">
            <dt>Закреплено</dt>
            <dd class="u-tabular">{{ cache.data.value?.pins ?? 0 }}</dd>
          </div>
        </dl>
        <Button label="Загрузить данные MOEX" severity="secondary" text size="small" @click="goToData">
          <template #icon><Database :size="14" aria-hidden="true" /></template>
        </Button>
      </GlassPanel>
    </div>
  </div>
</template>

<style scoped>
.verdicts {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-3);
}

@media (max-width: 900px) {
  .verdicts {
    grid-template-columns: minmax(0, 1fr);
  }
}

.verdicts__item {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  padding: var(--space-3);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.verdicts__title {
  margin: 0;
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
  font-weight: 700;
}

.verdicts__value {
  margin: 0;
  font-size: var(--font-16);
  font-weight: 600;
}

.verdicts__value--positive {
  color: var(--positive);
}

.verdicts__value--negative {
  color: var(--negative);
}

.verdicts__value--warning {
  color: var(--warning);
}

.verdicts__reason {
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
}

.verdicts__facts {
  margin: 0;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-3);
  font-size: var(--font-12);
}

@media (max-width: 700px) {
  .verdicts__facts {
    grid-template-columns: minmax(0, 1fr);
  }
}

.verdicts__facts dt {
  color: var(--muted);
  font-size: 11px;
}

.verdicts__facts dd {
  margin: 0;
  font-weight: 600;
}

.verdicts__note {
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
}

.history {
  border-top: 1px solid var(--border);
  padding-top: var(--space-2);
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: var(--font-12);
}

.history p {
  margin: 0;
}

.history__steps {
  margin: 0;
  padding-inline-start: var(--space-4);
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 11px;
}

.overview__equity-extra {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
  line-height: 1.4;
  margin-top: 2px;
}

.overview__layout {
  display: grid;
  grid-template-columns: minmax(0, 1.55fr) minmax(300px, 1fr);
  gap: 12px;
  align-items: start;
}

.overview__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  align-items: start;
}

.widget__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.widget__head h2 {
  font-size: var(--font-16);
}

.kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.kv__row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-3);
  font-size: var(--font-12);
}

.kv__row dt {
  color: var(--muted);
  flex-shrink: 0;
}

.kv__row dd {
  margin: 0;
  font-weight: 500;
  text-align: right;
  min-width: 0;
}

.jobs,
.models,
.accounts,
.candidates {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.jobs__item {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

.jobs__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.jobs__kind {
  font-size: var(--font-12);
}

.champion {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-2);
  border-radius: var(--radius-md);
  background: var(--positive-soft);
  font-size: var(--font-12);
  flex-wrap: wrap;
}

.champion__name {
  background: none;
  border: 0;
  padding: 0;
  font: inherit;
  font-weight: 600;
  color: var(--text);
  cursor: pointer;
  text-decoration: underline;
  text-underline-offset: 2px;
}

.models__button {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  width: 100%;
  min-height: var(--control-sm);
  padding: var(--space-1) var(--space-2);
  background: none;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  cursor: pointer;
  text-align: left;
  min-width: 0;
}

.models__button:hover {
  background: var(--hover);
  border-color: var(--border);
}

.models__name {
  font-size: var(--font-12);
  font-weight: 500;
  min-width: 0;
  flex: 1 1 auto;
}

.models__algo {
  font-size: 11px;
  flex-shrink: 0;
}

.accounts__item {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

.accounts__item--active {
  border-color: var(--primary);
  background: var(--selected);
}

.account-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
}

.account-card__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  min-width: 0;
}

.account-card__name {
  font-size: var(--font-14);
  font-weight: 600;
  min-width: 0;
}

.account-card__actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.accounts__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  min-width: 0;
}

.accounts__name {
  font-size: var(--font-12);
  font-weight: 600;
  min-width: 0;
}

.accounts__figures {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.accounts__selected {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 10px;
  color: var(--primary);
  font-weight: 600;
}

.accounts__readonly {
  font-size: 10px;
}

.accounts__note {
  font-size: 11px;
}

.screener__head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: 11px;
  flex-wrap: wrap;
}

.screener__count {
  font-size: var(--font-12);
}

.candidates__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: var(--font-12);
  padding: var(--space-1) 0;
  border-bottom: 1px solid var(--border);
}

.candidates__item:last-child {
  border-bottom: 0;
}

.candidates__symbol {
  font-weight: 600;
  min-width: 0;
}

.disclaimer {
  font-size: 10px;
  color: var(--muted);
  line-height: 1.45;
  border-top: 1px solid var(--border);
  padding-top: var(--space-2);
}

.quick {
  display: flex;
  flex-direction: column;
}

.quick__item {
  display: grid;
  grid-template-columns: 18px minmax(0, 1fr) 16px;
  grid-template-rows: auto auto;
  grid-template-areas:
    'icon label arrow'
    'icon hint arrow';
  align-items: center;
  gap: 1px 10px;
  padding: 12px 2px;
  border: 0;
  border-bottom: 1px solid var(--border);
  border-radius: 0;
  background: transparent;
  cursor: pointer;
  text-align: left;
  min-width: 0;
  color: var(--text);
  transition: background-color var(--dur) var(--ease);
}

.quick__item:last-child {
  border-bottom: 0;
}

.quick__item:hover {
  background: var(--hover);
}

.quick__item > svg:first-child {
  grid-area: icon;
  align-self: center;
  color: var(--muted);
}

.quick__label {
  grid-area: label;
  font-size: var(--font-14);
  font-weight: 600;
  min-width: 0;
}

.quick__hint {
  grid-area: hint;
  font-size: 11px;
  line-height: 1.35;
  min-width: 0;
}

.quick__arrow {
  grid-area: arrow;
  align-self: center;
  color: var(--muted);
}

.quick__foot {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  margin-top: 2px;
  padding-top: 10px;
  border-top: 1px solid var(--border);
}

@media (max-width: 1023px) {
  .overview__layout,
  .overview__grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 599px) {
  .overview__grid {
    gap: 10px;
  }
}
</style>
