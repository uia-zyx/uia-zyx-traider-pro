<script setup lang="ts">
/**
 * Выбор индикаторов терминала.
 *
 * Список и уровни приходят из `GET /api/v1/catalog/indicators`, поэтому новая
 * формула на бэкенде появляется в панели без правки этого файла. Выбор хранится
 * в настройках интерфейса (только идентификаторы, никаких денег и секретов).
 */
import { computed } from 'vue'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import Button from 'primevue/button'
import type { IndicatorCatalog, IndicatorSpec } from '@/api/types'

const props = defineProps<{
  catalog: IndicatorCatalog | null
  loading: boolean
  error: string | null
  selected: string[]
}>()

const emit = defineEmits<{
  (event: 'update:selected', value: string[]): void
  (event: 'retry'): void
}>()

const GROUP_LABELS: Record<string, string> = {
  overlay: 'Поверх свечей',
  trend: 'Тренд',
  momentum: 'Импульс',
  volatility: 'Волатильность',
  volume: 'Объём',
}

const groups = computed(() =>
  (props.catalog?.groups ?? []).map((group) => ({
    key: group.group,
    label: GROUP_LABELS[group.group] ?? group.group,
    items: group.items,
  })),
)

const selectedSet = computed(() => new Set(props.selected))

function toggle(item: IndicatorSpec): void {
  const next = new Set(props.selected)
  if (next.has(item.indicator_id)) next.delete(item.indicator_id)
  else next.add(item.indicator_id)
  emit('update:selected', [...next])
}

function clearAll(): void {
  emit('update:selected', [])
}

/** Presets: быстрый выбор вместо ручного перебора 46 позиций. */
const PRESETS: Array<{ label: string; ids: string[]; hint: string }> = [
  {
    label: 'Базовый',
    ids: ['ema_price_21', 'ema_price_50', 'vwap_price', 'rsi_14', 'macd_hist_pct'],
    hint: 'Две средние, VWAP, RSI и гистограмма MACD',
  },
  {
    label: 'Пробой',
    ids: [
      'donchian_high_price_20',
      'donchian_low_price_20',
      'rel_volume_20',
      'atr_pct_14',
      'efficiency_ratio_20',
    ],
    hint: 'Канал Дончиана, объём, ATR и эффективность тренда',
  },
  {
    label: 'Возврат к среднему',
    ids: ['bb_upper_price_20', 'bb_lower_price_20', 'bb_pct_b_20', 'rsi_14', 'vwap_z_20'],
    hint: 'Полосы Боллинджера, %B, RSI и отклонение от VWAP',
  },
  {
    label: 'Объём',
    ids: ['rel_volume_tod', 'obv_slope_20', 'cmf_20', 'mfi_14', 'force_index_13'],
    hint: 'Объём по времени суток, OBV, CMF, MFI и индекс силы',
  },
]

function applyPreset(ids: string[]): void {
  emit('update:selected', [...ids])
}
</script>

<template>
  <GlassPanel label="Индикаторы">
    <div class="ind">
      <header class="ind__head">
        <h3 class="ind__title">Индикаторы графика</h3>
        <Button
          v-if="selected.length"
          label="Сбросить"
          severity="secondary"
          size="small"
          text
          @click="clearAll"
        />
      </header>

      <p class="ind__hint u-muted">
        Значения считает сервер по тем же формулам, что и скринер: график и сигнал не расходятся.
      </p>

      <div class="ind__presets" role="group" aria-label="Готовые наборы индикаторов">
        <button
          v-for="preset in PRESETS"
          :key="preset.label"
          type="button"
          class="ind__preset"
          :title="preset.hint"
          @click="applyPreset(preset.ids)"
        >
          {{ preset.label }}
        </button>
      </div>

      <p v-if="loading" class="ind__state u-muted">Загрузка каталога индикаторов…</p>
      <div v-else-if="error" class="ind__state">
        <span class="u-muted">{{ error }}</span>
        <Button label="Повторить" size="small" text @click="emit('retry')" />
      </div>
      <p v-else-if="!groups.length" class="ind__state u-muted">
        Каталог индикаторов пуст: сервер не вернул ни одной группы.
      </p>

      <div v-for="group in groups" v-else :key="group.key" class="ind__group">
        <h4 class="ind__group-title">{{ group.label }}</h4>
        <div class="ind__items">
          <label
            v-for="item in group.items"
            :key="item.indicator_id"
            class="ind__item"
            :class="{ 'ind__item--on': selectedSet.has(item.indicator_id) }"
            :title="item.description || item.label"
          >
            <input
              type="checkbox"
              :checked="selectedSet.has(item.indicator_id)"
              @change="toggle(item)"
            />
            <span class="ind__label">{{ item.label }}</span>
          </label>
        </div>
      </div>

      <p class="ind__count u-muted">
        Выбрано: {{ selected.length }}<template v-if="catalog"> из {{ catalog.total }}</template>
      </p>
    </div>
  </GlassPanel>
</template>

<style scoped>
.ind {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.ind__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.ind__title {
  font-size: var(--font-14);
  font-weight: 600;
  margin: 0;
}

.ind__hint {
  margin: 0;
  font-size: 11px;
}

.ind__presets {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
}

.ind__preset {
  font: inherit;
  font-size: 11px;
  padding: 4px 10px;
  border-radius: var(--radius-pill);
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text);
  cursor: pointer;
}

.ind__preset:hover {
  background: var(--hover);
}

.ind__preset:focus-visible {
  outline: 2px solid var(--focus);
  outline-offset: 2px;
}

.ind__group {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  padding-top: var(--space-2);
  border-top: 1px solid var(--border);
}

.ind__group-title {
  margin: 0;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.4px;
  color: var(--muted);
  font-weight: 600;
}

.ind__items {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
  gap: 2px var(--space-3);
}

.ind__item {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: 11px;
  padding: 2px 4px;
  border-radius: var(--radius-sm);
  cursor: pointer;
  min-width: 0;
}

.ind__item:hover {
  background: var(--hover);
}

.ind__item--on {
  background: var(--selected);
}

.ind__label {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ind__state {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: 11px;
  margin: 0;
}

.ind__count {
  margin: 0;
  font-size: 10px;
}
</style>
