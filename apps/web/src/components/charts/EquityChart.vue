<script setup lang="ts">
/**
 * Equity curve vs benchmark.
 *
 * Validation and test segments are separated by a shaded mark-area: the whole
 * point of the walk-forward check is that the test period was NOT optimised, so
 * the chart must not blur the two into one line.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { init, type ECharts, type EChartsCoreOption } from './echarts'
import { usePreferencesStore } from '@/stores/preferences'
import { formatDateTime, formatMoney, toDecimal } from '@/lib/format'
import type { EquityPoint } from '@/api/types'

const props = withDefaults(
  defineProps<{
    points: EquityPoint[]
    /** Label for the strategy line. */
    seriesLabel?: string
    /** Currency for the axis labels. */
    currency?: string
    height?: number
    /** Show the benchmark series when present. */
    showBenchmark?: boolean
    /** Show the validation/test split shading. */
    showSegments?: boolean
    /**
     * Optional x-axis label override. Simulation equity points are indexed by
     * bar number (`step`) rather than by timestamp, so the caller can format
     * those labels itself instead of letting a date formatter print dashes.
     */
    xLabel?: (point: EquityPoint) => string
  }>(),
  {
    seriesLabel: 'Стратегия',
    currency: 'RUB',
    height: 300,
    showBenchmark: true,
    showSegments: true,
  },
)

const preferences = usePreferencesStore()
const container = ref<HTMLDivElement | null>(null)
let chart: ECharts | null = null
let resizeObserver: ResizeObserver | null = null

interface SeriesPoint {
  date: string
  label: string
  equity: number | null
  benchmark: number | null
  segment: 'validation' | 'test' | null
}

function token(name: string): string {
  if (typeof window === 'undefined') return '#888'
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888'
}

const series = computed<SeriesPoint[]>(() => {
  const out: SeriesPoint[] = []
  for (const point of props.points) {
    const equity = toDecimal(point.equity)
    const benchmark = toDecimal(point.benchmark)
    out.push({
      date: point.at,
      label: props.xLabel ? props.xLabel(point) : formatDateTime(point.at),
      equity: equity ? equity.toNumber() : null,
      benchmark: benchmark ? benchmark.toNumber() : null,
      segment: point.segment === 'validation' || point.segment === 'test' ? point.segment : null,
    })
  }
  return out
})

const hasBenchmark = computed(() => series.value.some((point) => point.benchmark !== null))

const summary = computed(() => {
  const points = series.value
  if (points.length === 0) return 'Кривая капитала отсутствует.'
  const first = points[0]
  const last = points[points.length - 1]
  if (!first || !last || first.equity === null || last.equity === null) {
    return 'Кривая капитала отсутствует.'
  }
  const change = first.equity === 0 ? 0 : ((last.equity - first.equity) / first.equity) * 100
  return (
    `Кривая капитала: ${points.length} точек. ` +
    `Начало ${formatMoney(first.equity, props.currency)}, конец ${formatMoney(last.equity, props.currency)}. ` +
    `Изменение ${change >= 0 ? '+' : '−'}${Math.abs(change).toFixed(2)} %.`
  )
})

function buildOption(): EChartsCoreOption {
  const points = series.value
  const categories = points.map((point) => point.label)
  const equityData = points.map((point) => point.equity)
  const benchmarkData = points.map((point) => point.benchmark)

  /** Shade the test period so it is visibly a different regime. */
  const markAreas: Array<[{ xAxis: string; itemStyle: { color: string } }, { xAxis: string }]> = []
  if (props.showSegments) {
    let testStart: string | null = null
    let testEnd: string | null = null
    for (const point of points) {
      if (point.segment === 'test' && testStart === null) testStart = point.label
      if (point.segment === 'test') testEnd = point.label
    }
    if (testStart && testEnd && testStart !== testEnd) {
      markAreas.push([
        { xAxis: testStart, itemStyle: { color: `${token('--research')}14` } },
        { xAxis: testEnd },
      ])
    }
  }

  type SeriesEntry = Record<string, unknown>
  const seriesConfig: SeriesEntry[] = [
    {
      name: props.seriesLabel,
      type: 'line',
      data: equityData,
      showSymbol: false,
      lineStyle: { width: 2, color: token('--primary') },
      itemStyle: { color: token('--primary') },
      connectNulls: false,
      smooth: false,
      ...(markAreas.length > 0 ? { markArea: { silent: true, data: markAreas } } : {}),
      emphasis: { focus: 'series' },
    },
  ]

  if (props.showBenchmark && hasBenchmark.value) {
    seriesConfig.push({
      name: 'Бенчмарк',
      type: 'line',
      data: benchmarkData,
      showSymbol: false,
      lineStyle: { width: 1, type: 'dashed', color: token('--muted') },
      itemStyle: { color: token('--muted') },
      connectNulls: false,
      emphasis: { focus: 'series' },
    })
  }

  return {
    animation: preferences.reducedMotion ? false : true,
    animationDuration: 250,
    grid: { left: 8, right: 16, top: 30, bottom: 44, containLabel: true },
    tooltip: {
      trigger: 'axis',
      confine: true,
      backgroundColor: token('--raised'),
      borderColor: token('--border'),
      textStyle: { color: token('--text'), fontSize: 12 },
      formatter: (params: unknown) => {
        const list = Array.isArray(params) ? params : [params]
        const lines: string[] = []
        for (const item of list) {
          if (!item || typeof item !== 'object') continue
          const record = item as { axisValue?: string; seriesName?: string; data?: unknown }
          if (lines.length === 0 && record.axisValue) lines.push(record.axisValue)
          const value = typeof record.data === 'number' ? formatMoney(record.data, props.currency) : '—'
          lines.push(`${record.seriesName ?? ''}: ${value}`)
        }
        return lines.join('<br/>')
      },
    },
    legend: {
      show: props.showBenchmark && hasBenchmark.value,
      top: 0,
      right: 0,
      textStyle: { color: token('--muted'), fontSize: 11 },
      itemWidth: 14,
      itemHeight: 8,
    },
    xAxis: {
      type: 'category',
      data: categories,
      boundaryGap: false,
      axisLine: { lineStyle: { color: token('--border') } },
      axisLabel: { color: token('--muted'), fontSize: 10, hideOverlap: true },
      axisTick: { show: false },
    },
    yAxis: {
      type: 'value',
      scale: true,
      axisLine: { show: false },
      axisTick: { show: false },
      splitLine: { lineStyle: { color: token('--chart-grid') } },
      axisLabel: {
        color: token('--muted'),
        fontSize: 10,
        formatter: (value: number) => formatMoney(value, props.currency, 0),
      },
    },
    dataZoom: points.length > 120 ? [{ type: 'inside', throttle: 60 }, { type: 'slider', height: 18, bottom: 4 }] : [],
    series: seriesConfig,
  }
}

function render(): void {
  if (!chart) return
  chart.setOption(buildOption(), { notMerge: true })
}

function create(): void {
  if (!container.value) return
  chart = init(container.value, undefined, { renderer: 'canvas' })
  chart.setOption(buildOption())
  resizeObserver = new ResizeObserver(() => chart?.resize())
  resizeObserver.observe(container.value)
}

watch(series, render, { deep: false })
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
  <div class="equity">
    <div
      ref="container"
      class="equity__canvas"
      :style="{ height: `${height}px` }"
      role="img"
      :aria-label="summary"
    />
    <p class="u-visually-hidden">{{ summary }}</p>

    <p v-if="series.length === 0" class="equity__empty">
      Кривая капитала появится после завершения обучения или симуляции.
    </p>

    <p v-if="showSegments && series.some((point) => point.segment === 'test')" class="equity__legend u-muted">
      Затенённая область — независимый тестовый период, не участвовавший в обучении.
    </p>
  </div>
</template>

<style scoped>
.equity {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
  width: 100%;
}

.equity__canvas {
  width: 100%;
  min-width: 0;
}

.equity__empty {
  font-size: var(--font-12);
  color: var(--muted);
  text-align: center;
  padding: var(--space-6);
}

.equity__legend {
  font-size: 10px;
  line-height: 1.4;
}
</style>
