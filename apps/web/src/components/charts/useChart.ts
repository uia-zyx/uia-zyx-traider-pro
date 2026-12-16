/**
 * Shared ECharts lifecycle for the small infographic components.
 *
 * Handles theme/reduced-motion re-renders, resize and disposal so each chart
 * component stays a thin builder of options. ECharts is already lazily loaded by
 * the callers that import these components.
 */
import { onBeforeUnmount, onMounted, watch, type Ref, type WatchSource } from 'vue'
import { init, type ECharts, type EChartsCoreOption } from './echarts'
import { usePreferencesStore } from '@/stores/preferences'

/**
 * @param container canvas host element
 * @param build   produces the full option object for the current props
 * @param sources reactive sources that should trigger a re-render
 */
export function useChart(
  container: Ref<HTMLDivElement | null>,
  build: () => EChartsCoreOption,
  sources: WatchSource[],
): void {
  const preferences = usePreferencesStore()
  let chart: ECharts | null = null
  let observer: ResizeObserver | null = null

  function render(): void {
    if (!chart) return
    chart.setOption(build(), { notMerge: true })
  }

  onMounted(() => {
    if (!container.value) return
    chart = init(container.value, undefined, { renderer: 'canvas' })
    chart.setOption(build())
    observer = new ResizeObserver(() => chart?.resize())
    observer.observe(container.value)
  })

  watch(sources, render)
  watch(() => [preferences.resolvedTheme, preferences.reducedMotion], render)

  onBeforeUnmount(() => {
    observer?.disconnect()
    observer = null
    chart?.dispose()
    chart = null
  })
}
