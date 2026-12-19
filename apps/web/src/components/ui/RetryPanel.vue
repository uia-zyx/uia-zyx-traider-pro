<script setup lang="ts">
/**
 * Retry panel for a *read* that failed. Wraps `ErrorState` with the compact
 * inline layout used inside widgets that must keep the rest of the page usable
 * (independent error states, spec §"Обзор").
 */
import { Button } from '@/components/design'
import { RefreshCw, WifiOff } from 'lucide-vue-next'
import { computed } from 'vue'
import { ApiError } from '@/api/client'

const props = withDefaults(
  defineProps<{
    error: unknown
    /** Retry callback — must re-run the query, never a mutation. */
    retry?: () => void
    /** Show a compact one-line variant. */
    compact?: boolean
    retrying?: boolean
    title?: string
  }>(),
  { compact: false, retrying: false, title: 'Не удалось обновить' },
)

const emit = defineEmits<{ retry: [] }>()

const message = computed(() => {
  if (props.error instanceof ApiError) return props.error.displayMessage
  if (props.error instanceof Error) return props.error.message
  return 'Неизвестная ошибка'
})

const isNetwork = computed(() => props.error instanceof ApiError && props.error.isNetwork)

function onRetry(): void {
  emit('retry')
  props.retry?.()
}
</script>

<template>
  <div :class="['retry', { 'retry--compact': compact }]" role="alert">
    <WifiOff v-if="isNetwork" :size="compact ? 16 : 20" aria-hidden="true" class="retry__icon" />
    <span class="retry__text">
      <strong>{{ title }}</strong>
      <span class="u-muted"> — {{ message }}</span>
    </span>
    <Button
      label="Повторить"
      severity="secondary"
      :size="compact ? 'small' : undefined"
      :loading="retrying"
      @click="onRetry"
    >
      <template #icon>
        <RefreshCw :size="14" aria-hidden="true" />
      </template>
    </Button>
  </div>
</template>

<style scoped>
.retry {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-3) var(--space-4);
  border: 1px solid color-mix(in srgb, var(--negative) 35%, var(--border));
  background: var(--negative-soft);
  border-radius: var(--radius-md);
  min-width: 0;
}

.retry--compact {
  padding: var(--space-2) var(--space-3);
  gap: var(--space-2);
}

.retry__icon {
  flex-shrink: 0;
  color: var(--negative);
}

.retry__text {
  font-size: var(--font-12);
  min-width: 0;
  flex: 1 1 auto;
  overflow-wrap: anywhere;
}
</style>
