<script setup lang="ts">
/**
 * Compact bar chart (horizontal or vertical) on ECharts.
 *
 * Used for small infographics — status distributions, score components, costs.
 * Bars can carry a semantic tone; the tooltip always prints the exact value
 * supplied by the caller so the UI never invents precision.
 */
import { computed, ref } from 'vue'
import { useChart } from './useChart'
import { readToken, tooltipStyle } from './chartTokens'

export interface BarDatum {
  label: string
  value: number
  /** Optional value suffix, e.g. « %», « ₽». */
  suffix?: string
  /** Semantic colour override. */
  color?: string
  /** Negative values are drawn in the negative colour and to the left. */
  tone?: 'neutral' | 'positive' | 'negative' | 'warning' | 'primary'
}

const props = withDefaults(
  defineProps<{
    items: BarDatum[]
    description: string
    /** Horizontal bars read better for long labels and small widths. */
    horizontal?: boolean
    height?: number
    /** Show numeric labels at the end of each bar. */
    showValues?: boolean
    /** Fixed upper bound; when omitted the axis scales to the data. */
    max?: number
    /** Colour bars by sign when no explicit tone is given. */
    signed?: boolean
    /** Max width of a horizontal bar label before truncation. */
    labelWidth?: number
  }>(),
  { horizontal: true, height: 160, showValues: true, max: undefined, signed: false, labelWidth: 110 },
)

const container = ref<HTMLDivElement | null>(null)

const rows = computed(() => props.items.filter((item) => Number.isFinite(item.value)))

function toneColor(item: BarDatum): string {
  if (item.color) return item.color
  if (item.tone && item.tone !== 'neutral') {
    return readToken(`--${item.tone === 'primary' ? 'primary' : item.tone}`)
  }
  if (props.signed) return readToken(item.value >= 0 ? '--positive' : '--negative')
  return readToken('--primary')
}

function formatValue(item: BarDatum): string {
  return `${item.value.toLocaleString('ru-RU', { maximumFractionDigits: 2 })}${item.suffix ?? ''}`
}

function build() {
  const labels = rows.value.map((item) => item.label)
  const data = rows.value.map((item) => ({
    value: item.value,
    itemStyle: {
      color: toneColor(item),
      borderRadius: props.horizontal ? [0, 3, 3, 0] : [3, 3, 0, 0],
    },
  }))
  const labelStyle = {
    show: props.showValues,
    color: readToken('--muted'),
    fontSize: 10,
    formatter: (params: { value?: number }) => {
      const index = rows.value.findIndex((item) => item.value === params.value)
      const item = index >= 0 ? rows.value[index] : null
      return item ? formatValue(item) : ''
    },
  }
  const categoryAxis = {
    type: 'category',
    data: labels,
    inverse: false,
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: readToken('--muted'), fontSize: 10, width: props.labelWidth, overflow: 'truncate' },
  }
  const valueAxis = {
    type: 'value',
    max: props.max,
    axisLine: { show: false },
    axisTick: { show: false },
    splitLine: { lineStyle: { color: readToken('--chart-grid', '#ffffff0d') } },
    axisLabel: { color: readToken('--muted'), fontSize: 10 },
  }

  return {
    animation: false,
    grid: props.horizontal
      ? { left: 4, right: props.showValues ? 46 : 12, top: 4, bottom: 4, containLabel: true }
      : { left: 4, right: 8, top: 18, bottom: 4, containLabel: true },
    tooltip: {
      ...tooltipStyle(),
      trigger: 'item',
      formatter: (params: unknown) => {
        const record = params as { name?: string; value?: number }
        const item = rows.value.find((row) => row.label === record.name)
        return item ? `${item.label}: ${formatValue(item)}` : ''
      },
    },
    xAxis: props.horizontal ? valueAxis : categoryAxis,
    yAxis: props.horizontal ? categoryAxis : valueAxis,
    series: [
      {
        type: 'bar',
        data,
        barMaxWidth: props.horizontal ? 14 : 26,
        label: props.horizontal
          ? { ...labelStyle, position: 'right', distance: 6 }
          : { ...labelStyle, position: 'top', distance: 4 },
      },
    ],
  }
}

useChart(container, build, [rows, () => props.horizontal, () => props.showValues, () => props.max, () => props.signed, () => props.labelWidth])
</script>

<template>
  <div class="bars">
    <div
      v-if="rows.length > 0"
      ref="container"
      class="bars__canvas"
      :style="{ height: `${height}px` }"
      role="img"
      :aria-label="description"
    />
    <p v-else class="bars__empty u-muted">{{ description }} — данных нет.</p>
  </div>
</template>

<style scoped>
.bars {
  min-width: 0;
}

.bars__canvas {
  width: 100%;
  min-width: 0;
}

.bars__empty {
  font-size: 11px;
  line-height: 1.5;
  margin: 0;
  padding: var(--space-3) 0;
}
</style>
