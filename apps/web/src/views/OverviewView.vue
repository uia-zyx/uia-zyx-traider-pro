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
  CircleCheck,
} from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import GlassCard from '@/components/ui/GlassCard.vue'
import MetricCard from '@/components/ui/MetricCard.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import JobProgress from '@/components/domain/JobProgress.vue'
import {
  useAccounts,
  useAccountSummaries,
  useActiveJobs,
  useCacheStats,
  useMarketStatus,
  useModels,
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
const paperAccountIds = computed(() => new Set(paperAccounts.value.map((account) => account.account_id)))
const selectedAccount = computed(
  () => accountItems.value.find((account) => account.account_id === context.accountId) ?? null,
)
const summaryItems = computed(() => summaries.data.value?.items ?? [])
const summaryByAccount = computed(() => {
  const map = new Map<string, (typeof summaryItems.value)[number]>()
  for (const item of summaryItems.value) map.set(item.account_id, item)
  return map
})

/**
 * Equity is per currency: summing RUB and USD paper accounts into one number
 * would be a lie. Group explicitly and show the RUB bucket first.
 */
const equityByCurrency = computed(() => {
  const buckets = new Map<string, { currency: string; total: number; count: number }>()
  for (const summary of summaryItems.value) {
    if (!paperAccountIds.value.has(summary.account_id)) continue
    const numeric = Number(summary.equity)
    if (!Number.isFinite(numeric)) continue
    const bucket = buckets.get(summary.currency) ?? {
      currency: summary.currency,
      total: 0,
      count: 0,
    }
    bucket.total += numeric
    bucket.count += 1
    buckets.set(summary.currency, bucket)
  }
  return [...buckets.values()].sort((a, b) => {
    if (a.currency === 'RUB') return -1
    if (b.currency === 'RUB') return 1
    return a.currency.localeCompare(b.currency)
  })
})

const primaryEquity = computed(() => equityByCurrency.value[0] ?? null)
const otherEquity = computed(() => equityByCurrency.value.slice(1))

const equityUnavailableReason = computed(() => {
  if (summaries.isError.value) return 'Сводка по счетам недоступна'
  if (paperAccounts.value.length === 0) return 'Виртуальные счета ещё не созданы'
  if (equityByCurrency.value.length === 0) return 'Нет рассчитанного капитала'
  return undefined
})

function accountEquity(accountId: string, fallbackCash: string): string {
  return summaryByAccount.value.get(accountId)?.equity ?? fallbackCash
}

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
    <!-- ------------------------------------------------ top action bar -->
    <div class="overview__bar">
      <div class="overview__bar-left">
        <h2 class="overview__heading">Сводка</h2>
        <FreshnessIndicator
          v-if="catalogUpdatedAt"
          :at="catalogUpdatedAt"
          label="каталог"
          :warm-sec="300"
          :stale-sec="1800"
        />
      </div>
      <div class="overview__bar-right">
        <Button
          label="Обновить"
          severity="secondary"
          size="small"
          :loading="anyPending"
          @click="refreshAll"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
        <Button label="Обучить модель" size="small" @click="goToLab">
          <template #icon><FlaskConical :size="15" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <!-- --------------------------------------------------------- KPI row -->
    <div class="overview__kpis">
      <GlassCard compact>
        <MetricCard
          label="Капитал paper-счетов"
          :value="primaryEquity === null ? null : formatMoney(primaryEquity.total, primaryEquity.currency)"
          :loading="accounts.isPending.value || summaries.isPending.value"
          :unavailable-reason="equityUnavailableReason"
          :hint="
            primaryEquity
              ? `Сумма по ${primaryEquity.count} виртуальным счетам, ${primaryEquity.currency}`
              : 'Сумма по виртуальным счетам'
          "
          size="md"
        />
        <div v-if="otherEquity.length > 0" class="overview__equity-extra">
          <span v-for="bucket in otherEquity" :key="bucket.currency" class="u-muted u-tabular">
            {{ bucket.currency }}: {{ formatMoney(bucket.total, bucket.currency) }}
          </span>
        </div>
      </GlassCard>

      <GlassCard compact>
        <MetricCard
          label="Активные задачи"
          :value="String(runningJobs.length)"
          :loading="jobs.isPending.value"
          :unavailable-reason="jobs.isError.value ? 'Очередь недоступна' : undefined"
          :hint="runningJobs.length > 0 ? 'Идёт выполнение' : 'Очередь пуста'"
        />
      </GlassCard>

      <GlassCard compact>
        <MetricCard
          label="Модели"
          :value="String(modelItems.length)"
          :loading="models.isPending.value"
          :unavailable-reason="models.isError.value ? 'Каталог моделей недоступен' : undefined"
          :secondary="`допущено к paper: ${approvedModels.length}`"
          secondary-label="из них"
        />
      </GlassCard>

      <GlassCard compact>
        <MetricCard
          label="Кэш артефактов"
          :value="cacheTotal === null ? null : formatBytes(cacheTotal)"
          :loading="cache.isPending.value"
          :unavailable-reason="cache.isError.value ? 'Статистика кэша недоступна' : undefined"
          :secondary="cacheHitRate === null ? undefined : formatRatio(cacheHitRate)"
          secondary-label="попаданий"
        />
      </GlassCard>    </div>

    <div class="overview__grid">
      <!-- ------------------------------------------------- market status -->
      <GlassPanel label="Состояние рынка">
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
              {{ marketStatus }}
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
              <strong class="jobs__kind">{{ job.kind }}</strong>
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
            <Tag value="paper-champion" severity="success" />
            <button type="button" class="champion__name" @click="openModel(championModel.model_id)">
              {{ championModel.name }}
            </button>
            <span class="u-muted">{{ championModel.algorithm }}</span>
          </div>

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
          v-else-if="accountItems.length === 0"
          title="Счетов нет"
          description="Создайте виртуальный счёт, чтобы отправлять заявки и видеть портфель."
          action-label="Создать счёт"
          compact
          @action="router.push({ name: 'accounts' })"
        />

        <ul v-else class="accounts">
          <li
            v-for="account in accountItems"
            :key="account.account_id"
            :class="['accounts__item', { 'accounts__item--active': account.account_id === context.accountId }]"
          >
            <div class="accounts__head">
              <span class="accounts__name u-truncate">{{ account.name }}</span>
              <Tag
                :value="account.kind === 'paper' ? 'виртуальный' : account.kind"
                severity="secondary"
              />
            </div>
            <div class="accounts__figures">
              <MoneyText :value="accountEquity(account.account_id, account.cash)" size="sm" :tone="false" />
              <StatusIndicator :status="account.status" size="sm" />
            </div>
            <Button
              v-if="account.kind === 'paper' && account.status !== 'closed' && account.account_id !== context.accountId"
              label="Выбрать"
              severity="secondary"
              text
              size="small"
              @click="context.setAccountId(account.account_id)"
            />
            <span v-else-if="account.account_id === context.accountId" class="accounts__selected">
              <CircleCheck :size="12" aria-hidden="true" /> выбран
            </span>
            <span v-else class="u-muted accounts__readonly">только просмотр</span>
          </li>
        </ul>

        <p v-if="selectedAccount" class="accounts__note u-muted">
          Текущий счёт: {{ selectedAccount.name }}
        </p>
      </GlassPanel>

      <!-- ---------------------------------------------------- screener -- -->
      <GlassPanel label="Последний скрининг">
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
              пресет {{ lastScreenerRun.preset ?? '—' }} · горизонт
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
            <dt>Артефактов</dt>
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

    <!-- ----------------------------------------------------- quick actions -->
    <GlassPanel label="Быстрые действия">
      <div class="quick">
        <button type="button" class="quick__item" @click="goToScreener">
          <Funnel :size="18" aria-hidden="true" />
          <span class="quick__label">Найти акции</span>
          <span class="quick__hint u-muted">Отбор по ожидаемой доходности</span>
          <ArrowRight :size="14" aria-hidden="true" class="quick__arrow" />
        </button>
        <button type="button" class="quick__item" @click="goToLab">
          <FlaskConical :size="18" aria-hidden="true" />
          <span class="quick__label">Обучить модель</span>
          <span class="quick__hint u-muted">Walk-forward с проверкой на независимом периоде</span>
          <ArrowRight :size="14" aria-hidden="true" class="quick__arrow" />
        </button>
        <button type="button" class="quick__item" @click="goToTerminal">
          <ChartCandlestick :size="18" aria-hidden="true" />
          <span class="quick__label">Открыть терминал</span>
          <span class="quick__hint u-muted">График и виртуальные заявки</span>
          <ArrowRight :size="14" aria-hidden="true" class="quick__arrow" />
        </button>
        <button type="button" class="quick__item" @click="goToData">
          <Database :size="18" aria-hidden="true" />
          <span class="quick__label">Загрузить данные</span>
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
</template>

<style scoped>
.overview__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.overview__bar-left {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
}

.overview__heading {
  font-size: var(--font-20);
}

.overview__bar-right {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.overview__kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
}

.overview__equity-extra {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
  line-height: 1.4;
  margin-top: 2px;
}

.overview__grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-4);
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
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-2);
}

.quick__item {
  display: grid;
  grid-template-columns: auto 1fr auto;
  grid-template-rows: auto auto;
  align-items: center;
  gap: 2px var(--space-2);
  padding: var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  cursor: pointer;
  text-align: left;
  min-width: 0;
  color: var(--text);
}

.quick__item:hover {
  background: var(--hover);
  border-color: var(--primary);
}

.quick__item > svg:first-child {
  grid-row: 1 / span 2;
  color: var(--primary);
}

.quick__label {
  font-size: var(--font-14);
  font-weight: 600;
}

.quick__hint {
  font-size: 11px;
  grid-column: 2 / span 1;
  line-height: 1.35;
}

.quick__arrow {
  grid-row: 1 / span 2;
  color: var(--muted);
}

.quick__foot {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  margin-top: var(--space-2);
}

@media (max-width: 1439px) {
  .overview__kpis {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .quick {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 1023px) {
  .overview__grid {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 599px) {
  .overview__kpis,
  .quick {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
