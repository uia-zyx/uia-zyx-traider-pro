<script setup lang="ts">
/**
 * Money. Always rendered through `decimal.js`, always with an explicit sign for
 * deltas, so colour is never the only differentiator.
 */
import { computed } from 'vue'
import { formatMoney, formatMoneyCompact, formatSignedMoney, signOf } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    value: string | number | null | undefined
    currency?: string
    /** Render a `+/−` sign and semantic colour. */
    signed?: boolean
    /** Shorten large sums (`1,24 млн ₽`) for KPI cards. */
    compact?: boolean
    decimals?: number
    /** Size step of the type scale. */
    size?: 'sm' | 'md' | 'lg' | 'xl'
    /** Colour the text even for unsigned values. */
    tone?: boolean
  }>(),
  {
    currency: 'RUB',
    signed: false,
    compact: false,
    decimals: 2,
    size: 'md',
    tone: true,
  },
)

const text = computed(() => {
  if (props.signed) return formatSignedMoney(props.value, props.currency, props.decimals)
  if (props.compact) return formatMoneyCompact(props.value, props.currency)
  return formatMoney(props.value, props.currency, props.decimals)
})

const tone = computed(() => {
  if (!props.tone) return 'neutral'
  if (props.signed) return signOf(props.value)
  const numeric = typeof props.value === 'number' ? props.value : Number(props.value)
  if (!Number.isFinite(numeric)) return 'neutral'
  return numeric < 0 ? 'negative' : 'neutral'
})
</script>

<template>
  <span :class="['money', `money--${size}`, `money--${tone}`, 'u-tabular']">{{ text }}</span>
</template>

<style scoped>
.money {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  font-weight: 600;
}

.money--sm { font-size: var(--font-12); font-weight: 500; }
.money--md { font-size: var(--font-14); }
.money--lg { font-size: var(--font-20); }
.money--xl { font-size: var(--font-24); }

.money--positive { color: var(--positive); }
.money--negative { color: var(--negative); }
.money--neutral { color: var(--text); }
</style>
