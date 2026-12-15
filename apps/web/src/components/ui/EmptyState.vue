<script setup lang="ts">
/**
 * Honest empty state. Never renders fake rows — it explains why there is
 * nothing and offers the one action that would produce data.
 */
import { computed } from 'vue'
import { Inbox, LoaderCircle } from 'lucide-vue-next'
import Button from 'primevue/button'

const props = withDefaults(
  defineProps<{
    title: string
    description?: string
    /** Primary action label; omit to hide the button. */
    actionLabel?: string
    /** Show a spinner instead of the icon (loading-but-empty). */
    loading?: boolean
    /** Icon component override. */
    tone?: 'neutral' | 'warning' | 'research'
    compact?: boolean
  }>(),
  { description: '', actionLabel: '', loading: false, tone: 'neutral', compact: false },
)

const emit = defineEmits<{ action: [] }>()

const accent = computed(() => {
  if (props.tone === 'warning') return 'var(--warning)'
  if (props.tone === 'research') return 'var(--research)'
  return 'var(--muted)'
})
</script>

<template>
  <div :class="['empty', { 'empty--compact': compact }]" role="status">
    <LoaderCircle v-if="loading" :size="28" class="empty__spin" :color="accent" aria-hidden="true" />
    <Inbox v-else :size="28" :color="accent" aria-hidden="true" />
    <p class="empty__title">{{ title }}</p>
    <p v-if="description" class="empty__description u-muted">{{ description }}</p>
    <Button
      v-if="actionLabel"
      :label="actionLabel"
      severity="secondary"
      size="small"
      @click="emit('action')"
    />
    <slot />
  </div>
</template>

<style scoped>
.empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: var(--space-2);
  text-align: center;
  padding: var(--space-8) var(--space-4);
  min-height: 180px;
  border: 1px dashed var(--border);
  border-radius: var(--radius-lg);
  background: transparent;
}

.empty--compact {
  min-height: 120px;
  padding: var(--space-4) var(--space-3);
}

.empty__title {
  font-weight: 600;
  font-size: var(--font-14);
  color: var(--text);
  margin-top: var(--space-1);
}

.empty__description {
  font-size: var(--font-12);
  max-width: 46ch;
  line-height: var(--line-base);
}

.empty__spin {
  animation: empty-spin 900ms linear infinite;
}

@keyframes empty-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .empty__spin {
    animation: none;
  }
}
</style>
