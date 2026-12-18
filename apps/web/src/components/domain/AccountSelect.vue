<script setup lang="ts">
/**
 * Account selector.
 *
 * Options come only from the real accounts list (`GET /api/accounts`). Virtual
 * (paper) accounts are selectable; registry records and any non-paper account
 * are shown disabled with the reason, and are never selected automatically.
 * When the list is empty or unavailable the component says so instead of
 * offering a made-up fallback account.
 */
import { computed, useId } from 'vue'
import Select from 'primevue/select'
import Button from 'primevue/button'
import { CircleAlert, RefreshCw, Wallet } from 'lucide-vue-next'
import { useAccounts } from '@/api/queries'
import { useContextStore } from '@/stores/context'
import type { Account } from '@/api/types'

const props = withDefaults(
  defineProps<{
    /** Compact variant for toolbars. */
    compact?: boolean
    label?: string
    /** Include non-paper accounts (shown disabled with the reason). */
    includeBroker?: boolean
    disabled?: boolean
  }>(),
  { compact: false, label: 'Счёт', includeBroker: false, disabled: false },
)

const context = useContextStore()
const accounts = useAccounts()

/** Unique per instance: the terminal mounts two selectors on one page. */
const selectId = useId()
const labelId = `${selectId}-label`

interface AccountOption {
  label: string
  value: string
  disabled: boolean
  hint: string
  account: Account
}

function optionLabel(account: Account): string {
  if (account.kind === 'paper') return 'Счёт 1 · Виртуальный'
  if (account.kind === 'registry') {
    return account.registry_kind === 'bcs'
      ? `${account.name} (счёт БКС)`
      : `${account.name} (реестр)`
  }
  return `${account.name} (недоступный счёт)`
}

function optionHint(account: Account): { disabled: boolean; hint: string } {
  if (account.kind !== 'paper') {
    const isBcs = account.kind === 'registry' || account.registry_kind === 'bcs'
    return {
      disabled: true,
      hint: isBcs
        ? 'Счёт БКС: только для просмотра, реальная торговля недоступна'
        : 'Для торговли доступны только виртуальные счета',
    }
  }
  if (account.mode === 'live' || account.live_enabled) {
    return { disabled: true, hint: 'Реальная торговля недоступна в этой сборке' }
  }
  if (account.status === 'closed' || account.status === 'suspended') {
    return { disabled: true, hint: 'Счёт закрыт или приостановлен' }
  }
  return { disabled: false, hint: `виртуальный · ${account.currency}` }
}

const options = computed<AccountOption[]>(() => {
  const items = accounts.data.value?.items ?? []
  const paperItems = items.filter(
    (account) => account.kind === 'paper' && account.status !== 'closed',
  )
  /** Only the single working virtual account is offered; legacy extras stay hidden. */
  const primaryPaper =
    paperItems.find((account) => account.name === 'Виртуальный счёт') ?? paperItems[0] ?? null
  const visible = props.includeBroker
    ? items.filter(
        (account) =>
          account.account_id === primaryPaper?.account_id ||
          (account.kind === 'registry' && account.registry_kind === 'bcs'),
      )
    : primaryPaper
      ? [primaryPaper]
      : []
  return visible
    .map((account) => {
      const state = optionHint(account)
      return {
        label: optionLabel(account),
        value: account.account_id,
        disabled: state.disabled,
        hint: state.hint,
        account,
      }
    })
})

/**
 * The select only reflects an id that is actually present among the shown
 * options: a stored id for a registry/closed account must not render as a
 * phantom selection. The store itself is never cleared here.
 */
const selected = computed({
  get: () => (options.value.some((option) => option.value === context.accountId) ? context.accountId : null),
  set: (value: string | null) => context.setAccountId(value),
})

const selectedOption = computed(
  () => options.value.find((option) => option.value === selected.value) ?? null,
)

const loading = computed(() => accounts.isPending.value)
const hasError = computed(() => accounts.isError.value)
const errorText = computed(() => accounts.error.value?.displayMessage ?? 'Счета недоступны')
const isEmpty = computed(() => !loading.value && !hasError.value && options.value.length === 0)

const ariaLabel = computed(() => {
  const parts = [props.label]
  if (loading.value) parts.push('загрузка')
  else if (hasError.value) parts.push(`счета недоступны: ${errorText.value}`)
  else if (options.value.length === 0) parts.push('нет доступных счетов')
  else parts.push(selectedOption.value ? `выбран ${selectedOption.value.label}` : 'счёт не выбран')
  return parts.join(': ')
})

const placeholder = computed(() => {
  if (hasError.value) return 'Счета недоступны'
  if (loading.value) return 'Загрузка счетов…'
  if (options.value.length === 0) return 'Нет виртуальных счетов'
  return 'Выберите счёт'
})
</script>

<template>
  <div :class="['account-select', { 'account-select--compact': compact }]">
    <label v-if="!compact" :id="labelId" class="account-select__label" :for="selectId">
      {{ label }}
    </label>
    <Select
      :label-id="selectId"
      v-model="selected"
      :options="options"
      option-label="label"
      option-value="value"
      option-disabled="disabled"
      :loading="loading"
      :disabled="disabled || loading || hasError || options.length === 0"
      :placeholder="placeholder"
      :aria-label="ariaLabel"
      class="account-select__control"
    >
      <template #option="slotProps">
        <div class="account-select__option">
          <span class="account-select__name">{{ slotProps.option.label }}</span>
          <span v-if="slotProps.option.hint" class="account-select__reason">
            {{ slotProps.option.hint }}
          </span>
        </div>
      </template>
      <template #empty>
        <div class="account-select__empty">
          <Wallet :size="16" aria-hidden="true" />
          <span v-if="hasError">{{ errorText }}</span>
          <span v-else-if="loading">Загрузка счетов…</span>
          <span v-else>Виртуальных счетов нет. Создайте счёт на экране «Счета».</span>
        </div>
      </template>
    </Select>

    <p v-if="hasError" class="account-select__error" role="alert">
      <CircleAlert :size="12" aria-hidden="true" />
      <span class="account-select__error-text">{{ errorText }}</span>
      <Button
        label="Повторить"
        text
        size="small"
        :loading="accounts.isFetching.value"
        @click="accounts.refetch()"
      >
        <template #icon>
          <RefreshCw :size="12" aria-hidden="true" />
        </template>
      </Button>
    </p>
    <p v-else-if="isEmpty && !compact" class="account-select__hint">
      Виртуальных счетов нет — создайте счёт на экране «Счета».
    </p>
  </div>
</template>

<style scoped>
.account-select {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}

.account-select--compact {
  min-width: 160px;
}

.account-select__label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.account-select__control {
  width: 100%;
  min-width: 0;
}

.account-select__option {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}

.account-select__name {
  font-size: var(--font-12);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.account-select__reason {
  font-size: 10px;
  color: var(--muted);
  white-space: normal;
  line-height: 1.3;
}

.account-select__empty {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-3);
  font-size: var(--font-12);
  color: var(--muted);
  text-align: left;
}

.account-select__error {
  display: flex;
  align-items: center;
  gap: var(--space-1);
  flex-wrap: wrap;
  margin: 0;
  font-size: 10px;
  line-height: 1.35;
  color: var(--negative);
}

.account-select__error-text {
  flex: 1 1 auto;
  min-width: 0;
  overflow-wrap: anywhere;
}

.account-select__hint {
  margin: 0;
  font-size: 10px;
  line-height: 1.35;
  color: var(--muted);
}
</style>
