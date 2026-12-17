<script setup lang="ts">
/**
 * Application shell.
 *
 * Layout (spec §"Оболочка"):
 * - ≥1024: rail + header + main + statusbar;
 * - 600–1023: collapsed rail, same grid;
 * - <600: no rail, bottom nav, no statusbar (its essential facts move into the
 *   screens themselves).
 *
 * The shell owns exactly three global concerns: toast rendering, the tasks
 * drawer and the command palette. Everything else belongs to a route.
 */
import { computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { RouterView, useRoute } from 'vue-router'
import Toast from 'primevue/toast'
import ConfirmDialog from 'primevue/confirmdialog'
import { useToast } from 'primevue/usetoast'
import AppHeader from './AppHeader.vue'
import AppSidebar from './AppSidebar.vue'
import AppStatusbar from './AppStatusbar.vue'
import BottomNav from './BottomNav.vue'
import TasksDrawer from './TasksDrawer.vue'
import CommandPalette from './CommandPalette.vue'
import { usePreferencesStore } from '@/stores/preferences'
import { useTasksStore } from '@/stores/tasks'
import { useAccounts, useDatasets } from '@/api/queries'
import { useContextStore } from '@/stores/context'
import { closeAll } from '@/api/sse'

const preferences = usePreferencesStore()
const tasks = useTasksStore()
const context = useContextStore()
const route = useRoute()
const toast = useToast()

const accounts = useAccounts()
const datasets = useDatasets()

const collapsed = computed(() => preferences.sidebarCollapsed)
const isBare = computed(() => route.meta.bare === true)

/**
 * Keep the selected account valid. A stored id can outlive the account (fresh
 * database, container reset), and every trading screen depends on it — so the
 * shell is the right place to reconcile it exactly once per accounts fetch.
 *
 * Only a **paper** (virtual) account may be the trading context: a registry /
 * broker account is a separate, read-only entity and must never be selected
 * automatically. If no paper account exists, the context is cleared instead of
 * silently pointing at a registry account.
 */
watch(
  () => accounts.data.value?.items,
  (items) => {
    if (!items) return
    const paperAccounts = items.filter(
      (account) => account.kind === 'paper' && account.status !== 'closed',
    )
    const current = context.accountId
    const found = paperAccounts.find((account) => account.account_id === current)
    if (found) return
    // One working account: prefer the canonical «Виртуальный счёт».
    const fallback =
      paperAccounts.find((account) => account.name === 'Виртуальный счёт') ?? paperAccounts[0]
    if (fallback) {
      context.setAccountId(fallback.account_id)
      return
    }
    // Do not auto-select a registry/live account; drop the stale paper id.
    if (current) context.setAccountId(null)
  },
  { immediate: true },
)

/**
 * Keep the selected dataset valid, and default to the freshest real dataset on
 * a fresh browser profile. The terminal, screener and lab are empty without a
 * dataset, so picking a real manifest once removes a dead-end screen. A stale
 * id (dataset removed) is replaced the same way; never invent data.
 */
watch(
  () => datasets.data.value,
  (items) => {
    if (!items) return
    const current = context.manifestId
    if (current && items.some((item) => item.manifest_id === current)) return
    const latest = [...items].sort((a, b) => {
      const aTime = Date.parse(a.updated_at ?? a.created_at ?? '') || 0
      const bTime = Date.parse(b.updated_at ?? b.created_at ?? '') || 0
      return bTime - aTime
    })[0]
    context.setManifestId(latest?.manifest_id ?? null)
  },
  { immediate: true },
)

/** Surface store notifications through PrimeVue's toast host. */
watch(
  () => tasks.toasts,
  (list) => {
    for (const item of list) {
      toast.add({
        severity: item.severity === 'warn' ? 'warn' : item.severity,
        summary: item.summary,
        detail: item.detail,
        life: item.life,
      })
      tasks.dismissToast(item.id)
    }
  },
  { deep: true },
)

function onKeydown(event: KeyboardEvent): void {
  // Escape closes the drawer, mirroring the dialog behaviour of PrimeVue.
  if (event.key === 'Escape' && tasks.drawerOpen) tasks.closeDrawer()
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onKeydown)
  // Never leave an EventSource open after the shell goes away.
  closeAll()
})

/** Layout class drives the reduced density of the terminal dock. */
const shellClass = computed(() => ({
  'shell--collapsed': collapsed.value,
  'shell--bare': isBare.value,
}))
</script>

<template>
  <div :class="['shell', shellClass]">
    <aside class="shell__rail">
      <AppSidebar />
    </aside>

    <div class="shell__header">
      <AppHeader />
    </div>

    <main id="main-content" class="shell__main" tabindex="-1">
      <RouterView v-slot="{ Component }">
        <Suspense>
          <component :is="Component" />
          <template #fallback>
            <div class="shell__suspense" role="status" aria-busy="true">
              <span class="u-visually-hidden">Загрузка экрана</span>
            </div>
          </template>
        </Suspense>
      </RouterView>
    </main>

    <div class="shell__status">
      <AppStatusbar />
    </div>

    <BottomNav />
    <TasksDrawer />
    <CommandPalette />

    <!-- Global hosts. `aria-live` is handled by PrimeVue's toast internals. -->
    <Toast position="bottom-right" />
    <ConfirmDialog :draggable="false" :style="{ width: 'min(420px, 92vw)' }" />
  </div>
</template>

<style scoped>
.shell {
  display: grid;
  grid-template-columns: var(--rail-w) minmax(0, 1fr);
  grid-template-rows: var(--header-h) minmax(0, 1fr) var(--statusbar-h);
  grid-template-areas:
    'rail header'
    'rail main'
    'rail status';
  width: 100vw;
  height: 100dvh;
  min-height: 0;
  overflow: hidden;
  background: transparent;
  padding: 12px;
  gap: 12px;
}

.shell--collapsed {
  grid-template-columns: var(--rail-w-collapsed) minmax(0, 1fr);
}

.shell__rail {
  grid-area: rail;
  min-width: 0;
  position: sticky;
  top: 12px;
  height: calc(100dvh - 24px);
}

.shell__header {
  grid-area: header;
  min-width: 0;
}

.shell__main {
  grid-area: main;
  min-width: 0;
  overflow: auto;
  outline: none;
  overscroll-behavior: contain;
}

.shell__status {
  grid-area: status;
  min-width: 0;
}

.shell__suspense {
  min-height: 200px;
}

/* The terminal docks its own toolbar and manages its own scrolling. */
.shell--bare .shell__main {
  overflow: hidden;
}

@media (max-width: 1023px) {
  .shell {
    grid-template-columns: var(--rail-w-collapsed) minmax(0, 1fr);
    padding: 10px;
    gap: 10px;
  }

  .shell__rail {
    position: sticky;
    top: 10px;
    height: calc(100dvh - 20px);
  }
}

@media (max-width: 599px) {
  .shell,
  .shell--collapsed {
    grid-template-columns: minmax(0, 1fr);
    grid-template-rows: auto minmax(0, 1fr);
    grid-template-areas:
      'header'
      'main';
    height: 100dvh;
    padding: 8px;
    gap: 8px;
  }

  .shell__rail {
    display: none;
  }

  .shell__main {
    padding-bottom: calc(var(--bottomnav-h) + env(safe-area-inset-bottom, 0px));
    overflow: auto;
  }

  .shell__status {
    display: none;
  }

  .shell--bare .shell__main {
    overflow: auto;
  }
}
</style>
