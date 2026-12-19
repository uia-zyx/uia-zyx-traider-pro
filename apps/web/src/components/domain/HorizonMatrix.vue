<script setup lang="ts">
/**
 * Матрица «правило × удержание» из внутридневного прогона скринера.
 *
 * Зачем отдельная таблица: при прогоне по сетке 15–360 минут плоский список
 * кандидатов скрывает главное — какое удержание вообще сработало. Здесь видно
 * каждую пару, включая нули: «сделок не было» — это тоже результат, а не
 * пропуск строки.
 *
 * Цвет не единственный носитель смысла: рядом с каждой ячейкой стоит число и
 * знак, поэтому таблица читается без цветового зрения.
 */
import { computed } from 'vue'
import { DataTable } from '@/components/design'
import { Column } from '@/components/design'
import { formatNumber, formatPercent } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    /** `horizon_table` from a screener run: rule → minutes → metrics. */
    table: Record<string, Record<string, Record<string, unknown>>>
    /** Lookback window label for the caption. */
    caption?: string
  }>(),
  { caption: '' },
)

const RULE_LABELS: Record<string, string> = {
  breakout: 'Пробой диапазона',
  momentum: 'Импульс',
  mean_reversion: 'Возврат к средней',
  vwap_reversion: 'Возврат к VWAP',
  orb: 'Пробой открытия',
  vwap_reclaim: 'Возврат над VWAP',
  momentum_ignition: 'Поджиг импульса',
  pullback_trend: 'Откат к EMA',
  squeeze_expansion: 'Сжатие → расширение',
}

/** Column labels: 15 → «15 мин», 60 → «1 ч», 90 → «1 ч 30 мин». */
function horizonLabel(minutes: string): string {
  const value = Number(minutes)
  if (!Number.isFinite(value) || value <= 0) return minutes
  const hours = Math.floor(value / 60)
  const rest = value % 60
  if (hours === 0) return `${rest} мин`
  if (rest === 0) return `${hours} ч`
  return `${hours} ч ${rest} мин`
}

/** Sorted numeric horizons as table columns. */
const horizons = computed(() => {
  const values = new Set<string>()
  for (const perRule of Object.values(props.table)) {
    for (const minutes of Object.keys(perRule)) values.add(minutes)
  }
  return [...values].sort((a, b) => Number(a) - Number(b))
})

interface Row {
  rule: string
  label: string
  cells: Record<string, Record<string, unknown> | null>
  totalTrades: number
  bestMinutes: string | null
  bestExpectancy: number | null
}

const rows = computed<Row[]>(() =>
  Object.entries(props.table)
    .map(([rule, perHorizon]) => {
      let totalTrades = 0
      let bestMinutes: string | null = null
      let bestExpectancy: number | null = null
      for (const minutes of horizons.value) {
        const cell = perHorizon[minutes]
        const trades = Number(cell?.trade_count ?? 0)
        totalTrades += Number.isFinite(trades) ? trades : 0
        const expectancy = Number(cell?.net_expectancy ?? NaN)
        if (Number.isFinite(expectancy) && trades > 0) {
          if (bestExpectancy === null || expectancy > bestExpectancy) {
            bestExpectancy = expectancy
            bestMinutes = minutes
          }
        }
      }
      return {
        rule,
        label: RULE_LABELS[rule] ?? rule,
        cells: perHorizon,
        totalTrades,
        bestMinutes,
        bestExpectancy,
      }
    })
    // Rules without a single trade are dropped: an empty row says nothing and
    // pushes the meaningful ones off the screen.
    .filter((row) => row.totalTrades > 0)
    .sort((a, b) => (b.bestExpectancy ?? -Infinity) - (a.bestExpectancy ?? -Infinity)),
)

function cellTrades(cell: Record<string, unknown> | null): number {
  const value = Number(cell?.trade_count ?? 0)
  return Number.isFinite(value) ? value : 0
}

function cellExpectancy(cell: Record<string, unknown> | null): number | null {
  const value = Number(cell?.net_expectancy ?? NaN)
  return Number.isFinite(value) ? value : null
}

function toneOf(cell: Record<string, unknown> | null): string {
  const value = cellExpectancy(cell)
  if (value === null || cellTrades(cell) === 0) return 'cell--empty'
  return value > 0 ? 'cell--positive' : 'cell--negative'
}
</script>

<template>
  <div class="matrix">
    <p v-if="caption" class="matrix__caption u-muted">{{ caption }}</p>

    <p v-if="!rows.length" class="matrix__empty u-muted">
      Ни одна пара «правило × удержание» не дала сделок на этом наборе.
    </p>

    <DataTable
      v-else
      :value="rows"
      data-key="rule"
      scrollable
      scroll-height="420px"
      size="small"
      class="matrix__table"
    >
      <Column field="label" header="Правило" frozen style="min-width: 160px" />
      <Column
        v-for="minutes in horizons"
        :key="minutes"
        :header="horizonLabel(minutes)"
        style="min-width: 104px"
      >
        <template #body="{ data }">
          <div class="cell" :class="toneOf(data.cells[minutes] ?? null)">
            <span v-if="cellTrades(data.cells[minutes] ?? null) === 0" class="cell__value">—</span>
            <template v-else>
              <span class="cell__value u-tabular">
                {{ formatPercent(cellExpectancy(data.cells[minutes] ?? null) ?? 0, { decimals: 2 }) }}
              </span>
              <span class="cell__trades u-muted u-tabular">
                {{ formatNumber(cellTrades(data.cells[minutes] ?? null), 0) }} сд.
              </span>
            </template>
          </div>
        </template>
      </Column>
      <Column header="Всего сделок" style="min-width: 110px">
        <template #body="{ data }">
          <span class="u-tabular">{{ formatNumber(data.totalTrades, 0) }}</span>
        </template>
      </Column>
    </DataTable>

    <p class="matrix__hint u-muted">
      В ячейке — средний чистый результат сделки после издержек и число сделок. Прочерк
      означает, что на этом удержании правило не открыло ни одной позиции.
    </p>
  </div>
</template>

<style scoped>
.matrix {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.matrix__caption {
  margin: 0;
  font-size: 11px;
}

.matrix__empty {
  margin: 0;
  padding: var(--space-6);
  text-align: center;
  font-size: var(--font-12);
}

.cell {
  display: flex;
  flex-direction: column;
  gap: 1px;
  border-radius: var(--radius-sm);
  padding: 2px 4px;
}

.cell--positive {
  background: var(--positive-soft);
}

.cell--negative {
  background: var(--negative-soft);
}

.cell--empty {
  background: transparent;
}

.cell__value {
  font-weight: 600;
  font-size: 11px;
}

.cell__trades {
  font-size: 9px;
}

.matrix__hint {
  margin: 0;
  font-size: 10px;
}
</style>
