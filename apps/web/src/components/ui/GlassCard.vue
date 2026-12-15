<script setup lang="ts">
/**
 * Compact glass card used in KPI grids and widget headers (Obsidian Pro).
 * Тонкая стеклянная карточка: без «плиточной» заливки, только стекло и блик.
 */
withDefaults(
  defineProps<{
    title?: string
    subtitle?: string
    /** Draws a left accent bar in the semantic colour. */
    tone?: 'neutral' | 'positive' | 'negative' | 'warning' | 'research' | 'primary'
    /** Reduce padding for dense grids. */
    compact?: boolean
  }>(),
  { title: '', subtitle: '', tone: 'neutral', compact: false },
)
</script>

<template>
  <div :class="['card', `card--${tone}`, { 'card--compact': compact }]">
    <header v-if="title || $slots.header" class="card__head">
      <slot name="header">
        <div class="card__titles">
          <h3 class="card__title">{{ title }}</h3>
          <p v-if="subtitle" class="card__subtitle u-muted">{{ subtitle }}</p>
        </div>
      </slot>
      <div v-if="$slots.actions" class="card__actions">
        <slot name="actions" />
      </div>
    </header>
    <div class="card__body">
      <slot />
    </div>
    <footer v-if="$slots.footer" class="card__footer">
      <slot name="footer" />
    </footer>
  </div>
</template>

<style scoped>
.card {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 16px 18px;
  background:
    linear-gradient(145deg, #ffffff06, transparent 55%), var(--glass);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow:
    inset 0 1px 0 var(--glass-rim),
    var(--shadow-2);
  backdrop-filter: blur(var(--blur)) saturate(var(--saturate));
  -webkit-backdrop-filter: blur(var(--blur)) saturate(var(--saturate));
  position: relative;
  overflow: hidden;
}

:root[data-glass='off'] .card {
  background: var(--surface);
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
  box-shadow: var(--shadow-1);
}

.card--compact {
  padding: 14px 16px;
  gap: 8px;
}

.card::before {
  content: '';
  position: absolute;
  inset-block: 0;
  inset-inline-start: 0;
  width: 3px;
  background: transparent;
}

.card--positive::before { background: var(--positive); }
.card--negative::before { background: var(--negative); }
.card--warning::before { background: var(--warning); }
.card--research::before { background: var(--research); }
.card--primary::before { background: var(--primary); }

.card__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-2);
  min-width: 0;
}

.card__titles {
  min-width: 0;
}

.card__title {
  font-size: 10px;
  font-weight: 600;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 1.2px;
}

.card__subtitle {
  font-size: var(--font-12);
  margin-top: 2px;
}

.card__actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  flex-shrink: 0;
}

.card__body {
  min-width: 0;
  flex: 1 1 auto;
}

.card__footer {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  border-top: 1px solid var(--border);
  padding-top: var(--space-3);
  font-size: var(--font-12);
  color: var(--muted);
}

@media (prefers-reduced-transparency: reduce) {
  .card {
    background: var(--surface);
    backdrop-filter: none;
    -webkit-backdrop-filter: none;
  }
}

@supports not (backdrop-filter: blur(1px)) {
  .card {
    background: var(--surface);
  }
}
</style>
