<script setup lang="ts">
/**
 * Accounts.
 *
 * Virtual (paper) accounts are the only tradable accounts. Equity comes from
 * `GET /api/v1/accounts/summary`; the account DTO itself carries only cash and
 * buying power. Broker records are registry entries (`kind === 'registry'`),
 * shown read-only: BCS is not connected because the official API is
 * unconfirmed, so there is no fake connection state and no fake data.
 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import Decimal from 'decimal.js'
import Button from 'primevue/button'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import Dialog from 'primevue/dialog'
import InputText from 'primevue/inputtext'
import InputNumber from 'primevue/inputnumber'
import Select from 'primevue/select'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import {
  ArrowUpRight,
  CircleAlert,
  CircleCheck,
  CircleX,
  History,
  Landmark,
  ListChecks,
  Lock,
  Plus,
  RefreshCw,
  Scale,
  ShieldCheck,
  Wallet,
} from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import {
  useAccount,
  useAccountLedger,
  useAccountOrders,
  useAccountSummaries,
  useAccounts,
  usePortfolio,
  useRiskProfiles,
} from '@/api/queries'
import {
  useCreateAccount,
  useReconcileAccount,
  useVerifyLedger,
} from '@/api/mutations'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import { toApiError, type ApiError } from '@/api/client'
import {
  formatDateTime,
  formatNumber,
  formatPercent,
  toDecimal,
} from '@/lib/format'
import type {
  Account,
  AccountSummary,
  LedgerVerifyResult,
  ReconcileFinding,
  ReconcileReport,
} from '@/api/types'

type StatusTone = 'positive' | 'negative' | 'warning' | 'info' | 'neutral' | 'research' | 'busy'

const router = useRouter()
const context = useContextStore()
const tasks = useTasksStore()

const accounts = useAccounts()
const summaries = useAccountSummaries()
const riskProfiles = useRiskProfiles()

const accountId = computed(() => context.accountId)
const currentAccount = useAccount(accountId)
const portfolio = usePortfolio(accountId)
const orders = useAccountOrders(accountId)
const ledger = useAccountLedger(accountId, { limit: 50 })

const verifyLedger = useVerifyLedger()
const reconcile = useReconcileAccount()
const createAccount = useCreateAccount()

/* ----------------------------------------------------------- split lists */

const allAccounts = computed(() => accounts.data.value?.items ?? [])
const paperAccounts = computed(() => allAccounts.value.filter((account) => account.kind === 'paper'))
/** Registry records (and any unexpected non-paper kind) — read-only. */
const otherAccounts = computed(() => allAccounts.value.filter((account) => account.kind !== 'paper'))

const selectedAccount = computed<Account | null>(() => {
  const id = accountId.value
  if (!id) return null
  const detail = currentAccount.data.value
  if (detail && detail.account_id === id) return detail
  return allAccounts.value.find((account) => account.account_id === id) ?? null
})
const selectedPaper = computed(() => selectedAccount.value?.kind === 'paper')
const selectedCurrency = computed(() => selectedAccount.value?.currency ?? 'RUB')

/* ------------------------------------------------------- summary (equity) */

const summaryItems = computed(() => summaries.data.value?.items ?? [])
const summaryByAccount = computed(() => {
  const map = new Map<string, AccountSummary>()
  for (const item of summaryItems.value) map.set(item.account_id, item)
  return map
})
const paperAccountIds = computed(() => new Set(paperAccounts.value.map((account) => account.account_id)))
const summaryNote = computed(() => summaries.data.value?.note ?? '')
const summaryAsOf = computed<string | null>(() => {
  let latest: string | null = null
  for (const item of summaryItems.value) {
    if (!paperAccountIds.value.has(item.account_id)) continue
    if (!latest || item.as_of > latest) latest = item.as_of
  }
  return latest
})

interface CurrencyBucket {
  currency: string
  total: Decimal
  count: number
}

/**
 * Equity is grouped by currency: summing RUB and USD paper accounts into one
 * number would be a lie. The backend also refuses to mix currencies/modes.
 */
const equityByCurrency = computed<CurrencyBucket[]>(() => {
  const buckets = new Map<string, CurrencyBucket>()
  for (const account of paperAccounts.value) {
    const summary = summaryByAccount.value.get(account.account_id)
    if (!summary) continue
    const equity = toDecimal(summary.equity)
    if (!equity) continue
    const currency = summary.currency || account.currency || 'RUB'
    const bucket = buckets.get(currency) ?? { currency, total: new Decimal(0), count: 0 }
    bucket.total = bucket.total.plus(equity)
    bucket.count += 1
    buckets.set(currency, bucket)
  }
  return [...buckets.values()].sort((a, b) => {
    if (a.currency === 'RUB') return -1
    if (b.currency === 'RUB') return 1
    return a.currency.localeCompare(b.currency)
  })
})

const paperPositionsCount = computed<number | null>(() => {
  if (paperAccounts.value.length === 0) return 0
  let total = 0
  for (const account of paperAccounts.value) {
    const summary = summaryByAccount.value.get(account.account_id)
    if (!summary) return null
    total += summary.positions_count
  }
  return total
})

function summaryOf(id: string): AccountSummary | undefined {
  return summaryByAccount.value.get(id)
}

function accountEquity(account: Account): string | null {
  return summaryOf(account.account_id)?.equity ?? null
}

function accountCash(account: Account): string {
  return summaryOf(account.account_id)?.cash ?? account.cash
}

function positionsLabel(account: Account): string {
  const summary = summaryOf(account.account_id)
  return summary ? `позиций: ${summary.positions_count}` : 'позиции: —'
}

function riskProfileLabel(id: string | undefined): string {
  if (!id) return '—'
  return riskProfiles.data.value?.find((profile) => profile.profile_id === id)?.name ?? id
}

/* ------------------------------------------------------------- selection */

function selectAccount(account: Account): void {
  if (account.kind !== 'paper') return
  context.setAccountId(account.account_id)
}

function goToTerminal(account: Account): void {
  if (account.kind !== 'paper') return
  context.setAccountId(account.account_id)
  void router.push({ name: 'terminal' })
}

function refreshAll(): void {
  void accounts.refetch()
  void summaries.refetch()
  if (!accountId.value) return
  void currentAccount.refetch()
  void portfolio.refetch()
  void orders.refetch()
  void ledger.refetch()
}

/* ------------------------------------------------------------- creation */

const LIMIT_FIELDS: Array<{
  key: string
  label: string
  kind: 'fraction' | 'plain' | 'bool' | 'rounding' | 'bps'
}> = [
  { key: 'max_position_weight', label: 'доля одной позиции', kind: 'fraction' },
  { key: 'max_gross_exposure', label: 'совокупная экспозиция', kind: 'fraction' },
  { key: 'max_positions', label: 'позиций', kind: 'plain' },
  { key: 'max_daily_loss', label: 'дневной убыток', kind: 'fraction' },
  { key: 'max_order_value', label: 'сумма заявки', kind: 'plain' },
]

function limitValueText(kind: (typeof LIMIT_FIELDS)[number]['kind'], value: unknown): string {
  if (kind === 'bool') return value ? 'да' : 'нет'
  if (kind === 'rounding') return String(value) === 'exact' ? 'точно' : 'вниз'
  if (kind === 'bps') return `${String(value)} б.п.`
  const decimalLike = typeof value === 'string' || typeof value === 'number' ? value : null
  if (kind === 'fraction') {
    const parsed = toDecimal(decimalLike)
    return parsed ? formatPercent(parsed, { decimals: 0 }) : '—'
  }
  return formatNumber(decimalLike, 0)
}

function profileHint(limits: Record<string, unknown> | undefined): string {
  if (!limits) return ''
  const parts: string[] = []
  for (const field of LIMIT_FIELDS) {
    if (!(field.key in limits)) continue
    parts.push(`${field.label}: ${limitValueText(field.kind, limits[field.key])}`)
  }
  return parts.join(' · ')
}

const profileOptions = computed(() =>
  (riskProfiles.data.value ?? []).map((profile) => ({
    label: profile.name || profile.profile_id,
    value: profile.profile_id,
    hint: profileHint(profile.limits),
  })),
)

function defaultProfileId(): string {
  return (
    profileOptions.value.find((profile) => profile.value === 'default')?.value ??
    profileOptions.value[0]?.value ??
    'default'
  )
}

const createOpen = ref(false)
const createSubmitted = ref(false)
const newName = ref('')
const newCapital = ref<number | null>(100_000)
const newProfile = ref('default')
const createError = ref<ApiError | null>(null)

const capitalNumber = computed<number | null>(() => {
  const value = newCapital.value
  return typeof value === 'number' && Number.isFinite(value) ? value : null
})
const nameValid = computed(() => {
  const length = newName.value.trim().length
  return length >= 2 && length <= 60
})
const capitalValid = computed(() => (capitalNumber.value ?? 0) >= 1000)

const createBlockReason = computed(() => {
  if (!nameValid.value) return 'Название счёта — от 2 до 60 символов'
  if (!capitalValid.value) return 'Стартовый капитал — минимум 1 000 ₽'
  if (riskProfiles.isError.value) return 'Профили риска недоступны — счёт создать нельзя'
  if (riskProfiles.isPending.value && profileOptions.value.length === 0) return 'Загрузка профилей риска…'
  if (!newProfile.value || !profileOptions.value.some((profile) => profile.value === newProfile.value)) {
    return 'Выберите доступный профиль риска'
  }
  return ''
})

function serverFieldError(...keys: string[]): string {
  const map = createError.value?.fieldErrorMap ?? {}
  for (const key of keys) {
    const message = map[key]
    if (message) return message
  }
  return ''
}

const nameError = computed(() => {
  const server = serverFieldError('name')
  if (server) return server
  if ((createSubmitted.value || newName.value.trim().length > 0) && !nameValid.value) {
    return 'Название счёта — от 2 до 60 символов'
  }
  return ''
})

const capitalError = computed(() => {
  const server = serverFieldError('initial_cash')
  if (server) return server
  if ((createSubmitted.value || newCapital.value === null) && !capitalValid.value) {
    return 'Стартовый капитал — минимум 1 000 ₽'
  }
  return ''
})

const profileError = computed(() => {
  if (riskProfiles.isError.value) {
    return `Профили риска недоступны: ${riskProfiles.error.value?.displayMessage ?? 'ошибка запроса'}`
  }
  return serverFieldError('risk_profile_id')
})

const otherFieldErrors = computed(() =>
  (createError.value?.fieldErrors ?? []).filter(
    (field) => !['name', 'initial_cash', 'risk_profile_id', 'currency'].includes(field.field),
  ),
)

watch([newName, newCapital, newProfile], () => {
  if (createError.value) createError.value = null
})

function openCreate(): void {
  newName.value = ''
  newCapital.value = 100_000
  newProfile.value = defaultProfileId()
  createSubmitted.value = false
  createError.value = null
  createOpen.value = true
}

function submitCreate(): void {
  createSubmitted.value = true
  if (createBlockReason.value || createAccount.isPending.value) return
  const capital = capitalNumber.value
  if (capital === null) return
  createError.value = null
  createAccount.mutate(
    {
      name: newName.value.trim(),
      initial_cash: capital.toFixed(2),
      risk_profile_id: newProfile.value,
      currency: 'RUB',
    },
    {
      onSuccess: (account) => {
        createOpen.value = false
        createSubmitted.value = false
        if (account.kind === 'paper') {
          context.setAccountId(account.account_id)
          tasks.notifySuccess('Счёт создан', `«${account.name}» выбран для работы.`)
        } else {
          tasks.notifySuccess('Счёт создан', `«${account.name}» — ${registryKindLabel(account)}.`)
        }
      },
      onError: (error) => {
        const apiError = toApiError(error)
        createError.value = apiError
        if (!createOpen.value) tasks.notifyError('Счёт не создан', apiError.displayMessage)
      },
    },
  )
}

/* ---------------------------------------------------------- ledger checks */

const ledgerResult = ref<LedgerVerifyResult | null>(null)
const reconcileResult = ref<ReconcileReport | null>(null)
const ledgerError = ref<ApiError | null>(null)
const reconcileError = ref<ApiError | null>(null)
/** Client-side time of the last verify request; the DTO has no timestamp. */
const verifyAt = ref<string | null>(null)

function resetChecks(): void {
  ledgerResult.value = null
  reconcileResult.value = null
  ledgerError.value = null
  reconcileError.value = null
  verifyAt.value = null
}

watch(accountId, () => {
  resetChecks()
})

function runVerify(): void {
  const id = accountId.value
  if (!id || verifyLedger.isPending.value) return
  ledgerError.value = null
  ledgerResult.value = null
  verifyAt.value = null
  verifyLedger.mutate(
    { accountId: id },
    {
      onSuccess: (result) => {
        if (accountId.value !== id) return
        ledgerResult.value = result
        verifyAt.value = new Date().toISOString()
        if (result.ok) {
          tasks.notifySuccess('Журнал сходится', `Проверено проводок: ${result.entries_checked}.`)
        } else {
          tasks.notifyWarn(
            'Журнал операций не сходится',
            result.first_bad_reason || 'Смотрите подробности проверки ниже.',
          )
        }
      },
      onError: (error) => {
        if (accountId.value !== id) return
        ledgerError.value = toApiError(error)
      },
    },
  )
}

function runReconcile(): void {
  const id = accountId.value
  if (!id || reconcile.isPending.value) return
  reconcileError.value = null
  reconcileResult.value = null
  reconcile.mutate(
    { accountId: id },
    {
      onSuccess: (result) => {
        if (accountId.value !== id) return
        reconcileResult.value = result
        const failed = result.findings.filter((finding) => !finding.ok).length
        if (result.ok) {
          tasks.notifyInfo('Сверка выполнена', 'Замечаний нет. Отчёт только для чтения.')
        } else {
          tasks.notifyWarn(
            'Сверка нашла замечания',
            `Замечаний: ${failed}. Отчёт только для чтения и ничего не меняет.`,
          )
        }
      },
      onError: (error) => {
        if (accountId.value !== id) return
        reconcileError.value = toApiError(error)
      },
    },
  )
}

const reconcileFailedCount = computed(
  () => reconcileResult.value?.findings.filter((finding) => !finding.ok).length ?? 0,
)

function seedLabel(finding: ReconcileFinding): string {
  if (finding.ok) return 'норма'
  if (finding.severity === 'critical') return 'критично'
  if (finding.severity === 'warning') return 'предупреждение'
  return 'к сведению'
}

function seedTone(finding: ReconcileFinding): 'success' | 'warn' | 'danger' | 'info' {
  if (finding.ok) return 'success'
  if (finding.severity === 'critical') return 'danger'
  if (finding.severity === 'warning') return 'warn'
  return 'info'
}

const CHECK_LABELS: Record<string, string> = {
  ledger_chain: 'Цепочка журнала',
  cash_balance: 'Баланс денег',
  negative_cash: 'Отрицательный остаток',
  positions_non_negative: 'Позиции неотрицательны',
  outbox_unapplied: 'Неприменённые намерения',
  kill_switch: 'Стоп-торговля',
}

function checkLabel(check: string): string {
  return CHECK_LABELS[check] ?? check
}

function showManualAction(finding: ReconcileFinding): boolean {
  const action = (finding.manual_action ?? '').trim()
  return Boolean(action) && (!finding.ok || action !== 'действий не требуется')
}

/* ------------------------------------------------------- selected details */

const positions = computed(() => portfolio.data.value?.positions ?? [])
const positionsCount = computed(() => positions.value.length)
const portfolioNote = computed(() => portfolio.data.value?.note ?? '')
const detailAsOf = computed(() => portfolio.data.value?.as_of ?? summaryOf(accountId.value ?? '')?.as_of ?? null)
const detailEquity = computed(
  () => portfolio.data.value?.equity ?? summaryOf(accountId.value ?? '')?.equity ?? null,
)
const detailCash = computed(
  () =>
    portfolio.data.value?.cash ??
    summaryOf(accountId.value ?? '')?.cash ??
    selectedAccount.value?.cash ??
    null,
)
const detailPositionsValue = computed(
  () => portfolio.data.value?.positions_value ?? summaryOf(accountId.value ?? '')?.positions_value ?? null,
)
const detailRealized = computed(
  () => portfolio.data.value?.realized_pnl ?? summaryOf(accountId.value ?? '')?.realized_pnl ?? null,
)
const detailBuyingPower = computed(() => selectedAccount.value?.buying_power ?? null)

const OPEN_STATUSES = new Set(['new', 'validated', 'submitted', 'partially_filled', 'unknown'])
const orderItems = computed(() => orders.data.value?.items ?? [])
const ordersTotal = computed(() => orders.data.value?.total ?? 0)
const recentOrders = computed(() => orderItems.value.slice(0, 10))
const openOrdersCount = computed<number | null>(() => {
  if (!accountId.value || !orders.data.value) return null
  if (orders.isError.value) return null
  return orderItems.value.filter((order) => OPEN_STATUSES.has(order.status)).length
})

const ledgerItems = computed(() => ledger.data.value?.items ?? [])
const ledgerTotal = computed(() => ledger.data.value?.total ?? 0)
const recentLedger = computed(() => ledgerItems.value.slice(0, 12))
const ledgerNote = computed(() => ledger.data.value?.note ?? '')

const ORDER_STATUS: Record<string, { label: string; tone: StatusTone }> = {
  new: { label: 'Новая', tone: 'neutral' },
  validated: { label: 'Проверена', tone: 'info' },
  submitted: { label: 'Отправлена', tone: 'busy' },
  partially_filled: { label: 'Частично исполнена', tone: 'info' },
  filled: { label: 'Исполнена', tone: 'positive' },
  cancelled: { label: 'Отменена', tone: 'warning' },
  rejected: { label: 'Отклонена', tone: 'negative' },
  expired: { label: 'Истекла', tone: 'neutral' },
  unknown: { label: 'Неизвестно', tone: 'warning' },
}

function orderStatus(status: string): { label: string; tone: StatusTone } {
  return ORDER_STATUS[status] ?? { label: status || 'неизвестно', tone: 'neutral' }
}

function sideLabel(side: string): string {
  if (side === 'buy') return 'покупка'
  if (side === 'sell') return 'продажа'
  return side
}

const ENTRY_TYPE_LABELS: Record<string, string> = {
  deposit: 'Пополнение',
  fee: 'Комиссия',
  trade_buy: 'Покупка',
  trade_sell: 'Продажа',
  realized_pnl: 'P&L (справка)',
  adjustment: 'Корректировка',
}

function entryTypeLabel(entryType: string): string {
  return ENTRY_TYPE_LABELS[entryType] ?? entryType
}

/* -------------------------------------------------------- broker section */

const brokerUnavailableReason =
  'Официальный API БКС не подтверждён в этой сборке: реальная торговля выключена, а подключение вернёт 503.'

function registryKindLabel(account: Account): string {
  if (account.kind === 'registry') {
    if (account.registry_kind === 'bcs') return 'БКС · реестр'
    return account.registry_kind ? `реестр · ${account.registry_kind}` : 'реестр'
  }
  return account.kind || 'неизвестный тип'
}

function bindingText(account: Account): string {
  const binding = account.paper_binding
  if (!binding) return 'не привязан'
  const paperId = binding.paper_account_id
  if (typeof paperId !== 'string' || !paperId) return 'не привязан'
  const linked = allAccounts.value.find((item) => item.account_id === paperId)
  return linked ? `привязан к «${linked.name}»` : `привязан к ${paperId}`
}

function liveText(account: Account): string {
  return account.live_enabled ? 'включён' : 'выключен'
}
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Торговля</p>
        <h1>Счета</h1>
        <p class="page-head__lead">
          Виртуальные счета для учебной торговли. Брокерские записи доступны только для
          чтения: реальные деньги не используются.
        </p>
      </div>
      <div class="page-head__actions">
        <Button
          aria-label="Обновить счета и сводку"
          severity="secondary"
          size="small"
          :loading="accounts.isFetching.value || summaries.isFetching.value"
          @click="refreshAll"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
        <Button label="Создать виртуальный счёт" size="small" @click="openCreate">
          <template #icon><Plus :size="15" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <RetryPanel
      v-if="accounts.isError.value"
      :error="accounts.error.value"
      title="Счета недоступны"
      @retry="accounts.refetch()"
    />

    <SkeletonBlock v-else-if="accounts.isPending.value" :lines="5" />

    <template v-else>
      <!-- ------------------------------------------------------ aggregate -->
      <section class="accounts__aggregate" aria-label="Сводка по виртуальным счетам">
        <div class="accounts__agg-item accounts__agg-item--wide">
          <span class="u-muted">Капитал paper-счетов (раздельно по валютам)</span>
          <div v-if="equityByCurrency.length > 0" class="accounts__agg-eq">
            <span v-for="bucket in equityByCurrency" :key="bucket.currency" class="accounts__agg-eq-item">
              <MoneyText :value="bucket.total.toFixed(2)" :currency="bucket.currency" size="lg" :tone="false" />
              <span class="u-muted accounts__agg-eq-count">{{ bucket.count }} сч.</span>
            </span>
          </div>
          <strong v-else class="accounts__agg-num u-muted">—</strong>
          <FreshnessIndicator v-if="summaryAsOf" :at="summaryAsOf" label="Сводка" compact />
        </div>
        <div class="accounts__agg-item">
          <span class="u-muted">Виртуальных счетов</span>
          <strong class="u-tabular accounts__agg-num">{{ paperAccounts.length }}</strong>
        </div>
        <div class="accounts__agg-item">
          <span class="u-muted">Позиций во всех paper-счетах</span>
          <strong class="u-tabular accounts__agg-num">{{ paperPositionsCount ?? '—' }}</strong>
        </div>
        <div class="accounts__agg-item">
          <span class="u-muted">Активных заявок текущего счёта</span>
          <strong class="u-tabular accounts__agg-num">{{ selectedAccount ? (openOrdersCount ?? '—') : '—' }}</strong>
        </div>
        <p v-if="summaries.isError.value" class="accounts__agg-note" role="status">
          <CircleAlert :size="12" aria-hidden="true" />
          <span>
            Сводка по счетам недоступна: {{ summaries.error.value?.displayMessage ?? 'ошибка запроса' }}.
            Капитал, позиции и P&amp;L не рассчитаны.
          </span>
          <Button
            label="Повторить"
            text
            size="small"
            :loading="summaries.isFetching.value"
            @click="summaries.refetch()"
          >
            <template #icon><RefreshCw :size="12" aria-hidden="true" /></template>
          </Button>
        </p>
        <p v-else-if="summaryNote" class="accounts__agg-note u-muted">{{ summaryNote }}</p>
      </section>

      <!-- -------------------------------------------------- paper accounts -->
      <GlassPanel label="Виртуальные счета">
        <div class="u-row u-row--nowrap">
          <span class="u-grow accounts__panel-title">Выберите активный счёт</span>
          <Tag value="paper" severity="info" />
        </div>

        <EmptyState
          v-if="paperAccounts.length === 0"
          title="Виртуальных счетов нет"
          description="Создайте счёт, чтобы открывать виртуальные позиции и проверять стратегии без риска."
          action-label="Создать счёт"
          compact
          @action="openCreate"
        />

        <div v-else class="accounts__grid">
          <article
            v-for="account in paperAccounts"
            :key="account.account_id"
            :class="['acct', { 'acct--active': account.account_id === context.accountId }]"
          >
            <header class="acct__head">
              <div class="acct__title">
                <Wallet :size="16" aria-hidden="true" />
                <h4>{{ account.name }}</h4>
              </div>
              <div class="acct__tags">
                <Tag :value="positionsLabel(account)" severity="secondary" />
                <StatusIndicator :status="account.status ?? 'unknown'" size="sm" />
              </div>
            </header>

            <div class="acct__hero">
              <span class="u-muted acct__hero-label">Капитал</span>
              <MoneyText :value="accountEquity(account)" :currency="account.currency" size="xl" :tone="false" />
            </div>
            <div class="acct__caption">
              <FreshnessIndicator
                v-if="summaryOf(account.account_id)"
                :at="summaryOf(account.account_id)?.as_of ?? null"
                label="Сводка"
                compact
              />
              <span v-else-if="summaries.isPending.value" class="u-muted">Загрузка сводки…</span>
              <span v-else-if="summaries.isError.value" class="u-muted">Сводка недоступна</span>
              <span v-else class="u-muted">Нет данных сводки</span>
            </div>

            <dl class="acct__facts">
              <div>
                <dt>Свободные средства</dt>
                <dd><MoneyText :value="accountCash(account)" :currency="account.currency" size="sm" :tone="false" /></dd>
              </div>
              <div>
                <dt>Начальный капитал</dt>
                <dd><MoneyText :value="account.initial_cash" :currency="account.currency" size="sm" :tone="false" /></dd>
              </div>
              <div>
                <dt>Профиль риска</dt>
                <dd>{{ riskProfileLabel(account.risk_profile_id) }}</dd>
              </div>
              <div>
                <dt>Открыт</dt>
                <dd>{{ formatDateTime(account.created_at) }}</dd>
              </div>
            </dl>

            <div class="acct__actions">
              <Button
                v-if="account.account_id !== context.accountId"
                label="Выбрать"
                size="small"
                @click="selectAccount(account)"
              />
              <span v-else class="acct__selected">
                <CircleCheck :size="13" aria-hidden="true" /> текущий счёт
              </span>
              <Button
                label="В терминал"
                severity="secondary"
                text
                size="small"
                @click="goToTerminal(account)"
              >
                <template #icon><ArrowUpRight :size="13" aria-hidden="true" /></template>
              </Button>
            </div>
          </article>
        </div>
      </GlassPanel>

      <!-- --------------------------------------------- selected account -->
      <template v-if="selectedAccount">
        <GlassPanel v-if="selectedPaper" label="Текущий виртуальный счёт">
          <div class="u-row u-row--nowrap detail__head">
            <div class="u-grow detail__title">
              <Wallet :size="16" aria-hidden="true" />
              <h3>{{ selectedAccount.name }}</h3>
              <StatusIndicator :status="selectedAccount.status ?? 'unknown'" size="sm" />
            </div>
            <Button
              label="В терминал"
              severity="secondary"
              size="small"
              @click="goToTerminal(selectedAccount)"
            >
              <template #icon><ArrowUpRight :size="13" aria-hidden="true" /></template>
            </Button>
          </div>

          <Message v-if="currentAccount.isError.value" severity="warn" :closable="false" class="check__alert">
            Данные счёта не обновлены: {{ currentAccount.error.value?.displayMessage ?? 'ошибка запроса' }}.
            Показаны данные из списка счетов.
          </Message>

          <dl class="detail__facts">
            <div>
              <dt>Капитал</dt>
              <dd><MoneyText :value="detailEquity" :currency="selectedCurrency" size="lg" :tone="false" /></dd>
            </div>
            <div>
              <dt>Свободные средства</dt>
              <dd><MoneyText :value="detailCash" :currency="selectedCurrency" size="sm" :tone="false" /></dd>
            </div>
            <div>
              <dt>Стоимость позиций (по цене приобретения)</dt>
              <dd><MoneyText :value="detailPositionsValue" :currency="selectedCurrency" size="sm" :tone="false" /></dd>
            </div>
            <div>
              <dt>Реализованный P&amp;L</dt>
              <dd><MoneyText :value="detailRealized" :currency="selectedCurrency" size="sm" signed /></dd>
            </div>
            <div>
              <dt>Доступно средств</dt>
              <dd><MoneyText :value="detailBuyingPower" :currency="selectedCurrency" size="sm" :tone="false" /></dd>
            </div>
            <div>
              <dt>Профиль риска</dt>
              <dd>{{ riskProfileLabel(selectedAccount.risk_profile_id) }}</dd>
            </div>
          </dl>

          <div class="detail__meta u-row">
            <FreshnessIndicator v-if="detailAsOf" :at="detailAsOf" label="Данные" compact />
            <span class="u-muted detail__hint">
              Оценка позиций — по цене приобретения; рыночные цены не подставляются.
            </span>
          </div>

          <!-- positions -->
          <div class="detail__section">
            <div class="u-row u-row--nowrap detail__section-head">
              <h4 class="u-grow">Позиции</h4>
              <span class="u-muted detail__count">открыто: {{ positionsCount }}</span>
            </div>
            <SkeletonBlock v-if="portfolio.isPending.value" :lines="2" />
            <RetryPanel
              v-else-if="portfolio.isError.value"
              compact
              :error="portfolio.error.value"
              title="Позиции недоступны"
              @retry="portfolio.refetch()"
            />
            <EmptyState
              v-else-if="positionsCount === 0"
              title="Позиций нет"
              description="Откройте позицию в терминале — она появится здесь."
              compact
            />
            <template v-else>
              <div class="table-scroll">
                <DataTable :value="positions" data-key="instrument_id" size="small" class="accounts__table">
                  <Column field="instrument_id" header="Инструмент" />
                  <Column header="Кол-во">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ data.quantity }}</span>
                    </template>
                  </Column>
                  <Column header="Средняя цена">
                    <template #body="{ data }">
                      <MoneyText :value="data.avg_price" :currency="selectedCurrency" size="sm" :tone="false" />
                    </template>
                  </Column>
                  <Column header="Стоимость">
                    <template #body="{ data }">
                      <MoneyText :value="data.book_value" :currency="selectedCurrency" size="sm" :tone="false" />
                    </template>
                  </Column>
                  <Column header="P&amp;L">
                    <template #body="{ data }">
                      <MoneyText :value="data.realized_pnl ?? null" :currency="selectedCurrency" size="sm" signed />
                    </template>
                  </Column>
                </DataTable>
              </div>
              <p v-if="portfolioNote" class="u-muted detail__hint">{{ portfolioNote }}</p>
            </template>
          </div>

          <!-- orders -->
          <div class="detail__section">
            <div class="u-row u-row--nowrap detail__section-head">
              <h4 class="u-grow">
                <ListChecks :size="14" aria-hidden="true" /> Заявки
              </h4>
              <span class="u-muted detail__count">
                всего: {{ ordersTotal }} · активных: {{ openOrdersCount ?? '—' }}
              </span>
            </div>
            <SkeletonBlock v-if="orders.isPending.value" :lines="2" />
            <RetryPanel
              v-else-if="orders.isError.value"
              compact
              :error="orders.error.value"
              title="Заявки недоступны"
              @retry="orders.refetch()"
            />
            <EmptyState
              v-else-if="ordersTotal === 0"
              title="Заявок нет"
              description="Заявки, отправленные из терминала, появятся здесь."
              compact
            />
            <template v-else>
              <div class="table-scroll">
                <DataTable :value="recentOrders" data-key="order_id" size="small" class="accounts__table">
                  <Column header="Время">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(data.created_at) }}</span>
                    </template>
                  </Column>
                  <Column field="instrument_id" header="Инструмент" />
                  <Column header="Сторона">
                    <template #body="{ data }">{{ sideLabel(data.side) }}</template>
                  </Column>
                  <Column header="Исполнено">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ data.filled_quantity }} / {{ data.quantity }}</span>
                    </template>
                  </Column>
                  <Column header="Статус">
                    <template #body="{ data }">
                      <StatusIndicator
                        :status="data.status"
                        :label="orderStatus(data.status).label"
                        :tone="orderStatus(data.status).tone"
                        size="sm"
                      />
                    </template>
                  </Column>
                  <Column header="Средняя цена">
                    <template #body="{ data }">
                      <MoneyText :value="data.avg_fill_price ?? null" :currency="selectedCurrency" size="sm" :tone="false" />
                    </template>
                  </Column>
                  <Column header="Причина отказа">
                    <template #body="{ data }">
                      <span v-if="data.reject_reason" class="detail__reject">{{ data.reject_reason }}</span>
                      <span v-else class="u-muted">—</span>
                    </template>
                  </Column>
                </DataTable>
              </div>
              <p v-if="ordersTotal > recentOrders.length" class="u-muted detail__hint">
                Показаны последние {{ recentOrders.length }} из {{ ordersTotal }} заявок.
              </p>
            </template>
          </div>

          <!-- ledger -->
          <div class="detail__section">
            <div class="u-row u-row--nowrap detail__section-head">
              <h4 class="u-grow">
                <History :size="14" aria-hidden="true" /> Журнал операций
              </h4>
              <span class="u-muted detail__count">проводок: {{ ledgerTotal }}</span>
            </div>
            <SkeletonBlock v-if="ledger.isPending.value" :lines="2" />
            <RetryPanel
              v-else-if="ledger.isError.value"
              compact
              :error="ledger.error.value"
              title="Журнал недоступен"
              @retry="ledger.refetch()"
            />
            <EmptyState
              v-else-if="ledgerTotal === 0"
              title="Проводок нет"
              description="Журнал заполняется при пополнении, сделках, комиссиях и корректировках."
              compact
            />
            <template v-else>
              <div class="table-scroll">
                <DataTable :value="recentLedger" data-key="entry_id" size="small" class="accounts__table">
                  <Column header="№">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ data.seq }}</span>
                    </template>
                  </Column>
                  <Column header="Время">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ formatDateTime(data.created_at) }}</span>
                    </template>
                  </Column>
                  <Column header="Тип">
                    <template #body="{ data }">{{ entryTypeLabel(data.entry_type) }}</template>
                  </Column>
                  <Column header="Инструмент">
                    <template #body="{ data }">{{ data.instrument_id ?? '—' }}</template>
                  </Column>
                  <Column header="Сумма">
                    <template #body="{ data }">
                      <MoneyText :value="data.amount" :currency="selectedCurrency" size="sm" signed />
                    </template>
                  </Column>
                  <Column header="Кол-во">
                    <template #body="{ data }">
                      <span class="u-tabular">{{ data.quantity }}</span>
                    </template>
                  </Column>
                  <Column header="Остаток">
                    <template #body="{ data }">
                      <MoneyText :value="data.balance_after" :currency="selectedCurrency" size="sm" :tone="false" />
                    </template>
                  </Column>
                </DataTable>
              </div>
              <p v-if="ledgerNote" class="u-muted detail__hint">{{ ledgerNote }}</p>
              <p v-if="ledgerTotal > recentLedger.length" class="u-muted detail__hint">
                Показаны последние {{ recentLedger.length }} из {{ ledgerTotal }} проводок.
              </p>
            </template>
          </div>
        </GlassPanel>

        <GlassPanel v-else label="Текущий счёт">
          <div class="u-row u-row--nowrap">
            <h3 class="u-grow">{{ selectedAccount.name }}</h3>
            <Lock :size="14" aria-hidden="true" class="u-muted" />
          </div>
          <Message severity="info" :closable="false">
            {{ registryKindLabel(selectedAccount) }} — доступна только для чтения. Реальная
            торговля через БКС не подключена; заявки и позиции по таким записям не
            отправляются. Выберите виртуальный счёт для работы.
          </Message>
          <p class="u-muted detail__hint">
            Привязка: {{ bindingText(selectedAccount) }} · Live: {{ liveText(selectedAccount) }} ·
            Обновлён: {{ formatDateTime(selectedAccount.updated_at) }}
          </p>
        </GlassPanel>

        <!-- ledger checks: only meaningful for virtual (paper) accounts -->
        <div v-if="selectedPaper" class="panes-2">
          <GlassPanel label="Журнал операций">
            <div class="u-row u-row--nowrap">
              <h3 class="u-grow">Сверка журнала</h3>
              <ShieldCheck :size="15" aria-hidden="true" class="u-muted" />
            </div>

            <p class="check__hint u-muted">
              Проверка пересчитывает цепочку контрольных сумм и баланс по журналу операций
              и сравнивает его с текущим состоянием счёта «{{ selectedAccount.name }}».
              Проверка ничего не меняет.
            </p>

            <Button
              label="Проверить журнал"
              severity="secondary"
              size="small"
              :loading="verifyLedger.isPending.value"
              :disabled="!accountId || verifyLedger.isPending.value"
              @click="runVerify"
            >
              <template #icon><Scale :size="14" aria-hidden="true" /></template>
            </Button>

            <Message v-if="ledgerError" severity="error" :closable="false" class="check__alert">
              <strong>Проверка не выполнена.</strong> {{ ledgerError.displayMessage }}
            </Message>

            <div v-if="ledgerResult" class="check__result">
              <div
                :class="['check__verdict', ledgerResult.ok ? 'check__verdict--ok' : 'check__verdict--bad']"
                role="status"
              >
                <component :is="ledgerResult.ok ? CircleCheck : CircleAlert" :size="15" aria-hidden="true" />
                <strong>{{ ledgerResult.ok ? 'Журнал сходится' : 'Обнаружены расхождения' }}</strong>
                <FreshnessIndicator v-if="verifyAt" :at="verifyAt" label="Запрос" compact />
              </div>

              <p v-if="ledgerResult.note" class="check__note u-muted">{{ ledgerResult.note }}</p>

              <ul v-if="!ledgerResult.chain_ok || !ledgerResult.cash_matches" class="check__issues">
                <li v-if="ledgerResult.first_bad_seq != null">
                  <CircleX :size="12" aria-hidden="true" />
                  <span>
                    Первое расхождение — seq {{ ledgerResult.first_bad_seq }}:
                    {{ ledgerResult.first_bad_reason || 'причина не указана' }}
                  </span>
                </li>
                <li v-if="!ledgerResult.cash_matches">
                  <CircleAlert :size="12" aria-hidden="true" />
                  <span>
                    Баланс счёта не совпадает с суммой проводок:
                    записано {{ ledgerResult.cash_recorded }}, по журналу
                    {{ ledgerResult.cash_from_ledger }}.
                  </span>
                </li>
              </ul>

              <dl class="check__balances">
                <div>
                  <dt>Проверено проводок</dt>
                  <dd class="u-tabular">{{ ledgerResult.entries_checked }}</dd>
                </div>
                <div>
                  <dt>Цепочка контрольных сумм</dt>
                  <dd>{{ ledgerResult.chain_ok ? 'сходится' : 'нарушена' }}</dd>
                </div>
                <div>
                  <dt>Расхождений</dt>
                  <dd class="u-tabular">{{ ledgerResult.mismatches }}</dd>
                </div>
                <div>
                  <dt>Баланс по журналу</dt>
                  <dd class="u-tabular">{{ ledgerResult.cash_from_ledger }}</dd>
                </div>
                <div>
                  <dt>Баланс счёта</dt>
                  <dd class="u-tabular">{{ ledgerResult.cash_recorded }}</dd>
                </div>
                <div>
                  <dt>Баланс совпадает</dt>
                  <dd>{{ ledgerResult.cash_matches ? 'да' : 'нет' }}</dd>
                </div>
                <div>
                  <dt>Начальная сумма</dt>
                  <dd class="u-mono detail__genesis" :title="ledgerResult.genesis_checksum">
                    {{ ledgerResult.genesis_checksum }}
                  </dd>
                </div>
              </dl>
            </div>
          </GlassPanel>

          <GlassPanel label="Сверка со счётом">
            <div class="u-row u-row--nowrap">
              <h3 class="u-grow">Сверка</h3>
              <Landmark :size="15" aria-hidden="true" class="u-muted" />
            </div>

            <p class="check__hint u-muted">
              Отчёт о сверке журнала, денег и позиций с состоянием счёта. Только чтение:
              сверка не исправляет данные и не отправляет заявки.
            </p>

            <Button
              label="Сформировать отчёт"
              severity="secondary"
              size="small"
              :loading="reconcile.isPending.value"
              :disabled="!accountId || reconcile.isPending.value"
              @click="runReconcile"
            >
              <template #icon><Scale :size="14" aria-hidden="true" /></template>
            </Button>

            <Message v-if="reconcileError" severity="error" :closable="false" class="check__alert">
              <strong>Сверка не выполнена.</strong> {{ reconcileError.displayMessage }}
            </Message>

            <div v-if="reconcileResult" class="check__result">
              <div
                :class="[
                  'check__verdict',
                  reconcileResult.ok ? 'check__verdict--ok' : 'check__verdict--bad',
                ]"
                role="status"
              >
                <component :is="reconcileResult.ok ? CircleCheck : CircleAlert" :size="15" aria-hidden="true" />
                <strong>
                  {{ reconcileResult.ok ? 'Замечаний нет' : `Замечаний: ${reconcileFailedCount}` }}
                </strong>
                <FreshnessIndicator :at="reconcileResult.as_of" label="Отчёт" compact />
              </div>

              <Message v-if="reconcileResult.report_only" severity="info" :closable="false" class="check__note">
                {{ reconcileResult.note || 'Отчёт только для чтения: расхождения не исправляются автоматически.' }}
              </Message>
              <p v-else-if="reconcileResult.note" class="check__note u-muted">{{ reconcileResult.note }}</p>

              <dl class="check__balances">
                <div>
                  <dt>Записано на счёте</dt>
                  <dd class="u-tabular">{{ reconcileResult.cash_recorded }}</dd>
                </div>
                <div>
                  <dt>По журналу</dt>
                  <dd class="u-tabular">{{ reconcileResult.cash_from_ledger }}</dd>
                </div>
                <div>
                  <dt>Стоимость позиций</dt>
                  <dd class="u-tabular">{{ reconcileResult.positions_book_value }}</dd>
                </div>
                <div>
                  <dt>Капитал по книге</dt>
                  <dd class="u-tabular">{{ reconcileResult.equity_book }}</dd>
                </div>
                <div>
                  <dt>Неприменённых намерений</dt>
                  <dd class="u-tabular">{{ reconcileResult.unapplied_intents }}</dd>
                </div>
              </dl>

              <ul class="check__findings">
                <li
                  v-for="finding in reconcileResult.findings"
                  :key="finding.check"
                  :class="['finding', { 'finding--bad': !finding.ok }]"
                >
                  <div class="finding__head">
                    <component :is="finding.ok ? CircleCheck : CircleAlert" :size="13" aria-hidden="true" />
                    <span class="finding__check">{{ checkLabel(finding.check) }}</span>
                    <Tag :value="seedLabel(finding)" :severity="seedTone(finding)" />
                  </div>
                  <p class="finding__detail">{{ finding.detail }}</p>
                  <p v-if="showManualAction(finding)" class="finding__action">
                    Действие: {{ finding.manual_action }}
                  </p>
                </li>
              </ul>
            </div>
          </GlassPanel>
        </div>
      </template>

      <GlassPanel v-else label="Журнал операций">
        <EmptyState
          title="Счёт не выбран"
          description="Выберите виртуальный счёт, чтобы проверить журнал операций и выполнить сверку."
          compact
        />
      </GlassPanel>

      <!-- --------------------------------------------------- broker section -->
      <GlassPanel label="Брокерские счета">
        <div class="u-row u-row--nowrap">
          <h3 class="u-grow">Брокерские счета (БКС)</h3>
          <Lock :size="14" aria-hidden="true" class="u-muted" />
        </div>

        <div class="broker">
          <div class="broker__status">
            <StatusIndicator status="unavailable" label="Не подключено" />
            <p class="u-muted broker__reason">{{ brokerUnavailableReason }}</p>
          </div>

          <Button
            label="Подключить БКС"
            severity="secondary"
            disabled
            aria-describedby="bcs-connect-reason"
          >
            <template #icon><Landmark :size="14" aria-hidden="true" /></template>
          </Button>
          <p id="bcs-connect-reason" class="broker__block-reason">
            Недоступно: официальный API БКС не подтверждён. Реальная торговля выключена в
            этой сборке — кнопка станет активной только после появления интеграции.
          </p>
        </div>

        <template v-if="otherAccounts.length > 0">
          <hr class="u-divider" />
          <p class="u-muted broker__section-hint">
            Сервер вернул записи, отличные от виртуальных счетов. Они доступны только для
            чтения: реальная торговля выключена, операции по ним не отправляются.
          </p>
          <div class="table-scroll">
            <DataTable :value="otherAccounts" data-key="account_id" size="small" class="accounts__table">
              <Column header="Счёт">
                <template #body="{ data }">
                  <div class="detail__registry-name">
                    <span>{{ data.name }}</span>
                    <span class="u-muted u-mono detail__registry-id">{{ data.account_id }}</span>
                  </div>
                </template>
              </Column>
              <Column header="Тип">
                <template #body="{ data }">{{ registryKindLabel(data) }}</template>
              </Column>
              <Column header="Статус">
                <template #body="{ data }">
                  <StatusIndicator :status="data.status ?? 'unknown'" size="sm" />
                </template>
              </Column>
              <Column header="Привязка">
                <template #body="{ data }">{{ bindingText(data) }}</template>
              </Column>
              <Column header="Live">
                <template #body="{ data }">{{ liveText(data) }}</template>
              </Column>
              <Column header="Обновлён">
                <template #body="{ data }">
                  <span class="u-tabular">{{ formatDateTime(data.updated_at) }}</span>
                </template>
              </Column>
            </DataTable>
          </div>
        </template>
        <p v-else class="u-muted broker__section-hint">
          Реестровых записей брокерских счетов нет: сервер их не возвращал.
        </p>
      </GlassPanel>
    </template>

    <!-- ----------------------------------------------------- create dialog -->
    <Dialog
      v-model:visible="createOpen"
      modal
      header="Новый виртуальный счёт"
      :style="{ width: 'min(480px, 94vw)' }"
    >
      <div class="create">
        <p class="u-muted create__hint">
          Счёт виртуальный: деньги ненастоящие, заявки исполняются по историческим данным.
          Валюта нового счёта — российский рубль (RUB). Реальный режим закрыт.
        </p>

        <div class="create__field">
          <label class="create__label" for="new-account-name">Название</label>
          <InputText
            id="new-account-name"
            v-model="newName"
            maxlength="60"
            placeholder="Например: Портфель стратегий"
            autocomplete="off"
            :invalid="Boolean(nameError)"
            :disabled="createAccount.isPending.value"
            :aria-describedby="nameError ? 'new-account-name-error' : undefined"
            class="create__control"
          />
          <p v-if="nameError" id="new-account-name-error" class="create__error" role="alert">
            {{ nameError }}
          </p>
        </div>

        <div class="create__field">
          <label class="create__label" for="new-account-capital">Стартовый капитал, ₽</label>
          <InputNumber
            input-id="new-account-capital"
            v-model="newCapital"
            :min="1000"
            :step="10000"
            :max-fraction-digits="2"
            mode="decimal"
            :invalid="Boolean(capitalError)"
            :disabled="createAccount.isPending.value"
            placeholder="100000"
            class="create__control"
            :pt="{ pcInputText: { 'aria-describedby': capitalError ? 'new-account-capital-error' : undefined } }"
          />
          <p v-if="capitalError" id="new-account-capital-error" class="create__error" role="alert">
            {{ capitalError }}
          </p>
        </div>

        <div class="create__field">
          <label class="create__label" for="new-account-profile">Профиль риска</label>
          <Select
            label-id="new-account-profile"
            v-model="newProfile"
            :options="profileOptions"
            option-label="label"
            option-value="value"
            aria-label="Профиль риска"
            :loading="riskProfiles.isPending.value"
            :disabled="riskProfiles.isError.value || profileOptions.length === 0 || createAccount.isPending.value"
            :invalid="Boolean(profileError)"
            class="create__control"
          >
            <template #option="slotProps">
              <div class="create__option">
                <span>{{ slotProps.option.label }}</span>
                <span v-if="slotProps.option.hint" class="create__option-hint">
                  {{ slotProps.option.hint }}
                </span>
              </div>
            </template>
            <template #empty>
              <span class="create__option-hint">Профили риска не загружены.</span>
            </template>
          </Select>
          <p v-if="profileError" class="create__error" role="alert">{{ profileError }}</p>
        </div>

        <Message v-if="createError" severity="error" :closable="false">
          <strong>Счёт не создан.</strong> {{ createError.displayMessage }}
          <ul v-if="otherFieldErrors.length" class="create__field-errors">
            <li v-for="field in otherFieldErrors" :key="field.field">
              <code>{{ field.field }}</code> — {{ field.message }}
            </li>
          </ul>
        </Message>

        <p v-if="createBlockReason" class="create__block-reason">{{ createBlockReason }}</p>
      </div>

      <template #footer>
        <Button
          label="Отмена"
          severity="secondary"
          text
          :disabled="createAccount.isPending.value"
          @click="createOpen = false"
        />
        <Button
          label="Создать"
          :loading="createAccount.isPending.value"
          :disabled="Boolean(createBlockReason) || createAccount.isPending.value"
          @click="submitCreate"
        >
          <template #icon><Plus :size="14" aria-hidden="true" /></template>
        </Button>
      </template>
    </Dialog>
  </div>
</template>

<style scoped>
.accounts__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.accounts__title {
  font-size: var(--font-20);
}

.accounts__subtitle {
  font-size: var(--font-12);
  max-width: 72ch;
  line-height: 1.5;
  margin-top: 2px;
}

.accounts__head-actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.accounts__panel-title {
  font-size: var(--font-14);
}

.accounts__aggregate {
  display: grid;
  grid-template-columns: minmax(0, 1.6fr) repeat(3, minmax(0, 1fr));
  gap: var(--space-2) var(--space-3);
  padding: var(--space-2) var(--space-3);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

.accounts__agg-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
  line-height: 1.35;
  min-width: 0;
}

.accounts__agg-num {
  font-size: var(--font-16);
  font-weight: 600;
}

.accounts__agg-eq {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--space-2);
  min-width: 0;
}

.accounts__agg-eq-item {
  display: inline-flex;
  align-items: baseline;
  gap: 4px;
}

.accounts__agg-eq-count {
  font-size: 10px;
}

.accounts__agg-note {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin: 0;
  padding-top: var(--space-2);
  border-top: 1px solid var(--border);
  font-size: 10px;
  line-height: 1.45;
  color: var(--muted);
}

.accounts__grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: var(--space-3);
}

.acct {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  min-width: 0;
}

.acct--active {
  border-color: var(--primary);
  background: var(--selected);
}

.acct__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-2);
}

.acct__title {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  color: var(--primary);
}

.acct__title h4 {
  font-size: var(--font-14);
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.acct__tags {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
  justify-content: flex-end;
}

.acct__hero {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
}

.acct__hero-label {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.acct__caption {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: 10px;
  min-width: 0;
}

.acct__facts {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-2);
  margin: 0;
}

.acct__facts > div {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
}

.acct__facts dt {
  font-size: 9px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.acct__facts dd {
  margin: 0;
  font-size: 11px;
  font-weight: 500;
  overflow-wrap: anywhere;
}

.acct__actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin-top: auto;
  padding-top: var(--space-1);
}

.acct__selected {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  font-size: 10px;
  font-weight: 600;
  color: var(--primary);
}

.detail__head {
  flex-wrap: wrap;
}

.detail__title {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
}

.detail__title h3 {
  font-size: var(--font-16);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.detail__facts {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-3);
  margin: 0;
  padding: var(--space-3);
  background: var(--canvas);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

.detail__facts > div {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.detail__facts dt {
  font-size: 9px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  color: var(--muted);
}

.detail__facts dd {
  margin: 0;
  font-size: var(--font-12);
  font-weight: 500;
  overflow-wrap: anywhere;
}

.detail__meta {
  align-items: center;
  gap: var(--space-2);
}

.detail__hint {
  font-size: 10px;
  line-height: 1.45;
  margin: 0;
}

.detail__section {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.detail__section-head {
  gap: var(--space-2);
  padding-top: var(--space-2);
  border-top: 1px solid var(--border);
}

.detail__section-head h4 {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: var(--font-12);
}

.detail__count {
  font-size: 10px;
  white-space: nowrap;
}

.detail__reject {
  font-size: 11px;
  color: var(--negative);
  overflow-wrap: anywhere;
}

.detail__genesis {
  max-width: 26ch;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  text-align: right;
}

.detail__registry-name {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
}

.detail__registry-id {
  font-size: 9px;
  overflow-wrap: anywhere;
}

.table-scroll {
  max-width: 100%;
  overflow-x: auto;
  min-width: 0;
}

.accounts__table {
  font-size: var(--font-12);
}

.check__hint {
  font-size: 11px;
  line-height: 1.5;
  margin-bottom: var(--space-1);
}

.check__alert {
  margin-top: var(--space-2);
  font-size: 11px;
}

.check__result {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  margin-top: var(--space-3);
}

.check__verdict {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  font-size: var(--font-12);
  flex-wrap: wrap;
}

.check__verdict--ok {
  background: var(--positive-soft);
  color: var(--positive);
}

.check__verdict--bad {
  background: var(--negative-soft);
  color: var(--negative);
}

.check__note {
  font-size: 11px;
  line-height: 1.45;
  margin: 0;
}

.check__issues {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
}

.check__issues li {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  line-height: 1.4;
  color: var(--negative);
}

.check__balances {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.check__balances > div {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
  line-height: 1.4;
}

.check__balances dt {
  color: var(--muted);
}

.check__balances dd {
  margin: 0;
  font-weight: 500;
  text-align: right;
  overflow-wrap: anywhere;
}

.check__findings {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.finding {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  font-size: 11px;
  line-height: 1.4;
  min-width: 0;
}

.finding--bad {
  border-color: color-mix(in srgb, var(--warning) 45%, var(--border));
  background: var(--warning-soft);
}

.finding__head {
  display: flex;
  align-items: center;
  gap: 5px;
  flex-wrap: wrap;
}

.finding__check {
  font-weight: 600;
}

.finding__detail {
  margin: 0;
  overflow-wrap: anywhere;
}

.finding__action {
  margin: 0;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.broker {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  align-items: flex-start;
}

.broker__status {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.broker__reason {
  font-size: var(--font-12);
  line-height: 1.5;
  max-width: 72ch;
}

.broker__block-reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.45;
  max-width: 72ch;
  margin: 0;
}

.broker__section-hint {
  font-size: 11px;
  line-height: 1.45;
  margin: 0;
}

.create {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.create__hint {
  font-size: var(--font-12);
  line-height: 1.5;
  margin: 0;
}

.create__field {
  display: flex;
  flex-direction: column;
  gap: 3px;
}

.create__label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.create__control {
  width: 100%;
}

.create__error {
  font-size: 11px;
  color: var(--negative);
  line-height: 1.4;
  margin: 0;
}

.create__block-reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.4;
  margin: 0;
}

.create__field-errors {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
}

.create__option {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.create__option-hint {
  font-size: 10px;
  color: var(--muted);
  line-height: 1.3;
  white-space: normal;
}

@media (max-width: 1023px) {
  .accounts__aggregate {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }

  .detail__facts {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 599px) {
  .accounts__aggregate {
    grid-template-columns: minmax(0, 1fr);
  }

  .detail__facts {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (prefers-reduced-motion: reduce) {
  .accounts__grid,
  .check__result,
  .finding {
    scroll-behavior: auto;
  }
}
</style>
