<script setup lang="ts">
/**
 * Instrument selector, scoped to the instruments the server returned for the
 * selected dataset. Search is client-side over that list because the catalogue
 * endpoint is paginated and the terminal only ever needs the current dataset.
 */
import { computed, ref } from 'vue'
import { Select } from '@/components/design'
import { Search } from 'lucide-vue-next'
import { useInstruments } from '@/api/queries'
import { useContextStore } from '@/stores/context'
import type { Instrument } from '@/api/types'

const props = withDefaults(
  defineProps<{
    label?: string
    compact?: boolean
    disabled?: boolean
    placeholder?: string
  }>(),
  { label: 'Инструмент', compact: false, disabled: false, placeholder: 'Выберите инструмент' },
)

const context = useContextStore()
const manifestId = computed(() => context.manifestId)
const instruments = useInstruments(manifestId)

interface InstrumentOption {
  label: string
  value: string
  symbol: string
  hint: string
  instrument: Instrument
}

function symbolOf(instrument: Instrument): string {
  return instrument.symbol ?? instrument.secid ?? instrument.instrument_id
}

const options = computed<InstrumentOption[]>(() => {
  const items = instruments.data.value ?? []
  return items.map((instrument) => ({
    label: symbolOf(instrument),
    value: instrument.instrument_id,
    symbol: symbolOf(instrument),
    hint: instrument.short_name ?? instrument.name ?? instrument.board ?? '',
    instrument,
  }))
})

const selected = computed({
  get: () => context.instrumentId,
  set: (value: string | null) => {
    const option = options.value.find((item) => item.value === value)
    context.selectInstrument(value, option?.symbol ?? null)
  },
})

const filterValue = ref('')

/** Pre-filter keeps the dropdown responsive for a few hundred instruments. */
const filteredOptions = computed(() => {
  const needle = selected.value ? '' : filterValue.value.trim().toLowerCase()
  if (!needle) return options.value
  return options.value.filter(
    (option) =>
      option.symbol.toLowerCase().includes(needle) || option.hint.toLowerCase().includes(needle),
  )
})

const unavailableReason = computed(() => {
  if (!manifestId.value) return 'Сначала выберите набор данных на экране «Данные»'
  if (instruments.isError.value) return instruments.error.value?.message ?? 'Инструменты недоступны'
  if ((instruments.data.value ?? []).length === 0 && !instruments.isPending.value) {
    return 'В выбранном наборе нет инструментов'
  }
  return ''
})

const isDisabled = computed(
  () => props.disabled || !manifestId.value || options.value.length === 0,
)
</script>

<template>
  <div :class="['instrument-select', { 'instrument-select--compact': compact }]">
    <label v-if="!compact" class="instrument-select__label" for="instrument-select-input">
      {{ label }}
    </label>
    <Select
      id="instrument-select-input"
      v-model="selected"
      :options="filteredOptions"
      option-label="label"
      option-value="value"
      :loading="instruments.isPending.value"
      :disabled="isDisabled"
      filter
      :filter-fields="['label', 'hint']"
      :placeholder="placeholder"
      :aria-label="label"
      :aria-describedby="unavailableReason ? 'instrument-select-reason' : undefined"
      class="instrument-select__control"
    >
      <template #option="slotProps">
        <div class="instrument-select__option">
          <span class="instrument-select__symbol">{{ slotProps.option.symbol }}</span>
          <span v-if="slotProps.option.hint" class="instrument-select__hint">
            {{ slotProps.option.hint }}
          </span>
        </div>
      </template>
      <template #empty>
        <div class="instrument-select__empty">
          <Search :size="14" aria-hidden="true" />
          <span>Инструменты не найдены</span>
        </div>
      </template>
    </Select>
    <p v-if="unavailableReason" id="instrument-select-reason" class="instrument-select__reason">
      {{ unavailableReason }}
    </p>
  </div>
</template>

<style scoped>
.instrument-select {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}

.instrument-select__label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.instrument-select__control {
  width: 100%;
  min-width: 0;
}

.instrument-select__option {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  min-width: 0;
}

.instrument-select__symbol {
  font-weight: 600;
  font-size: var(--font-12);
}

.instrument-select__hint {
  font-size: 10px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.instrument-select__empty {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-3);
  font-size: var(--font-12);
  color: var(--muted);
}

.instrument-select__reason {
  font-size: 10px;
  color: var(--warning);
  line-height: 1.35;
}
</style>
