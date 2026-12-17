<script setup lang="ts">
/**
 * Левая навигация (Obsidian Pro): стеклянная панель 208px / 68px.
 *
 * Группы разделов как в прототипе: Рабочая область, Торговля, Исследования,
 * Капитал, Система. На мобильных (<600px) скрыта — работает BottomNav.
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
  Bot,
  Wallet,
  Database,
  ListChecks,
  Settings,
  FileText,
} from 'lucide-vue-next'
import { usePreferencesStore } from '@/stores/preferences'
import { useTasksStore } from '@/stores/tasks'

interface NavItem {
  name: string
  label: string
  icon: typeof House
  hint: string
}

interface NavGroup {
  title: string
  items: NavItem[]
}

const GROUPS: NavGroup[] = [
  {
    title: 'Рабочая область',
    items: [{ name: 'overview', label: 'Обзор', icon: House, hint: 'Состояние рынка и задач' }],
  },
  {
    title: 'Торговля',
    items: [
      { name: 'terminal', label: 'Терминал', icon: ChartCandlestick, hint: 'График и заявки' },
      { name: 'accounts', label: 'Счета', icon: Wallet, hint: 'Виртуальные счета' },
      {
        name: 'deployments',
        label: 'Развёртывания',
        icon: Bot,
        hint: 'Модель и счёт; исполнителя нет',
      },
    ],
  },
  {
    title: 'Исследования',
    items: [
      { name: 'screener', label: 'Скринер', icon: Funnel, hint: 'Отбор акций MOEX' },
      { name: 'reports', label: 'Отчёты', icon: FileText, hint: 'Результаты и выгрузка' },
      { name: 'lab', label: 'Лаборатория', icon: FlaskConical, hint: 'Обучение моделей' },
      { name: 'models', label: 'Модели', icon: Layers, hint: 'Сравнение и допуск' },
      { name: 'simulations', label: 'Симуляции', icon: CirclePlay, hint: 'Повтор истории без будущего' },
    ],
  },
  {
    title: 'Система',
    items: [
      { name: 'data', label: 'Данные', icon: Database, hint: 'Загрузка и покрытие' },
      { name: 'jobs', label: 'Задачи', icon: ListChecks, hint: 'Очередь и журналы' },
      { name: 'settings', label: 'Настройки', icon: Settings, hint: 'Тема и хранение данных' },
    ],
  },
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
      <span class="rail__logo" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M7 17L17 7" />
          <path d="M9 7h8v8" />
        </svg>
      </span>
      <span v-if="!collapsed" class="rail__brand-text">
        <strong>traider<span class="rail__dot">.</span></strong>
        <small class="u-muted">Рабочее пространство</small>
      </span>
    </RouterLink>

    <div class="rail__groups">
      <div v-for="group in GROUPS" :key="group.title" class="rail__group">
        <p v-if="!collapsed" class="rail__group-title">{{ group.title }}</p>
        <ul class="rail__list">
          <li v-for="item in group.items" :key="item.name">
            <RouterLink
              :to="{ name: item.name }"
              :class="['rail__link', { 'rail__link--active': isActive(item) }]"
              :aria-current="isActive(item) ? 'page' : undefined"
              :title="collapsed ? item.label : undefined"
            >
              <component :is="item.icon" :size="16" class="rail__icon" aria-hidden="true" />
              <span v-if="!collapsed" class="rail__label">{{ item.label }}</span>
              <span
                v-if="badgeFor(item)"
                class="rail__badge"
                :aria-label="`Активных задач: ${badgeFor(item)}`"
              >
                {{ badgeFor(item) }}
              </span>
              <span v-if="collapsed" class="u-visually-hidden">{{ item.label }}</span>
            </RouterLink>
          </li>
        </ul>
      </div>
    </div>

    <div class="rail__footer">
      <p v-if="!collapsed" class="rail__note u-muted">
        Локальное пространство<br />MOEX · виртуальная торговля
      </p>
    </div>
  </nav>
</template>

<style scoped>
.rail {
  display: flex;
  flex-direction: column;
  gap: 2px;
  height: 100%;
  padding: 16px 10px 12px;
  border-radius: 16px;
  overflow-y: auto;
  overflow-x: hidden;
}

.rail--collapsed {
  padding-inline: 8px;
  align-items: center;
}

.rail__brand {
  display: flex;
  align-items: center;
  gap: 10px;
  text-decoration: none;
  color: var(--text);
  padding: 2px 8px 20px;
  min-width: 0;
}

.rail__logo {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  flex-shrink: 0;
  border-radius: 10px;
  background: linear-gradient(145deg, #e1e6f0, #8595b0);
  color: #18202c;
  box-shadow:
    inset 0 1px 1px #ffffffcc,
    0 4px 12px #0003;
}

:root[data-theme='dark'] .rail__logo {
  background: linear-gradient(145deg, #2a3040, #1a1f29);
  color: #dbe4f0;
  box-shadow:
    inset 0 1px 1px #ffffff33,
    0 4px 12px #0006;
}

.rail__brand-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
  line-height: 1.15;
}

.rail__brand-text strong {
  font-size: 19px;
  font-weight: 700;
  letter-spacing: -0.7px;
  white-space: nowrap;
}

.rail__brand-text small {
  font-size: 9px;
  font-weight: 600;
  letter-spacing: 1.6px;
  white-space: nowrap;
}

.rail__dot {
  color: var(--primary);
}

.rail__groups {
  display: flex;
  flex-direction: column;
  width: 100%;
  min-width: 0;
}

.rail__group + .rail__group {
  margin-top: 12px;
}

.rail__group-title {
  font-size: 9px;
  font-weight: 600;
  letter-spacing: 1.2px;
  text-transform: uppercase;
  color: var(--muted);
  padding: 6px 10px 4px;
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
  gap: 9px;
  min-height: 36px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  border: 1px solid transparent;
  color: var(--muted);
  text-decoration: none;
  font-size: var(--font-14);
  font-weight: 450;
  position: relative;
  transition: background-color var(--dur) var(--ease), color var(--dur) var(--ease),
    border-color var(--dur) var(--ease);
}

.rail--collapsed .rail__link {
  justify-content: center;
  padding-inline: 0;
  min-height: 38px;
}

.rail__link:hover {
  background: var(--hover);
  color: var(--text);
}

.rail__link--active {
  background: var(--selected);
  border-color: var(--border);
  box-shadow: inset 0 1px 0 var(--glass-rim);
  color: var(--text);
  font-weight: 600;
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
  padding: 12px 10px 2px;
  border-top: 1px solid var(--border);
  width: 100%;
}

.rail__note {
  font-size: 10px;
  line-height: 1.5;
}

@media (max-width: 1023px) {
  .rail__label,
  .rail__brand-text,
  .rail__note,
  .rail__group-title {
    display: none;
  }

  .rail {
    padding-inline: 6px;
    align-items: center;
  }

  .rail__link {
    justify-content: center;
    padding-inline: 0;
    min-height: 38px;
  }

  .rail__group + .rail__group {
    margin-top: 8px;
    padding-top: 8px;
    border-top: 1px solid var(--border);
    width: 100%;
  }
}

@media (max-width: 599px) {
  .rail {
    display: none;
  }
}
</style>
