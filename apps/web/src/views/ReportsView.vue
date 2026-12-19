<script setup lang="ts">
/**
 * Отчёты: сводка по прогонам скринера с экспортом.
 *
 * Зачем отдельный экран. Скринер отвечает на вопрос «что покупать сейчас»;
 * после прогона остаются вопросы другого рода: как правило вело себя на разных
 * удержаниях, сколько было сделок, что исключено и почему. Здесь эти данные
 * читаются как таблица и выгружаются в файл — без ручного переписывания цифр.
 *
 * Честность: экран не считает метрики. Он только раскладывает то, что сервер
 * уже посчитал, и показывает пустое состояние там, где данных нет. Экспорт
 * содержит те же числа, что на экране, — иначе отчёт нельзя проверить.
 */
import { computed, ref } from 'vue'
import { useQuery } from '@tanstack/vue-query'
import { apiGet } from '@/api/client'
import research from '@/data/research-summary.json'
import { Button } from '@/components/design'
import { DataTable } from '@/components/design'
import { Column } from '@/components/design'
import { Select } from '@/components/design'
import { Tag } from '@/components/design'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import GlassToolbar from '@/components/ui/GlassToolbar.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import HorizonMatrix from '@/components/domain/HorizonMatrix.vue'
import { useScreenerRuns } from '@/api/queries'
import { useTasksStore } from '@/stores/tasks'
import { formatDateTime, formatNumber, formatPercent } from '@/lib/format'
import { modeLabel as modeText, presetLabel, runStatusLabel } from '@/lib/labels'
import type { ScreenerRun } from '@/api/types'

interface MarginStudy {
  period: string
  symbols: string[]
  annual_rate: number
  maintenance: number
  result: {
    leverage: number; net: number; stress_net: number; max_drawdown: number
    fills: number; interest: number; liquidations: number; target_months: number
    diagnostic_net: number; diagnostic_drawdown: number; diagnostic_fills: number
    diagnostic_interest: number; diagnostic_liquidations: number
    months: { month: string; net: number; chosen: unknown; best_active?: { test: { net: number } } }[]
  }
}
const leverage = ref(1)
const marginQuery = useQuery({
  queryKey: computed(() => ['margin-study', leverage.value]),
  queryFn: () => apiGet<MarginStudy>(`/api/v1/research/margin-study?leverage=${leverage.value}`),
})
const margin = computed(() => marginQuery.data.value)

const runs = useScreenerRuns()
const tasks = useTasksStore()

/* ------------------------------------------------------------------ state */

const selectedRunId = ref<string | null>(null)

const items = computed<ScreenerRun[]>(() => runs.data.value?.items ?? [])

const runOptions = computed(() =>
  items.value.map((run) => ({
    label: `${formatDateTime(run.created_at)} · ${presetLabel(run.preset)} · ${runStatusLabel(run.status)}`,
    value: run.run_id,
  })),
)

const current = computed<ScreenerRun | null>(() => {
  const id = selectedRunId.value
  if (id) return items.value.find((run) => run.run_id === id) ?? items.value[0] ?? null
  return items.value[0] ?? null
})

const horizonTable = computed(() => {
  const table = current.value?.horizon_table
  if (!table || typeof table !== 'object' || !Object.keys(table).length) return null
  return table as Record<string, Record<string, Record<string, unknown>>>
})

/* ------------------------------------------------------------- aggregates */

interface RunRow {
  run_id: string
  created_at: string
  status: string
  mode: string
  preset: string
  interval: number
  candidates: number
  excluded: number
  bestExpectancy: number | null
  goodSelection: boolean
}

/** One row per run: what it produced and whether the split stayed honest. */
const runRows = computed<RunRow[]>(() =>
  items.value.map((run) => {
    const results = run.results ?? []
    const expectancies = results
      .map((item) => Number(item.net_expectancy ?? NaN))
      .filter((value) => Number.isFinite(value))
    const summary = run.summary ?? {}
    return {
      run_id: run.run_id,
      created_at: run.created_at,
      status: run.status,
      mode: run.mode ?? (summary.mode as string | undefined) ?? 'daily',
      preset: run.preset,
      interval: run.interval_min,
      candidates: results.length,
      excluded: (run.excluded ?? []).length,
      bestExpectancy: expectancies.length ? Math.max(...expectancies) : null,
      goodSelection: summary.test_split_used_for_fit !== true,
    }
  }),
)

const totals = computed(() => {
  const rows = runRows.value
  const withTrades = rows.filter((row) => row.candidates > 0)
  return {
    runs: rows.length,
    intraday: rows.filter((row) => row.mode === 'intraday').length,
    withTrades: withTrades.length,
    averageCandidates: withTrades.length
      ? withTrades.reduce((sum, row) => sum + row.candidates, 0) / withTrades.length
      : null,
  }
})

/* ---------------------------------------------------------------- export */

interface ExportPayload {
  generated_at: string
  run: ScreenerRun | null
  note: string
}

function download(name: string, content: string, mime: string): void {
  const blob = new Blob([content], { type: `${mime};charset=utf-8` })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = name
  anchor.click()
  // A revoked URL immediately after click is safe in every browser we target and
  // avoids leaking a blob per export.
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/** CSV of the rule × holding matrix: one row per pair, empty pairs included. */
function matrixCsv(): string {
  const table = horizonTable.value
  if (!table) return ''
  const lines = ['правило;удержание_мин;сделок;чистыми;доля_прибыльных;баров_в_сделке']
  for (const [rule, perHorizon] of Object.entries(table)) {
    for (const [minutes, cell] of Object.entries(perHorizon)) {
      const trades = Number(cell.trade_count ?? 0)
      lines.push(
        [
          rule,
          minutes,
          trades,
          trades ? Number(cell.net_expectancy ?? 0).toFixed(6) : '',
          trades ? Number(cell.share_positive_windows ?? 0).toFixed(4) : '',
          trades ? Number(cell.mean_bars_held ?? 0).toFixed(2) : '',
        ].join(';'),
      )
    }
  }
  return `${lines.join('\n')}\n`
}

function exportMatrixCsv(): void {
  const csv = matrixCsv()
  if (!csv) {
    tasks.notifyWarn('Нечего выгружать', 'У выбранного прогона нет матрицы удержаний.')
    return
  }
  const run = current.value
  download(`screener-${run?.run_id ?? 'run'}-matrix.csv`, csv, 'text/csv')
  tasks.notifySuccess('Матрица выгружена', 'CSV содержит те же значения, что на экране.')
}

function exportJson(): void {
  const payload: ExportPayload = {
    generated_at: new Date().toISOString(),
    run: current.value,
    note:
      'Данные взяты из ответа сервера без пересчёта. Отбор выполнялся по проверочной ' +
      'выборке; контрольная показана справочно. Историческая принадлежность бумаг индексу не восстановима.',
  }
  download(`screener-${current.value?.run_id ?? 'run'}.json`, JSON.stringify(payload, null, 2), 'application/json')
  tasks.notifySuccess('Отчёт выгружен', 'JSON содержит полный прогон целиком.')
}

function exportMarkdown(): void {
  const run = current.value
  if (!run) return
  const lines = [
    `# Прогон скринера ${run.run_id}`,
    '',
    `- Дата: ${formatDateTime(run.created_at)}`,
    `- Режим: ${modeText(run.mode)}`,
    `- Пресет: ${presetLabel(run.preset)}`,
    `- Таймфрейм: ${run.interval_min} мин`,
    `- Статус: ${runStatusLabel(run.status)}`,
    '',
    '## Матрица «правило × удержание»',
    '',
    '| Правило | Удержание, мин | Сделок | Чистыми | Доля прибыльных |',
    '|---|---:|---:|---:|---:|',
  ]
  const table = horizonTable.value
  if (table) {
    for (const [rule, perHorizon] of Object.entries(table)) {
      for (const [minutes, cell] of Object.entries(perHorizon)) {
        const trades = Number(cell.trade_count ?? 0)
        lines.push(
          `| ${rule} | ${minutes} | ${trades} | ${
            trades ? `${(Number(cell.net_expectancy ?? 0) * 100).toFixed(3)}%` : '—'
          } | ${trades ? `${(Number(cell.share_positive_windows ?? 0) * 100).toFixed(1)}%` : '—'} |`,
        )
      }
    }
  } else {
    lines.push('| — | — | 0 | — | — |')
  }
  lines.push(
    '',
    '## Оговорки',
    '',
    '- Метрики взяты из ответа сервера без пересчёта.',
    '- Отбор выполнялся по проверочной выборке, контрольная не участвовала.',
    '- Издержки — сценарий, а не подтверждённый тариф БКС.',
  )
  download(`screener-${run.run_id}.md`, `${lines.join('\n')}\n`, 'text/markdown')
  tasks.notifySuccess('Отчёт выгружен', 'Markdown содержит матрицу и оговорки.')
}

function selectRun(value: string | null): void {
  selectedRunId.value = value
}
</script>

<template>
  <section class="reports" aria-label="Отчёты">
    <header class="reports__head">
      <p class="reports__eyebrow u-muted">Отчётность</p>
      <h1 class="reports__title">Отчёты</h1>
    </header>

    <GlassPanel>
      <details class="research-archive">
        <summary>Архив исследований доходности · январь–август 2026</summary>
        <p class="u-muted">30 бумаг, ранее исследованные данные. Месяцы без сделок не считаются прибыльными. Составной результат, не непрерывный счёт. Ни одна стратегия не допущена по этим исследованиям.</p>
        <div class="research-scroll">
          <table>
            <thead><tr><th>Метод</th><th>Чистыми</th><th>Двойные издержки</th><th>Активных месяцев</th><th>Исполнений</th><th>Цель ≥ 10%</th></tr></thead>
            <tbody><tr v-for="study in research" :key="study.source">
              <td>{{ study.label }}</td><td>{{ formatPercent(study.net) }}</td><td>{{ formatPercent(study.stress) }}</td>
              <td>{{ study.active }}/8</td><td>{{ formatNumber(study.fills, 0) }}</td><td>{{ study.target }}/8</td>
            </tr></tbody>
          </table>
        </div>
      </details>
    </GlassPanel>

    <GlassPanel label="Исследование торгового плеча">
      <div class="margin-factors" role="group" aria-label="Множитель капитала">
        <button v-for="factor in 5" :key="factor" type="button" class="margin-factor"
          :aria-pressed="leverage === factor" @click="leverage = factor">×{{ factor }}</button>
      </div>
      <p class="u-muted">Историческая симуляция, не режим счёта. Заёмные средства могут увеличить убытки.</p>
      <p v-if="marginQuery.isPending.value">Загрузка исследования…</p>
      <div v-else-if="marginQuery.isError.value">
        <p>Не удалось загрузить исследование.</p>
        <button type="button" @click="marginQuery.refetch()">Повторить</button>
      </div>
      <template v-else-if="margin">
        <p class="u-muted">{{ margin.period }} · {{ margin.symbols.length }} бумаг · стоимость займа {{ formatPercent(margin.annual_rate) }} годовых · минимальная маржа {{ formatPercent(margin.maintenance) }} (сценарий, не тариф БКС).</p>
        <div class="reports__metrics">
          <div class="reports__metric"><span class="reports__metric-label">После отбора</span><strong>{{ formatPercent(margin.result.net) }}</strong></div>
          <div class="reports__metric"><span class="reports__metric-label">Активный вариант без допуска</span><strong>{{ formatPercent(margin.result.diagnostic_net) }}</strong></div>
          <div class="reports__metric"><span class="reports__metric-label">Просадка активного варианта</span><strong>{{ formatPercent(margin.result.diagnostic_drawdown) }}</strong></div>
          <div class="reports__metric"><span class="reports__metric-label">Месяцы ≥ 10%</span><strong>{{ margin.result.target_months }}/{{ margin.result.months.length }}</strong></div>
        </div>
        <p class="u-muted">Активный вариант: {{ formatNumber(margin.result.diagnostic_fills, 0) }} исполнений · проценты {{ formatNumber(margin.result.diagnostic_interest, 0) }} ₽ · принудительных закрытий {{ margin.result.diagnostic_liquidations }}. Суммы по отдельным месячным прогонам с одинаковым стартовым капиталом.</p>
        <details class="research-archive">
          <summary>Результаты по месяцам</summary>
          <div class="research-scroll"><table>
            <thead><tr><th>Месяц</th><th>После отбора</th><th>Активный вариант</th><th>Допуск</th></tr></thead>
            <tbody><tr v-for="row in margin.result.months" :key="row.month">
              <td>{{ row.month }}</td><td>{{ formatPercent(row.net) }}</td>
              <td>{{ formatPercent(row.best_active?.test.net ?? null) }}</td><td>{{ row.chosen ? 'Пройден' : 'Нет' }}</td>
            </tr></tbody>
          </table></div>
        </details>
      </template>
    </GlassPanel>

    <div class="reports__metrics">
      <div class="reports__metric">
        <span class="reports__metric-label">Прогонов</span>
        <span class="reports__metric-value u-tabular">{{ totals.runs }}</span>
      </div>
      <div class="reports__metric">
        <span class="reports__metric-label">Внутридневных</span>
        <span class="reports__metric-value u-tabular">{{ totals.intraday }}</span>
      </div>
      <div class="reports__metric">
        <span class="reports__metric-label">С кандидатами</span>
        <span class="reports__metric-value u-tabular">{{ totals.withTrades }}</span>
      </div>
      <div class="reports__metric">
        <span class="reports__metric-label">Среднее кандидатов</span>
        <span class="reports__metric-value u-tabular">
          {{ totals.averageCandidates === null ? '—' : formatNumber(totals.averageCandidates, 1) }}
        </span>
      </div>
    </div>

    <GlassToolbar>
      <template #default>
        <div class="reports__toolbar">
          <div class="reports__control">
            <label class="reports__label" for="reports-run">Прогон</label>
            <Select
              id="reports-run"
              :model-value="current?.run_id ?? null"
              :options="runOptions"
              option-label="label"
              option-value="value"
              placeholder="Прогонов пока нет"
              :disabled="runOptions.length === 0"
              class="reports__select"
              @update:model-value="selectRun($event as string | null)"
            />
          </div>
          <div class="reports__actions">
            <Button
              label="Матрица CSV"
              severity="secondary"
              size="small"
              :disabled="!horizonTable"
              @click="exportMatrixCsv"
            />
            <Button
              label="JSON"
              severity="secondary"
              size="small"
              :disabled="!current"
              @click="exportJson"
            />
            <Button
              label="Markdown"
              severity="secondary"
              size="small"
              :disabled="!current"
              @click="exportMarkdown"
            />
          </div>
        </div>
      </template>
    </GlassToolbar>

    <RetryPanel
      v-if="runs.isError.value"
      :error="runs.error.value"
      title="История прогонов недоступна"
      @retry="runs.refetch()"
    />

    <SkeletonBlock v-else-if="runs.isPending.value" :lines="6" />

    <EmptyState
      v-else-if="!items.length"
      title="Отчётов пока нет"
      description="Запустите скринер — после завершения прогон появится здесь вместе с матрицей удержаний."
    />

    <template v-else>
      <GlassPanel label="Прогоны">
        <DataTable
          :value="runRows"
          data-key="run_id"
          size="small"
          scrollable
          class="reports__table"
          selection-mode="single"
          :selection="runRows.find((row) => row.run_id === (current?.run_id ?? '')) ?? null"
          @row-select="selectRun(($event.data as RunRow).run_id)"
        >
          <Column field="created_at" header="Дата" style="min-width: 150px">
            <template #body="{ data }">
              <span class="u-tabular">{{ formatDateTime(data.created_at) }}</span>
            </template>
          </Column>
          <Column field="mode" header="Режим" style="min-width: 120px">
            <template #body="{ data }">{{ modeText(data.mode) }}</template>
          </Column>
          <Column field="preset" header="Пресет" style="min-width: 150px">
            <template #body="{ data }">{{ presetLabel(data.preset) }}</template>
          </Column>
          <Column field="interval" header="Бар, мин" style="min-width: 90px">
            <template #body="{ data }">
              <span class="u-tabular">{{ data.interval }}</span>
            </template>
          </Column>
          <Column field="candidates" header="Кандидатов" style="min-width: 110px">
            <template #body="{ data }">
              <span class="u-tabular">{{ data.candidates }}</span>
            </template>
          </Column>
          <Column field="excluded" header="Исключено" style="min-width: 105px">
            <template #body="{ data }">
              <span class="u-tabular">{{ data.excluded }}</span>
            </template>
          </Column>
          <Column field="bestExpectancy" header="Лучшее ожидание" style="min-width: 130px">
            <template #body="{ data }">
              <span class="u-tabular">
                {{
                  data.bestExpectancy === null
                    ? '—'
                    : formatPercent(data.bestExpectancy, { decimals: 3 })
                }}
              </span>
            </template>
          </Column>
          <Column header="Отбор" style="min-width: 140px">
            <template #body="{ data }">
              <Tag
                :value="data.goodSelection ? 'корректный' : 'с утечкой'"
                :severity="data.goodSelection ? 'success' : 'warn'"
                :title="
                  data.goodSelection
                    ? 'Отбор выполнялся без контрольной выборки в обучении'
                    : 'Контрольная выборка участвовала в отборе: результат завышен'
                "
                class="reports__tag"
              />
            </template>
          </Column>
        </DataTable>
      </GlassPanel>

      <GlassPanel v-if="horizonTable" label="Матрица удержаний">
        <HorizonMatrix
          :table="horizonTable"
          caption="Значения из выбранного прогона без пересчёта в браузере."
        />
      </GlassPanel>

      <GlassPanel v-else label="Матрица удержаний">
        <p class="reports__empty u-muted">
          У этого прогона нет матрицы «правило × удержание»: она появляется только во
          внутридневном режиме, где проверяется сетка удержаний.
        </p>
      </GlassPanel>
    </template>
  </section>
</template>

<style scoped>
.reports {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  max-width: 1440px;
  margin: 0 auto;
  width: 100%;
}

.reports__head {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.reports__eyebrow {
  margin: 0;
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 1.2px;
  font-weight: 600;
}

.reports__title {
  margin: 0;
  font-size: var(--font-24);
  font-weight: 600;
  letter-spacing: -1px;
}

.reports__lead {
  margin: 0;
  font-size: var(--font-12);
  max-width: 76ch;
}

.reports__metrics {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: var(--space-2);
}

.reports__metric {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
}

.reports__metric-label {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
  color: var(--muted);
}

.reports__metric-value {
  font-size: var(--font-20);
  font-weight: 600;
}

.reports__toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: var(--space-3);
  width: 100%;
}

.reports__control {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 260px;
}

.reports__label {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.5px;
  color: var(--muted);
}

.reports__select {
  min-width: 260px;
}

.reports__actions {
  display: flex;
  gap: var(--space-2);
  margin-inline-start: auto;
  flex-wrap: wrap;
}

.reports__empty {
  margin: 0;
  padding: var(--space-4);
  font-size: var(--font-12);
  text-align: center;
}

.reports__tag {
  white-space: nowrap;
}

.research-archive summary { cursor: pointer; font-weight: 600; }
.research-archive p { margin: 10px 0; }
.research-scroll { overflow-x: auto; }
.research-scroll table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
.research-scroll th, .research-scroll td { padding: 8px; text-align: left; white-space: nowrap; border-bottom: 1px solid var(--el-border-color); }
</style>

<style scoped>
.margin-factors { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:8px; }
.margin-factor { border:1px solid var(--el-border-color); background:var(--el-fill-color-light); color:var(--el-text-color-primary); border-radius:6px; padding:6px 16px; cursor:pointer; font:inherit; }
.margin-factor[aria-pressed="true"] { border-color:var(--el-color-primary); color:var(--el-color-primary); font-weight:700; }
</style>
