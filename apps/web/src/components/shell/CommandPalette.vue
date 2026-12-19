<script setup lang="ts">
/**
 * Command palette (⌘K / Ctrl+K).
 *
 * Navigation-only: it never *runs* a mutation. Actions that would create or
 * change server state are exposed as navigations that pre-fill a form, so the
 * user still confirms inside the screen that owns the contract.
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Dialog } from '@/components/design'
import { Search, CornerDownRight, ArrowUp, ArrowDown } from 'lucide-vue-next'
import { useAccounts, useModels, useDatasets } from '@/api/queries'
import { useContextStore } from '@/stores/context'
import { usePreferencesStore } from '@/stores/preferences'
import { formatDateTime } from '@/lib/format'
import type { RouteLocationRaw } from 'vue-router'

interface Command {
  id: string
  label: string
  hint: string
  group: string
  to: RouteLocationRaw
  /** Extra work after navigation (e.g. switching theme). */
  run?: () => void
}

const router = useRouter()
const context = useContextStore()
const preferences = usePreferencesStore()

const accounts = useAccounts()
const models = useModels()
const datasets = useDatasets()

const visible = ref(false)
const query = ref('')
const activeIndex = ref(0)
const inputRef = ref<HTMLInputElement | null>(null)

const NAV_COMMANDS: Command[] = [
  { id: 'nav-overview', label: 'Обзор', hint: 'Состояние рынка и задач', group: 'Экраны', to: { name: 'overview' } },
  { id: 'nav-screener', label: 'Скринер', hint: 'Отбор акций MOEX', group: 'Экраны', to: { name: 'screener' } },
  { id: 'nav-reports', label: 'Отчёты', hint: 'Результаты и выгрузка', group: 'Экраны', to: { name: 'reports' } },
  { id: 'nav-lab', label: 'Лаборатория', hint: 'Обучение моделей', group: 'Экраны', to: { name: 'lab' } },
  { id: 'nav-models', label: 'Модели', hint: 'Сравнение и допуск', group: 'Экраны', to: { name: 'models' } },
  { id: 'nav-simulations', label: 'Симуляции', hint: 'Повтор истории без будущего', group: 'Экраны', to: { name: 'simulations' } },
  { id: 'nav-terminal', label: 'Терминал', hint: 'График и заявки', group: 'Экраны', to: { name: 'terminal' } },
  { id: 'nav-accounts', label: 'Счета', hint: 'Виртуальные счета', group: 'Экраны', to: { name: 'accounts' } },
  { id: 'nav-data', label: 'Данные', hint: 'Загрузка и покрытие', group: 'Экраны', to: { name: 'data' } },
  { id: 'nav-jobs', label: 'Задачи', hint: 'Очередь и журналы', group: 'Экраны', to: { name: 'jobs' } },
  { id: 'nav-settings', label: 'Настройки', hint: 'Тема и хранение данных', group: 'Экраны', to: { name: 'settings' } },
]

const PREFERENCE_COMMANDS: Command[] = [
  {
    id: 'theme-light',
    label: 'Светлая тема',
    hint: 'Переключить оформление',
    group: 'Оформление',
    to: { name: 'settings' },
    run: () => preferences.setThemeMode('light'),
  },
  {
    id: 'theme-dark',
    label: 'Тёмная тема',
    hint: 'Переключить оформление',
    group: 'Оформление',
    to: { name: 'settings' },
    run: () => preferences.setThemeMode('dark'),
  },
  {
    id: 'theme-system',
    label: 'Тема как в системе',
    hint: 'Следовать настройке ОС',
    group: 'Оформление',
    to: { name: 'settings' },
    run: () => preferences.setThemeMode('system'),
  },
  {
    id: 'density-compact',
    label: 'Компактная плотность',
    hint: 'Больше строк на экране',
    group: 'Оформление',
    to: { name: 'settings' },
    run: () => preferences.setDensity('compact'),
  },
  {
    id: 'density-comfortable',
    label: 'Комфортная плотность',
    hint: 'Крупнее элементы',
    group: 'Оформление',
    to: { name: 'settings' },
    run: () => preferences.setDensity('comfortable'),
  },
]

/** Russian names for model statuses shown in the command hint. */
const STATUS_TEXT: Record<string, string> = {
  candidate: 'кандидат',
  validated: 'проверена',
  rejected: 'отклонена',
  approved_paper: 'допущена к виртуальной торговле',
  paper_champion: 'ведущая модель',
  suspended: 'приостановлена',
}

function statusText(status: string): string {
  return STATUS_TEXT[status] ?? status
}

const dynamicCommands = computed<Command[]>(() => {  const items: Command[] = []

  // Only the single working virtual account may become the trading context.
  // A registry / broker account is read-only and separate.
  const paperAccounts = (accounts.data.value?.items ?? []).filter(
    (account) => account.kind === 'paper' && account.status !== 'closed',
  )
  const primaryPaper =
    paperAccounts.find((account) => account.name === 'Виртуальный счёт') ??
    paperAccounts[0] ??
    null
  for (const account of primaryPaper ? [primaryPaper] : []) {
    items.push({
      id: `account-${account.account_id}`,
      label: `Счёт: ${account.name}`,
      hint: 'виртуальный счёт',
      group: 'Счета',
      to: { name: 'terminal' },
      run: () => context.setAccountId(account.account_id),
    })
  }

  for (const model of models.data.value?.items ?? []) {
    items.push({
      id: `model-${model.model_id}`,
      label: `Модель: ${model.name}`,
      hint: `${model.algorithm} · ${statusText(model.status)}`,
      group: 'Модели',
      to: { name: 'models', query: { model: model.model_id } },
    })
  }

  for (const dataset of datasets.data.value ?? []) {
    items.push({
      id: `dataset-${dataset.manifest_id}`,
      label: `Набор: ${dataset.name || `${formatDateTime(dataset.updated_at)} · ${dataset.interval_min} мин`}`,
      hint: `${dataset.bar_count} баров · ${dataset.interval_min} мин`,
      group: 'Данные',
      to: { name: 'data' },
      run: () => context.setManifestId(dataset.manifest_id),
    })
  }

  return items
})

const allCommands = computed<Command[]>(() => [
  ...NAV_COMMANDS,
  ...PREFERENCE_COMMANDS,
  ...dynamicCommands.value,
])

const filtered = computed<Command[]>(() => {
  const needle = query.value.trim().toLowerCase()
  if (!needle) return allCommands.value.slice(0, 14)
  return allCommands.value
    .filter(
      (command) =>
        command.label.toLowerCase().includes(needle) ||
        command.hint.toLowerCase().includes(needle) ||
        command.group.toLowerCase().includes(needle),
    )
    .slice(0, 20)
})

/** Group headers in display order. */
const grouped = computed(() => {
  const map = new Map<string, Command[]>()
  for (const command of filtered.value) {
    const list = map.get(command.group) ?? []
    list.push(command)
    map.set(command.group, list)
  }
  return [...map.entries()]
})

watch(filtered, () => {
  activeIndex.value = 0
})

function open(): void {
  visible.value = true
  query.value = ''
  activeIndex.value = 0
  void nextTick(() => inputRef.value?.focus())
}

function close(): void {
  visible.value = false
}

function select(command: Command | undefined): void {
  if (!command) return
  close()
  command.run?.()
  void router.push(command.to)
}

function move(delta: number): void {
  const size = filtered.value.length
  if (size === 0) return
  activeIndex.value = (activeIndex.value + delta + size) % size
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'ArrowDown') {
    event.preventDefault()
    move(1)
    return
  }
  if (event.key === 'ArrowUp') {
    event.preventDefault()
    move(-1)
    return
  }
  if (event.key === 'Enter') {
    event.preventDefault()
    select(filtered.value[activeIndex.value])
  }
}

function onGlobalKeydown(event: KeyboardEvent): void {
  const isPaletteKey = (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k'
  if (isPaletteKey) {
    event.preventDefault()
    open()
  }
}

function onOpenRequest(): void {
  open()
}

onMounted(() => {
  window.addEventListener('keydown', onGlobalKeydown)
  window.addEventListener('traider:open-command-palette', onOpenRequest)
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', onGlobalKeydown)
  window.removeEventListener('traider:open-command-palette', onOpenRequest)
})

/** Flat list of ids, used to map a hovered item back to its keyboard position. */
const flatIndex = computed(() => filtered.value.map((command) => command.id))
</script>

<template>
  <Dialog
    v-model:visible="visible"
    :show-header="false"
    modal
    :dismissable-mask="true"
    :style="{ width: 'min(560px, 92vw)' }"
    content-class="palette"
    @hide="query = ''"
  >
    <div class="palette__inner">
      <div class="palette__search">
        <Search :size="16" aria-hidden="true" />
        <input
          ref="inputRef"
          v-model="query"
          type="text"
          class="palette__input"
          placeholder="Экран, счёт, модель, набор данных…"
          aria-label="Поиск по приложению"
          autocomplete="off"
          @keydown="onKeydown"
        />
      </div>

      <div class="palette__list" role="listbox" aria-label="Результаты поиска">
        <p v-if="filtered.length === 0" class="palette__empty u-muted">
          Ничего не найдено. Попробуйте другое название экрана или сущности.
        </p>

        <template v-for="[group, commands] in grouped" :key="group">
          <p class="palette__group">{{ group }}</p>
          <button
            v-for="command in commands"
            :key="command.id"
            type="button"
            role="option"
            :aria-selected="filtered[activeIndex]?.id === command.id"
            :class="['palette__item', { 'palette__item--active': filtered[activeIndex]?.id === command.id }]"
            @click="select(command)"
            @mouseenter="activeIndex = flatIndex.indexOf(command.id)"
          >
            <CornerDownRight :size="14" aria-hidden="true" class="palette__item-icon" />
            <span class="palette__item-label">{{ command.label }}</span>
            <span class="palette__item-hint u-muted">{{ command.hint }}</span>
          </button>
        </template>
      </div>

      <div class="palette__footer u-muted">
        <span class="palette__key"><ArrowUp :size="11" aria-hidden="true" /><ArrowDown :size="11" aria-hidden="true" /> навигация</span>
        <span class="palette__key"><kbd>Enter</kbd> открыть</span>
        <span class="palette__key"><kbd>Esc</kbd> закрыть</span>
      </div>
    </div>
  </Dialog>
</template>

<style scoped>
.palette__inner {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.palette__search {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: var(--space-3);
  border-bottom: 1px solid var(--border);
  color: var(--muted);
}

.palette__input {
  flex: 1 1 auto;
  min-width: 0;
  border: 0;
  background: transparent;
  color: var(--text);
  font: inherit;
  font-size: var(--font-14);
  outline: none;
}

.palette__list {
  max-height: min(52dvh, 420px);
  overflow-y: auto;
  padding: var(--space-2);
}

.palette__group {
  font-size: 10px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--muted);
  padding: var(--space-2) var(--space-2) var(--space-1);
}

.palette__item {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  width: 100%;
  min-height: var(--control-md);
  padding: var(--space-2);
  border: 0;
  border-radius: var(--radius-md);
  background: transparent;
  text-align: left;
  cursor: pointer;
  min-width: 0;
}

.palette__item--active {
  background: var(--selected);
}

.palette__item-icon {
  flex-shrink: 0;
  color: var(--muted);
}

.palette__item-label {
  font-size: var(--font-14);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.palette__item-hint {
  margin-inline-start: auto;
  font-size: 11px;
  flex-shrink: 0;
  max-width: 40%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.palette__empty {
  padding: var(--space-6) var(--space-3);
  text-align: center;
  font-size: var(--font-12);
}

.palette__footer {
  display: flex;
  gap: var(--space-4);
  padding: var(--space-2) var(--space-3);
  border-top: 1px solid var(--border);
  font-size: 10px;
  flex-wrap: wrap;
}

.palette__key {
  display: inline-flex;
  align-items: center;
  gap: 3px;
}

.palette__key kbd {
  border: 1px solid var(--border);
  border-radius: 3px;
  padding: 0 4px;
  font-size: 10px;
}
</style>
