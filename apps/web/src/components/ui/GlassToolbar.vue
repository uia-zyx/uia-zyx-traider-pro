<script setup lang="ts">
/**
 * Horizontal toolbar that sits above tables and charts. Wraps on narrow
 * viewports; slots keep the toolbar agnostic about which controls it holds.
 */
withDefaults(defineProps<{ sticky?: boolean; dense?: boolean }>(), { sticky: false, dense: false })
</script>

<template>
  <div :class="['toolbar', { 'toolbar--sticky': sticky, 'toolbar--dense': dense }]" role="toolbar">
    <div class="toolbar__group">
      <slot />
    </div>
    <div v-if="$slots.end" class="toolbar__end">
      <slot name="end" />
    </div>
  </div>
</template>

<style scoped>
.toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
  min-width: 0;
  min-height: var(--control-md);
  padding-block: var(--space-1);
}

.toolbar--dense {
  gap: var(--space-2);
  min-height: var(--control-sm);
}

.toolbar--sticky {
  position: sticky;
  top: 0;
  z-index: 10;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: var(--space-2) var(--space-3);
}

.toolbar__group {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-wrap: wrap;
  min-width: 0;
}

.toolbar__end {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  margin-inline-start: auto;
  flex-shrink: 0;
}
</style>
