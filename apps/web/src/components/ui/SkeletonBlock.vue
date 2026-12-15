<script setup lang="ts">
/**
 * Loading placeholder that mirrors the shape of the content it replaces.
 * `aria-busy` + a visually hidden label keep screen readers informed without
 * announcing every placeholder block.
 */
withDefaults(
  defineProps<{
    /** Number of text lines to draw. */
    lines?: number
    /** Height of the block variant. */
    height?: string
    /** Render a circle (avatar/metric) instead of bars. */
    circle?: boolean
    width?: string
    /** Announce the loading state to assistive tech. */
    label?: string
  }>(),
  { lines: 3, height: '16px', circle: false, width: '100%', label: 'Загрузка данных' },
)
</script>

<template>
  <div class="skeleton" role="status" aria-busy="true" :aria-label="label">
    <div v-if="circle" class="skeleton__circle" :style="{ width: height, height }" aria-hidden="true" />
    <template v-else>
      <div
        v-for="index in lines"
        :key="index"
        class="skeleton__bar"
        :style="{
          height,
          width: index === lines && lines > 1 ? '70%' : width,
        }"
        aria-hidden="true"
      />
    </template>
    <span class="u-visually-hidden">{{ label }}</span>
  </div>
</template>

<style scoped>
.skeleton {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  width: 100%;
  min-width: 0;
}

.skeleton__bar,
.skeleton__circle {
  background: linear-gradient(90deg, var(--hover) 25%, var(--selected) 50%, var(--hover) 75%);
  background-size: 200% 100%;
  border-radius: var(--radius-sm);
  animation: skeleton-shimmer 1.4s ease-in-out infinite;
}

.skeleton__circle {
  border-radius: 50%;
}

@keyframes skeleton-shimmer {
  0% {
    background-position: 200% 0;
  }
  100% {
    background-position: -200% 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .skeleton__bar,
  .skeleton__circle {
    animation: none;
    background: var(--hover);
  }
}
</style>
