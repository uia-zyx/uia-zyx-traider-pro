<script setup lang="ts">
/**
 * 404. Offers the two destinations that resolve almost every dead end.
 */
import { useRouter } from 'vue-router'
import { Button } from '@/components/design'
import { House, ArrowLeft, Search } from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'

const router = useRouter()

/** The palette lives in the shell; announce intent rather than reaching into it. */
function openSearch(): void {
  window.dispatchEvent(new CustomEvent('traider:open-command-palette'))
}
</script>

<template>
  <div class="workspace">
    <GlassPanel label="Страница не найдена">
      <div class="nf">
        <p class="nf__code u-mono">404</p>
        <h1 class="nf__title">Страница не найдена</h1>
        <p class="nf__text u-muted">
          Такого адреса в приложении нет. Возможно, ссылка устарела или содержит опечатку.
        </p>
        <div class="nf__actions">
          <Button label="На обзор" @click="router.push({ name: 'overview' })">
            <template #icon><House :size="16" aria-hidden="true" /></template>
          </Button>
          <Button label="Назад" severity="secondary" @click="router.back()">
            <template #icon><ArrowLeft :size="16" aria-hidden="true" /></template>
          </Button>
          <Button
            label="Открыть поиск"
            severity="secondary"
            text
            @click="openSearch"
          >
            <template #icon><Search :size="16" aria-hidden="true" /></template>
          </Button>
        </div>
      </div>
    </GlassPanel>
  </div>
</template>

<style scoped>
.nf {
  display: flex;
  flex-direction: column;
  align-items: center;
  text-align: center;
  gap: var(--space-3);
  padding: var(--space-8) var(--space-4);
}

.nf__code {
  font-size: var(--font-32);
  font-weight: 700;
  color: var(--muted);
  letter-spacing: 0.04em;
}

.nf__title {
  font-size: var(--font-20);
}

.nf__text {
  max-width: 46ch;
  font-size: var(--font-14);
}

.nf__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
  justify-content: center;
  margin-top: var(--space-2);
}
</style>
