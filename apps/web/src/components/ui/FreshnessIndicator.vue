<script setup lang="ts">
/**
 * Data freshness chip. Mirrors the backend `timeutil.humanize_age` wording so
 * the same age reads identically in the API docs and the UI. Staleness is
 * signalled by icon + label, never by colour alone.
 */
import { computed, onBeforeUnmount, ref } from 'vue'
import { Clock, CircleAlert, CircleCheck } from 'lucide-vue-next'
import { formatAge, formatDateTime, freshnessOf, DASH, type Freshness } from '@/lib/format'

const props = withDefaults(
  defineProps<{
    /** ISO timestamp from the API (UTC with `Z`). */
    at?: string | null
    /**
     * Reference moment for the age/threshold comparison. Historical screener
     * runs pass the run's decision moment (`as_of`) so data that was current at
     * that moment is not flagged stale just because the clock moved on.
     */
    reference?: string | number | Date | null
    /** Prefix label, e.g. «свечи» or «котировка». */
    label?: string
    /** Seconds within which the data counts as fresh. */
    warmSec?: number
    /** Seconds after which the data is stale and must be flagged. */
    staleSec?: number
    /** Re-render the relative label on a timer. */
    live?: boolean
    /** Show the absolute timestamp as a title tooltip. */
    showAbsolute?: boolean
    compact?: boolean
  }>(),
  {
    at: null,
    reference: null,
    label: '',
    warmSec: 60,
    staleSec: 600,
    live: true,
    showAbsolute: true,
    compact: false,
  },
)

const now = ref(Date.now())
let timer: ReturnType<typeof setInterval> | null = null

if (props.live) {
  timer = setInterval(() => {
    now.value = Date.now()
  }, 15_000)
}

onBeforeUnmount(() => {
  if (timer) clearInterval(timer)
})

const referenceMs = computed(() => {
  const raw = props.reference
  if (raw === null || raw === undefined || raw === '') return now.value
  const date = raw instanceof Date ? raw : new Date(raw)
  return Number.isNaN(date.getTime()) ? now.value : date.getTime()
})

const level = computed<Freshness>(() =>
  freshnessOf(
    props.at,
    { warmSec: props.warmSec, staleSec: props.staleSec },
    referenceMs.value,
  ),
)

const relative = computed(() => (props.at ? formatAge(props.at, referenceMs.value) : DASH))
const absolute = computed(() => formatDateTime(props.at))

const icon = computed(() => {
  if (level.value === 'stale' || level.value === 'unknown') return CircleAlert
  if (level.value === 'fresh') return CircleCheck
  return Clock
})

const title = computed(() => {
  if (!props.at) return 'Время данных неизвестно'
  const base = props.showAbsolute ? absolute.value : relative.value
  if (level.value === 'stale') return `${base} — данные устарели`
  return base
})

const levelLabel = computed(() => {
  if (level.value === 'stale') return 'устарело'
  if (level.value === 'unknown') return 'нет отметки времени'
  if (level.value === 'warm') return 'недавно'
  return 'актуально'
})
</script>

<template>
  <span
    :class="['freshness', `freshness--${level}`, { 'freshness--compact': compact }]"
    :title="title"
    :aria-label="`${label ? `${label}: ` : ''}${relative}, ${levelLabel}`"
  >
    <component :is="icon" :size="compact ? 12 : 14" aria-hidden="true" class="freshness__icon" />
    <span v-if="label" class="freshness__label">{{ label }}</span>
    <span class="freshness__age u-tabular">{{ relative }}</span>
    <span v-if="level === 'stale'" class="freshness__flag">устарело</span>
  </span>
</template>

<style scoped>
.freshness {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  font-size: var(--font-12);
  color: var(--muted);
  white-space: nowrap;
  min-width: 0;
}

.freshness--compact {
  font-size: 11px;
  gap: 3px;
}

.freshness__icon {
  flex-shrink: 0;
}

.freshness--fresh .freshness__icon {
  color: var(--positive);
}

.freshness--warm .freshness__icon {
  color: var(--muted);
}

.freshness--stale .freshness__icon,
.freshness--stale .freshness__flag {
  color: var(--warning);
}

.freshness--unknown .freshness__icon {
  color: var(--muted);
}

.freshness__label {
  color: var(--muted);
}

.freshness__age {
  color: inherit;
}

.freshness__flag {
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  font-size: 10px;
}
</style>
