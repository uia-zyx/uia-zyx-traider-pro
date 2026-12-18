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
import Button from 'primevue/button'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import Message from 'primevue/message'
import Tag from 'primevue/tag'
import {
  ArrowUpRight,
  CircleAlert,
  CircleCheck,
  CircleX,
  Landmark,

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
  useAccounts,
  usePortfolio,
  useRiskProfiles,
} from '@/api/queries'
import {
  useReconcileAccount,
  useVerifyLedger,
} from '@/api/mutations'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import { toApiError, type ApiError } from '@/api/client'
import {
  formatDateTime,
} from '@/lib/format'
import type {
  Account,
  LedgerVerifyResult,
  ReconcileFinding,
  ReconcileReport,
} from '@/api/types'

type StatusTone = 'positive' | 'negative' | 'warning' | 'info' | 'neutral' | 'research' | 'busy'

const router = useRouter()
const context = useContextStore()
const tasks = useTasksStore()

const accounts = useAccounts()
const riskProfiles = useRiskProfiles()

const accountId = computed(() => context.accountId)
const currentAccount = useAccount(accountId)
const portfolio = usePortfolio(accountId)
const orders = useAccountOrders(accountId)
const ledger = useAccountLedger(accountId, { limit: 50 })

const verifyLedger = useVerifyLedger()
const reconcile = useReconcileAccount()

/* ----------------------------------------------------------- split lists */

const allAccounts = computed(() => accounts.data.value?.items ?? [])
const paperAccounts = computed(() => allAccounts.value.filter((account) => account.kind === 'paper'))

/** The only working account: the canonical «Виртуальный счёт» when present,
 * otherwise the context choice, otherwise the first virtual account. */
const primaryPaperAccount = computed<Account | null>(() => {
  const papers = paperAccounts.value
  if (papers.length === 0) return null
  return (
    papers.find((account) => account.name === 'Виртуальный счёт') ??
    papers.find((account) => account.account_id === accountId.value) ??
    papers[0] ??
    null
  )
})

watch(
  primaryPaperAccount,
  (account) => {
    if (account && account.account_id !== accountId.value) {
      context.setAccountId(account.account_id)
    }
  },
  { immediate: true },
)

const selectedAccount = computed<Account | null>(() => {
  const id = accountId.value
  if (!id) return null
  const detail = currentAccount.data.value
  if (detail && detail.account_id === id) return detail
  return allAccounts.value.find((account) => account.account_id === id) ?? null
})
const selectedPaper = computed(() => selectedAccount.value?.kind === 'paper')
const selectedCurrency = computed(() => selectedAccount.value?.currency ?? 'RUB')

function riskProfileLabel(id: string | undefined): string {
  if (!id) return '—'
  return riskProfiles.data.value?.find((profile) => profile.profile_id === id)?.name ?? id
}

/* ------------------------------------------------------------- selection */

function goToTerminal(account: Account): void {
  if (account.kind !== 'paper') return
  context.setAccountId(account.account_id)
  void router.push({ name: 'terminal' })
}

function refreshAll(): void {
  void accounts.refetch()
  if (!accountId.value || section.value === "bcs") return
  void currentAccount.refetch()
  void portfolio.refetch()
  void orders.refetch()
  void ledger.refetch()
}

/* ------------------------------------------------------------- accounts */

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

const detailAsOf = computed(() => portfolio.data.value?.as_of ?? null)
const detailEquity = computed(() => portfolio.data.value?.equity ?? null)
const detailCash = computed(() => portfolio.data.value?.cash ?? selectedAccount.value?.cash ?? null)
const detailPositionsValue = computed(() => portfolio.data.value?.positions_value ?? null)
const detailRealized = computed(() => portfolio.data.value?.realized_pnl ?? null)
const reserved = computed(() => {
  const available = selectedAccount.value?.buying_power
  return available != null && detailCash.value != null && Number(available) !== Number(detailCash.value)
})
const activity = ref<'positions'|'orders'|'ledger'>('positions')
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
  realized_pnl: 'Реализованный итог',
  adjustment: 'Корректировка',
}

function entryTypeLabel(entryType: string): string {
  return ENTRY_TYPE_LABELS[entryType] ?? entryType
}

/* -------------------------------------------------------- broker section */

/** One read-only BCS record in this build — never tradable. */
const section = ref<'paper'|'bcs'>('paper')

const broker = computed(() => allAccounts.value.find(a=>a.kind==='registry' && a.registry_kind==='bcs'))
</script>
<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <h1>Счета</h1>
      </div>
      <div class="page-head__actions">
        <Button
          aria-label="Обновить счета и сводку"
          severity="secondary"
          size="small"
          :loading="accounts.isFetching.value || portfolio.isFetching.value"
          @click="refreshAll"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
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

      <nav class="switcher" aria-label="Выбор счёта">
        <button :aria-pressed="section==='paper'" @click="section='paper'"><Wallet :size="16"/>Счёт 1</button>
        <button :aria-pressed="section==='bcs'" @click="section='bcs'"><Landmark :size="16"/>БКС</button>
      </nav>
      <template v-if="section==='paper'">
      <template v-if="selectedPaper && selectedAccount">
        <GlassPanel label="Виртуальный счёт">
          <div class="u-row u-row--nowrap detail__head">
            <div class="u-grow detail__title">

              <span>Виртуальный</span>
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
              <dt>В позициях по цене покупки</dt>
              <dd><MoneyText :value="detailPositionsValue" :currency="selectedCurrency" size="sm" :tone="false" /></dd>
            </div>
            <div>
                  <dt>Реализованный итог</dt>
              <dd><MoneyText :value="detailRealized" :currency="selectedCurrency" size="sm" signed /></dd>
            </div>

          </dl>
          <div class="detail__meta u-row">
            <FreshnessIndicator v-if="detailAsOf" :at="detailAsOf" label="Данные" compact />
            <span>Риск · {{ riskProfileLabel(selectedAccount.risk_profile_id) }}</span>
            <span v-if="reserved">Доступно для покупок <MoneyText :value="selectedAccount.buying_power" :currency="selectedCurrency" size="sm" :tone="false" /></span>
          </div>
        </GlassPanel>
        <GlassPanel label="Активность счёта">
          <nav class="activity" aria-label="Данные счёта">
            <button :aria-pressed="activity==='positions'" @click="activity='positions'">Позиции <small v-if="portfolio.data.value">{{ positionsCount }}</small></button>
            <button :aria-pressed="activity==='orders'" @click="activity='orders'">Заявки <small v-if="orders.data.value">{{ ordersTotal }}</small></button>
            <button :aria-pressed="activity==='ledger'" @click="activity='ledger'">Операции <small v-if="ledger.data.value">{{ ledgerTotal }}</small></button>
          </nav>
          <div v-if="activity==='positions'">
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
                  <Column header="Прибыль">
                    <template #body="{ data }">
                      <MoneyText :value="data.realized_pnl ?? null" :currency="selectedCurrency" size="sm" signed />
                    </template>
                  </Column>
                </DataTable>
              </div>
            </template>
          </div>

          <div v-else-if="activity==='orders'">
            <p class="u-muted" v-if="openOrdersCount">Активных заявок {{openOrdersCount}}</p>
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

          <div v-else>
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

        <details class="checks">
          <summary>Проверка журнала и сверка баланса</summary>
        <div class="panes-2">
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
                    Первое расхождение — запись {{ ledgerResult.first_bad_seq }}:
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
              <Scale :size="15" aria-hidden="true" class="u-muted" />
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

        </details>
      </template>

      <GlassPanel v-else label="Виртуальный счёт">
        <EmptyState
          title="Виртуального счёта нет"
          description="Счёт создаётся сервером при первом запуске. Перезапустите приложение — сервер добавит один виртуальный счёт."
          compact
        />
      </GlassPanel>

      <!-- --------------------------------------------------- broker section -->
      </template>

      <GlassPanel v-else label="Брокерский счёт">
        <div class="broker"><Landmark :size="22"/><strong>Только чтение</strong><StatusIndicator status="unavailable" label="Нет подключения" /></div>
        <p v-if="broker">{{broker.name}} · {{formatDateTime(broker.updated_at)}}</p>
        <p class="u-muted">Синхронизация с брокером недоступна. Баланс и позиции БКС не загружены, отправка заявок отключена.</p>
      </GlassPanel>
    </template>
  </div>
</template>
<style scoped>
.switcher,.activity,.broker {display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.switcher{background:var(--surface);border:1px solid var(--border);padding:4px;width:fit-content;border-radius:14px}
.switcher button,.activity button{font:inherit;font-weight:600;display:inline-flex;align-items:center;justify-content:center;gap:8px;cursor:pointer;background:transparent;color:var(--muted);padding:10px 20px;border:0;border-radius:10px}
.switcher button[aria-pressed=true]{color:var(--on-primary);background:var(--primary)}
.activity{border-bottom:1px solid var(--border)}
.activity button{padding:10px 12px;border-radius:0;border-bottom:2px solid transparent}
.activity button[aria-pressed=true]{color:var(--primary);border-color:currentColor}
.activity small{font-variant-numeric:tabular-nums;font-weight:500}
.activity button:hover,.switcher button:hover:not([aria-pressed=true]){background:var(--selected)}
.detail__title,.detail__meta{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.detail__meta{font-size:12px;color:var(--muted);border-top:1px solid var(--border);padding-top:12px}
.detail__facts{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:18px;margin:6px 0}
.detail__facts dt{font-size:12px;color:var(--muted);margin-bottom:6px}
.detail__facts dd{margin:0;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.detail__facts dd :deep(.money){font-size:clamp(14px,1.3vw,20px)}
.checks summary{cursor:pointer;color:var(--muted);font-weight:500;padding:12px 0}
.broker{gap:12px}
@media(max-width:950px){.detail__facts{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:540px){
.switcher{width:100%}.switcher button{flex:1}
.activity{gap:0;justify-content:space-between}.activity button{padding:10px 2px;font-size:12px;gap:4px}
.detail__facts{gap:16px 8px}.detail__facts dt{font-size:11px}
.detail__title{gap:6px;font-size:12px}.detail__meta{gap:8px}
}
.detail__hint {
  font-size: 10px;
  line-height: 1.45;
  margin: 0;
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

</style>
