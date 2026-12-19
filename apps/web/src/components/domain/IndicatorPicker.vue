<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/design'
import { InputText } from '@/components/design'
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

const labels: Record<string, string> = {
  overlay: 'На графике', trend: 'Тренд', momentum: 'Импульс',
  volatility: 'Волатильность', volume: 'Объём',
}
const search = ref('')
const category = ref('all')
const selectedSet = computed(() => new Set(props.selected))
const allGroups = computed(() => props.catalog?.groups ?? [])
const available = computed(() => new Set(allGroups.value.flatMap(g => g.items.map(i => i.indicator_id))))
const groups = computed(() =>
  allGroups.value.filter(g => category.value === 'all' || category.value === 'selected' || g.group === category.value)
    .map(g => ({
      ...g, label: labels[g.group] ?? g.group,
      items: g.items.filter(i =>
        (category.value !== 'selected' || selectedSet.value.has(i.indicator_id)) &&
        [i.label, i.indicator_id, i.description].join(' ').toLowerCase().includes(search.value.trim().toLowerCase())),
    })).filter(g => g.items.length),
)
const presets = [
  { label: 'Базовый', ids: ['ema_price_21', 'ema_price_50', 'vwap_price', 'rsi_14', 'macd_hist_pct'] },
  { label: 'Скальпинг', ids: ['vwap_price', 'rsi_7', 'atr_pct_14', 'rel_volume_tod', 'roc_10'] },
  { label: 'Спекуляция', ids: ['donchian_high_price_20', 'donchian_low_price_20', 'roc_10', 'range_expansion_10', 'rel_volume_20'] },
  { label: 'Внутри дня', ids: ['vwap_price', 'ema_price_21', 'macd_hist_pct', 'rsi_14', 'rel_volume_tod'] },
  { label: 'Тренд', ids: ['ema_price_21', 'ema_price_50', 'ema_stack', 'efficiency_ratio_20', 'atr_pct_14'] },
  { label: 'Пробой', ids: ['donchian_high_price_20', 'donchian_low_price_20', 'rel_volume_20', 'atr_pct_14', 'efficiency_ratio_20'] },
  { label: 'Возврат к среднему', ids: ['bb_upper_price_20', 'bb_lower_price_20', 'bb_pct_b_20', 'rsi_14', 'vwap_z_20'] },
  { label: 'Объём', ids: ['rel_volume_tod', 'obv_slope_20', 'cmf_20', 'mfi_14', 'force_index_13'] },
  { label: 'Волатильность', ids: ['bb_upper_price_20', 'bb_lower_price_20', 'atr_pct_14', 'realized_vol_20', 'range_expansion_10'] },
  { label: 'Ротация', ids: ['ema_price_50', 'roc_10', 'trend_slope_20', 'rel_volume_20', 'atr_pct_14'] },
]
function toggle(item: IndicatorSpec) {
  const next = new Set(props.selected)
  if (next.has(item.indicator_id)) next.delete(item.indicator_id)
  else next.add(item.indicator_id)
  emit('update:selected', [...next])
}
function applyPreset(ids: string[]) {
  emit('update:selected', ids.filter(id => available.value.has(id)))
}
</script>

<template>
  <div class="picker">
    <div class="picker__search">
      <InputText v-model="search" placeholder="Поиск по названию" aria-label="Поиск индикаторов"/>
      <Button label="Очистить" severity="secondary" text size="small" :disabled="!selected.length" @click="emit('update:selected', [])"/>
    </div>
    <p v-if="loading" class="u-muted">Загрузка каталога…</p>
    <div v-else-if="error" role="alert">{{ error }} <Button label="Повторить" text @click="emit('retry')"/></div>
    <template v-else>
      <span class="picker__caption">Готовые наборы</span>
      <div class="picker__chips">
        <button v-for="preset in presets" :key="preset.label" type="button" class="picker__chip"
          :aria-pressed="preset.ids.length===selected.length && preset.ids.every(id=>selectedSet.has(id))"
          :disabled="!preset.ids.every(id=>available.has(id))"
          @click="applyPreset(preset.ids)">{{ preset.label }}</button>
      </div>
      <div class="picker__chips picker__categories">
        <button v-for="item in [{group:'all',label:'Все'},{group:'selected',label:'Выбрано'}, ...allGroups.map(g=>({group:g.group,label:labels[g.group]??g.group}))]"
          :key="item.group" type="button" class="picker__chip" :aria-pressed="category===item.group" @click="category=item.group">{{ item.label }}</button>
      </div>
      <div class="picker__list">
        <div v-for="group in groups" :key="group.group" class="picker__group">
          <h4>{{ group.label }}</h4>
          <label v-for="item in group.items" :key="item.indicator_id" class="picker__item">
            <input type="checkbox" :checked="selectedSet.has(item.indicator_id)" @change="toggle(item)"/>
            <span><strong>{{ item.label }}</strong><small v-if="item.description">{{ item.description }}</small></span>
          </label>
        </div>
        <p v-if="!groups.length" class="u-muted">Нет подходящих индикаторов.</p>
      </div>
    </template>
    <footer class="picker__footer">Выбрано {{ selected.length }}<span v-if="catalog"> из {{ catalog.total }}</span></footer>
  </div>
</template>

<style scoped>
.picker{display:grid;gap:12px;min-width:0}
.picker__search{display:flex;gap:8px;align-items:center}
.picker__search :deep(.el-input){flex:1;min-width:0}
.picker__chips{display:flex;gap:6px;flex-wrap:wrap}
.picker__caption,.picker__footer,h4{font-size:12px;color:var(--muted);margin:0}
.picker__chip{font:inherit;font-size:12px;color:var(--text);background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:7px 10px;cursor:pointer}
.picker__chip[aria-pressed=true]{background:var(--selected);border-color:var(--focus)}
.picker__chip:disabled{opacity:.5;cursor:default}
.picker__categories{border-top:1px solid var(--border);padding-top:12px}
.picker__list{max-height:min(350px,38vh);overflow-y:auto;display:grid;gap:12px}
.picker__group{display:grid;gap:3px}
.picker__item{display:flex;align-items:flex-start;gap:10px;padding:8px;border-radius:8px;cursor:pointer}
.picker__item:hover{background:var(--hover)}
.picker__item input{margin-top:3px;accent-color:var(--focus)}
.picker__item span{display:grid;gap:2px;min-width:0}
.picker__item strong{font-size:13px;font-weight:500}
.picker__item small{font-size:11px;color:var(--muted);line-height:1.4}
</style>
