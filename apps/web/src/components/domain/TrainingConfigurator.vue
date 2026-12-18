<script lang="ts">
/**
 * Training configurator (Lab wizard) — config shape and defaults.
 *
 * Kept in a plain `<script>` block on purpose: `<script setup>` cannot contain
 * ES module exports (Vue SFC compiler rule), while LabView imports the config
 * type and `defaults()` as named exports from this SFC.
 *
 * The fields mirror the real train request (`POST /api/v1/jobs` with
 * `kind=train_experiment`) and the preflight body (`POST /api/v1/research/preflight`).
 * Fields the backend does not accept (universe filter, period, goal, custom
 * position limit) are deliberately not part of the config; `goal` is an
 * operator note that is never sent.
 */
export interface TrainingConfig {
  /** Free-form operator note. Never sent to the server. */
  goal: string
  /** Algorithm id from `GET /api/algorithms`. */
  algorithm: string
  /** Feature preset id from `GET /api/v1/catalog/features`. */
  preset: string
  /** Walk-forward fold count (`n_folds`). */
  nFolds: number
  /** Forecast horizon in bars (`horizon_bars`). */
  horizonBars: number
  /** Embargo window in bars (`embargo_bars`). */
  embargoBars: number
  /** Held-out tail share (`test_fraction`). */
  testFraction: number
  /** Risk profile id from `GET /api/v1/catalog/risk-profiles`. */
  riskProfile: string
  /** Starting capital, RUB (`capital` in preflight, `initial_cash` in job). */
  capital: number
  /** Broker fee on a buy, percent of notional (`buy_bps` = value × 100). */
  buyPercent: number
  /** Broker fee on a sell, percent of notional (`sell_bps` = value × 100). */
  sellPercent: number
  /** Slippage per side, basis points (`slippage_bps`). */
  slippageBps: number
  /** Instruments in the portfolio each step (`top_k`). */
  topK: number
  /** Deterministic trials recorded in the result (`max_trials`). */
  maxTrials: number
  /** Research preset id from `GET /api/v1/research/presets` (an operator note). */
  researchPreset: string
  /** Model parameters from the catalog schema (typed, never free-form JSON). */
  params: Record<string, unknown>
}

export function defaults(): TrainingConfig {
  return {
    goal: '',
    algorithm: 'PPO',
    preset: 'adaptive',
    nFolds: 4,
    horizonBars: 72,
    embargoBars: 1,
    testFraction: 0.2,
    riskProfile: 'default',
    capital: 1_000_000,
    // The audit's starting scenario: 0 % buy is an assumption, 0.03 % sell is
    // the parameter. It is not a confirmed BCS tariff and the UI says so.
    buyPercent: 0,
    sellPercent: 0.03,
    slippageBps: 2,
    topK: 5,
    maxTrials: 1,
    researchPreset: 'autonomous',
    params: { architecture: 'temporal', total_timesteps: 32768, seeds: 3 },
  }
}
</script>

<script setup lang="ts">
/**
 * Training configurator (Lab wizard).
 *
 * The single source of truth for the training request. The parent owns only
 * `v-model`; this component owns validation, presets and the request-aligned
 * field set. Any structural edit emits `changed`, which invalidates preflight.
 */
import { computed, watch } from 'vue'
import Accordion from 'primevue/accordion'
import AccordionPanel from 'primevue/accordionpanel'
import AccordionHeader from 'primevue/accordionheader'
import AccordionContent from 'primevue/accordioncontent'
import Select from 'primevue/select'
import InputNumber from 'primevue/inputnumber'
import ToggleSwitch from 'primevue/toggleswitch'
import Tag from 'primevue/tag'
import Button from 'primevue/button'
import {
  Database,
  Brain,
  SlidersVertical,
  Coins,
  CircleAlert,
  RotateCcw,
} from 'lucide-vue-next'
import {
  useAlgorithmCatalog,
  useAlgorithms,
  useCapabilities,
  useDatasets,
  useFeatureGraphPresets,
  useResearchPresets,
  useRiskProfiles,
} from '@/api/queries'
import { useContextStore } from '@/stores/context'
import BarChart from '@/components/charts/BarChart.vue'
import {
  formatInteger,
  formatMoney,
  formatPercent,
} from '@/lib/format'
import type { AlgorithmCatalog, AlgorithmEntry, AlgorithmSchema } from '@/api/types'

/* ------------------------------------------------------------------ model */

const config = defineModel<TrainingConfig>({ required: true })

const emit = defineEmits<{
  /** Fired whenever the configuration changes in a way that invalidates preflight. */
  changed: []
}>()

const context = useContextStore()
const algorithmsQuery = useAlgorithms()
const algorithmCatalog = useAlgorithmCatalog()
const capabilities = useCapabilities()
const datasetsQuery = useDatasets()
const riskProfilesQuery = useRiskProfiles()
const presetsQuery = useFeatureGraphPresets()
const researchPresetsQuery = useResearchPresets()

/* ------------------------------------------------- research presets (hints) */

/**
 * The four research hypotheses plus the control profile. They set *risk limits
 * and cadence* for an experiment; picking one is an operator note that also
 * prefills the risk profile, so the form and the preset cannot disagree.
 */
const researchPresetOptions = computed(() => {
  const items = researchPresetsQuery.data.value?.items ?? []
  return items.map((item) => ({
    label: item.available ? item.label : `${item.label} — недоступен`,
    value: item.preset_id,
    disabled: !item.available,
    item,
  }))
})

const selectedResearchPreset = computed(
  () =>
    researchPresetOptions.value.find((option) => option.value === config.value.researchPreset) ??
    null,
)

const researchPresetNote = computed(() => {
  if (researchPresetsQuery.isError.value) {
    return 'Каталог исследовательских пресетов недоступен: показаны только собственные настройки.'
  }
  const option = selectedResearchPreset.value
  if (!option) return ''
  if (option.disabled) return option.item.unavailable_reason
  return option.item.principle
})

/** The preset's own limits, so the form shows what the profile actually allows. */
const researchPresetFacts = computed(() => {
  const item = selectedResearchPreset.value?.item
  if (!item) return []
  return [
    { label: 'Бар / удержание', value: `${item.bar_min} мин / ${item.bar_min * item.horizon_bars} мин` },
    { label: 'Пересмотр', value: `${item.rebalance_bars} бар(ов)` },
    { label: 'Позиций / доля / всего', value: `${item.max_positions} / ${Math.round(item.position_cap * 100)} % / ${Math.round(item.gross_cap * 100)} %` },
    { label: 'Гипотеза риска до стопа', value: `${(item.risk_per_trade * 100).toFixed(2)} %` },
    { label: 'Исследовательские пороги убытка', value: `${(item.daily_loss_trigger * 100).toFixed(1)} % / ${(item.drawdown_trigger * 100).toFixed(1)} %` },
    { label: 'Буфер сверх затрат', value: `${item.edge_buffer_bps} б.п.` },
    { label: 'Модели', value: item.models.join(', ') },
  ]
})

/* ---------------------------------------------------------------- fallbacks */

const FALLBACK_PRESETS = [
  {label:'Адаптивный',value:'adaptive'}, {label:'Спекулятивные акции',value:'speculative'}, {label:'Скальпинг',value:'scalping'}, {label:'Внутридневная торговля',value:'intraday'}, {label:'Пробои',value:'breakout'},
  { label: 'Базовый', value: 'basic' },
  { label: 'Технический', value: 'technical' },
  { label: 'Портфельный', value: 'portfolio' },
  { label: 'Моментум', value: 'momentum' },
  { label: 'Возврат к среднему', value: 'mean_reversion' },
  { label: 'Волатильность', value: 'volatility' },
  { label: 'Объём', value: 'volume' },
]

const FALLBACK_RISK_PROFILES: RiskOption[] = [
  { label: 'Консервативный', value: 'conservative', limits: {} },
  { label: 'Сбалансированный', value: 'default', limits: {} },
  { label: 'Агрессивный', value: 'aggressive', limits: {} },
]

interface RiskOption {
  label: string
  value: string
  limits: Record<string, unknown>
}

/* ----------------------------------------------------------------- dataset */

const manifestId = computed(() => context.manifestId)
const manifest = computed(
  () => (datasetsQuery.data.value ?? []).find((item) => item.manifest_id === manifestId.value) ?? null,
)
const datasetAvailable = computed(() => Boolean(manifestId.value))
const datasetLabel = computed(() => manifest.value?.name || manifestId.value || 'не выбран')
const datasetInstruments = computed(() =>
  Array.isArray(manifest.value?.instruments) ? manifest.value.instruments.length : null,
)
const intervalMin = computed(() => {
  const value = manifest.value?.interval_min ?? context.intervalMin
  return Number.isFinite(value) && value > 0 ? value : 5
})
const pendingUniverseCount = computed(() => context.pendingUniverse.length)

/* --------------------------------------------------------------- algorithms */

const algorithmOptions = computed(() =>
  (algorithmsQuery.data.value ?? []).map((entry: AlgorithmEntry) => ({
    label: entry.label,
    value: entry.algorithm_id,
    disabled: entry.status !== 'available',
    reason: entry.status === 'available' ? '' : entry.reason || `Статус: ${entry.status}`,
    entry,
  })),
)

/** Typed catalog entries keyed by id (task, schema, horizons, limitations). */
const schemaById = computed<Record<string, AlgorithmSchema>>(() => {
  const catalog: AlgorithmCatalog | undefined = algorithmCatalog.data.value ?? undefined
  const map: Record<string, AlgorithmSchema> = {}
  for (const item of catalog?.items ?? []) map[item.algorithm_id] = item
  return map
})

/** Task chosen by the person; models are filtered to the ones that fit it. */
const TASK_LABELS: Record<string, string> = {
  ranking: 'Ранжирование инструментов',
  regression: 'Прогноз доходности',
  portfolio: 'Управление портфелем',
}

const selectedTask = computed(() => schemaById.value[config.value.algorithm]?.task ?? 'ranking')

const taskOptions = computed(() => {
  const fromCatalog = algorithmCatalog.data.value?.tasks ?? []
  const present = new Set(Object.values(schemaById.value).map((item) => item.task))
  const items = fromCatalog.length
    ? fromCatalog.filter((item) => present.has(item.task))
    : Object.keys(TASK_LABELS)
        .filter((task) => present.has(task))
        .map((task) => ({ task, label: TASK_LABELS[task] ?? task }))
  return items.map((item) => ({ label: item.label, value: item.task }))
})

/**
 * Only models that belong to the chosen task are selectable. A model of another
 * task is not "unavailable" — it is simply not offered, which keeps a ranking
 * model from being started on a portfolio objective.
 */
const taskAlgorithmOptions = computed(() =>
  algorithmOptions.value.filter(
    (option) => (schemaById.value[option.value]?.task ?? 'ranking') === selectedTask.value,
  ),
)

/** Models that cannot run in this build, shown separately with a real reason. */
const unavailableAlgorithms = computed(() =>
  algorithmOptions.value.filter(
    (option) =>
      option.disabled || schemaById.value[option.value]?.dependencies_available === false,
  ),
)

const selectedAlgorithm = computed(
  () => algorithmOptions.value.find((option) => option.value === config.value.algorithm) ?? null,
)

const selectedSchema = computed(() => schemaById.value[config.value.algorithm] ?? null)

/** Schema-driven parameters of the selected model (typed, no hand-written JSON). */
const algorithmParams = computed(() => {
  const schema = selectedSchema.value
  if (!schema) return []
  return schema.param_schema.map((param) => ({
    ...param,
    value: (config.value.params as Record<string, unknown>)[param.name] ?? param.default,
  }))
})

function updateParam(name: string, value: unknown): void {
  config.value = {
    ...config.value,
    params: { ...(config.value.params as Record<string, unknown>), [name]: value },
  }
}

const FAMILY_LABELS: Record<string, string> = {
  linear: 'линейная',
  tree: 'деревья',
  boosting: 'бустинг',
  rl: 'обучение с подкреплением',
  ml: 'машинное обучение',
  ensemble: 'ансамбль',
  neural: 'нейросеть',
  statistical: 'статистическая',
}

const algorithmFamilyLabel = computed(() => {
  const family = selectedAlgorithm.value?.entry.family ?? ''
  return FAMILY_LABELS[family] ?? 'модель'
})

const selectedPresetLabel = computed(
  () =>
    presetOptions.value.find((option) => option.value === config.value.preset)?.label ??
    'свой набор',
)

const algorithmUnavailableReason = computed(() => {
  if (algorithmsQuery.isError.value) {
    return algorithmsQuery.error.value?.message ?? 'Каталог алгоритмов недоступен'
  }
  if (algorithmsQuery.isPending.value) return ''
  if (!selectedAlgorithm.value) {
    return config.value.algorithm
      ? `Алгоритм «${config.value.algorithm}» отсутствует в каталоге`
      : 'Алгоритм не выбран'
  }
  return selectedAlgorithm.value.disabled ? selectedAlgorithm.value.reason : ''
})

const trainingDisabled = computed(() => {
  const caps = capabilities.data.value
  return Boolean(caps && caps.features && caps.features.training === false)
})

/* --------------------------------------------------------- presets & risk */

const featureForResearch: Record<string, string> = {
  control: 'basic', breakout_5: 'breakout', momentum_15: 'speculative',
  vwap_5: 'mean_reversion', vwap_15: 'mean_reversion', rotation_30: 'intraday', autonomous: 'adaptive', scalp_policy:'scalping', intraday_policy:'intraday', focus_policy:'speculative',
}
function chooseResearchPreset(value: string) {
  const item = researchPresetOptions.value.find(o=>o.value===value)?.item
  const algorithm = item?.family==='portfolio' && !item.models.includes(config.value.algorithm) ? 'PPO' : config.value.algorithm
  config.value = { ...config.value, researchPreset:value,
    preset: featureForResearch[value] ?? config.value.preset,
    algorithm,
    params: algorithm===config.value.algorithm ? config.value.params : {},
    topK: item?.max_positions ?? config.value.topK,
    horizonBars: item ? Math.max(1, Math.floor(item.bar_min * item.horizon_bars / intervalMin.value)) : config.value.horizonBars,
  }
}
const presetOptions = computed(() => {
  const items = presetsQuery.data.value ?? []
  if (items.length > 0) {
    return items.map((preset) => ({ label: preset.label || preset.preset_id, value: preset.preset_id }))
  }
  return FALLBACK_PRESETS
})

const presetsFallbackNote = computed(() => {
  if (presetsQuery.isPending.value) return ''
  if (presetsQuery.isError.value) {
    return `Каталог пресетов недоступен (${presetsQuery.error.value?.message ?? 'ошибка'}), показаны встроенные пресеты.`
  }
  return ''
})

const riskProfileOptions = computed<RiskOption[]>(() => {
  const items = riskProfilesQuery.data.value ?? []
  if (items.length > 0) {
    return items.map((profile) => ({
      label: profile.name || profile.profile_id,
      value: profile.profile_id,
      limits: (profile.limits ?? {}) as Record<string, unknown>,
    }))
  }
  return FALLBACK_RISK_PROFILES
})

const selectedRiskProfile = computed(
  () => riskProfileOptions.value.find((option) => option.value === config.value.riskProfile) ?? null,
)

const LIMIT_LABELS: Record<string, string> = {
  max_position_weight: 'Лимит на одну позицию',
  max_gross_exposure: 'Валовая экспозиция',
  max_positions: 'Максимум позиций',
  max_daily_loss: 'Дневной лимит убытка',
  stop_loss_pct: 'Стоп-лосс на позицию',
  max_order_value: 'Максимум на заявку',
  allow_short: 'Короткие позиции',
}

function formatLimit(key: string, value: unknown): string {
  if (key === 'allow_short') return value ? 'да' : 'нет'
  const numeric = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : NaN
  if (!Number.isFinite(numeric)) return '—'
  if (
    key === 'max_position_weight' ||
    key === 'max_gross_exposure' ||
    key === 'stop_loss_pct' ||
    key === 'max_daily_loss'
  ) {
    return formatPercent(numeric, { decimals: 1 })
  }
  if (key.endsWith('_value')) return formatMoney(numeric, 'RUB', 0)
  return formatInteger(numeric)
}

const riskLimitRows = computed(() => {
  const limits = selectedRiskProfile.value?.limits ?? {}
  return Object.entries(LIMIT_LABELS)
    .filter(([key]) => key in limits)
    .map(([key, label]) => ({ key, label, value: formatLimit(key, limits[key]) }))
})

/** Percentage limits as bars — the quickest read of how tight the profile is. */
const riskLimitBars = computed(() =>
  Object.entries(LIMIT_LABELS)
    .filter(([key]) => key !== 'allow_short' && key !== 'max_positions' && !key.endsWith('_value'))
    .map(([key, label]) => {
      const raw = selectedRiskProfile.value?.limits?.[key]
      const numeric = typeof raw === 'number' ? raw : typeof raw === 'string' ? Number(raw) : NaN
      return {
        label,
        value: Number.isFinite(numeric) ? Number((numeric * 100).toFixed(2)) : 0,
        suffix: ' %',
        tone: 'primary' as const,
      }
    })
    .filter((row) => row.value > 0),
)

/* ------------------------------------------------------ keep selection valid */

/**
 * Selecting a task keeps the current model when it fits, otherwise picks the
 * first available model of that task. A ranking model cannot silently stay
 * selected after "Управление портфелем" is chosen.
 */
watch(
  selectedTask,
  (task) => {
    const schema = schemaById.value[config.value.algorithm]
    if (schema && schema.task === task) return
    const candidate = taskAlgorithmOptions.value.find(
      (option) => !option.disabled && schemaById.value[option.value]?.task === task,
    )
    if (candidate) config.value = { ...config.value, algorithm: candidate.value, params: {} }
  },
  { immediate: true },
)

function selectTask(task: string): void {
  const candidate = algorithmOptions.value.find(
    (option) =>
      !option.disabled && (schemaById.value[option.value]?.task ?? 'ranking') === task,
  )
  if (!candidate) return
  config.value = { ...config.value, algorithm: candidate.value, params: {} }
}

watch(
  algorithmOptions,
  (options) => {
    if (options.length === 0 || algorithmsQuery.isPending.value) return
    if (options.some((option) => option.value === config.value.algorithm)) return
    const firstAvailable = options.find((option) => !option.disabled)
    if (firstAvailable) config.value = { ...config.value, algorithm: firstAvailable.value }
  },
  { immediate: true },
)

watch(
  presetOptions,
  (options) => {
    if (options.length === 0) return
    if (options.some((option) => option.value === config.value.preset)) return
    config.value = { ...config.value, preset: options[0]?.value ?? 'technical' }
  },
  { immediate: true },
)

watch(
  riskProfileOptions,
  (options) => {
    if (options.length === 0) return
    if (options.some((option) => option.value === config.value.riskProfile)) return
    config.value = { ...config.value, riskProfile: options[0]?.value ?? 'default' }
  },
  { immediate: true },
)

/* ------------------------------------------------------------- validation */

const errors = computed<Record<string, string>>(() => {
  const found: Record<string, string> = {}
  const value = config.value

  if (!datasetAvailable.value) {
    found.dataset = 'Набор данных не выбран — выберите его на экране «Данные»'
  }
  if (!value.algorithm) found.algorithm = 'Выберите алгоритм обучения'
  else if (algorithmUnavailableReason.value) found.algorithm = algorithmUnavailableReason.value

  if (!value.preset) found.preset = 'Выберите пресет признаков'
  else if (!presetOptions.value.some((option) => option.value === value.preset)) {
    found.preset = 'Пресет отсутствует в каталоге'
  }

  if (!Number.isFinite(value.nFolds) || value.nFolds < 2) found.nFolds = 'Нужно минимум 2 фолда walk-forward'
  else if (value.nFolds > 20) found.nFolds = 'Не больше 20 фолдов'

  if (!Number.isFinite(value.horizonBars) || value.horizonBars < 1) {
    found.horizonBars = 'Горизонт — минимум 1 бар'
  } else if (value.horizonBars > 240) found.horizonBars = 'Горизонт — не больше 240 баров'

  if (!Number.isFinite(value.embargoBars) || value.embargoBars < 0) {
    found.embargoBars = 'Embargo не может быть отрицательным'
  } else if (value.embargoBars > 240) found.embargoBars = 'Embargo — не больше 240 баров'

  if (!Number.isFinite(value.testFraction) || value.testFraction < 0.05 || value.testFraction > 0.5) {
    found.testFraction = 'Доля теста — от 5 % до 50 %'
  }

  if (!Number.isFinite(value.capital) || value.capital <= 0) {
    found.capital = 'Капитал должен быть больше нуля'
  }
  if (!Number.isFinite(value.buyPercent) || value.buyPercent < 0) {
    found.buyPercent = 'Ставка покупки не может быть отрицательной'
  } else if (value.buyPercent > 10) {
    found.buyPercent = 'Ставка покупки — не больше 10 %'
  }
  if (!Number.isFinite(value.sellPercent) || value.sellPercent < 0) {
    found.sellPercent = 'Ставка продажи не может быть отрицательной'
  } else if (value.sellPercent > 10) {
    found.sellPercent = 'Ставка продажи — не больше 10 %'
  }
  if (!Number.isFinite(value.slippageBps) || value.slippageBps < 0) {
    found.slippageBps = 'Проскальзывание не может быть отрицательным'
  }
  if (!Number.isFinite(value.topK) || value.topK < 1) found.topK = 'Минимум одна позиция'
  else if (value.topK > 50) found.topK = 'Не больше 50 позиций'
  if (!Number.isFinite(value.maxTrials) || value.maxTrials < 1) found.maxTrials = 'Минимум одно испытание'
  else if (value.maxTrials > 20) found.maxTrials = 'Не больше 20 испытаний'

  return found
})

const isValid = computed(() => Object.keys(errors.value).length === 0)

/* ---------------------------------------------------------- cost previews */

/** Notional of one position if capital is split equally across top_k names. */
const positionNotional = computed(() => config.value.capital / Math.max(1, config.value.topK))

/**
 * Round-trip cost of one position in RUB with **independent** sides: a buy at
 * `buyPercent` and a sell at `sellPercent`, each plus its own slippage. A 0 %
 * buy is a real zero here, not a default that silently becomes 5 bps.
 */
const roundTripCost = computed(() => {
  const position = positionNotional.value
  if (!Number.isFinite(position) || position <= 0) return 0
  const slip = config.value.slippageBps / 10_000
  const buy = (config.value.buyPercent / 100 + slip) * position
  const sell = (config.value.sellPercent / 100 + slip) * position
  return buy + sell
})

const roundTripShare = computed(() => {
  if (!Number.isFinite(positionNotional.value) || positionNotional.value <= 0) return null
  const slipBps = config.value.slippageBps * 2
  return (config.value.buyPercent * 100 + config.value.sellPercent * 100 + slipBps) / 100
})

/** Human-readable per-side rate, e.g. «0 % покупка · 0,03 % продажа». */
const feeRateLabel = computed(() => {
  const buy = Number.isFinite(config.value.buyPercent) ? config.value.buyPercent : 0
  const sell = Number.isFinite(config.value.sellPercent) ? config.value.sellPercent : 0
  return `${formatPercent(buy / 100, { decimals: 3 })} покупка · ${formatPercent(sell / 100, { decimals: 3 })} продажа`
})

/* ------------------------------------------------------ derived windows */

/** Purge = horizon × interval; the trainer derives it exactly this way. */
const purgeMinutes = computed(() => config.value.horizonBars * intervalMin.value)
const embargoMinutes = computed(() => config.value.embargoBars * intervalMin.value)

/* -------------------------------------------------------------- mutations */

function resetToDefaults(): void {
  config.value = defaults()
}

/* Any structural edit invalidates a previous preflight. */
watch(
  config,
  () => {
    emit('changed')
  },
  { deep: true },
)

defineExpose({ isValid, errors })
</script>

<template>
  <div class="configurator">
    <Accordion :multiple="true" :value="['model']">
      <!-- --------------------------------------------------------- dataset -->
      <AccordionPanel value="dataset">
        <AccordionHeader>
          <span class="block-head">
            <Database :size="15" aria-hidden="true" />
            <span>Набор данных</span>
            <Tag
              :value="datasetAvailable ? 'выбран' : 'не выбран'"
              :severity="datasetAvailable ? 'secondary' : 'warn'"
            />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div v-if="!datasetAvailable" class="field__note field__note--warn">
            <CircleAlert :size="14" aria-hidden="true" />
            <p>
              Набор данных не выбран. Откройте экран «Данные», скачайте историю MOEX и
              выберите набор — после этого станет доступна проверка конфигурации.
            </p>
          </div>

          <template v-else>
            <dl class="dataset-facts">
              <div class="dataset-facts__row">
                <dt>Название</dt>
                <dd>{{ datasetLabel }}</dd>
              </div>
              <div class="dataset-facts__row">
                <dt>Интервал</dt>
                <dd class="u-tabular">{{ intervalMin }} мин</dd>
              </div>
              <div class="dataset-facts__row">
                <dt>Свечей в наборе</dt>
                <dd class="u-tabular">
                  {{ manifest?.bar_count !== undefined ? formatInteger(manifest.bar_count) : '—' }}
                </dd>
              </div>
              <div class="dataset-facts__row">
                <dt>Инструментов</dt>
                <dd class="u-tabular">
                  {{ datasetInstruments === null ? '—' : formatInteger(datasetInstruments) }}
                </dd>
              </div>
            </dl>
            <p class="field__hint u-muted">
              Обучение идёт по всему выбранному набору.
              <template v-if="pendingUniverseCount > 0">
                В скринере отмечено инструментов: {{ pendingUniverseCount }}.
              </template>
            </p>
          </template>
          <p v-if="errors.dataset" class="field__error">{{ errors.dataset }}</p>
        </AccordionContent>
      </AccordionPanel>

      <!-- ----------------------------------------------------------- model -->
      <AccordionPanel value="model">
        <AccordionHeader>
          <span class="block-head">
            <Brain :size="15" aria-hidden="true" />
            <span>Модель</span>
            <Tag
              v-if="selectedAlgorithm"
              :value="algorithmFamilyLabel"
              severity="secondary"
            />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="field">
            <label class="field__label" for="train-research-preset">
              Исследовательский пресет
            </label>
            <Select
              id="train-research-preset"
              :model-value="config.researchPreset"
              :options="researchPresetOptions"
              option-label="label"
              option-value="value"
              option-disabled="disabled"
              :loading="researchPresetsQuery.isPending.value"
              class="field__control"
              @update:model-value="(value) => chooseResearchPreset(String(value ?? 'control'))"
            />
            <p v-if="researchPresetNote" class="field__hint u-muted">{{ researchPresetNote }}</p>
            <details v-if="researchPresetFacts.length > 0" class="advanced-params">
              <summary>Параметры пресета</summary>
              <dl class="costs advanced-params__grid">
                <div v-for="row in researchPresetFacts" :key="row.label" class="costs__row">
                  <dt>{{ row.label }}</dt><dd>{{ row.value }}</dd>
                </div>
              </dl>
              <p class="u-muted">Только историческое исследование. Без плеча и коротких позиций.</p>
            </details>
          </div>

          <div class="field">
            <label class="field__label" for="train-task">Задача</label>
            <Select
              id="train-task"
              :model-value="selectedTask"
              :options="taskOptions"
              option-label="label"
              option-value="value"
              :loading="algorithmCatalog.isPending.value"
              class="field__control"
              @update:model-value="(value) => value && selectTask(String(value))"
            />
            <p class="field__hint u-muted">
              Задача определяет, какие модели доступны: ранжирование, прогноз доходности
              или управление портфелем.
            </p>
          </div>

          <div class="field">
            <label class="field__label" for="train-algorithm">Алгоритм</label>
            <Select
              id="train-algorithm"
              :model-value="config.algorithm"
              :options="taskAlgorithmOptions"
              option-label="label"
              option-value="value"
              option-disabled="disabled"
              :loading="algorithmsQuery.isPending.value"
              :aria-describedby="algorithmUnavailableReason ? 'train-algorithm-reason' : undefined"
              class="field__control"
              @update:model-value="(value) => (config = { ...config, algorithm: value ?? config.algorithm, params: {} })"
            >
              <template #option="slotProps">
                <div class="algo-option">
                  <span>{{ slotProps.option.label }}</span>
                  <span v-if="slotProps.option.reason" class="algo-option__reason">
                    {{ slotProps.option.reason }}
                  </span>
                </div>
              </template>
            </Select>
            <p v-if="algorithmUnavailableReason" id="train-algorithm-reason" class="field__error">
              {{ algorithmUnavailableReason }}
            </p>
            <p v-else-if="selectedAlgorithm" class="field__hint u-muted">
              {{ selectedAlgorithm.entry.label }} — {{ algorithmFamilyLabel }}.
            </p>
            <p v-if="algorithmsQuery.isError.value" class="field__hint u-muted">
              Каталог алгоритмов недоступен — список может быть неполным.
            </p>
          </div>

          <!-- Parameters come from the server schema: no hand-written JSON. -->
          <div v-if="algorithmParams.length > 0" class="grid-2">
            <div v-for="param in algorithmParams.filter(p=>['total_timesteps','seeds','architecture'].includes(p.name))" :key="param.name" class="field">
              <label class="field__label" :for="`train-param-${param.name}`">
                {{ param.label }}
              </label>
              <InputNumber
                v-if="param.kind === 'int' || param.kind === 'float'"
                :id="`train-param-${param.name}`"
                :model-value="Number(param.value)"
                :min="param.minimum ?? undefined"
                :max="param.maximum ?? undefined"
                :step="param.step ?? (param.kind === 'int' ? 1 : 0.001)"
                :max-fraction-digits="param.kind === 'int' ? 0 : 6"
                show-buttons
                class="field__control"
                @update:model-value="(value) => updateParam(param.name, Number(value ?? param.default))"
              />
              <ToggleSwitch
                v-else-if="param.kind === 'bool'"
                :id="`train-param-${param.name}`"
                :model-value="Boolean(param.value)"
                @update:model-value="(value) => updateParam(param.name, Boolean(value))"
              />
              <Select
                v-else-if="param.kind === 'enum'"
                :id="`train-param-${param.name}`"
                :model-value="param.value"
                :options="param.name === 'architecture' ? (param.options ?? []).map(v=>({label:v==='temporal'?'Временная память и эксперты':v==='categorical'?'Выбор акции, денег или удержания':'Внимание между акциями',value:v})) : param.options ?? []"
                :option-label="param.name === 'architecture' ? 'label' : undefined"
                :option-value="param.name === 'architecture' ? 'value' : undefined"
                class="field__control"
                @update:model-value="(value) => updateParam(param.name, value)"
              />
              <p v-if="param.help" class="field__hint u-muted">{{ param.help }}</p>
            </div>
          </div>

          <p v-if="['PPO','SAC','TD3'].includes(config.algorithm)" class="field__hint u-muted">
            Бюджет до {{ formatInteger(Number(config.params.total_timesteps ?? 32768) * config.nFolds * Number(config.params.seeds ?? 1)) }} решений на фолдах и запусках. Время зависит от объёма истории и скорости устройства.
          </p>
          <details v-if="algorithmParams.some(p=>!['total_timesteps','seeds','architecture'].includes(p.name))" class="advanced-params">
            <summary>Гиперпараметры модели</summary>
          <div class="grid-2 advanced-params__grid">
            <div v-for="param in algorithmParams.filter(p=>!['total_timesteps','seeds','architecture'].includes(p.name))" :key="param.name" class="field">
              <label class="field__label" :for="`train-param-${param.name}`">
                {{ param.label }}
              </label>
              <InputNumber
                v-if="param.kind === 'int' || param.kind === 'float'"
                :id="`train-param-${param.name}`"
                :model-value="Number(param.value)"
                :min="param.minimum ?? undefined"
                :max="param.maximum ?? undefined"
                :step="param.step ?? (param.kind === 'int' ? 1 : 0.001)"
                :max-fraction-digits="param.kind === 'int' ? 0 : 6"
                show-buttons
                class="field__control"
                @update:model-value="(value) => updateParam(param.name, Number(value ?? param.default))"
              />
              <ToggleSwitch
                v-else-if="param.kind === 'bool'"
                :id="`train-param-${param.name}`"
                :model-value="Boolean(param.value)"
                @update:model-value="(value) => updateParam(param.name, Boolean(value))"
              />
              <Select
                v-else-if="param.kind === 'enum'"
                :id="`train-param-${param.name}`"
                :model-value="param.value"
                :options="param.name === 'architecture' ? (param.options ?? []).map(v=>({label:v==='temporal'?'Временная память и эксперты':v==='categorical'?'Выбор акции, денег или удержания':'Внимание между акциями',value:v})) : param.options ?? []"
                :option-label="param.name === 'architecture' ? 'label' : undefined"
                :option-value="param.name === 'architecture' ? 'value' : undefined"
                class="field__control"
                @update:model-value="(value) => updateParam(param.name, value)"
              />
              <p v-if="param.help" class="field__hint u-muted">{{ param.help }}</p>
            </div>
          </div>

          </details>
          <div v-if="selectedSchema?.limitations?.length" class="field__note">
            <CircleAlert :size="14" aria-hidden="true" />
            <div>
              <p v-for="item in selectedSchema.limitations" :key="item">{{ item }}</p>
            </div>
          </div>

          <div v-if="unavailableAlgorithms.length > 0" class="field">
            <p class="field__label">Недоступные в этой сборке</p>
            <ul class="algo-unavailable">
              <li v-for="item in unavailableAlgorithms" :key="item.value">
                <span>{{ item.label }}</span>
                <span class="u-muted">{{ item.reason }}</span>
              </li>
            </ul>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field__label" for="train-topk">Позиций в портфеле</label>
              <InputNumber
                id="train-topk"
                :model-value="config.topK"
                :min="1"
                :max="50"
                :step="1"
                :max-fraction-digits="0"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, topK: value ?? 1 })"
              />
              <p class="field__hint u-muted">Сколько бумаг одновременно держит стратегия.</p>
              <p v-if="errors.topK" class="field__error">{{ errors.topK }}</p>
            </div>

            <div v-if="!['PPO','SAC','TD3'].includes(config.algorithm)" class="field">
              <label class="field__label" for="train-trials">Число испытаний</label>
              <InputNumber
                id="train-trials"
                :model-value="config.maxTrials"
                :min="1"
                :max="20"
                :step="1"
                :max-fraction-digits="0"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, maxTrials: value ?? 1 })"
              />
              <p class="field__hint u-muted">Сколько вариантов настроек перебрать.</p>
              <p v-if="errors.maxTrials" class="field__error">{{ errors.maxTrials }}</p>
            </div>
          </div>

          <div v-if="trainingDisabled" class="field__note field__note--warn">
            <CircleAlert :size="14" aria-hidden="true" />
            <p>
              Сервер сообщает, что обучение недоступно в этой сборке. Запуск будет
              заблокирован.
            </p>
          </div>
        </AccordionContent>
      </AccordionPanel>

      <!-- -------------------------------------------------------- features -->
      <AccordionPanel value="features">
        <AccordionHeader>
          <span class="block-head">
            <SlidersVertical :size="15" aria-hidden="true" />
            <span>Признаки</span>
            <Tag :value="selectedPresetLabel" severity="secondary" />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="field">
            <label class="field__label" for="train-preset">Набор признаков</label>
            <Select
              id="train-preset"
              :model-value="config.preset"
              :options="presetOptions"
              option-label="label"
              option-value="value"
              :loading="presetsQuery.isPending.value"
              class="field__control"
              @update:model-value="(value) => (config = { ...config, preset: value ?? config.preset })"
            />
            <p class="field__hint u-muted">
              Готовый набор признаков. Свои признаки можно собрать на вкладке «Признаки» —
              выбранный на вкладке набор применяется при запуске.
            </p>
            <p v-if="presetsFallbackNote" class="field__hint u-muted">{{ presetsFallbackNote }}</p>
            <p v-if="errors.preset" class="field__error">{{ errors.preset }}</p>
          </div>
        </AccordionContent>
      </AccordionPanel>

      <!-- ----------------------------------------------------------- money -->
      <AccordionPanel value="money">
        <AccordionHeader>
          <span class="block-head">
            <Coins :size="15" aria-hidden="true" />
            <span>Капитал, издержки и риск</span>
            <Tag :value="formatMoney(config.capital, 'RUB', 0)" severity="secondary" />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="field">
            <label class="field__label" for="train-risk-profile">Риск-профиль</label>
            <Select
              id="train-risk-profile"
              :model-value="config.riskProfile"
              :options="riskProfileOptions"
              option-label="label"
              option-value="value"
              :loading="riskProfilesQuery.isPending.value"
              class="field__control"
              @update:model-value="(value) => (config = { ...config, riskProfile: value ?? config.riskProfile })"
            />
            <p class="field__hint u-muted">
              Ограничения, с которыми стратегия торгует на каждом шаге.
            </p>
            <BarChart
              v-if="riskLimitBars.length > 0"
              :items="riskLimitBars"
              description="Лимиты выбранного профиля риска, проценты"
              :height="150"
              :label-width="150"
              :max="100"
            />
            <dl v-if="riskLimitRows.length > 0" class="costs">
              <div v-for="row in riskLimitRows" :key="row.key" class="costs__row">
                <dt>{{ row.label }}</dt>
                <dd>{{ row.value }}</dd>
              </div>
            </dl>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field__label" for="train-capital">Стартовый капитал, ₽</label>
              <InputNumber
                id="train-capital"
                :model-value="config.capital"
                :min="1000"
                :step="50000"
                :max-fraction-digits="2"
                mode="decimal"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, capital: value ?? 1000000 })"
              />
              <p v-if="errors.capital" class="field__error">{{ errors.capital }}</p>
            </div>

            <div class="field">
              <label class="field__label" for="train-buy">Покупка, % от оборота</label>
              <InputNumber
                id="train-buy"
                :model-value="config.buyPercent"
                :min="0"
                :max="10"
                :step="0.01"
                :max-fraction-digits="4"
                :min-fraction-digits="0"
                mode="decimal"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, buyPercent: value ?? 0 })"
              />
              <p class="field__hint u-muted">Допущение сценария, не подтверждённый тариф.</p>
              <p v-if="errors.buyPercent" class="field__error">{{ errors.buyPercent }}</p>
            </div>

            <div class="field">
              <label class="field__label" for="train-sell">Продажа, % от оборота</label>
              <InputNumber
                id="train-sell"
                :model-value="config.sellPercent"
                :min="0"
                :max="10"
                :step="0.01"
                :max-fraction-digits="4"
                :min-fraction-digits="0"
                mode="decimal"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, sellPercent: value ?? 0 })"
              />
              <p class="field__hint u-muted">0,03 % — заданный параметр задачи, не тариф БКС.</p>
              <p v-if="errors.sellPercent" class="field__error">{{ errors.sellPercent }}</p>
            </div>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field__label" for="train-slippage">Проскальзывание, б.п. за сторону</label>
              <InputNumber
                id="train-slippage"
                :model-value="config.slippageBps"
                :min="0"
                :max="100"
                :step="0.5"
                :max-fraction-digits="2"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, slippageBps: value ?? 0 })"
              />
              <p v-if="errors.slippageBps" class="field__error">{{ errors.slippageBps }}</p>
            </div>
          </div>

          <dl class="costs">
            <div class="costs__row">
              <dt>Средний размер позиции</dt>
              <dd>{{ formatMoney(positionNotional, 'RUB', 0) }}</dd>
            </div>
            <div class="costs__row">
              <dt>Ставки сторон</dt>
              <dd>{{ feeRateLabel }}</dd>
            </div>
            <div class="costs__row">
              <dt>Издержки на вход и выход</dt>
              <dd>
                <strong>{{ formatMoney(roundTripCost, 'RUB', 2) }}</strong>
                <template v-if="roundTripShare !== null">
                  · {{ formatPercent(roundTripShare / 100, { decimals: 3 }) }}
                </template>
              </dd>
            </div>
          </dl>
          <p class="field__hint u-muted">
            Сценарий: ставки покупки и продажи задаются отдельно, проскальзывание
            списывается по стороне исполнения. Это не подтверждённый тариф БКС.
          </p>
        </AccordionContent>
      </AccordionPanel>

      <!-- ------------------------------------------------------ validation -->
      <AccordionPanel value="validation">
        <AccordionHeader>
          <span class="block-head">
            <Target :size="15" aria-hidden="true" />
            <span>Проверка</span>
            <Tag :value="`${config.nFolds} проверок`" severity="secondary" />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="grid-3">
            <div class="field">
              <label class="field__label" for="train-folds">Проверок</label>
              <InputNumber
                id="train-folds"
                :model-value="config.nFolds"
                :min="2"
                :max="20"
                :step="1"
                :max-fraction-digits="0"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, nFolds: value ?? 2 })"
              />
              <p v-if="errors.nFolds" class="field__error">{{ errors.nFolds }}</p>
            </div>

            <div class="field">
              <label class="field__label" for="train-horizon">Горизонт, свечей</label>
              <InputNumber
                id="train-horizon"
                :model-value="config.horizonBars"
                :min="1"
                :max="240"
                :step="1"
                :max-fraction-digits="0"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, horizonBars: value ?? 1 })"
              />
              <p v-if="errors.horizonBars" class="field__error">{{ errors.horizonBars }}</p>
            </div>

            <div class="field">
              <label class="field__label" for="train-embargo">Отступ у границ, свечей</label>
              <InputNumber
                id="train-embargo"
                :model-value="config.embargoBars"
                :min="0"
                :max="240"
                :step="1"
                :max-fraction-digits="0"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, embargoBars: value ?? 0 })"
              />
              <p v-if="errors.embargoBars" class="field__error">{{ errors.embargoBars }}</p>
            </div>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field__label" for="train-test-fraction">Доля контрольного периода</label>
              <InputNumber
                id="train-test-fraction"
                :model-value="config.testFraction"
                :min="0.05"
                :max="0.5"
                :step="0.05"
                :max-fraction-digits="2"
                mode="decimal"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, testFraction: value ?? 0.2 })"
              />
              <p class="field__hint u-muted">
                Последний отрезок истории проверяется один раз в конце.
              </p>
              <p v-if="errors.testFraction" class="field__error">{{ errors.testFraction }}</p>
            </div>
          </div>

          <dl class="costs">
            <div class="costs__row">
              <dt>Отступ из-за горизонта ({{ intervalMin }} мин)</dt>
              <dd>{{ purgeMinutes }} мин</dd>
            </div>
            <div class="costs__row">
              <dt>Дополнительный отступ</dt>
              <dd>{{ embargoMinutes }} мин</dd>
            </div>
          </dl>
          <p class="field__hint u-muted">
            Свечи у границ проверки пропускаются, чтобы модель не видела будущее.
          </p>
        </AccordionContent>
      </AccordionPanel>
    </Accordion>

    <div class="configurator__footer">
      <Button label="Сбросить" severity="secondary" text size="small" @click="resetToDefaults">
        <template #icon><RotateCcw :size="13" aria-hidden="true" /></template>
      </Button>
      <span v-if="!isValid" class="configurator__invalid u-muted">
        Заполните обязательные поля: блоки с ошибками выделены.
      </span>
    </div>
  </div>
</template>

<style scoped>
.configurator {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.block-head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-14);
  font-weight: 600;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  margin-bottom: var(--space-3);
}

.field__label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
}

.field__control {
  width: 100%;
}

.field__hint {
  font-size: 10px;
  line-height: 1.45;
  margin-top: 1px;
}

.field__error {
  font-size: 11px;
  color: var(--negative);
  line-height: 1.4;
}

.field__note {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  background: var(--research-soft);
  color: var(--research);
  font-size: 11px;
  line-height: 1.45;
  margin-bottom: var(--space-3);
}

.field__note--warn {
  background: var(--warning-soft);
  color: var(--warning);
}

.dataset-facts {
  margin: 0 0 var(--space-2);
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2);
  background: var(--canvas);
  border-radius: var(--radius-sm);
}

.dataset-facts__row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
}

.dataset-facts__row dt {
  color: var(--muted);
  flex-shrink: 0;
}

.dataset-facts__row dd {
  margin: 0;
  font-variant-numeric: tabular-nums;
}

.dataset-facts__id {
  max-width: 32ch;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 10px;
}

.presets {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-2);
  margin-bottom: var(--space-3);
}

.algo-option {
  display: flex;
  flex-direction: column;
  gap: 1px;
}

.algo-option__reason {
  font-size: 10px;
  color: var(--muted);
  line-height: 1.3;
  white-space: normal;
}

.algo-unavailable {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  font-size: 11px;
}

.algo-unavailable li {
  display: flex;
  justify-content: space-between;
  gap: var(--space-2);
  padding: var(--space-1) var(--space-2);
  border-radius: var(--radius-sm);
  background: var(--surface);
}

.grid-2 {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: var(--space-3);
}

.grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-3);
}

.costs {
  margin: 0 0 var(--space-2);
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-2);
  background: var(--canvas);
  border-radius: var(--radius-sm);
}

.costs__row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
}

.costs__row dt {
  color: var(--muted);
}

.costs__row dd {
  margin: 0;
  font-variant-numeric: tabular-nums;
  text-align: right;
}

.configurator__footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.configurator__invalid {
  font-size: 10px;
}

@media (max-width: 767px) {
  .presets {
    grid-template-columns: minmax(0, 1fr);
  }

  .grid-2,
  .grid-3 {
    grid-template-columns: minmax(0, 1fr);
  }
}
.advanced-params{border:1px solid var(--border);border-radius:8px;padding:10px}.advanced-params summary{cursor:pointer;color:var(--muted)}.advanced-params__grid{margin-top:12px}
</style>
