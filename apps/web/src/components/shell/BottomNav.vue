<script setup lang="ts">
/**
 * Мобильная нижняя навигация (Obsidian Pro): стеклянная «пилюля» внизу.
 * Обзор / Терминал / Скринер / Лаборатория / Ещё. Touch-target ≥ 44px.
 * «Ещё» открывает лист с остальными разделами.
 */
import { computed, ref } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import {
  House,
  Funnel,
  FlaskConical,
  ChartCandlestick,
  Ellipsis,
  X,
  Layers,
  CirclePlay,
  Bot,
  Wallet,
  Database,
  ListChecks,
  Settings,
  FileText,
} from 'lucide-vue-next'

interface Tab {
  name: string
  label: string
  icon: typeof House
}

const PRIMARY: Tab[] = [
  { name: 'overview', label: 'Обзор', icon: House },
  { name: 'terminal', label: 'Терминал', icon: ChartCandlestick },
  { name: 'screener', label: 'Скринер', icon: Funnel },
  { name: 'lab', label: 'Лаборатория', icon: FlaskConical },
]

const MORE: Tab[] = [
  { name: 'ai-agents', label: 'AI-агенты', icon: Bot },
  { name: 'reports', label: 'Отчёты', icon: FileText },
  { name: 'models', label: 'Модели', icon: Layers },
  { name: 'simulations', label: 'Симуляции', icon: CirclePlay },
  { name: 'accounts', label: 'Счета', icon: Wallet },
  { name: 'deployments', label:'Автоторговля', icon: Bot },
  { name: 'data', label: 'Данные', icon: Database },
  { name: 'jobs', label: 'Задачи', icon: ListChecks },
  { name: 'settings', label: 'Настройки', icon: Settings },
]

const route = useRoute()
const sheetOpen = ref(false)

const activeName = computed(() => (route.meta.nav as string | undefined) ?? '')
const moreActive = computed(() => MORE.some((item) => item.name === activeName.value))

function close(): void {
  sheetOpen.value = false
}
</script>

<template>
  <nav class="bottomnav glass" aria-label="Навигация (мобильная)">
    <ul class="bottomnav__list">
      <li v-for="tab in PRIMARY" :key="tab.name">
        <RouterLink
          :to="{ name: tab.name }"
          :class="['bottomnav__link', { 'bottomnav__link--active': activeName === tab.name }]"
          :aria-current="activeName === tab.name ? 'page' : undefined"
        >
          <component :is="tab.icon" :size="19" aria-hidden="true" />
          <span class="bottomnav__label">{{ tab.label }}</span>
        </RouterLink>
      </li>
      <li>
        <button
          type="button"
          :class="['bottomnav__link', { 'bottomnav__link--active': moreActive }]"
          :aria-expanded="sheetOpen"
          aria-controls="bottomnav-sheet"
          @click="sheetOpen = !sheetOpen"
        >
          <Ellipsis :size="19" aria-hidden="true" />
          <span class="bottomnav__label">Ещё</span>
        </button>
      </li>
    </ul>

    <div
      v-if="sheetOpen"
      id="bottomnav-sheet"
      class="bottomnav__sheet glass"
      role="dialog"
      aria-label="Остальные разделы"
    >
      <div class="bottomnav__sheet-head">
        <strong>Разделы</strong>
        <button type="button" class="bottomnav__close" aria-label="Закрыть" @click="close">
          <X :size="18" aria-hidden="true" />
        </button>
      </div>
      <ul class="bottomnav__sheet-list">
        <li v-for="item in MORE" :key="item.name">
          <RouterLink
            :to="{ name: item.name }"
            class="bottomnav__sheet-link"
            :aria-current="activeName === item.name ? 'page' : undefined"
            @click="close"
          >
            <component :is="item.icon" :size="17" aria-hidden="true" />
            {{ item.label }}
          </RouterLink>
        </li>
      </ul>
    </div>
  </nav>
</template>

<style scoped>
.bottomnav {
  display: none;
}

@media (max-width: 599px) {
  .bottomnav {
    display: block;
    position: fixed;
    inset-inline: 0;
    bottom: 0;
    padding-bottom: env(safe-area-inset-bottom, 0px);
    z-index: 30;
    border-radius: 0;
    border-width: 1px 0 0;
    padding: 4px;
  }

  .bottomnav__list {
    display: grid;
    grid-template-columns: repeat(5, 1fr);
    margin: 0;
    padding: 0;
    list-style: none;
  }

  .bottomnav__link {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 3px;
    min-height: 48px;
    padding: var(--space-1);
    color: var(--muted);
    text-decoration: none;
    background: none;
    border: 0;
    width: 100%;
    font-size: 10px;
    border-radius: 14px;
    position: relative;
  }

  .bottomnav__link--active {
    color: var(--primary);
    background: var(--selected);
    font-weight: 600;
  }

  .bottomnav__label {
    line-height: 1.1;
  }

  .bottomnav__sheet {
    position: fixed;
    inset-inline: 0;
    bottom: calc(var(--bottomnav-h) + 16px + env(safe-area-inset-bottom, 0px));
    border-radius: 16px;
    padding: var(--space-3);
    max-height: 60dvh;
    overflow-y: auto;
    background: var(--glass-strong);
  }

  .bottomnav__sheet-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: var(--space-2);
  }

  .bottomnav__close {
    background: none;
    border: 0;
    min-width: var(--touch-target);
    min-height: var(--touch-target);
    display: grid;
    place-items: center;
    border-radius: var(--radius-sm);
    color: var(--text);
  }

  .bottomnav__sheet-list {
    list-style: none;
    margin: 0;
    padding: 0;
  }

  .bottomnav__sheet-link {
    display: flex;
    align-items: center;
    gap: 10px;
    min-height: var(--touch-target);
    padding-inline: var(--space-2);
    border-radius: var(--radius-sm);
    color: var(--text);
    text-decoration: none;
    font-size: var(--font-14);
  }

  .bottomnav__sheet-link[aria-current='page'] {
    background: var(--selected);
    color: var(--text);
    font-weight: 600;
  }
}
</style>
