<script setup lang="ts">
/**
 * Order ticket.
 *
 * The safety contract (spec §15 «Терминал»):
 *
 * 1. «Проверить заявку» calls `POST /api/accounts/orders/preview` and shows every
 *    risk reason the server returned (`preview.reasons`, `preview.warnings`,
 *    `preview.decision.checks`).
 * 2. «Отправить» is enabled ONLY when a preview succeeded (`preview.allowed`), the
 *    preview is still fresh, and the current form payload is *identical* to the
 *    one that produced that preview. Any field change invalidates it. The submit
 *    body is built from the same frozen `previewRequest` snapshot that produced
 *    the preview, so `reference_price`, `order_type`, `quantity` and `price`
 *    cannot drift — the server recomputes the preview fingerprint and answers
 *    409 `preview_stale` otherwise.
 * 3. The submitted body carries `client_order_id`, `preview_id` + a stable
 *    `Idempotency-Key` reused across retries of the same logical submission.
 * 4. 409 / 422 / 503 are surfaced verbatim; on an *unknown* outcome (timeout or
 *    network loss after send) resubmission is blocked until the user reconciles
 *    orders, because the order may already exist.
 */
import { computed, onUnmounted, ref, watch } from 'vue'
import InputNumber from 'primevue/inputnumber'
import InputText from 'primevue/inputtext'
import SelectButton from 'primevue/selectbutton'
import Button from 'primevue/button'
import Tag from 'primevue/tag'
import {
  ShieldAlert,
  CircleCheck,
  CircleX,
  Send,
  RefreshCw,
  TriangleAlert,
  ListChecks,
} from 'lucide-vue-next'
import MoneyText from '@/components/ui/MoneyText.vue'
import { usePreviewOrder, useSubmitOrder } from '@/api/mutations'
import { usePortfolio } from '@/api/queries'
import { useContextStore } from '@/stores/context'
import { useTasksStore } from '@/stores/tasks'
import { ApiError, newIdempotencyKey } from '@/api/client'
import { formatNumber, toDecimal } from '@/lib/format'
import type { OrderPreview, OrderPreviewRequest, OrderSubmitRequest } from '@/api/types'

const context = useContextStore()
const tasks = useTasksStore()

const emit = defineEmits<{
  /** Ask the parent to refresh orders/positions after a confirmed submission. */
  submitted: []
  /** Ask the parent to open the orders tab so the user can reconcile. */
  reconcile: []
}>()

/** Russian names for the order statuses the server returns. */
const ORDER_STATUS_TEXT: Record<string, string> = {
  new: 'новая',
  pending: 'в обработке',
  working: 'в работе',
  accepted: 'принята',
  partially_filled: 'исполнена частично',
  filled: 'исполнена',
  cancelled: 'отменена',
  canceled: 'отменена',
  rejected: 'отклонена',
  expired: 'истекла',
  unknown: 'статус уточняется',
}

function orderStatusText(status: string): string {
  return ORDER_STATUS_TEXT[status] ?? 'статус уточняется'
}

/* ------------------------------------------------------------------ state */

type Side = 'buy' | 'sell'
type OrderType = 'market' | 'limit'

const side = ref<Side>('buy')
const orderType = ref<OrderType>('limit')
const quantity = ref<number | null>(1)
const limitPrice = ref<number | null>(null)
/** Market orders have no price; the server needs a reference price for risk maths. */
const referencePrice = ref<number | null>(null)
const timeInForce = ref<'day' | 'ioc'>('day')

const preview = ref<OrderPreview | null>(null)
/**
 * Exact request that produced `preview`. The submit body is replayed from this
 * snapshot (never rebuilt from the live form), so the preview fingerprint the
 * server recomputes on submit is identical by construction.
 */
const previewRequest = ref<OrderPreviewRequest | null>(null)
const previewCreatedAt = ref<number | null>(null)
/** Set when the last submission ended with an unknown result. */
const outcomeUnknown = ref(false)
/** One key per logical submission; regenerated only after a confirmed success. */
const idempotencyKey = ref<string>(newIdempotencyKey())
/**
 * Server-side dedupe id of the logical order. Stable across retries and
 * re-previews after a failed attempt; a fresh one is minted only once an order
 * is confirmed or the account changes.
 */
const clientOrderId = ref<string>(newIdempotencyKey())
/** Set once the server confirmed the order. */
const lastOrderId = ref<string | null>(null)

const accountIdRef = computed(() => context.accountId)
const portfolio = usePortfolio(accountIdRef)

const previewMutation = usePreviewOrder()
const submitMutation = useSubmitOrder()

/* -------------------------------------------------------------- payload */

const needsPrice = computed(() => orderType.value === 'limit')

/**
 * Build the permission request. Returns null when the form is incomplete, so
 * callers can distinguish "invalid form" from "server rejected".
 *
 * - limit: `price` is the limit price, no `reference_price`;
 * - market: `reference_price` is mandatory for risk maths (the server rejects
 *   "цена не определена" otherwise), and `price` is not sent at all.
 */
const payload = computed<OrderPreviewRequest | null>(() => {
  const account = context.accountId
  const instrument = context.instrumentId
  const rawQuantity = quantity.value
  const qty =
    rawQuantity !== null && Number.isFinite(rawQuantity) ? Math.trunc(rawQuantity) : 0
  if (!account || !instrument || qty <= 0) return null

  const common = {
    account_id: account,
    instrument_id: instrument,
    side: side.value,
    quantity: qty,
    time_in_force: timeInForce.value,
  }

  if (needsPrice.value) {
    const price = limitPrice.value
    if (price === null || !Number.isFinite(price) || price <= 0) return null
    return { ...common, order_type: 'limit', price: String(price) }
  }

  const reference = referencePrice.value
  if (reference === null || !Number.isFinite(reference) || reference <= 0) return null
  return { ...common, order_type: 'market', reference_price: String(reference) }
})

/**
 * Deterministic fingerprint of every field the server hashes into the preview
 * token (see `preview_fingerprint` in `oms/orders.py`). `JSON.stringify` of a
 * freshly built array has stable order, so this is a reliable equality check.
 */
function fingerprintOf(request: OrderPreviewRequest | null): string {
  if (!request) return ''
  return JSON.stringify([
    request.account_id,
    request.instrument_id,
    request.side,
    String(request.quantity),
    request.order_type,
    request.price ?? null,
    request.reference_price ?? null,
    request.time_in_force ?? null,
  ])
}

const currentFingerprint = computed(() => fingerprintOf(payload.value))

const previewMatchesForm = computed(
  () =>
    preview.value !== null &&
    previewRequest.value !== null &&
    fingerprintOf(previewRequest.value) === currentFingerprint.value,
)

/** Preview goes stale after 60s so a moved market cannot be traded blind. */
const PREVIEW_TTL_MS = 60_000
const nowTick = ref(Date.now())
const clock = setInterval(() => {
  nowTick.value = Date.now()
}, 5_000)
onUnmounted(() => clearInterval(clock))

const previewExpired = computed(() => {
  if (!previewMatchesForm.value || previewCreatedAt.value === null) return false
  return nowTick.value - previewCreatedAt.value > PREVIEW_TTL_MS
})

const previewValid = computed(
  () => preview.value?.allowed === true && previewMatchesForm.value && !previewExpired.value,
)

/** The preview only ever shown while it still belongs to the current form. */
const shownPreview = computed(() => (previewMatchesForm.value ? preview.value : null))

function resetPreview(): void {
  preview.value = null
  previewRequest.value = null
  previewCreatedAt.value = null
}

function resetSubmissionIdentity(): void {
  idempotencyKey.value = newIdempotencyKey()
  clientOrderId.value = newIdempotencyKey()
}

/* Any field change drops the preview — including the instrument and account. */
watch(currentFingerprint, () => {
  if (!previewMatchesForm.value) resetPreview()
})

watch(() => [context.instrumentId,context.manifestId] as const, (next,old) => {
  if (next[0]===old[0] && next[1]===old[1]) return
  limitPrice.value=null
  referencePrice.value=null
  quantity.value=1
  resetPreview()
}, {flush:'sync'})

/* Switching accounts must not carry a preview or submission identity across. */
watch(
  () => context.accountId,
  () => {
    resetPreview()
    outcomeUnknown.value = false
    lastOrderId.value = null
    resetSubmissionIdentity()
    previewMutation.reset()
    submitMutation.reset()
  },
)

/* --------------------------------------------------------------- actions */

function requestPreview(): void {
  const request = payload.value
  if (!request) return
  lastOrderId.value = null
  previewMutation.mutate(request, {
    onSuccess: (result) => {
      // Ignore a response that no longer matches the form (user edited while
      // the request was in flight): it must never be shown or submitted.
      if (fingerprintOf(request) !== currentFingerprint.value) return
      preview.value = result
      previewRequest.value = request
      previewCreatedAt.value = Date.now()
      outcomeUnknown.value = false
    },
    onError: (error) => {
      // Clear only a preview built from the same payload; a newer preview for
      // an edited form must survive a late failure of an older request.
      if (
        previewRequest.value &&
        fingerprintOf(previewRequest.value) === fingerprintOf(request)
      ) {
        resetPreview()
      }
      if (error instanceof ApiError && error.isUnavailable) {
        tasks.notifyWarn('Проверка недоступна', 'Сервис проверки заявок временно не отвечает.')
      }
    },
  })
}

function submit(): void {
  const request = previewRequest.value
  const currentPreview = preview.value
  if (!request || !currentPreview || !previewValid.value) return

  // Replay the exact snapshot the preview was built from; only the server-side
  // binding fields are added. Anything else risks 409 preview_stale.
  const body: OrderSubmitRequest = {
    ...request,
    preview_id: currentPreview.preview_id,
    client_order_id: clientOrderId.value,
  }

  submitMutation.mutate(
    {
      payload: body,
      accountId: request.account_id,
      idempotencyKey: idempotencyKey.value,
    },
    {
      onSuccess: (order) => {
        lastOrderId.value = order.order_id
        outcomeUnknown.value = false
        // A confirmed submission consumes both identities: the next order is a
        // different logical action and must not be deduped against this one.
        resetSubmissionIdentity()
        resetPreview()
        tasks.notifySuccess(
          'Заявка принята',
          `${order.side === 'sell' ? 'Продажа' : 'Покупка'} ${order.quantity} шт. · ${orderStatusText(order.status)}`,
        )
        emit('submitted')
      },
      onError: (error) => {
        const apiError = error instanceof ApiError ? error : null
        if (!apiError) {
          outcomeUnknown.value = true
          tasks.notifyWarn(
            'Итог заявки неизвестен',
            'Связь прервалась после отправки. Сверьте список заявок перед повтором.',
          )
          return
        }
        // A timeout/network loss leaves the true outcome unknown.
        outcomeUnknown.value = apiError.isNetwork
        if (outcomeUnknown.value) {
          tasks.notifyWarn(
            'Итог заявки неизвестен',
            'Связь прервалась после отправки. Сверьте список заявок перед повтором.',
          )
          return
        }
        if (apiError.isConflict) {
          // preview_stale / risk_rejected / idempotency reuse: the decision or
          // state changed, so the old preview must not be reused.
          if (preview.value?.preview_id === currentPreview.preview_id) resetPreview()
          tasks.notifyWarn(
            'Заявка не отправлена',
            `${apiError.message}. Обновите список заявок и повторите.`,
          )
          emit('reconcile')
          return
        }
        if (apiError.isValidation) {
          tasks.notifyError('Заявка отклонена проверкой', apiError.message)
          return
        }
        if (apiError.isUnavailable) {
          tasks.notifyWarn('Сервис недоступен', 'Заявка не отправлена. Повторите позже.')
          return
        }
        tasks.notifyError('Не удалось отправить заявку', apiError.message)
      },
    },
  )
}

function reconcile(): void {
  outcomeUnknown.value = false
  emit('reconcile')
}

/* ------------------------------------------------------- derived display */

const canPreview = computed(() => payload.value !== null && !previewMutation.isPending.value)

const canSubmit = computed(
  () => previewValid.value && !submitMutation.isPending.value && !outcomeUnknown.value,
)

const submitBlockReason = computed(() => {
  if (outcomeUnknown.value) return 'Итог предыдущей заявки неизвестен — сверьте список заявок'
  if (payload.value === null) {
    return needsPrice.value
      ? 'Заполните инструмент, количество и цену'
      : 'Заполните инструмент, количество и ориентир цены'
  }
  if (!preview.value) return 'Сначала проверьте заявку'
  if (!previewMatchesForm.value) return 'Параметры изменились — проверьте заявку заново'
  if (previewExpired.value) return 'Проверка устарела — проверьте заявку заново'
  if (preview.value.allowed !== true) return 'Проверка не пройдена — смотрите причины ниже'
  return ''
})

const estimatedTotal = computed(() => {
  const current = shownPreview.value
  if (!current) return null
  if (current.decision.estimated_notional) return current.decision.estimated_notional
  const qty = toDecimal(current.decision.quantity)
  const price = toDecimal(current.decision.resolved_price)
  if (!qty || !price) return null
  return qty.times(price).toString()
})

const commission = computed(() => shownPreview.value?.decision.estimated_fee ?? null)

const availableCash = computed(() => {
  const decision = shownPreview.value?.decision
  return decision?.buying_power ?? decision?.cash ?? portfolio.data.value?.cash ?? null
})

const resolvedPrice = computed(() => shownPreview.value?.decision.resolved_price ?? null)

const lotSize = computed(() => shownPreview.value?.decision.lot_size ?? null)

const roundedQuantity = computed(() => shownPreview.value?.decision.quantity ?? null)

const requestedQuantity = computed(() => {
  if (!shownPreview.value) return null
  return shownPreview.value.decision.requested_quantity ?? previewRequest.value?.quantity ?? null
})

const quantityWasRounded = computed(
  () =>
    roundedQuantity.value !== null &&
    requestedQuantity.value !== null &&
    roundedQuantity.value !== requestedQuantity.value,
)

/** Top-level `warnings` mirrors `decision.warnings`; fall back if only one is present. */
const warnings = computed<string[]>(() => {
  const current = shownPreview.value
  if (!current) return []
  const top = current.warnings ?? []
  if (top.length > 0) return top
  return current.decision.warnings ?? []
})

const reasons = computed<string[]>(() => shownPreview.value?.reasons ?? [])

const checks = computed(() => shownPreview.value?.decision.checks ?? [])

const previewError = computed(() => {
  const error = previewMutation.error.value
  if (!error) return null
  return error instanceof ApiError ? error : new ApiError({ message: String(error) })
})

const submitError = computed(() => {
  const error = submitMutation.error.value
  if (!error) return null
  return error instanceof ApiError ? error : new ApiError({ message: String(error) })
})

const priceFieldValid = computed(() =>
  needsPrice.value
    ? limitPrice.value !== null && limitPrice.value > 0
    : referencePrice.value !== null && referencePrice.value > 0,
)

const SIDE_OPTIONS: Array<{ label: string; value: Side }> = [
  { label: 'Купить', value: 'buy' },
  { label: 'Продать', value: 'sell' },
]

const TYPE_OPTIONS: Array<{ label: string; value: OrderType }> = [
  { label: 'Лимитная', value: 'limit' },
  { label: 'Рыночная', value: 'market' },
]
</script>

<template>
  <section class="ticket" aria-label="Заявка">
    <header class="ticket__head">
      <h2 class="ticket__title">Заявка · {{ context.symbol || "—" }}</h2>
      <Tag value="виртуально" severity="secondary" />
    </header>



    <div class="ticket__row">
      <label class="ticket__label" for="ticket-side">Направление</label>
      <SelectButton
        id="ticket-side"
        v-model="side"
        :options="SIDE_OPTIONS"
        option-label="label"
        option-value="value"
        :allow-empty="false"
        class="ticket__segmented"
      />
    </div>

    <div class="ticket__row">
      <label class="ticket__label" for="ticket-type">Тип</label>
      <SelectButton
        id="ticket-type"
        v-model="orderType"
        :options="TYPE_OPTIONS"
        option-label="label"
        option-value="value"
        :allow-empty="false"
        class="ticket__segmented"
      />
    </div>

    <div class="ticket__field">
      <label class="ticket__label" for="ticket-quantity">Количество, шт.</label>
      <InputNumber
        id="ticket-quantity"
        v-model="quantity"
        :min="1"
        :step="1"
        :max-fraction-digits="0"
        show-buttons
        :allow-empty="false"
        aria-describedby="ticket-quantity-hint"
        class="ticket__control"
      />
      <p id="ticket-quantity-hint" class="ticket__hint u-muted">
        Размер лота уточняется при проверке.
      </p>
    </div>

    <!-- Limit: the limit price itself. -->
    <div v-if="needsPrice" class="ticket__field">
      <label class="ticket__label" for="ticket-price">Цена, ₽</label>
      <InputNumber
        id="ticket-price"
        v-model="limitPrice"
        mode="decimal"
        :min="0"
        :min-fraction-digits="2"
        :max-fraction-digits="4"
        :invalid="limitPrice !== null && !priceFieldValid"
        aria-describedby="ticket-price-hint"
        class="ticket__control"
      />
      <p id="ticket-price-hint" class="ticket__hint u-muted">
        Цена за одну акцию.
      </p>
    </div>

    <!-- Market: no price; the server needs a reference price for risk maths. -->
    <div v-else class="ticket__field">
      <label class="ticket__label" for="ticket-reference-price">
        Ориентир цены, ₽
      </label>
      <InputNumber
        id="ticket-reference-price"
        v-model="referencePrice"
        mode="decimal"
        :min="0"
        :min-fraction-digits="2"
        :max-fraction-digits="4"
        :invalid="referencePrice !== null && !priceFieldValid"
        aria-describedby="ticket-reference-price-hint"
        class="ticket__control"
      />
      <p id="ticket-reference-price-hint" class="ticket__hint u-muted">
        Используется только для расчёта риска; рынок исполнится по доступной цене.
      </p>
    </div>

    <div class="ticket__field">
      <label class="ticket__label" for="ticket-tif">Срок действия</label>
      <InputText id="ticket-tif" :model-value="timeInForce === 'day' ? 'до конца дня' : 'немедленно'" readonly class="ticket__control" />
    </div>

    <!-- ------------------------------------------------------- estimate -->
    <dl class="ticket__summary">
      <div class="ticket__summary-row">
        <dt>Оценка стоимости</dt>
        <dd><MoneyText :value="estimatedTotal" size="sm" :tone="false" /></dd>
      </div>
      <div class="ticket__summary-row">
        <dt>Комиссия</dt>
        <dd><MoneyText :value="commission" size="sm" :tone="false" /></dd>
      </div>
      <div class="ticket__summary-row">
        <dt>Доступно средств</dt>
        <dd><MoneyText :value="availableCash" size="sm" :tone="false" /></dd>
      </div>
    </dl>

    <!-- -------------------------------------------------------- preview -->
    <div v-if="previewError" class="ticket__alert ticket__alert--error" role="alert">
      <CircleX :size="15" aria-hidden="true" />
      <div>
        <p class="ticket__alert-title">Проверка не удалась</p>
        <p class="ticket__alert-text">{{ previewError.message }}</p>
        <ul v-if="previewError.fieldErrors.length" class="ticket__field-errors">
          <li v-for="field in previewError.fieldErrors" :key="field.field">
            <code>{{ field.field }}</code> — {{ field.message }}
          </li>
        </ul>
      </div>
    </div>

    <div v-if="shownPreview" class="ticket__preview">
      <div :class="['ticket__verdict', shownPreview.allowed ? 'ticket__verdict--ok' : 'ticket__verdict--bad']">
        <component :is="shownPreview.allowed ? CircleCheck : ShieldAlert" :size="15" aria-hidden="true" />
        <strong>{{ shownPreview.allowed ? 'Проверка пройдена' : 'Проверка не пройдена' }}</strong>
        <span v-if="previewExpired" class="ticket__expired">устарела</span>
      </div>

      <p v-if="lotSize !== null || quantityWasRounded" class="ticket__quote u-muted">
        <template v-if="lotSize !== null">Лот: {{ lotSize }} шт.</template>
        <template v-if="quantityWasRounded">
          <template v-if="lotSize !== null"> · </template>
          Количество с учётом лота: {{ roundedQuantity }} шт. (запрошено {{ requestedQuantity }})
        </template>
      </p>

      <p v-if="resolvedPrice" class="ticket__quote u-muted">
        Цена расчёта: {{ formatNumber(resolvedPrice, 2) }} ₽
      </p>

      <ul v-if="reasons.length > 0" class="ticket__reasons">
        <li
          v-for="(reason, index) in reasons"
          :key="`reason-${index}`"
          class="ticket__reason ticket__reason--error"
        >
          <CircleX :size="12" aria-hidden="true" />
          <span>{{ reason }}</span>
        </li>
      </ul>

      <ul v-if="warnings.length > 0" class="ticket__warnings">
        <li
          v-for="(warning, index) in warnings"
          :key="`warning-${index}`"
          class="ticket__reason ticket__reason--warning"
        >
          <TriangleAlert :size="12" aria-hidden="true" />
          <span>{{ warning }}</span>
        </li>
      </ul>

      <ul v-if="checks.length > 0" class="ticket__checks">
        <li v-for="check in checks" :key="check.name" class="ticket__check">
          <component
            :is="check.ok ? CircleCheck : CircleX"
            :size="11"
            :class="check.ok ? 'u-positive' : 'u-negative'"
            aria-hidden="true"
          />
          <span>{{ check.name }}</span>
          <span v-if="check.detail" class="u-muted">{{ check.detail }}</span>
        </li>
      </ul>

      <p v-if="shownPreview.note" class="ticket__quote u-muted">{{ shownPreview.note }}</p>
    </div>

    <div v-if="outcomeUnknown" class="ticket__alert ticket__alert--warning" role="alert">
      <TriangleAlert :size="15" aria-hidden="true" />
      <div>
        <p class="ticket__alert-title">Итог заявки неизвестен</p>
        <p class="ticket__alert-text">
          Связь прервалась после отправки. Заявка могла быть принята — повторная отправка
          заблокирована, чтобы не создать дубль. Сверьте список заявок.
        </p>
        <Button label="Сверить заявки" size="small" severity="secondary" @click="reconcile">
          <template #icon><ListChecks :size="14" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <div v-else-if="lastOrderId" class="ticket__alert ticket__alert--ok" role="status">
      <CircleCheck :size="15" aria-hidden="true" />
      <div>
        <p class="ticket__alert-title">Заявка принята</p>
        <p class="ticket__alert-text">Она появилась в списке заявок.</p>
      </div>
    </div>

    <div v-if="submitError && !outcomeUnknown" class="ticket__alert ticket__alert--error" role="alert">
      <CircleX :size="15" aria-hidden="true" />
      <div>
        <p class="ticket__alert-title">Заявка не отправлена</p>
        <p class="ticket__alert-text">{{ submitError.message }}</p>
      </div>
    </div>

    <!-- -------------------------------------------------------- actions -->
    <div class="ticket__actions">
      <Button
        label="Проверить заявку"
        severity="secondary"
        :loading="previewMutation.isPending.value"
        :disabled="!canPreview"
        @click="requestPreview"
      >
        <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
      </Button>

      <Button
        :label="side === 'buy' ? 'Купить' : 'Продать'"
        :severity="side === 'buy' ? 'success' : 'danger'"
        :loading="submitMutation.isPending.value"
        :disabled="!canSubmit"
        :aria-describedby="submitBlockReason ? 'ticket-submit-reason' : undefined"
        @click="submit"
      >
        <template #icon><Send :size="14" aria-hidden="true" /></template>
      </Button>
    </div>

    <p v-if="submitBlockReason" id="ticket-submit-reason" class="ticket__block-reason">
      {{ submitBlockReason }}
    </p>

  </section>
</template>

<style scoped>
.ticket {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
  padding: var(--space-3);
  overflow-y: auto;
}

.ticket__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.ticket__title {
  font-size: var(--font-16);
}

.ticket__row,
.ticket__field {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}

.ticket__label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.ticket__segmented {
  width: 100%;
}

.ticket__segmented :deep(.p-selectbutton) {
  display: flex;
  width: 100%;
}

.ticket__segmented :deep(.p-togglebutton) {
  flex: 1 1 0;
}

.ticket__control {
  width: 100%;
}

.ticket__hint {
  font-size: 10px;
  line-height: 1.35;
  display: flex;
  align-items: center;
  gap: 3px;
}

.ticket__summary {
  margin: var(--space-1) 0 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  padding: var(--space-2);
  background: var(--canvas);
  border-radius: var(--radius-sm);
}

.ticket__summary-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: var(--font-12);
}

.ticket__summary-row dt {
  color: var(--muted);
}

.ticket__summary-row dd {
  margin: 0;
}

.ticket__alert {
  display: flex;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  font-size: var(--font-12);
  border: 1px solid var(--border);
  align-items: flex-start;
}

.ticket__alert--error {
  background: var(--negative-soft);
  border-color: color-mix(in srgb, var(--negative) 35%, var(--border));
  color: var(--negative);
}

.ticket__alert--warning {
  background: var(--warning-soft);
  border-color: color-mix(in srgb, var(--warning) 35%, var(--border));
  color: var(--warning);
}

.ticket__alert--ok {
  background: var(--positive-soft);
  border-color: color-mix(in srgb, var(--positive) 35%, var(--border));
  color: var(--positive);
}

.ticket__alert-title {
  font-weight: 600;
  margin-bottom: 1px;
}

.ticket__alert-text {
  line-height: 1.4;
  overflow-wrap: anywhere;
}

.ticket__field-errors {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: 11px;
}

.ticket__preview {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
}

.ticket__verdict {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-12);
}

.ticket__verdict--ok {
  color: var(--positive);
}

.ticket__verdict--bad {
  color: var(--negative);
}

.ticket__expired {
  margin-inline-start: auto;
  font-size: 10px;
  text-transform: uppercase;
  color: var(--warning);
  font-weight: 700;
}

.ticket__reasons,
.ticket__warnings,
.ticket__checks {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
}

.ticket__reason {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  line-height: 1.4;
}

.ticket__reason--error {
  color: var(--negative);
}

.ticket__reason--warning {
  color: var(--warning);
}

.ticket__check {
  display: flex;
  align-items: center;
  gap: 4px;
  color: var(--muted);
}

.ticket__quote {
  font-size: 10px;
}

.ticket__actions {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-2);
  margin-top: var(--space-1);
}

.ticket__block-reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.35;
  text-align: center;
}

.ticket__note {
  font-size: 10px;
}

@media (max-width: 1023px) {
  .ticket__actions {
    grid-template-columns: 1fr;
  }
}
@media (min-width: 1100px) {
  .ticket {gap: 5px}
  .ticket__field :deep(.p-inputtext), .ticket__field :deep(.p-togglebutton), .ticket__field :deep(.p-select-label) {padding-block: 7px;min-height:34px}
  .ticket__field :deep(.p-select), .ticket__field :deep(.p-inputnumber) {min-height:34px}
  .ticket__hint {margin:0}
}
</style>
