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
  /** Commission per side, basis points (`commission_bps`). */
  commissionBps: number
  /** Slippage per side, basis points (`slippage_bps`). */
  slippageBps: number
  /** Instruments in the portfolio each step (`top_k`). */
  topK: number
  /** Deterministic trials recorded in the result (`max_trials`). */
  maxTrials: number
}

export function defaults(): TrainingConfig {
  return {
    goal: '',
    algorithm: 'Ridge',
    preset: 'technical',
    nFolds: 4,
    horizonBars: 3,
    embargoBars: 1,
    testFraction: 0.2,
    riskProfile: 'default',
    capital: 1_000_000,
    commissionBps: 5,
    slippageBps: 2,
    topK: 5,
    maxTrials: 1,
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
import InputText from 'primevue/inputtext'
import Tag from 'primevue/tag'
import Button from 'primevue/button'
import {
  Target,
  Database,
  Brain,
  SlidersVertical,
  Coins,
  CircleAlert,
  RotateCcw,
} from 'lucide-vue-next'
import {
  useAlgorithms,
  useCapabilities,
  useDatasets,
  useFeatureGraphPresets,
  useRiskProfiles,
} from '@/api/queries'
import { useContextStore } from '@/stores/context'
import {
  formatInteger,
  formatMoney,
  formatPercent,
} from '@/lib/format'
import type { AlgorithmEntry } from '@/api/types'

/* ------------------------------------------------------------------ model */

const config = defineModel<TrainingConfig>({ required: true })

const emit = defineEmits<{
  /** Fired whenever the configuration changes in a way that invalidates preflight. */
  changed: []
}>()

const context = useContextStore()
const algorithmsQuery = useAlgorithms()
const capabilities = useCapabilities()
const datasetsQuery = useDatasets()
const riskProfilesQuery = useRiskProfiles()
const presetsQuery = useFeatureGraphPresets()

/* ---------------------------------------------------------------- fallbacks */

const FALLBACK_PRESETS = [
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

const selectedAlgorithm = computed(
  () => algorithmOptions.value.find((option) => option.value === config.value.algorithm) ?? null,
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

const showRlNote = computed(() => selectedAlgorithm.value?.entry.family === 'rl')

const trainingDisabled = computed(() => {
  const caps = capabilities.data.value
  return Boolean(caps && caps.features && caps.features.training === false)
})

/* --------------------------------------------------------- presets & risk */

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

/* ------------------------------------------------------ keep selection valid */

watch(
  algorithmOptions,
  (options) => {
    if (options.length === 0) return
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
  if (!Number.isFinite(value.commissionBps) || value.commissionBps < 0) {
    found.commissionBps = 'Комиссия не может быть отрицательной'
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
 * Round-trip cost of one position (entry + exit) in RUB, using the same
 * commission/slippage bps the trainer's cost model applies per side.
 */
const roundTripCost = computed(() => {
  const perSide = (config.value.commissionBps + config.value.slippageBps) / 10_000
  return positionNotional.value * perSide * 2
})

const roundTripShare = computed(() => {
  if (!Number.isFinite(positionNotional.value) || positionNotional.value <= 0) return null
  return ((config.value.commissionBps + config.value.slippageBps) * 2) / 100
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
    <Accordion
      :multiple="true"
      :value="['goal', 'dataset', 'model', 'features', 'money', 'validation']"
    >
      <!-- ------------------------------------------------------------ goal -->
      <AccordionPanel value="goal">
        <AccordionHeader>
          <span class="block-head">
            <Target :size="15" aria-hidden="true" />
            <span>Цель</span>
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="field">
            <label class="field__label" for="train-goal">Что вы хотите проверить?</label>
            <InputText
              id="train-goal"
              v-model="config.goal"
              maxlength="200"
              placeholder="Например: стратегия для ликвидных акций на горизонте 3 бара"
              class="field__control"
            />
            <p class="field__hint u-muted">
              Заметка для себя: она не отправляется на сервер и не влияет на расчёт.
              Результаты определяются только параметрами ниже.
            </p>
          </div>
        </AccordionContent>
      </AccordionPanel>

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
                <dt>Манифест</dt>
                <dd class="u-mono dataset-facts__id" :title="datasetLabel">{{ datasetLabel }}</dd>
              </div>
              <div class="dataset-facts__row">
                <dt>Интервал баров</dt>
                <dd class="u-tabular">{{ intervalMin }} мин</dd>
              </div>
              <div class="dataset-facts__row">
                <dt>Баров в наборе</dt>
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
              Обучение идёт по всему набору данных: отбор инструментов из скринера
              не фильтрует обучение и не отправляется в запрос.
              <template v-if="pendingUniverseCount > 0">
                Сейчас в скринере отобрано {{ pendingUniverseCount }} инструментов — это
                только контекст.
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
              :value="selectedAlgorithm.entry.family"
              severity="secondary"
            />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="field">
            <label class="field__label" for="train-algorithm">Алгоритм</label>
            <Select
              id="train-algorithm"
              :model-value="config.algorithm"
              :options="algorithmOptions"
              option-label="label"
              option-value="value"
              option-disabled="disabled"
              :loading="algorithmsQuery.isPending.value"
              :aria-describedby="algorithmUnavailableReason ? 'train-algorithm-reason' : undefined"
              class="field__control"
              @update:model-value="(value) => (config = { ...config, algorithm: value ?? config.algorithm })"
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
              {{ selectedAlgorithm.entry.reason }}
            </p>
            <p v-if="algorithmsQuery.isError.value" class="field__hint u-muted">
              Каталог алгоритмов недоступен — список может быть неполным.
            </p>
          </div>

          <div v-if="showRlNote" class="field__note">
            <CircleAlert :size="14" aria-hidden="true" />
            <p>
              RL-модели (PPO) обучаются на распределении портфеля, а не на отдельных
              сигналах. Комиссия и лимиты риска применяются на каждом шаге среды.
            </p>
          </div>

          <div class="grid-2">
            <div class="field">
              <label class="field__label" for="train-topk">Позиций в портфеле (top_k)</label>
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
              <p class="field__hint u-muted">
                На каждом шаге в портфель попадают top_k имён с наибольшим сигналом.
              </p>
              <p v-if="errors.topK" class="field__error">{{ errors.topK }}</p>
            </div>

            <div class="field">
              <label class="field__label" for="train-trials">Испытаний (max_trials)</label>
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
              <p class="field__hint u-muted">
                Детерминированная сетка кандидатов; все попытки попадут в результат
                как trials.
              </p>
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
            <Tag :value="config.preset || '—'" severity="secondary" />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="field">
            <label class="field__label" for="train-preset">Пресет признаков</label>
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
              Пресет задаёт список признаков на сервере (`GET /api/v1/catalog/features`).
              Руками признаки можно собрать во вкладке «Признаки»: проверенный граф
              имеет приоритет над пресетом.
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
              Лимиты профиля передаются в обучение как `risk_limits` и применяются
              к весам портфеля на каждом шаге.
            </p>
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
              <label class="field__label" for="train-commission">Комиссия, б.п. за сторону</label>
              <InputNumber
                id="train-commission"
                :model-value="config.commissionBps"
                :min="0"
                :max="100"
                :step="0.5"
                :max-fraction-digits="2"
                show-buttons
                class="field__control"
                @update:model-value="(value) => (config = { ...config, commissionBps: value ?? 0 })"
              />
              <p v-if="errors.commissionBps" class="field__error">{{ errors.commissionBps }}</p>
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
              <dt>Средний размер позиции (капитал / top_k)</dt>
              <dd>{{ formatMoney(positionNotional, 'RUB', 0) }}</dd>
            </div>
            <div class="costs__row">
              <dt>Издержки полного круга по позиции (оценка)</dt>
              <dd>
                <strong>{{ formatMoney(roundTripCost, 'RUB', 2) }}</strong>
                <template v-if="roundTripShare !== null">
                  · {{ formatPercent(roundTripShare / 100, { decimals: 2 }) }}
                </template>
              </dd>
            </div>
          </dl>
          <p class="field__hint u-muted">
            Оценка: комиссия и проскальзывание применяются на входе и выходе. Реальные
            издержки зависят от лотов и доступности цен на каждом баре.
          </p>
        </AccordionContent>
      </AccordionPanel>

      <!-- ------------------------------------------------------ validation -->
      <AccordionPanel value="validation">
        <AccordionHeader>
          <span class="block-head">
            <Target :size="15" aria-hidden="true" />
            <span>Валидация</span>
            <Tag :value="`${config.nFolds} фолдов`" severity="secondary" />
          </span>
        </AccordionHeader>
        <AccordionContent>
          <div class="grid-3">
            <div class="field">
              <label class="field__label" for="train-folds">Фолдов walk-forward</label>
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
              <label class="field__label" for="train-horizon">Горизонт, баров</label>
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
              <label class="field__label" for="train-embargo">Embargo, баров</label>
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
              <label class="field__label" for="train-test-fraction">Доля отложенной выборки</label>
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
                Последний хвост истории оценивается один раз после фиксации правил.
              </p>
              <p v-if="errors.testFraction" class="field__error">{{ errors.testFraction }}</p>
            </div>
          </div>

          <dl class="costs">
            <div class="costs__row">
              <dt>Purge (горизонт × интервал {{ intervalMin }} мин)</dt>
              <dd>{{ purgeMinutes }} мин</dd>
            </div>
            <div class="costs__row">
              <dt>Embargo (embargo_bars × интервал)</dt>
              <dd>{{ embargoMinutes }} мин</dd>
            </div>
          </dl>
          <p class="field__hint u-muted">
            Purge вычисляется сервером из горизонта и интервала баров: бары на границе
            train/validation отбрасываются, чтобы модель не видела будущее.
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
</style>
