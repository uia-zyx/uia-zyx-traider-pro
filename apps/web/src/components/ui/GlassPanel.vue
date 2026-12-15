<script setup lang="ts">
/**
 * Page-level panel (Obsidian Pro).
 *
 * Панель — дымчатое стекло с тонкой границей и верхним бликом. Таблицы и
 * графики внутри неё остаются на плотной подложке `--surface` (см. `.p-datatable`
 * и `.chart-surface`), поэтому читаемость не страдает.
 *
 * `flush` убирает внутренние отступы, `raised` — приподнятый вариант для
 * плавающих панелей.
 */
withDefaults(
  defineProps<{
    /** Плотная непрозрачная подложка вместо стекла (для таблиц/графиков). */
    glass?: boolean
    /** Remove inner padding when the child manages its own layout. */
    flush?: boolean
    /** Render a raised (elevated) variant, e.g. a floating toolbar. */
    raised?: boolean
    /** Semantic landmark role + label for assistive tech. */
    as?: 'section' | 'aside' | 'div'
    label?: string
    /** Small uppercase label shown above the content, as in the prototype. */
    eyebrow?: string
  }>(),
  { glass: false, flush: false, raised: false, as: 'section', label: '', eyebrow: '' },
)
</script>

<template>
  <component
    :is="as"
    :class="[
      'panel',
      {
        'panel--glass glass': glass,
        'panel--flush': flush,
        'panel--raised raised': raised,
      },
    ]"
    :aria-label="label || undefined"
  >
    <p v-if="eyebrow" class="section-label">{{ eyebrow }}</p>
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
  box-shadow: inset 0 1px 0 var(--glass-rim);
  padding: 16px 18px;
  gap: 12px;
}

.panel--flush {
  padding: 0;
  gap: 0;
  overflow: hidden;
}

.panel--raised {
  box-shadow:
    inset 0 1px 0 var(--glass-rim),
    var(--shadow-3);
  background: var(--raised);
  border-radius: var(--radius-lg);
}

@media (max-width: 599px) {
  .panel {
    padding: 14px;
  }
}
</style>
