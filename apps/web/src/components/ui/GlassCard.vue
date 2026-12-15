<script setup lang="ts">
/**
 * Compact card used in KPI grids and widget headers.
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
  gap: var(--space-3);
  padding: var(--space-4);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  position: relative;
  overflow: hidden;
}

.card--compact {
  padding: var(--space-3);
  gap: var(--space-2);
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
  font-size: var(--font-14);
  font-weight: 600;
  color: var(--muted);
  text-transform: uppercase;
  letter-spacing: 0.04em;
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
</style>
