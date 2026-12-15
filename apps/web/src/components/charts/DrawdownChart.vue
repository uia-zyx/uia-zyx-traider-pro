<script setup lang="ts">
/**
 * Drawdown chart (underwater plot). Always ≤ 0 %, filled area, so the depth of a
 * loss is readable at a glance rather than inferred from a price line.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { init, type ECharts, type EChartsCoreOption } from './echarts'
import { usePreferencesStore } from '@/stores/preferences'
import { formatDateTime, formatPercent, toDecimal } from '@/lib/format'
import type { EquityPoint } from '@/api/types'

const props = withDefaults(
  defineProps<{
    points: EquityPoint[]
    height?: number
    /** Compute drawdown from equity when points carry no explicit value. */
    derive?: boolean
    /** Optional x-axis label override (simulation points are indexed by `step`). */
    xLabel?: (point: EquityPoint) => string
  }>(),
  { height: 180, derive: true },
)

const preferences = usePreferencesStore()
const container = ref<HTMLDivElement | null>(null)
let chart: ECharts | null = null
let resizeObserver: ResizeObserver | null = null

function token(name: string): string {
  if (typeof window === 'undefined') return '#888'
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888'
}

interface DrawdownPoint {
  label: string
  /** Negative percentage, or null when unknown. */
  value: number | null
}

const series = computed<DrawdownPoint[]>(() => {
  const out: DrawdownPoint[] = []
  let peak: number | null = null

  for (const point of props.points) {
    const explicit = toDecimal(point.drawdown)
    const equity = toDecimal(point.equity)

    let value: number | null = null
    if (explicit !== null) {
      // API may send a fraction (-0.12) or an already-scaled percent (-12).
      const numeric = explicit.toNumber()
      value = numeric > -1 && numeric < 0 ? numeric * 100 : numeric
    } else if (props.derive && equity !== null) {
      const current = equity.toNumber()
      if (peak === null || current > peak) peak = current
      value = peak > 0 ? ((current - peak) / peak) * 100 : 0
    }

    out.push({ label: props.xLabel ? props.xLabel(point) : formatDateTime(point.at), value })
  }
  return out
})

const worst = computed(() => {
  let minimum = 0
  for (const point of series.value) {
    if (point.value !== null && point.value < minimum) minimum = point.value
  }
  return minimum
})

const summary = computed(() => {
  if (series.value.length === 0) return 'Просадка недоступна.'
  return `График просадки: ${series.value.length} точек. Максимальная просадка ${formatPercent(worst.value, {
    alreadyPercent: true,
  })}.`
})

function buildOption(): EChartsCoreOption {
  return {
    animation: preferences.reducedMotion ? false : true,
    animationDuration: 250,
    grid: { left: 8, right: 16, top: 12, bottom: 8, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      backgroundColor: token('--raised'),
      borderColor: token('--border'),
      textStyle: { color: token('--text'), fontSize: 12 },
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [params]
        const first = list[0]
        if (!first || typeof first !== 'object') return ''
        const record = first as { axisValue?: string; data?: unknown }
        const value = typeof record.data === 'number' ? formatPercent(record.data, { alreadyPercent: true }) : '—'
        return `${record.axisValue ?? ''}<br/>просадка: ${value}`
      },
    },
    xAxis: {
      type: 'category',
      data: series.value.map((point) => point.label),
      boundaryGap: false,
      axisLine: { lineStyle: { color: token('--border') } },
      axisLabel: { color: token('--muted'), fontSize: 10, hideOverlap: true },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      max: 0,
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: token('--chart-grid') } },
      axisLabel: {
        color: token('--muted'),
        fontSize: 10,
        formatter: (value: number) => `${value.toFixed(0)} %`,
      },
    },
    series: [
      {
        name: 'Просадка',
        type: 'line',
        data: series.value.map((point) => point.value),
        showSymbol: false,
        connectNulls: false,
        lineStyle: { width: 1.5, color: token('--negative') },
        itemStyle: { color: token('--negative') },
        areaStyle: { color: `${token('--negative')}28` },
      },
    ],
  }
}

function render(): void {
  chart?.setOption(buildOption(), { notMerge: true })
}

function create(): void {
  if (!container.value) return
  chart = init(container.value, undefined, { renderer: 'canvas' })
  chart.setOption(buildOption())
  resizeObserver = new ResizeObserver(() => chart?.resize())
  resizeObserver.observe(container.value)
}

watch(series, render)
watch(() => [preferences.resolvedTheme, preferences.reducedMotion], render)

onMounted(create)

onBeforeUnmount(() => {
  resizeObserver?.disconnect()
  resizeObserver = null
  chart?.dispose()
  chart = null
})
</script>

<template>
  <div class="drawdown">
    <div
      ref="container"
      class="drawdown__canvas"
      :style="{ height: `${height}px` }"
      role="img"
      :aria-label="summary"
    />
    <p class="u-visually-hidden">{{ summary }}</p>
    <p v-if="series.length === 0" class="drawdown__empty">Просадка появится после обучения или симуляции.</p>
  </div>
</template>

<style scoped>
.drawdown {
  display: flex;
  flex-direction: column;
  min-width: 0;
  width: 100%;
}

.drawdown__canvas {
  width: 100%;
  min-width: 0;
}

.drawdown__empty {
  font-size: var(--font-12);
  color: var(--muted);
  text-align: center;
  padding: var(--space-4);
}
</style>
