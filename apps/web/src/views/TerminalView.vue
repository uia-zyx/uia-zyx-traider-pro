<script setup lang="ts">
/**
 * Terminal.
 *
 * Docked three-pane layout on desktop (watchlist / chart / ticket), with a
 * bottom tabbed area for positions, orders and the account capital summary. On
 * mobile the panes stack and the ticket moves into a bottom drawer.
 *
 * Contract notes for this build:
 * - there is NO fills/executions endpoint: the «Сделки» tab is gone and an
 *   honest note explains where filled quantity lives instead (orders carry
 *   `filled_quantity` / `avg_fill_price` / `remaining_quantity`);
 * - the watchlist is the real dataset instrument list (`useInstruments`); only
 *   the selected instrument has candles loaded, so no price is invented for the
 *   other rows;
 * - positions are valued at acquisition cost (`book_value`), never at an
 *   invented market price; there is no equity-snapshot endpoint, so the
 *   «Капитал» tab shows current totals only and says so;
 * - everything is paper-only. The kill switch blocks new orders but explicitly
 *   does NOT close open positions — it stops new risk, which is what the
 *   backend actually does.
 */
import { computed, ref, watch } from 'vue'
import { useConfirm } from 'primevue/useconfirm'
import Button from 'primevue/button'
import SelectButton from 'primevue/selectbutton'
import Tabs from 'primevue/tabs'
import TabList from 'primevue/tablist'
import Tab from 'primevue/tab'
import TabPanels from 'primevue/tabpanels'
import TabPanel from 'primevue/tabpanel'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import Drawer from 'primevue/drawer'
import {
  ShieldAlert,
  RefreshCw,
  Star,
  Maximize2,
  Minimize2,
} from 'lucide-vue-next'
import OrderTicket from '@/components/domain/OrderTicket.vue'
import AccountSelect from '@/components/domain/AccountSelect.vue'
import InstrumentSelect from '@/components/domain/InstrumentSelect.vue'
import CandleChart from '@/components/charts/CandleChart.vue'
import IndicatorPanels from '@/components/charts/IndicatorPanels.vue'
import Dialog from 'primevue/dialog'
import IndicatorPicker from '@/components/domain/IndicatorPicker.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import IntradayReport from '@/components/domain/IntradayReport.vue'
import MoneyText from '@/components/ui/MoneyText.vue'
import DonutChart from '@/components/charts/DonutChart.vue'

import {
  useAccountOrders,
  useBars,
  useIndicatorCatalog,
  useIndicators,
  useInstruments,
  usePortfolio,
} from '@/api/queries'
import { useCancelOrder, useKillSwitch } from '@/api/mutations'
import { useContextStore } from '@/stores/context'
import { usePreferencesStore } from '@/stores/preferences'
import { useTasksStore } from '@/stores/tasks'
import { formatDateTime, formatMoney, formatNumber } from '@/lib/format'
import type { Order, Position } from '@/api/types'

const context = useContextStore()
const tasks = useTasksStore()
const preferences = usePreferencesStore()
const confirm = useConfirm()

/* ------------------------------------------------------------------ data */

const accountId = computed(() => context.accountId)
const manifestId = computed(() => context.manifestId)
const instrumentId = computed(() => context.instrumentId)

const portfolio = usePortfolio(accountId)
const orders = useAccountOrders(accountId, { refetchInterval: 10_000 })
const instruments = useInstruments(manifestId)
const bars = useBars(manifestId, instrumentId, computed(() => context.intervalMin), true)

/**
 * Default to a real instrument once the dataset list arrives, and drop an id
 * that no longer belongs to the selected dataset. The chart and the watchlist
 * are otherwise dead-ends on a fresh profile.
 */
watch(
  () => [instruments.data.value, manifestId.value] as const,
  ([list, dataset]) => {
    if (!list) return
    const ids = list.map((item) => item.instrument_id)
    if (instrumentId.value && ids.includes(instrumentId.value)) return
    const first = list[0]
    if (first) {
      context.selectInstrument(first.instrument_id, first.symbol || first.secid || first.instrument_id)
    } else if (instrumentId.value && dataset) {
      // dataset changed and has no instruments: clear the stale selection
      context.selectInstrument(null, null)
    }
  },
  { immediate: true },
)

/* ------------------------------------------------------------- chart state */

const intervalOptions = [
  { label: '5м', value: 5 },
  { label: '10м', value: 10 },
  { label: '15м', value: 15 },
  { label: '30м', value: 30 },
  { label: '1ч', value: 60 },
  { label: '2ч', value: 120 },
  { label: '3ч', value: 180 },
  { label: '6ч', value: 360 },
]

const intervalValue = computed({
  get: () => context.intervalMin,
  set: (value: number) => context.setIntervalMin(value),
})

const chartExpanded = ref(false)
const activeBottomTab = ref('positions')
const ticketVisible = ref(false)

const barsList = computed(() => bars.data.value?.bars ?? [])
const lastBar = computed(() => barsList.value.at(-1) ?? null)
const lastClose = computed(() => lastBar.value?.close ?? null)

/* ---------------------------------------------------------- indicators -- */

/**
 * Which indicators the terminal draws. Persisted in the preferences store as
 * identifiers only (no money, no secrets), so the panel reopens as the user left
 * it and a shared link cannot carry a price.
 */
const indicatorIds = ref<string[]>(
  [...preferences.terminalIndicators],
)

watch(
  indicatorIds,
  (value) => {
    preferences.setTerminalIndicators(value)
  },
  { deep: true },
)

const indicatorsOpen = ref(false)
const indicatorCatalog = useIndicatorCatalog()
const indicatorSeries = useIndicators(
  computed(() => barsList.value.length ? manifestId.value : null),
  instrumentId,
  computed(() => context.intervalMin),
  indicatorIds,
)

/** Overlays drawn on the price scale; safe when the request has not resolved. */
const chartOverlays = computed(() => {
  const payload = indicatorSeries.data.value
  if (!payload) return []
  return payload.series
    .filter((series) => series.panel === 'overlay')
    .map((series) => ({
      indicator_id: series.indicator_id,
      label: series.label,
      ts: payload.ts,
      values: series.values,
    }))
})

const oscillatorSeries = computed(() => indicatorSeries.data.value?.series ?? [])
const oscillatorPanels = computed(() =>
  oscillatorSeries.value.filter((series) => series.panel !== 'overlay'),
)

const indicatorNotice = computed(() => {
  if (!indicatorIds.value.length) return ''
  if (indicatorSeries.isError.value) {
    return indicatorSeries.error.value?.message ?? 'Индикаторы недоступны.'
  }
  const payload = indicatorSeries.data.value
  if (!payload) return ''
  return payload.message ?? ''
})

const chartUnavailableReason = computed(() => {
  if (!manifestId.value) return 'Набор данных не выбран. Откройте «Данные» и загрузите свечи MOEX.'
  if (!instrumentId.value) return 'Инструмент не выбран.'
  if (bars.isError.value) return bars.error.value?.message ?? 'Свечи недоступны.'
  if (barsList.value.length === 0 && !bars.isPending.value) {
    return 'В выбранном наборе нет свечей для этого инструмента.'
  }
  return ''
})

/* -------------------------------------------------------------- watchlist */

interface WatchlistRow {
  instrument_id: string
  symbol: string
}

/**
 * The watchlist is the real instrument list of the selected dataset. Prices are
 * only shown for the selected instrument because bars are fetched for one
 * symbol at a time — nothing is fabricated for the other rows.
 */
const watchlistRows = computed<WatchlistRow[]>(() =>
  (instruments.data.value ?? []).map((item) => ({
    instrument_id: item.instrument_id,
    symbol: item.symbol || item.secid || item.instrument_id,
  })),
)

const watchlistUnavailableReason = computed(() => {
  if (!manifestId.value) return 'Набор данных не выбран. Откройте «Данные» и загрузите свечи MOEX.'
  if (instruments.isError.value) return instruments.error.value?.message ?? 'Инструменты недоступны.'
  if (watchlistRows.value.length === 0 && !instruments.isPending.value) {
    return 'В выбранном наборе нет инструментов.'
  }
  return ''
})

function selectWatchlistItem(row: WatchlistRow): void {
  context.selectInstrument(row.instrument_id, row.symbol)
}

/* ------------------------------------------------------ portfolio / orders */

const positions = computed<Position[]>(() => portfolio.data.value?.positions ?? [])

const portfolioEquity = computed(() => portfolio.data.value?.equity ?? null)
const portfolioCash = computed(() => portfolio.data.value?.cash ?? null)
const portfolioPositionsValue = computed(
  () => portfolio.data.value?.positions_value ?? portfolio.data.value?.book_value_total ?? null,
)
const portfolioRealizedPnl = computed(() => portfolio.data.value?.realized_pnl ?? null)

/** Cash vs booked positions — a quick capital-structure read. */
const portfolioSegments = computed(() => {
  const cash = Number(portfolioCash.value ?? 0)
  const positionsValue = Number(portfolioPositionsValue.value ?? 0)
  return [
    { label: 'Денежные средства', value: Number.isFinite(cash) ? cash : 0 },
    { label: 'Стоимость позиций', value: Number.isFinite(positionsValue) ? positionsValue : 0 },
  ].filter((segment) => segment.value > 0)
})

/** Order statuses from the backend state machine (`oms/orders.py`). */
const ORDER_OPEN_STATUSES = new Set([
  'new',
  'validated',
  'submitted',
  'partially_filled',
  'unknown',
])
const ORDER_CANCELLABLE_STATUSES = new Set([
  'new',
  'validated',
  'submitted',
  'partially_filled',
])

type OrderTone = 'positive' | 'negative' | 'warning' | 'info' | 'neutral' | 'busy'

const ORDER_STATUS_LABELS: Record<string, string> = {
  new: 'Новая',
  validated: 'Проверена',
  submitted: 'Отправлена',
  partially_filled: 'Частично исполнена',
  filled: 'Исполнена',
  cancelled: 'Отменена',
  rejected: 'Отклонена',
  expired: 'Истекла',
  unknown: 'Исход неизвестен',
}

const ORDER_STATUS_TONES: Record<string, OrderTone> = {
  new: 'neutral',
  validated: 'info',
  submitted: 'busy',
  partially_filled: 'busy',
  filled: 'positive',
  cancelled: 'warning',
  rejected: 'negative',
  expired: 'neutral',
  unknown: 'warning',
}

function orderStatusLabel(status: string): string {
  return ORDER_STATUS_LABELS[status] ?? status
}

function orderStatusTone(status: string): OrderTone {
  return ORDER_STATUS_TONES[status] ?? 'neutral'
}

function sideLabel(side: string): string {
  if (side === 'buy') return 'Покупка'
  if (side === 'sell') return 'Продажа'
  return side || '—'
}

function sideClass(side: string): string {
  if (side === 'buy') return 'u-positive'
  if (side === 'sell') return 'u-negative'
  return 'u-muted'
}

function orderTypeLabel(type: string): string {
  if (type === 'limit') return 'Лимитная'
  if (type === 'market') return 'Рыночная'
  return type || '—'
}

const orderRows = computed<Order[]>(() => orders.data.value?.items ?? [])
const ordersTotal = computed(() => orders.data.value?.total ?? 0)
const ordersTruncated = computed(() => ordersTotal.value > orderRows.value.length)

const openOrders = computed(() =>
  orderRows.value.filter((order) => ORDER_OPEN_STATUSES.has(order.status)),
)
const unknownOrders = computed(() =>
  orderRows.value.filter((order) => order.status === 'unknown'),
)

const canCancel = (order: Order): boolean => ORDER_CANCELLABLE_STATUSES.has(order.status)

/* --------------------------------------------------------------- actions */

const cancelOrder = useCancelOrder()
const killSwitch = useKillSwitch()

function requestCancel(order: Order): void {
  confirm.require({
    message: `Отменить заявку «${sideLabel(order.side)}» ${order.quantity} по инструменту ${
      order.symbol ?? order.instrument_id
    }?`,
    header: 'Отмена заявки',
    icon: 'pi pi-exclamation-triangle',
    rejectLabel: 'Оставить',
    acceptLabel: 'Отменить заявку',
    acceptClass: 'p-button-danger',
    accept: () => {
      cancelOrder.mutate(
        { orderId: order.order_id, accountId: order.account_id },
        {
          onSuccess: () => tasks.notifySuccess('Заявка отменена', 'Отмена отправлена серверу.'),
          onError: (error) => tasks.notifyError('Не удалось отменить заявку', error.message),
        },
      )
    },
  })
}

function requestKillSwitch(): void {
  const account = accountId.value
  if (!account) return
  confirm.require({
    header: 'Остановить торговлю',
    message:
      'Новые заявки по этому счёту будут заблокированы.\n\n' +
      'Открытые позиции НЕ закрываются автоматически — это защита от новых рисков, а не ликвидация портфеля.',
    icon: 'pi pi-shield',
    rejectLabel: 'Отмена',
    acceptLabel: 'Остановить торговлю',
    acceptClass: 'p-button-danger',
    accept: () => {
      killSwitch.mutate(
        { accountId: account, reason: 'Остановка из терминала' },
        {
          onSuccess: (result) => {
            if (result.active) {
              tasks.notifyWarn(
                'Торговля остановлена',
                `Причина: ${result.reason}. Новые заявки по счёту заблокированы; открытые позиции не закрывались.`,
              )
            } else {
              tasks.notifyInfo('Переключатель не активен', result.reason)
            }
          },
          onError: (error) => tasks.notifyError('Не удалось остановить торговлю', error.message),
        },
      )
    },
  })
}

function refreshAll(): void {
  portfolio.refetch()
  orders.refetch()
  instruments.refetch()
  bars.refetch()
}

function onSubmitted(): void {
  ticketVisible.value = false
  activeBottomTab.value = 'orders'
  orders.refetch()
  portfolio.refetch()
}

function onReconcile(): void {
  ticketVisible.value = false
  activeBottomTab.value = 'orders'
  orders.refetch()
}
</script>

<template>
  <div class="terminal">
    <div class="terminal__head">
      <div class="page-head">
        <div class="page-head__title">
          <p class="page-head__eyebrow">Торговля</p>
          <h1>Терминал</h1>
          <p class="page-head__lead">График, наблюдение и виртуальные заявки.</p>
        </div>
      </div>
    </div>

    <!-- --------------------------------------------------------- toolbar -->
    <div class="terminal__toolbar" role="toolbar" aria-label="Панель терминала">
      <div class="terminal__toolbar-left">
        <AccountSelect compact label="Счёт" />
        <InstrumentSelect compact label="Инструмент" />
        <div class="terminal__interval">
          <span class="terminal__interval-label">Интервал</span>
          <SelectButton
            v-model="intervalValue"
            :options="intervalOptions"
            option-label="label"
            option-value="value"
            :allow-empty="false"
            aria-label="Интервал свечей"
          />
        </div>
      </div>

      <div class="terminal__toolbar-right">
        <FreshnessIndicator :at="lastBar?.at ?? bars.data.value?.available_at ?? null" label="свечи" />
        <Button
          aria-label="Обновить данные терминала"
          severity="secondary"
          text
          size="small"
          @click="refreshAll"
        >
          <template #icon><RefreshCw :size="15" aria-hidden="true" /></template>
        </Button>
        <Button
          label="Остановить торговлю"
          severity="danger"
          outlined
          size="small"
          :loading="killSwitch.isPending.value"
          :disabled="!accountId"
          @click="requestKillSwitch"
        >
          <template #icon><ShieldAlert :size="15" aria-hidden="true" /></template>
        </Button>
        <Button
          class="terminal__ticket-toggle"
          label="Заявка"
          size="small"
          @click="ticketVisible = true"
        />
      </div>
    </div>

    <!-- ------------------------------------------------------------ panes -->
    <IntradayReport :manifest="manifestId" :selected="instrumentId" :items="watchlistRows" />
    <div :class="['terminal__panes', { 'terminal__panes--expanded': chartExpanded }]">
      <!-- watchlist -->
      <aside class="terminal__watchlist" aria-label="Список наблюдения">
        <div class="terminal__watchlist-head">
          <h2 class="terminal__panel-title">Наблюдение</h2>
          <Star :size="14" aria-hidden="true" class="u-muted" />
        </div>

        <div
          v-if="instruments.isPending.value && !watchlistUnavailableReason"
          class="terminal__watchlist-body"
        >
          <SkeletonBlock :lines="5" />
        </div>
        <div v-else-if="instruments.isError.value" class="terminal__watchlist-body">
          <RetryPanel
            :error="instruments.error.value"
            compact
            title="Инструменты недоступны"
            @retry="instruments.refetch()"
          />
        </div>
        <div v-else-if="watchlistUnavailableReason" class="terminal__watchlist-body">
          <p class="terminal__watchlist-empty u-muted">{{ watchlistUnavailableReason }}</p>
        </div>
        <ul v-else class="terminal__watchlist-list">
          <li v-for="item in watchlistRows" :key="item.instrument_id">
            <button
              type="button"
              :class="[
                'terminal__watchlist-item',
                { 'terminal__watchlist-item--active': item.instrument_id === instrumentId },
              ]"
              :aria-current="item.instrument_id === instrumentId ? 'true' : undefined"
              @click="selectWatchlistItem(item)"
            >
              <span class="terminal__watchlist-symbol">{{ item.symbol }}</span>
              <span
                v-if="item.instrument_id === instrumentId"
                class="terminal__watchlist-price u-tabular"
              >
                {{ lastClose === null ? '—' : formatNumber(lastClose, 2) }}
              </span>
            </button>
          </li>
        </ul>

        <p class="terminal__watchlist-count u-muted">
          Инструментов в наборе: {{ watchlistRows.length }}
        </p>
      </aside>

      <!-- chart -->
      <section class="terminal__chart" aria-label="График">
        <div class="terminal__chart-head">
          <div class="terminal__chart-title">
            <strong>{{ context.symbol ?? 'инструмент не выбран' }}</strong>
            <span v-if="lastClose !== null" class="terminal__chart-price u-tabular">
              {{ formatNumber(lastClose, 2) }} ₽
            </span>
          </div>
          <Button
            :aria-label="chartExpanded ? 'Свернуть график' : 'Развернуть график'"
            severity="secondary"
            text
            size="small"
            @click="chartExpanded = !chartExpanded"
          >
            <template #icon>
              <Minimize2 v-if="chartExpanded" :size="15" aria-hidden="true" />
              <Maximize2 v-else :size="15" aria-hidden="true" />
            </template>
          </Button>
        </div>

        <div class="indicator-toolbar">
          <Button size="small" severity="secondary" outlined :label="`Индикаторы · ${indicatorIds.length}`" @click="indicatorsOpen=true"/>
        </div>
        <Dialog v-model:visible="indicatorsOpen" modal header="Индикаторы графика" :style="{width:'620px',maxWidth:'calc(100vw - 24px)'}" :draggable="false">
        <IndicatorPicker
          class="terminal__indicators"
          :catalog="indicatorCatalog.data.value ?? null"
          :loading="indicatorCatalog.isPending.value"
          :error="
            indicatorCatalog.isError.value
              ? (indicatorCatalog.error.value?.message ?? 'Каталог индикаторов недоступен.')
              : null
          "
          :selected="indicatorIds"
          @update:selected="indicatorIds = $event"
          @retry="indicatorCatalog.refetch()"
        />
        </Dialog>
        <div class="terminal__chart-body">
          <RetryPanel
            v-if="bars.isError.value"
            :error="bars.error.value"
            compact
            title="Свечи недоступны"
            @retry="bars.refetch()"
          />
          <SkeletonBlock v-else-if="manifestId && (instrumentId ? bars.isPending.value : instruments.isPending.value)" :lines="4" />
          <CandleChart
            v-else-if="barsList.length > 0"
            :bars="barsList"
            :symbol="context.symbol ?? ''"
            :visible-bars="120"
            :height="chartExpanded ? 620 : 420"
            :moving-average="0"
            :overlays="chartOverlays"
          />
          <EmptyState
            v-else
            title="Нет данных для графика"
            :description="chartUnavailableReason"
          />
        </div>

        <p v-if="indicatorNotice" class="terminal__indicator-note u-muted">
          {{ indicatorNotice }}
        </p>
        <!--
          Осцилляторы прячутся под disclosure-блок: иначе на ноутбучной высоте
          они выдавливают свечи, и график перестаёт быть графиком. Свёрнутое
          состояние — не «нет данных», поэтому счётчик панелей виден в summary.
        -->
        <details v-if="oscillatorSeries.length" class="terminal__oscillators">
          <summary class="terminal__oscillators-summary">
            Осцилляторы ({{ oscillatorPanels.length }})
          </summary>
          <IndicatorPanels :series="oscillatorSeries" :height="chartExpanded ? 96 : 72" />
        </details>
      </section>

      <!-- ticket (desktop) -->
      <div class="terminal__ticket">
        <OrderTicket @submitted="onSubmitted" @reconcile="onReconcile" />
      </div>
    </div>

    <!-- ----------------------------------------------------- bottom tables -->
    <section class="terminal__bottom" aria-label="Позиции, заявки и капитал">
      <Tabs v-model:value="activeBottomTab">
        <TabList>
          <Tab value="positions">Позиции ({{ positions.length }})</Tab>
          <Tab value="orders">Заявки ({{ orderRows.length }})</Tab>
          <Tab value="equity">Капитал</Tab>
        </TabList>

        <TabPanels>
          <TabPanel value="positions">
            <EmptyState
              v-if="!accountId"
              title="Счёт не выбран"
              description="Выберите виртуальный счёт в панели инструментов — позиции, заявки и капитал привязаны к счёту."
              compact
            />
            <RetryPanel
              v-else-if="portfolio.isError.value"
              :error="portfolio.error.value"
              compact
              title="Портфель недоступен"
              @retry="portfolio.refetch()"
            />
            <SkeletonBlock v-else-if="portfolio.isPending.value" :lines="3" />
            <EmptyState
              v-else-if="positions.length === 0"
              title="Позиций нет"
              description="Открытые позиции появятся здесь после исполнения заявок."
              compact
            />
            <template v-else>
              <DataTable
                :value="positions"
                size="small"
                scrollable
                class="terminal__table"
                data-key="instrument_id"
              >
                <Column field="symbol" header="Инструмент" sortable>
                  <template #body="{ data }">
                    <span class="u-mono">{{ data.symbol ?? '—' }}</span>
                  </template>
                </Column>
                <Column field="quantity" header="Кол-во" sortable>
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatNumber(data.quantity, 0) }}</span>
                  </template>
                </Column>
                <Column field="avg_price" header="Средняя цена">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatNumber(data.avg_price, 2) }}</span>
                  </template>
                </Column>
                <Column field="book_value" header="Стоимость">
                  <template #body="{ data }">
                    <MoneyText :value="data.book_value ?? null" size="sm" :tone="false" />
                  </template>
                </Column>
                <Column field="realized_pnl" header="Закрытый результат">
                  <template #body="{ data }">
                    <MoneyText :value="data.realized_pnl ?? null" size="sm" signed />
                  </template>
                </Column>
                <Column field="updated_at" header="Обновлено">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatDateTime(data.updated_at) }}</span>
                  </template>
                </Column>
              </DataTable>
              <p class="terminal__bottom-note u-muted">
                {{
                  portfolio.data.value?.note ||
                  'Оценка по цене приобретения: рыночные цены не подставляются.'
                }}
              </p>
            </template>
          </TabPanel>

          <TabPanel value="orders">
            <EmptyState
              v-if="!accountId"
              title="Счёт не выбран"
              description="Выберите виртуальный счёт в панели инструментов — заявки привязаны к счёту."
              compact
            />
            <RetryPanel
              v-else-if="orders.isError.value"
              :error="orders.error.value"
              compact
              title="Заявки недоступны"
              @retry="orders.refetch()"
            />
            <SkeletonBlock v-else-if="orders.isPending.value" :lines="3" />
            <EmptyState
              v-else-if="orderRows.length === 0"
              title="Заявок нет"
              description="Проверьте и отправьте заявку — она появится здесь со статусом и исполненным объёмом."
              compact
            />
            <template v-else>
              <DataTable
                :value="orderRows"
                size="small"
                scrollable
                class="terminal__table"
                data-key="order_id"
              >
                <Column field="created_at" header="Время" sortable>
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatDateTime(data.created_at) }}</span>
                  </template>
                </Column>
                <Column field="symbol" header="Инструмент">
                  <template #body="{ data }">
                    <span class="u-mono">{{ data.symbol ?? '—' }}</span>
                  </template>
                </Column>
                <Column field="side" header="Сторона">
                  <template #body="{ data }">
                    <span :class="sideClass(data.side)">{{ sideLabel(data.side) }}</span>
                  </template>
                </Column>
                <Column field="order_type" header="Тип">
                  <template #body="{ data }">
                    <span>{{ orderTypeLabel(data.order_type) }}</span>
                  </template>
                </Column>
                <Column field="quantity" header="Кол-во">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatNumber(data.quantity, 0) }}</span>
                  </template>
                </Column>
                <Column field="filled_quantity" header="Исполнено">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatNumber(data.filled_quantity, 0) }}</span>
                  </template>
                </Column>
                <Column field="remaining_quantity" header="Остаток">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatNumber(data.remaining_quantity, 0) }}</span>
                  </template>
                </Column>
                <Column field="price" header="Цена">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatNumber(data.price, 2) }}</span>
                  </template>
                </Column>
                <Column field="avg_fill_price" header="Средняя цена исполнения">
                  <template #body="{ data }">
                    <span class="u-tabular">{{ formatNumber(data.avg_fill_price, 2) }}</span>
                  </template>
                </Column>
                <Column field="status" header="Статус">
                  <template #body="{ data }">
                    <StatusIndicator
                      :status="data.status"
                      :label="orderStatusLabel(data.status)"
                      :tone="orderStatusTone(data.status)"
                      size="sm"
                    />
                  </template>
                </Column>
                <Column field="reject_reason" header="Причина отклонения">
                  <template #body="{ data }">
                    <span
                      v-if="data.reject_reason"
                      class="terminal__reject-reason"
                      :title="data.reject_reason"
                    >
                      {{ data.reject_reason }}
                    </span>
                    <span v-else class="u-muted">—</span>
                  </template>
                </Column>
                <Column header="Действие">
                  <template #body="{ data }">
                    <Button
                      v-if="canCancel(data)"
                      label="Отменить"
                      severity="danger"
                      text
                      size="small"
                      :disabled="cancelOrder.isPending.value"
                      @click="requestCancel(data)"
                    />
                    <span v-else class="u-muted">—</span>
                  </template>
                </Column>
              </DataTable>

              <p v-if="ordersTruncated" class="terminal__bottom-note u-muted">
                Показано {{ orderRows.length }} из {{ ordersTotal }} заявок — загружены последние 200.
              </p>
              <p v-if="openOrders.length > 0" class="terminal__bottom-note u-muted">
                Открытых заявок: {{ openOrders.length }}
              </p>
              <p
                v-if="unknownOrders.length > 0"
                class="terminal__bottom-note terminal__bottom-note--warning"
              >
                Заявок с неизвестным исходом: {{ unknownOrders.length }} — сверьте список перед
                повторной отправкой.
              </p>
            </template>
          </TabPanel>

          <TabPanel value="equity">
            <EmptyState
              v-if="!accountId"
              title="Счёт не выбран"
              description="Выберите виртуальный счёт в панели инструментов — итоги считаются по счёту."
              compact
            />
            <RetryPanel
              v-else-if="portfolio.isError.value"
              :error="portfolio.error.value"
              compact
              title="Портфель недоступен"
              @retry="portfolio.refetch()"
            />
            <SkeletonBlock v-else-if="portfolio.isPending.value" :lines="3" />
            <div v-else class="terminal__equity">
              <div class="terminal__equity-head">
                <span class="u-muted">Итоги счёта</span>
                <FreshnessIndicator
                  :at="portfolio.data.value?.as_of ?? null"
                  label="портфель"
                  compact
                />
              </div>
              <div class="terminal__equity-figures">
                <div class="terminal__equity-item">
                  <span class="u-muted">Капитал</span>
                  <MoneyText :value="portfolioEquity" size="lg" :tone="false" />
                </div>
                <div class="terminal__equity-item">
                  <span class="u-muted">Денежные средства</span>
                  <MoneyText :value="portfolioCash" size="md" :tone="false" />
                </div>
                <div class="terminal__equity-item">
                  <span class="u-muted">Стоимость позиций</span>
                  <MoneyText :value="portfolioPositionsValue" size="md" :tone="false" />
                </div>
                <div class="terminal__equity-item">
                  <span class="u-muted">Закрытый результат</span>
                  <MoneyText :value="portfolioRealizedPnl" size="md" signed />
                </div>
              </div>
              <div v-if="portfolioSegments.length > 1" class="terminal__equity-chart">
                <DonutChart
                  :segments="portfolioSegments"
                  :center-value="portfolioEquity === null ? '—' : formatMoney(portfolioEquity, 'RUB', 0)"
                  center-label="капитал"
                  :description="'Денежные средства и стоимость позиций'"
                  :height="132"
                />
              </div>
              <p class="u-muted terminal__equity-note">
                Кривая капитала и результат за день пока недоступны: история стоимости портфеля
                не ведётся, а рыночные цены не подставляются. «Стоимость позиций» — оценка по
                цене приобретения.
              </p>
            </div>
          </TabPanel>
        </TabPanels>
      </Tabs>
    </section>

    <!-- mobile ticket drawer -->
    <Drawer
      v-model:visible="ticketVisible"
      position="bottom"
      header="Заявка"
      :modal="true"
      class="terminal__ticket-drawer"
    >
      <OrderTicket @submitted="onSubmitted" @reconcile="onReconcile" />
    </Drawer>

    <p class="terminal__disclaimer">
      Только виртуальные заявки · реальная торговля отключена
    </p>
  </div>
</template>

<style scoped>
.terminal {
  display: flex;
  flex-direction: column;
  height: 100%;
  min-height: 0;
  min-width: 0;
  gap: var(--space-2);
  padding: var(--space-2);
  /*
   * Прокрутка вместо обрезки. Раньше здесь стоял `overflow: hidden`, и на
   * ноутбучной высоте график (320px) клипался до 162px: свечи превращались в
   * полоску, а пользователь видел «нет данных». Лучше прокрутить экран, чем
   * показать обрезанный график.
   */
  overflow-y: auto;
  overflow-x: hidden;
}

.terminal__head {
  flex-shrink: 0;
  padding: 0 6px;
}

.terminal__head .page-head__title {
  flex-direction: row;
  align-items: baseline;
  gap: 10px;
  flex-wrap: wrap;
}

.terminal__head .page-head__eyebrow {
  order: 1;
}

.terminal__head h1 {
  order: 2;
}

.terminal__head .page-head__lead {
  order: 3;
}

.terminal__head .page-head__eyebrow,
.terminal__head .page-head__lead {
  font-size: var(--font-12);
  margin: 0;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  max-width: 60ch;
}

.terminal__head h1 {
  font-size: 20px;
  letter-spacing: -0.4px;
}

.terminal__toolbar {
  display: flex;
  align-items: flex-end;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
  flex-shrink: 0;
}

.terminal__toolbar-left {
  display: flex;
  align-items: flex-end;
  gap: var(--space-3);
  flex-wrap: wrap;
  min-width: 0;
}

.terminal__toolbar-right {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.terminal > * {flex-shrink:0}
.terminal__interval :deep(.p-selectbutton) {flex-wrap:wrap}
.terminal__interval {max-width:100%;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
}

.terminal__interval-label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.terminal__ticket-toggle {
  display: none;
}

.terminal__panes {
  display: grid;
  grid-template-columns: 200px minmax(0, 1fr) 320px;
  gap: var(--space-2);
  min-height: 505px;
  flex: 1 0 auto;
  align-items: stretch;
}

.terminal__panes.terminal__panes--expanded {grid-template-columns: minmax(0,1fr)}
.terminal__panes--expanded .terminal__watchlist,.terminal__panes--expanded .terminal__ticket{display:none}
.terminal__panes--expanded .terminal__chart-body{min-height:65vh}

.terminal__watchlist {
  max-height: 620px;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: var(--space-2);
  overflow: hidden;
}

.terminal__watchlist-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.terminal__panel-title {
  font-size: var(--font-12);
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--muted);
  font-weight: 700;
}

.terminal__watchlist-body {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
}

.terminal__watchlist-empty {
  font-size: 11px;
  line-height: 1.4;
}

.terminal__watchlist-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1 1 auto;
  overflow-y: auto;
}

.terminal__watchlist-list li {
  min-width: 0;
}

.terminal__watchlist-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  width: 100%;
  padding: var(--space-1) var(--space-2);
  border: 0;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--font-12);
  text-align: left;
  cursor: pointer;
  min-height: var(--row-h-sm);
  min-width: 0;
}

.terminal__watchlist-item:hover {
  background: var(--hover);
}

.terminal__watchlist-item--active,
.terminal__watchlist-item--active:hover {
  background: var(--selected);
  color: var(--primary);
  font-weight: 600;
}

.terminal__watchlist-symbol {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.terminal__watchlist-price {
  font-variant-numeric: tabular-nums;
  flex-shrink: 0;
}

.terminal__watchlist-count {
  font-size: 10px;
  border-top: 1px solid var(--border);
  padding-top: var(--space-1);
}

.terminal__watchlist-hint {
  font-size: 10px;
  line-height: 1.35;
}

.terminal__chart {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
  min-height: 320px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: var(--space-2);
  overflow: hidden;
}

/*
 * График масштабируется по доступной высоте, а не по фиксированным 380px.
 * Раньше панель была 380px в контейнере 162px: свечи обрезались до полоски, и
 * это выглядело как «нет данных», хотя данные были.
 */
.terminal__chart-body {
  flex: 1 1 auto;
  min-height: clamp(320px,44vh,540px);
  overflow: hidden;
  display: flex;
  flex-direction: column;
}

.terminal__chart-body > * {
  min-height: 0;
}

.terminal__chart-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-shrink: 0;
}

.terminal__chart-title {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  min-width: 0;
}

.terminal__chart-title strong {
  font-size: var(--font-14);
}

.terminal__chart-price {
  font-size: var(--font-12);
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.terminal__ticket {
  min-width: 0;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  overflow: hidden;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.terminal__indicators {
  max-height: 46vh;
  overflow: auto;
}

.terminal__indicator-note {
  margin: 0;
  padding: 0 var(--space-1);
  font-size: 11px;
  line-height: 1.4;
}

.terminal__oscillators {
  flex: 0 0 auto;
  border-top: 1px solid var(--border);
  padding-top: var(--space-1);
}

.terminal__oscillators-summary {
  cursor: pointer;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
  color: var(--muted);
  padding: 2px var(--space-1);
}

.terminal__oscillators-summary:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 2px;
}

.terminal__fills-note {
  flex-shrink: 0;
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  padding: 0 var(--space-1);
  font-size: 11px;
  line-height: 1.4;
}

.terminal__fills-note :deep(svg) {
  flex-shrink: 0;
  margin-top: 2px;
}

.terminal__bottom {
  flex-shrink: 0;
  max-height: 26%;
  min-height: 120px;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: var(--space-2);
}

.terminal__bottom :deep(.p-tabpanels) {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
  padding-top: var(--space-2);
}

.terminal__table {
  font-size: var(--font-12);
}

.terminal__reject-reason {
  display: inline-block;
  max-width: 220px;
  color: var(--negative);
  line-height: 1.35;
  overflow-wrap: anywhere;
}

.terminal__bottom-note {
  font-size: 10px;
  line-height: 1.4;
  margin-top: var(--space-1);
}

.terminal__bottom-note--warning {
  color: var(--warning);
}

.terminal__equity {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
}

.terminal__equity-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
}

.terminal__equity-figures {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
}

.terminal__equity-chart {
  margin-top: var(--space-3);
  max-width: 420px;
}

.terminal__equity-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 10px;
  min-width: 0;
}

.terminal__equity-note {
  font-size: 11px;
  line-height: 1.45;
}

.terminal__disclaimer {
  flex-shrink: 0;
  font-size: 10px;
  margin: 0;
  color: var(--muted);
  text-align: center;
}

/* tablet: drop the watchlist */
@media (max-width: 1279px) {
  .terminal__panes,
  .terminal__panes--expanded {
    grid-template-columns: minmax(0, 1fr) 300px;
  }

  .terminal__watchlist {
    display: none;
  }
}

/* narrow: ticket becomes a drawer */
@media (max-width: 1023px) {
  .terminal__panes,
  .terminal__panes--expanded {
    grid-template-columns: minmax(0, 1fr);
  }

  .terminal__ticket {
    display: none;
  }

  .terminal__ticket-toggle {
    display: inline-flex;
  }

  .terminal__bottom {
    max-height: 40%;
  }

  .terminal__equity-figures {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 599px) {
  .terminal {
    height: auto;
    overflow: visible;
    padding: var(--space-2);
  }

  .terminal__panes {
    min-height: 420px;
  }

  .terminal__bottom {
    max-height: none;
  }

  .terminal__equity-figures {
    grid-template-columns: minmax(0, 1fr);
  }
}
@media(min-width: 1200px) {
  .terminal__toolbar {gap:6px}
  .terminal__toolbar-left {gap:7px}
  .terminal__interval :deep(.p-togglebutton){padding-inline:9px;min-width:38px}
}
.indicator-toolbar{display:flex;align-items:center;padding:4px 0}
</style>
