<script setup lang="ts">
/**
 * Верхняя панель (Obsidian Pro): компактная стеклянная полоса 50px.
 * Слева — текущий раздел (крошка) и статус рынка, справа — поиск, задачи,
 * переключатель темы. Заголовок и пояснение экрана живут в самом экране.
 */
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Button from 'primevue/button'
import {
  Search,
  PanelLeftClose,
  PanelLeftOpen,
  ListChecks,
  CircleAlert,
} from 'lucide-vue-next'
import ThemeToggle from './ThemeToggle.vue'
import { usePreferencesStore } from '@/stores/preferences'
import { useTasksStore } from '@/stores/tasks'
import { useHealth, useMarketStatus } from '@/api/queries'

const route = useRoute()
const router = useRouter()
const preferences = usePreferencesStore()
const tasks = useTasksStore()
const health = useHealth({ refetchInterval: 60_000 })
const market = useMarketStatus({ refetchInterval: 60_000 })

const pageTitle = computed(() => route.meta.title ?? 'Traider Pro')

const runningCount = computed(() => tasks.runningCount)
const taskBadge = computed(() => (runningCount.value > 0 ? String(runningCount.value) : ''))

const apiDegraded = computed(() => health.isError.value)

/** Короткая сводка состояния рынка для верхней панели. */
const marketLabel = computed(() => {
  if (market.isError.value) return 'MOEX · нет связи'
  const status = market.data.value?.status
  if (!status) return 'MOEX · неизвестно'
  if (status === 'ok') return 'MOEX · данные актуальны'
  if (status === 'stale') return 'MOEX · данные устарели'
  return `MOEX · ${status}`
})

const marketOk = computed(
  () => !market.isError.value && market.data.value?.status === 'ok',
)

function openCommandPalette(): void {
  window.dispatchEvent(new CustomEvent('traider:open-command-palette'))
}

function goToJobs(): void {
  void router.push({ name: 'jobs' })
}
</script>

<template>
  <header class="header glass">
    <div class="header__left">
      <Button
        :aria-label="preferences.sidebarCollapsed ? 'Развернуть меню' : 'Свернуть меню'"
        :aria-expanded="!preferences.sidebarCollapsed"
        severity="secondary"
        text
        size="small"
        class="header__rail-toggle"
        @click="preferences.toggleSidebar()"
      >
        <template #icon>
          <PanelLeftOpen v-if="preferences.sidebarCollapsed" :size="17" aria-hidden="true" />
          <PanelLeftClose v-else :size="17" aria-hidden="true" />
        </template>
      </Button>

      <span class="header__crumb">{{ pageTitle }}</span>

      <span class="header__status" :class="{ 'header__status--ok': marketOk }">
        <i class="header__dot" aria-hidden="true" />
        {{ marketLabel }}
      </span>
    </div>

    <div class="header__right">
      <button
        type="button"
        class="header__btn header__search"
        aria-label="Открыть поиск и команды"
        @click="openCommandPalette"
      >
        <Search :size="15" aria-hidden="true" />
        <span class="header__search-text">Поиск</span>
        <kbd class="header__kbd">Ctrl K</kbd>
      </button>

      <button
        v-if="apiDegraded"
        type="button"
        class="header__btn header__btn--danger"
        aria-label="Сервер недоступен, открыть состояние"
        @click="goToJobs"
      >
        <CircleAlert :size="16" aria-hidden="true" />
      </button>

      <button
        type="button"
        class="header__btn"
        :aria-label="`Активные задачи: ${runningCount}`"
        @click="tasks.openDrawer()"
      >
        <ListChecks :size="16" aria-hidden="true" />
        <span class="header__tasks-text">Задачи</span>
        <span v-if="taskBadge" class="header__badge">{{ taskBadge }}</span>
      </button>

      <ThemeToggle />
    </div>
  </header>
</template>

<style scoped>
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  height: var(--header-h);
  padding-inline: 10px 12px;
  border-radius: 13px;
  position: sticky;
  top: 12px;
  z-index: 20;
  min-width: 0;
}

.header__left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1 1 auto;
}

.header__crumb {
  font-size: var(--font-14);
  font-weight: 650;
  letter-spacing: -0.1px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.header__status {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: var(--font-12);
  color: var(--muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  padding-inline-start: 10px;
  border-inline-start: 1px solid var(--border);
}

.header__dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--warning);
  flex-shrink: 0;
}

.header__status--ok .header__dot {
  background: var(--positive);
}

.header__right {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}

.header__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  height: 32px;
  padding: 0 9px;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: var(--muted);
  font: inherit;
  font-size: var(--font-12);
  cursor: pointer;
  transition: background-color var(--dur) var(--ease), color var(--dur) var(--ease);
}

.header__btn:hover {
  background: var(--hover);
  color: var(--text);
}

.header__btn--danger {
  color: var(--negative);
}

.header__search {
  gap: 8px;
}

.header__search-text,
.header__tasks-text {
  font-size: var(--font-12);
}

.header__kbd {
  font-family: var(--font-mono);
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--hover);
  color: var(--muted);
}

.header__badge {
  min-width: 17px;
  height: 17px;
  padding-inline: 4px;
  display: inline-grid;
  place-items: center;
  border-radius: 999px;
  background: var(--primary);
  color: var(--on-primary);
  font-size: 10px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

@media (max-width: 1023px) {
  .header__rail-toggle {
    display: none;
  }
}

@media (max-width: 767px) {
  .header {
    top: 8px;
    padding-inline: 8px;
  }

  .header__status {
    display: none;
  }

  .header__search-text,
  .header__kbd,
  .header__tasks-text {
    display: none;
  }
}
</style>
