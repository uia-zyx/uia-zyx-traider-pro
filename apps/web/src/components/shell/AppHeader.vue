<script setup lang="ts">
/**
 * Header. 56px tall, glass chrome, holds: rail toggle, breadcrumb, global search
 * trigger, task counter, theme toggle, connections status.
 *
 * Everything here is local UI state or a read-only query — no mutation lives in
 * the chrome except the theme preference, which never touches the network.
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
import { useHealth } from '@/api/queries'
import { formatDateTime } from '@/lib/format'

const route = useRoute()
const router = useRouter()
const preferences = usePreferencesStore()
const tasks = useTasksStore()
const health = useHealth({ refetchInterval: 60_000 })

const pageTitle = computed(() => route.meta.title ?? 'Traider Pro')
const pageSubtitle = computed(() => route.meta.subtitle ?? '')

const runningCount = computed(() => tasks.runningCount)
const taskBadge = computed(() => (runningCount.value > 0 ? String(runningCount.value) : ''))

const apiDegraded = computed(() => health.isError.value)

function openCommandPalette(): void {
  // Dispatch a window event the palette listens for; keeps the header decoupled
  // from the palette's mounting strategy.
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
          <PanelLeftOpen v-if="preferences.sidebarCollapsed" :size="18" aria-hidden="true" />
          <PanelLeftClose v-else :size="18" aria-hidden="true" />
        </template>
      </Button>

      <div class="header__titles">
        <h1 class="header__title">{{ pageTitle }}</h1>
        <p v-if="pageSubtitle" class="header__subtitle u-muted">{{ pageSubtitle }}</p>
      </div>
    </div>

    <div class="header__right">
      <Button
        class="header__search"
        severity="secondary"
        text
        size="small"
        aria-label="Открыть поиск и команды"
        @click="openCommandPalette"
      >
        <template #icon>
          <Search :size="16" aria-hidden="true" />
        </template>
        <span class="header__search-text">Поиск</span>
        <kbd class="header__kbd">⌘K</kbd>
      </Button>

      <Button
        v-if="apiDegraded"
        severity="danger"
        text
        size="small"
        aria-label="API недоступен, открыть состояние"
        @click="goToJobs"
      >
        <template #icon>
          <CircleAlert :size="16" aria-hidden="true" />
        </template>
      </Button>

      <Button
        severity="secondary"
        text
        size="small"
        :aria-label="`Активные задачи: ${runningCount}`"
        :badge="taskBadge"
        badge-severity="info"
        @click="tasks.openDrawer()"
      >
        <template #icon>
          <ListChecks :size="16" aria-hidden="true" />
        </template>
      </Button>

      <ThemeToggle />

      <span
        v-if="health.data.value?.version"
        class="header__version u-muted u-mono"
        :title="`Версия API: ${health.data.value.version}. Время сервера: ${formatDateTime(health.data.value.time)}`"
      >
        v{{ health.data.value.version }}
      </span>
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
  padding-inline: var(--space-3) var(--space-4);
  border-radius: 0;
  border: 0;
  border-bottom: 1px solid var(--border);
  position: sticky;
  top: 0;
  z-index: 20;
  min-width: 0;
}

.header__left {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-width: 0;
  flex: 1 1 auto;
}

.header__titles {
  min-width: 0;
}

.header__title {
  font-size: var(--font-16);
  font-weight: 600;
  line-height: 1.2;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.header__subtitle {
  font-size: 11px;
  line-height: 1.3;
  margin-top: 1px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.header__right {
  display: flex;
  align-items: center;
  gap: var(--space-1);
  flex-shrink: 0;
}

.header__search {
  gap: var(--space-2);
}

.header__search-text {
  font-size: var(--font-12);
}

.header__kbd {
  font-family: var(--font-mono);
  font-size: 10px;
  padding: 1px 5px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
  background: var(--canvas);
  color: var(--muted);
}

.header__version {
  font-size: 11px;
  margin-inline-start: var(--space-1);
}

@media (max-width: 1023px) {
  .header__rail-toggle {
    display: none;
  }

  .header__subtitle {
    display: none;
  }
}

@media (max-width: 767px) {
  .header {
    padding-inline: var(--space-2);
  }

  .header__search-text,
  .header__kbd,
  .header__version {
    display: none;
  }
}
</style>
