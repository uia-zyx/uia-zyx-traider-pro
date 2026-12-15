<script setup lang="ts">
/**
 * Left navigation rail. 232px expanded / 56px collapsed (CSS-driven by
 * `data-rail` on <html>).
 *
 * On mobile (<600px) the rail is hidden entirely and `BottomNav` takes over, so
 * this component only renders the desktop/tablet navigation.
 */
import { computed } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import {
  House,
  Funnel,
  FlaskConical,
  Layers,
  CirclePlay,
  ChartCandlestick,
  Wallet,
  Database,
  ListChecks,
  Settings,
} from 'lucide-vue-next'
import { usePreferencesStore } from '@/stores/preferences'
import { useTasksStore } from '@/stores/tasks'

interface NavItem {
  name: string
  label: string
  icon: typeof House
  /** Short hint shown in the collapsed tooltip. */
  hint: string
}

const NAV: NavItem[] = [
  { name: 'overview', label: 'Обзор', icon: House, hint: 'Состояние рынка и задач' },
  { name: 'screener', label: 'Скринер', icon: Funnel, hint: 'Отбор акций MOEX' },
  { name: 'lab', label: 'Лаборатория', icon: FlaskConical, hint: 'Обучение моделей' },
  { name: 'models', label: 'Модели', icon: Layers, hint: 'Сравнение и допуск' },
  { name: 'simulations', label: 'Симуляции', icon: CirclePlay, hint: 'Replay без будущего' },
  { name: 'terminal', label: 'Терминал', icon: ChartCandlestick, hint: 'График и заявки' },
  { name: 'accounts', label: 'Счета', icon: Wallet, hint: 'Виртуальные счета' },
  { name: 'data', label: 'Данные', icon: Database, hint: 'Загрузка и покрытие' },
  { name: 'jobs', label: 'Задачи', icon: ListChecks, hint: 'Очередь и журналы' },
  { name: 'settings', label: 'Настройки', icon: Settings, hint: 'Тема и окружение' },
]

const route = useRoute()
const preferences = usePreferencesStore()
const tasks = useTasksStore()

const collapsed = computed(() => preferences.sidebarCollapsed)
const activeName = computed(() => (route.meta.nav as string | undefined) ?? '')

function isActive(item: NavItem): boolean {
  return activeName.value === item.name
}

function badgeFor(item: NavItem): string {
  if (item.name === 'jobs' && tasks.runningCount > 0) return String(tasks.runningCount)
  return ''
}
</script>

<template>
  <nav
    :class="['rail', 'glass', { 'rail--collapsed': collapsed }]"
    aria-label="Основная навигация"
  >
    <RouterLink :to="{ name: 'overview' }" class="rail__brand" aria-label="Traider Pro — на главную">
      <span class="rail__logo" aria-hidden="true">TP</span>
      <span v-if="!collapsed" class="rail__brand-text">
        <strong>Traider Pro</strong>
        <small class="u-muted">MOEX · paper</small>
      </span>
    </RouterLink>

    <ul class="rail__list">
      <li v-for="item in NAV" :key="item.name">
        <RouterLink
          :to="{ name: item.name }"
          :class="['rail__link', { 'rail__link--active': isActive(item) }]"
          :aria-current="isActive(item) ? 'page' : undefined"
          :title="collapsed ? item.label : undefined"
        >
          <component :is="item.icon" :size="18" class="rail__icon" aria-hidden="true" />
          <span v-if="!collapsed" class="rail__label">{{ item.label }}</span>
          <span v-if="badgeFor(item)" class="rail__badge" :aria-label="`Активных задач: ${badgeFor(item)}`">
            {{ badgeFor(item) }}
          </span>
          <span v-if="collapsed" class="u-visually-hidden">{{ item.label }}</span>
        </RouterLink>
      </li>
    </ul>

    <div class="rail__footer">
      <p v-if="!collapsed" class="rail__note u-muted">
        Локальный research-стенд. Реальная торговля недоступна.
      </p>
    </div>
  </nav>
</template>

<style scoped>
.rail {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  height: 100%;
  padding: var(--space-3) var(--space-2);
  border-radius: 0;
  border: 0;
  border-right: 1px solid var(--border);
  overflow-y: auto;
  overflow-x: hidden;
}

.rail--collapsed {
  padding-inline: 6px;
  align-items: center;
}

.rail__brand {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  text-decoration: none;
  color: var(--text);
  padding: var(--space-1);
  border-radius: var(--radius-md);
  min-width: 0;
}

.rail__logo {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  border-radius: var(--radius-md);
  background: var(--primary);
  color: var(--on-primary);
  font-weight: 700;
  font-size: var(--font-12);
  letter-spacing: 0.02em;
}

.rail__brand-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  line-height: 1.2;
}

.rail__brand-text strong {
  font-size: var(--font-14);
  white-space: nowrap;
}

.rail__brand-text small {
  font-size: 10px;
  white-space: nowrap;
}

.rail__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
}

.rail__link {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-height: var(--control-md);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  color: var(--text);
  text-decoration: none;
  font-size: var(--font-14);
  font-weight: 500;
  position: relative;
  transition: background-color var(--dur) var(--ease), color var(--dur) var(--ease);
}

.rail--collapsed .rail__link {
  justify-content: center;
  padding-inline: 0;
}

.rail__link:hover {
  background: var(--hover);
}

.rail__link--active {
  background: var(--selected);
  color: var(--primary);
  font-weight: 600;
}

/* The active item also carries a left bar so the state is not colour-only. */
.rail__link--active::before {
  content: '';
  position: absolute;
  inset-inline-start: 0;
  inset-block: 25%;
  width: 3px;
  border-radius: 0 2px 2px 0;
  background: var(--primary);
}

.rail__icon {
  flex-shrink: 0;
}

.rail__label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.rail__badge {
  margin-inline-start: auto;
  min-width: 18px;
  height: 18px;
  padding-inline: 5px;
  display: grid;
  place-items: center;
  border-radius: 999px;
  background: var(--primary);
  color: var(--on-primary);
  font-size: 10px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}

.rail--collapsed .rail__badge {
  position: absolute;
  top: 2px;
  inset-inline-end: 4px;
}

.rail__footer {
  margin-top: auto;
  padding: var(--space-2);
}

.rail__note {
  font-size: 10px;
  line-height: 1.4;
}

/* Below 1024 the rail stays collapsed and relies on tooltips. */
@media (max-width: 1023px) {
  .rail__label,
  .rail__brand-text,
  .rail__note {
    display: none;
  }

  .rail__link {
    justify-content: center;
    padding-inline: 0;
  }
}

/* Mobile uses BottomNav instead. */
@media (max-width: 599px) {
  .rail {
    display: none;
  }
}
</style>
