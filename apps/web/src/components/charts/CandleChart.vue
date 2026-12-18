<script setup lang="ts">
/**
 * Candlestick chart on lightweight-charts v5.
 *
 * v5 API note: series are created via `chart.addSeries(CandlestickSeries, opts)`
 * — the old `addCandlestickSeries()` helper is gone.
 *
 * Accessibility: a chart is decorative for screen readers unless it has a text
 * equivalent, so a visually hidden summary (range, first/last close, bar count)
 * is always rendered. The canvas itself is `aria-hidden`.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  CandlestickSeries,
  HistogramSeries,
  LineSeries,
  createChart,
  type IChartApi,
  type ISeriesApi,
  type CandlestickData,
  type HistogramData,
  type LineData,
  type UTCTimestamp,
} from 'lightweight-charts'
import { usePreferencesStore } from '@/stores/preferences'
import { formatDateTime, formatNumber, toDecimal } from '@/lib/format'
import type { Bar } from '@/api/types'

const props = withDefaults(
  defineProps<{
    /** Bars as returned by the API (oldest first). */
    bars: Bar[]
    /** Instrument label for the accessible summary. */
    symbol?: string
    /** Volume histogram below the candles. */
    showVolume?: boolean
    /** Optional moving average window (in bars); 0 disables it. */
    movingAverage?: number
    visibleBars?: number
    height?: number
    /** Show a crosshair readout above the chart. */
    showLegend?: boolean
    /**
     * Overlay series drawn on the price scale (EMA/VWAP/Bollinger/Donchian).
     * Values come from `GET /api/datasets/{id}/indicators`, so the terminal and
     * the screener share one formula instead of redrawing lines in the browser.
     */
    overlays?: OverlaySeries[]
  }>(),
  {
    symbol: '',
    showVolume: true,
    movingAverage: 0,
    height: 360,
    showLegend: true,
    overlays: () => [],
  },
)

/** One overlay line in price units, aligned with `bars` by timestamp. */
export interface OverlaySeries {
  indicator_id: string
  label: string
  /** Timestamps matching the values array (ISO strings). */
  ts: string[]
  values: (number | null)[]
}

const preferences = usePreferencesStore()

const container = ref<HTMLDivElement | null>(null)
let chart: IChartApi | null = null
let candleSeries: ISeriesApi<'Candlestick'> | null = null
let volumeSeries: ISeriesApi<'Histogram'> | null = null
let maSeries: ISeriesApi<'Line'> | null = null
let overlaySeries: Array<{ key: string; series: ISeriesApi<'Line'>; label: string }> = []
let resizeObserver: ResizeObserver | null = null

const crosshairBar = ref<{ time: number; open: string; high: string; low: string; close: string } | null>(null)

/* ------------------------------------------------------------------ data */

interface NormalizedBar {
  time: UTCTimestamp
  open: number
  high: number
  low: number
  close: number
  volume: number | null
}

/** Coerce a bar into chart shape, dropping rows without a usable timestamp. */
function normalize(bars: Bar[]): NormalizedBar[] {
  const out: NormalizedBar[] = []
  for (const bar of bars) {
    const rawTime = bar.at ?? bar.ts ?? bar.time
    if (!rawTime) continue
    const timestamp = new Date(rawTime).getTime()
    if (Number.isNaN(timestamp)) continue

    const open = toDecimal(bar.open)
    const high = toDecimal(bar.high)
    const low = toDecimal(bar.low)
    const close = toDecimal(bar.close)
    if (!open || !high || !low || !close) continue

    const volume = toDecimal(bar.volume)

    out.push({
      time: Math.floor(timestamp / 1000) as UTCTimestamp,
      open: open.toNumber(),
      high: high.toNumber(),
      low: low.toNumber(),
      close: close.toNumber(),
      volume: volume ? volume.toNumber() : null,
    })
  }
  return out
}

const normalized = computed(() => normalize(props.bars))

/** Simple moving average, computed only over available bars (no padding). */
const movingAverageData = computed<LineData[]>(() => {
  const window = props.movingAverage
  const data = normalized.value
  if (!window || window < 2 || data.length < window) return []
  const result: LineData[] = []
  let sum = 0
  for (let index = 0; index < data.length; index += 1) {
    const bar = data[index]
    if (!bar) continue
    sum += bar.close
    if (index >= window) {
      const outgoing = data[index - window]
      if (outgoing) sum -= outgoing.close
    }
    if (index >= window - 1) {
      result.push({ time: bar.time, value: sum / window })
    }
  }
  return result
})

const accessibleSummary = computed(() => {
  const data = normalized.value
  if (data.length === 0) return 'Данные для графика отсутствуют.'
  const first = data[0]
  const last = data[data.length - 1]
  if (!first || !last) return 'Данные для графика отсутствуют.'
  const high = Math.max(...data.map((bar) => bar.high))
  const low = Math.min(...data.map((bar) => bar.low))
  const change = first.close === 0 ? 0 : ((last.close - first.close) / first.close) * 100
  const name = props.symbol ? `Инструмент ${props.symbol}. ` : ''
  return (
    `${name}Свечной график: ${data.length} бар(ов). ` +
    `Первое закрытие ${formatNumber(first.close, 2)}, последнее ${formatNumber(last.close, 2)} ` +
    `(${change >= 0 ? 'рост' : 'падение'} ${formatNumber(Math.abs(change), 2)} %). ` +
    `Максимум ${formatNumber(high, 2)}, минимум ${formatNumber(low, 2)}.`
  )
})

/**
 * Overlay lines mapped onto bar timestamps.
 *
 * The API returns its own `ts` array; joining by timestamp (rather than by
 * index) keeps the line correct even when the indicator window was trimmed by
 * warm-up: a shifted line would be a silent lie about the past.
 */
const overlayLines = computed(() =>
  props.overlays.map((overlay) => {
    const points: LineData[] = []
    for (let position = 0; position < overlay.ts.length; position += 1) {
      const stamp = overlay.ts[position]
      const value = overlay.values[position]
      if (value === null || value === undefined || !stamp) continue
      const seconds = Math.floor(new Date(stamp).getTime() / 1000)
      if (Number.isNaN(seconds)) continue
      points.push({ time: seconds as UTCTimestamp, value })
    }
    return { indicator_id: overlay.indicator_id, label: overlay.label, points }
  }),
)

/* --------------------------------------------------------------- helpers */

/** Read a CSS custom property so the chart follows the active theme. */
function token(name: string): string {
  if (typeof window === 'undefined') return '#888'
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || '#888'
}

function applyTheme(): void {
  if (!chart) return
  chart.applyOptions({
    layout: {
      background: { color: 'transparent' },
      textColor: token('--muted'),
      fontSize: 11,
      fontFamily: getComputedStyle(document.documentElement).getPropertyValue('--font-sans').trim(),
    },
    grid: {
      vertLines: { color: token('--chart-grid') },
      horzLines: { color: token('--chart-grid') },
    },
    crosshair: {
      vertLine: { color: token('--chart-crosshair'), labelBackgroundColor: token('--muted') },
      horzLine: { color: token('--chart-crosshair'), labelBackgroundColor: token('--muted') },
    },
    timeScale: { borderColor: token('--border') },
    rightPriceScale: { borderColor: token('--border') },
  })

  candleSeries?.applyOptions({
    upColor: token('--positive'),
    downColor: token('--negative'),
    borderUpColor: token('--positive'),
    borderDownColor: token('--negative'),
    wickUpColor: token('--positive'),
    wickDownColor: token('--negative'),
  })

  volumeSeries?.applyOptions({ color: `${token('--muted')}55` })
  maSeries?.applyOptions({ color: token('--primary') })
}

/* ----------------------------------------------------------------- setup */

function create(): void {
  if (!container.value) return
  // Высота контейнера, а не проп `height`: панель может быть ниже 380px, и
  // фиксированная высота обрезала свечи до полоски.
  const measured = Math.max(120, container.value.clientHeight || props.height)

  chart = createChart(container.value, {
    height: measured,
    autoSize: false,
    layout: { background: { color: 'transparent' }, textColor: token('--muted'), fontSize: 11 },
    grid: {
      vertLines: { color: token('--chart-grid') },
      horzLines: { color: token('--chart-grid') },
    },
    rightPriceScale: { borderColor: token('--border'), scaleMargins: { top: 0.08, bottom: 0.28 } },
    timeScale: { borderColor: token('--border'), timeVisible: true, secondsVisible: false },
    crosshair: { mode: 0 },
    localization: {
      locale: 'ru-RU',
      timeFormatter: (time: number) => formatDateTime(new Date(time * 1000).toISOString()),
    },
  })

  candleSeries = chart.addSeries(CandlestickSeries, {
    upColor: token('--positive'),
    downColor: token('--negative'),
    borderVisible: false,
  })

  if (props.showVolume) {
    volumeSeries = chart.addSeries(HistogramSeries, {
      priceFormat: { type: 'volume' },
      priceScaleId: 'volume',
    })
    chart.priceScale('volume').applyOptions({ scaleMargins: { top: 0.78, bottom: 0 } })
  }

  if (props.movingAverage > 0) {
    maSeries = chart.addSeries(LineSeries, {
      color: token('--primary'),
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
    })
  }

  // Overlays share the price scale with the candles: their values are prices.
  overlaySeries = []
  const palette = ['--primary', '--research', '--warning', '--muted', '--negative', '--positive']
  overlayLines.value.forEach((line, position) => {
    if (!chart) return
    const series = chart.addSeries(LineSeries, {
      color: token(palette[position % palette.length] ?? '--primary'),
      lineWidth: 1,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    })
    series.setData(line.points)
    overlaySeries.push({ key: line.indicator_id, series, label: line.label })
  })

  applyTheme()
  pushData()

  chart.subscribeCrosshairMove((param) => {
    if (!param.time || !candleSeries) {
      crosshairBar.value = null
      return
    }
    const data = param.seriesData.get(candleSeries) as CandlestickData<UTCTimestamp> | undefined
    if (!data) {
      crosshairBar.value = null
      return
    }
    crosshairBar.value = {
      time: Number(param.time),
      open: formatNumber(data.open, 2),
      high: formatNumber(data.high, 2),
      low: formatNumber(data.low, 2),
      close: formatNumber(data.close, 2),
    }
  })

  resizeObserver = new ResizeObserver(() => {
    if (!chart || !container.value) return
    chart.applyOptions({
      width: container.value.clientWidth,
      // Следовать за контейнером по высоте: окно терминала меняет раскладку
      // (развёрнутый график, свёрнутые осцилляторы), и канвас не должен
      // оставаться в старой высоте.
      height: Math.max(120, container.value.clientHeight),
    })
  })
  resizeObserver.observe(container.value)
}

function pushData(): void {
  if (!candleSeries) return
  const data = normalized.value
  candleSeries.setData(
    data.map<CandlestickData<UTCTimestamp>>((bar) => ({
      time: bar.time,
      open: bar.open,
      high: bar.high,
      low: bar.low,
      close: bar.close,
    })),
  )

  if (volumeSeries) {
    const up = token('--positive') + '55'
    const down = token('--negative') + '55'
    volumeSeries.setData(
      data
        .filter((bar) => bar.volume !== null)
        .map<HistogramData<UTCTimestamp>>((bar) => ({
          time: bar.time,
          value: bar.volume ?? 0,
          color: bar.close >= bar.open ? up : down,
        })),
    )
  }

  if (maSeries) maSeries.setData(movingAverageData.value)

  if (data.length > 160 && props.visibleBars) {
    chart?.timeScale().setVisibleLogicalRange({from:Math.max(0,data.length-props.visibleBars),to:data.length+3})
  } else if (data.length > 0) chart?.timeScale().fitContent()
}

/** Refresh overlay data without rebuilding the chart (common case). */
function pushOverlays(): void {
  if (!overlaySeries.length) return
  const lines = overlayLines.value
  overlaySeries.forEach((entry, position) => {
    const line = lines[position]
    if (!line) return
    entry.series.setData(line.points)
  })
}

function fitContent(): void {
  chart?.timeScale().fitContent()
}

/* --------------------------------------------------------------- effects */

watch(
  () => props.bars,
  () => {
    pushData()
  },
  { deep: false },
)

watch(
  () => props.movingAverage,
  () => {
    // Recreating is the only safe way to add/remove a series.
    dispose()
    create()
  },
)

watch(
  () => props.overlays,
  () => {
    // Set is not enough: the set of lines itself can change (toggle in the
    // terminal), so a rebuild is required to add or remove a series.
    const signature = props.overlays.map((item) => item.indicator_id).join('|')
    if (signature === overlaySeries.map((item) => item.key).join('|')) {
      pushOverlays()
      return
    }
    dispose()
    create()
  },
  { deep: false },
)

watch(
  () => [preferences.resolvedTheme, preferences.density],
  () => {
    applyTheme()
    pushData()
  },
)

onMounted(() => {
  create()
})

function dispose(): void {
  resizeObserver?.disconnect()
  resizeObserver = null
  chart?.remove()
  chart = null
  candleSeries = null
  volumeSeries = null
  maSeries = null
  overlaySeries = []
}

onBeforeUnmount(() => {
  dispose()
})

defineExpose({ fitContent })
</script>

<template>
  <div class="candle">
    <div v-if="showLegend" class="candle__legend" aria-hidden="true">
      <template v-if="crosshairBar">
        <span class="candle__time u-tabular">{{ formatDateTime(new Date(crosshairBar.time * 1000).toISOString()) }}</span>
        <span class="candle__pair"><span class="u-muted">O</span> {{ crosshairBar.open }}</span>
        <span class="candle__pair"><span class="u-muted">H</span> {{ crosshairBar.high }}</span>
        <span class="candle__pair"><span class="u-muted">L</span> {{ crosshairBar.low }}</span>
        <span class="candle__pair"><span class="u-muted">C</span> {{ crosshairBar.close }}</span>
      </template>
      <span v-else class="candle__hint u-muted">
        Наведите курсор на свечу, чтобы увидеть цены открытия, максимум, минимум и закрытие.
      </span>
    </div>

    <ul v-if="overlays.length" class="candle__overlays" aria-label="Индикаторы на графике">
      <li v-for="overlay in overlays" :key="overlay.indicator_id" class="candle__overlay">
        {{ overlay.label }}
      </li>
    </ul>

    <div
      ref="container"
      class="candle__canvas"
      aria-hidden="true"
    />

    <!-- Text equivalent for screen readers and for the "no canvas" case. -->
    <p class="u-visually-hidden">{{ accessibleSummary }}</p>

    <p v-if="normalized.length === 0" class="candle__empty">
      Нет свечей для отображения. Выберите набор данных и инструмент.
    </p>
  </div>
</template>

<style scoped>
.candle {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
  min-height: 0;
  flex: 1 1 auto;
  width: 100%;
}

.candle__legend {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-height: 18px;
  font-size: 11px;
  flex-wrap: wrap;
  padding-inline: var(--space-1);
}

.candle__time {
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}

.candle__pair {
  font-variant-numeric: tabular-nums;
  font-weight: 500;
}

.candle__hint {
  font-size: 10px;
}

.candle__overlays {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin: 0;
  padding: 0 var(--space-1);
  list-style: none;
}

.candle__overlay {
  font-size: 10px;
  color: var(--muted);
  border: 1px solid var(--border);
  border-radius: var(--radius-pill);
  padding: 1px 8px;
  white-space: nowrap;
}

.candle__canvas {
  width: 100%;
  min-width: 0;
  flex: 1 1 auto;
  min-height: 140px;
}

.candle__empty {
  font-size: var(--font-12);
  color: var(--muted);
  text-align: center;
  padding: var(--space-6);
}
</style>
