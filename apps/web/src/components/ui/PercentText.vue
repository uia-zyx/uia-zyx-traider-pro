<script setup lang="ts">
/**
 * Percentage / ratio. `alreadyPercent` handles API fields that are already in
 * percent units (e.g. `coverage_ratio: 98.4`) instead of fractions.
 */
import { computed } from 'vue'
import { formatPercent, formatRatio, signOf } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    value: string | number | null | undefined
    /** Value is already 0..100, not a fraction. */
    alreadyPercent?: boolean
    /** Render `+/−` and semantic colour. */
    signed?: boolean
    /** Treat the value as a ratio field (auto-detects 0..1 vs 0..100). */
    ratio?: boolean
    decimals?: number
    size?: 'sm' | 'md' | 'lg'
    tone?: boolean
  }>(),
  {
    alreadyPercent: false,
    signed: false,
    ratio: false,
    decimals: 2,
    size: 'md',
    tone: true,
  },
)

const text = computed(() => {
  if (props.ratio) return formatRatio(props.value, props.decimals)
  return formatPercent(props.value, {
    alreadyPercent: props.alreadyPercent,
    decimals: props.decimals,
  })
})

const tone = computed(() => {
  if (!props.tone || !props.signed) return 'neutral'
  return signOf(props.value)
})
</script>

<template>
  <span :class="['percent', `percent--${size}`, `percent--${tone}`, 'u-tabular']">{{ text }}</span>
</template>

<style scoped>
.percent {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  font-weight: 600;
}

.percent--sm { font-size: var(--font-12); font-weight: 500; }
.percent--md { font-size: var(--font-14); }
.percent--lg { font-size: var(--font-20); }

.percent--positive { color: var(--positive); }
.percent--negative { color: var(--negative); }
.percent--neutral { color: var(--text); }
</style>
