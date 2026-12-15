<script setup lang="ts">
/**
 * Page-level panel. `glass` is reserved for chrome — tables and charts must use
 * the opaque variant, which is the default.
 */
withDefaults(
  defineProps<{
    /** Use the translucent chrome treatment (dialogs/popovers only). */
    glass?: boolean
    /** Remove inner padding when the child manages its own layout. */
    flush?: boolean
    /** Render a raised (elevated) variant, e.g. a floating toolbar. */
    raised?: boolean
    /** Semantic landmark role + label for assistive tech. */
    as?: 'section' | 'aside' | 'div'
    label?: string
  }>(),
  { glass: false, flush: false, raised: false, as: 'section', label: '' },
)
</script>

<template>
  <component :is="as" :class="['panel', { 'panel--glass glass': glass, 'panel--flush': flush, 'panel--raised raised': raised }]" :aria-label="label || undefined">
    <slot />
  </component>
</template>

<style scoped>
.panel {
  min-width: 0;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: var(--space-4);
  gap: var(--space-3);
}

.panel--flush {
  padding: 0;
  gap: 0;
}

.panel--raised {
  box-shadow: var(--shadow-3);
  background: var(--raised);
  border-radius: var(--radius-lg);
}

@media (max-width: 599px) {
  .panel {
    padding: var(--space-3);
  }
}
</style>
