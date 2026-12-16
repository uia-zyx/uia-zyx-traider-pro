/**
 * ECharts core registration shared by the equity/drawdown charts.
 *
 * Kept in one module so both charts pull the same, minimal set of components —
 * importing `echarts` wholesale would defeat the `manualChunks: charts` split in
 * `vite.config.ts`.
 */
import { use } from 'echarts/core'
import { LineChart, BarChart, CandlestickChart, ScatterChart, PieChart } from 'echarts/charts'
import {
  GridComponent,
  TooltipComponent,
  LegendComponent,
  DataZoomComponent,
  MarkLineComponent,
  MarkAreaComponent,
  TitleComponent,
  AriaComponent,
  DatasetComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import { init, type ECharts, type EChartsCoreOption } from 'echarts/core'

use([
  LineChart,
  BarChart,
  CandlestickChart,
  ScatterChart,
  PieChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  DataZoomComponent,
  MarkLineComponent,
  MarkAreaComponent,
  TitleComponent,
  AriaComponent,
  DatasetComponent,
  CanvasRenderer,
])

export type { ECharts, EChartsCoreOption }
export { init }
