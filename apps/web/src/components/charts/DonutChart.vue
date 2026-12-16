<script setup lang="ts">
/**
 * Compact donut with a legend, built on ECharts pie so it matches the rest of
 * the analytical charts. Zero/empty segments are dropped; when nothing has a
 * positive value the component renders an honest empty state instead of an
 * invented slice.
 */
import { computed, ref } from 'vue'
import { useChart } from './useChart'
import { segmentColor, sharePercent, tooltipStyle, type Segment } from './chartTokens'

const props = withDefaults(
  defineProps<{
    segments: Segment[]
    /** Centre caption, e.g. «всего». */
    centerLabel?: string
    /** Centre value, already formatted. */
    centerValue?: string
    /** Overall accessible description. */
    description: string
    height?: number
    /** Compact: legend in one wrapping row under the ring. */
    legendPosition?: 'right' | 'bottom'
  }>(),
  { centerLabel: '', centerValue: '', height: 180, legendPosition: 'right' },
)

const container = ref<HTMLDivElement | null>(null)

const positive = computed(() =>
  props.segments.filter((segment) => Number.isFinite(segment.value) && segment.value > 0),
)
const total = computed(() => positive.value.reduce((sum, segment) => sum + segment.value, 0))

const legend = computed(() =>
  positive.value.map((segment, index) => ({
    ...segment,
    color: segmentColor(segment, index),
    percent: sharePercent(segment.value, total.value),
  })),
)

function build() {
  const data = legend.value.map((segment) => ({
    name: segment.label,
    value: segment.value,
    itemStyle: { color: segment.color, borderWidth: 0 },
  }))

  return {
    animation: false,
    tooltip: {
      ...tooltipStyle(),
      trigger: 'item',
      formatter: (params: unknown) => {
        const record = params as { name?: string; value?: number; percent?: number }
        return `${record.name ?? ''}: ${record.value ?? ''} (${record.percent ?? 0} %)`
      },
    },
    series: [
      {
        type: 'pie',
        radius: ['66%', '88%'],
        center: ['50%', '50%'],
        avoidLabelOverlap: true,
        label: { show: false },
        labelLine: { show: false },
        silent: legend.value.length <= 1,
        data,
        emphasis: { scale: false },
      },
    ],
  }
}

useChart(container, build, [positive, () => props.height])
</script>

<template>
  <div :class="['donut', `donut--${legendPosition}`]">
    <div
      v-if="legend.length > 0"
      class="donut__ring"
      :style="{ height: `${height}px`, width: `${height}px` }"
    >
      <div ref="container" class="donut__canvas" role="img" :aria-label="description" />
      <div v-if="centerValue || centerLabel" class="donut__center">
        <span v-if="centerValue" class="donut__value u-tabular">{{ centerValue }}</span>
        <span v-if="centerLabel" class="donut__label">{{ centerLabel }}</span>
      </div>
    </div>

    <ul v-if="legend.length > 0" class="donut__legend">
      <li v-for="item in legend" :key="item.label" class="donut__item">
        <span class="donut__swatch" :style="{ background: item.color }" aria-hidden="true" />
        <span class="donut__name u-truncate">{{ item.label }}</span>
        <span class="donut__share u-tabular u-muted">{{ item.percent }}</span>
      </li>
    </ul>

    <p v-else class="donut__empty u-muted">{{ description }} — данных для распределения нет.</p>
  </div>
</template>

<style scoped>
.donut {
  display: flex;
  align-items: center;
  gap: var(--space-4);
  min-width: 0;
}

.donut--bottom {
  flex-direction: column;
  align-items: stretch;
}

.donut__ring {
  position: relative;
  flex: 0 0 auto;
  max-width: 100%;
  margin-inline: auto;
}

.donut__canvas {
  width: 100%;
  height: 100%;
}

.donut__center {
  position: absolute;
  inset: 0;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px;
  pointer-events: none;
  text-align: center;
  padding: 0 18%;
}

.donut__value {
  font-size: var(--font-16);
  font-weight: 650;
  letter-spacing: -0.01em;
  line-height: 1.2;
  overflow-wrap: anywhere;
}

.donut__label {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--muted);
}

.donut__legend {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
  flex: 1 1 auto;
}

.donut--bottom .donut__legend {
  flex-direction: row;
  flex-wrap: wrap;
  gap: 4px 14px;
}

.donut__item {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  min-width: 0;
}

.donut__swatch {
  width: 8px;
  height: 8px;
  border-radius: 2px;
  flex-shrink: 0;
}

.donut__name {
  color: var(--muted);
  min-width: 0;
}

.donut__share {
  font-weight: 600;
  margin-inline-start: auto;
}

.donut--bottom .donut__share {
  margin-inline-start: 0;
}

.donut__empty {
  font-size: 11px;
  line-height: 1.5;
  margin: 0;
}

@media (max-width: 599px) {
  .donut {
    flex-direction: column;
    align-items: stretch;
  }

  .donut__legend {
    flex-direction: row;
    flex-wrap: wrap;
    gap: 4px 12px;
  }
}
</style>
