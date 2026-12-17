<script setup lang="ts">
/**
 * Компактная панель осцилляторов под графиком.
 *
 * Рисуется обычным SVG, а не отдельным экземпляром графика: панели короткие
 * (RSI 0–100, MACD около нуля), и второй canvas на каждый индикатор давал бы
 * заметный оверхед при переключении инструмента.
 *
 * Важно: здесь **нет расчёта**. Значения приходят с сервера из того же
 * реестра, что использует скринер, поэтому панель не может показать другой
 * RSI, чем тот, по которому принималось решение.
 */
import { computed } from 'vue'
import type { IndicatorSeries } from '@/api/types'
import { formatNumber } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    /** Series from `GET /api/datasets/{id}/indicators`. */
    series: IndicatorSeries[]
    height?: number
  }>(),
  { height: 72 },
)

const oscillators = computed(() =>
  props.series.filter((item) => item.panel !== 'overlay'),
)

/** Path for one panel; `null` values break the line instead of bridging it. */
function pathOf(values: (number | null)[], min: number, max: number): string {
  const span = max - min || 1
  const count = values.length
  if (count < 2) return ''
  const points: string[] = []
  let open = false
  values.forEach((value, index) => {
    const x = (index / (count - 1)) * 100
    if (value === null || value === undefined) {
      open = false
      return
    }
    const clamped = Math.min(max, Math.max(min, value))
    const y = 100 - ((clamped - min) / span) * 100
    points.push(`${open ? 'L' : 'M'}${x.toFixed(2)},${y.toFixed(2)}`)
    open = true
  })
  return points.join(' ')
}

function boundsOf(series: IndicatorSeries): { min: number; max: number } {
  const values = series.values.filter((value): value is number => value !== null)
  const hasBands = series.bands.length >= 2
  if (hasBands) {
    // Уровни панели (RSI 30/70) не должны вылезать за шкалу: берём их в расчёт.
    const low = Math.min(...(series.bands as number[]), ...values)
    const high = Math.max(...(series.bands as number[]), ...values)
    return { min: low, max: high }
  }
  if (!values.length) return { min: 0, max: 1 }
  const low = Math.min(...values)
  const high = Math.max(...values)
  if (low === high) return { min: low - 1, max: high + 1 }
  return { min: low, max: high }
}

const panels = computed(() =>
  oscillators.value.map((series) => {
    const { min, max } = boundsOf(series)
    return {
      series,
      min,
      max,
      path: pathOf(series.values, min, max),
      last: [...series.values].reverse().find((value) => value !== null) ?? null,
    }
  }),
)
</script>

<template>
  <section v-if="panels.length" class="osc" aria-label="Осцилляторы">
    <article v-for="panel in panels" :key="panel.series.indicator_id" class="osc__item">
      <header class="osc__head">
        <span class="osc__title">{{ panel.series.label }}</span>
        <span class="osc__value u-tabular">
          {{ panel.last === null ? '—' : formatNumber(panel.last, 2) }}
        </span>
      </header>
      <svg
        class="osc__plot"
        :style="{ height: `${height}px` }"
        viewBox="0 0 100 100"
        preserveAspectRatio="none"
        role="img"
        :aria-label="`${panel.series.label}: ${panel.last === null ? 'нет данных' : formatNumber(panel.last, 2)}`"
      >
        <line
          v-for="band in panel.series.bands"
          :key="`${panel.series.indicator_id}-${band}`"
          class="osc__band"
          x1="0"
          x2="100"
          :y1="100 - ((Math.min(panel.max, Math.max(panel.min, band)) - panel.min) / (panel.max - panel.min || 1)) * 100"
          :y2="100 - ((Math.min(panel.max, Math.max(panel.min, band)) - panel.min) / (panel.max - panel.min || 1)) * 100"
        />
        <path class="osc__line" :d="panel.path" />
      </svg>
      <footer class="osc__scale u-muted u-tabular">
        <span>{{ formatNumber(panel.min, 2) }}</span>
        <span>{{ formatNumber(panel.max, 2) }}</span>
      </footer>
    </article>
  </section>
</template>

<style scoped>
.osc {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: var(--space-3);
}

.osc__item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  min-width: 0;
}

.osc__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
}

.osc__title {
  font-size: 10px;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.4px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.osc__value {
  font-size: var(--font-12);
  font-weight: 600;
}

.osc__plot {
  width: 100%;
  display: block;
}

.osc__band {
  stroke: var(--chart-grid);
  stroke-width: 1;
  vector-effect: non-scaling-stroke;
}

.osc__line {
  fill: none;
  stroke: var(--primary);
  stroke-width: 1.4;
  vector-effect: non-scaling-stroke;
}

.osc__scale {
  display: flex;
  justify-content: space-between;
  font-size: 9px;
}
</style>
