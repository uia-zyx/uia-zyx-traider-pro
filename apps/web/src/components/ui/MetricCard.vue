<script setup lang="ts">
/**
 * KPI metric card. Shows a primary value, an optional delta and a footnote.
 * When `value` is nullish the card renders an em dash with an explicit
 * "нет данных" hint — it never invents a zero.
 */
import { computed } from 'vue'
import { CircleAlert, Info } from 'lucide-vue-next'
import { DASH } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    label: string
    value?: string | null
    /** Pre-formatted delta, e.g. `+1,24 %`. */
    delta?: string | null
    deltaTone?: 'positive' | 'negative' | 'neutral'
    /** Explanatory footnote, e.g. «за 30 дней». */
    hint?: string
    /** Loading state — renders a skeleton bar instead of a value. */
    loading?: boolean
    /** Reason the value is missing; shown as a hint next to the dash. */
    unavailableReason?: string
    size?: 'sm' | 'md' | 'lg'
    /** Optional secondary value (e.g. benchmark). */
    secondary?: string | null
    secondaryLabel?: string
  }>(),
  {
    value: null,
    delta: null,
    deltaTone: 'neutral',
    hint: '',
    loading: false,
    unavailableReason: '',
    size: 'md',
    secondary: null,
    secondaryLabel: '',
  },
)

const displayValue = computed(() => props.value ?? DASH)
const isMissing = computed(() => props.value === null || props.value === undefined || props.value === '')
</script>

<template>
  <div :class="['metric', `metric--${size}`]">
    <p class="metric__label">{{ label }}</p>

    <div v-if="loading" class="metric__loading" role="status" aria-busy="true">
      <span class="metric__skeleton" aria-hidden="true" />
      <span class="u-visually-hidden">Загрузка показателя</span>
    </div>

    <template v-else>
      <div class="metric__value-row">
        <span :class="['metric__value', 'u-tabular', { 'metric__value--missing': isMissing }]">
          {{ displayValue }}
        </span>
        <span v-if="delta" :class="['metric__delta', `metric__delta--${deltaTone}`]">{{ delta }}</span>
      </div>

      <p v-if="isMissing && unavailableReason" class="metric__missing">
        <CircleAlert :size="12" aria-hidden="true" />
        <span>{{ unavailableReason }}</span>
      </p>

      <p v-if="secondary" class="metric__secondary u-muted">
        <span v-if="secondaryLabel">{{ secondaryLabel }}:</span>
        <span class="u-tabular">{{ secondary }}</span>
      </p>

      <p v-if="hint" class="metric__hint">
        <Info :size="11" aria-hidden="true" />
        <span>{{ hint }}</span>
      </p>
    </template>
  </div>
</template>

<style scoped>
.metric {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}

.metric__label {
  font-size: var(--font-12);
  font-weight: 600;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.metric__value-row {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  flex-wrap: wrap;
  min-width: 0;
}

.metric__value {
  font-size: var(--font-24);
  font-weight: 600;
  line-height: var(--line-tight);
  letter-spacing: -0.01em;
  color: var(--text);
  overflow-wrap: anywhere;
}

.metric--sm .metric__value { font-size: var(--font-20); }
.metric--lg .metric__value { font-size: var(--font-32); }

.metric__value--missing {
  color: var(--muted);
}

.metric__delta {
  font-size: var(--font-12);
  font-weight: 600;
  font-variant-numeric: tabular-nums;
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  background: var(--hover);
}

.metric__delta--positive { color: var(--positive); background: var(--positive-soft); }
.metric__delta--negative { color: var(--negative); background: var(--negative-soft); }
.metric__delta--neutral { color: var(--muted); }

.metric__secondary {
  font-size: var(--font-12);
  display: flex;
  gap: var(--space-1);
}

.metric__hint,
.metric__missing {
  display: flex;
  align-items: flex-start;
  gap: 4px;
  font-size: 11px;
  color: var(--muted);
  line-height: 1.4;
}

.metric__missing {
  color: var(--warning);
}

.metric__loading {
  min-height: 34px;
  display: flex;
  align-items: center;
}

.metric__skeleton {
  display: block;
  height: 26px;
  width: 70%;
  border-radius: var(--radius-sm);
  background: var(--hover);
  animation: metric-pulse 1.4s ease-in-out infinite;
}

@keyframes metric-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.55; }
}

@media (prefers-reduced-motion: reduce) {
  .metric__skeleton { animation: none; }
}
</style>
