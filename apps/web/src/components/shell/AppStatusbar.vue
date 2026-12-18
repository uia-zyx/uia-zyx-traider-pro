<script setup lang="ts">
/**
 * Нижняя строка состояния (Obsidian Pro): тонкая стеклянная полоса 28px.
 * Показывает постоянные факты, которые трейдеру нельзя прятать: выбранный счёт,
 * набор данных, режим, статус MOEX, время последнего бара, задачи и соединение.
 */
import { computed } from 'vue'
import { RouterLink } from 'vue-router'
import { Clock } from 'lucide-vue-next'
import ConnectionStatus from '@/components/ui/ConnectionStatus.vue'
import { useContextStore } from '@/stores/context'
import { useAccounts, useMarketStatus } from '@/api/queries'
import { useTasksStore } from '@/stores/tasks'
import { formatShortTime, formatMsckZoneLabel } from '@/lib/format'

const context = useContextStore()
const tasks = useTasksStore()
const accounts = useAccounts()
const market = useMarketStatus({ refetchInterval: 60_000 })

const account = computed(() => {
  const items = accounts.data.value?.items ?? []
  return items.find((item) => item.account_id === context.accountId) ?? null
})

const accountLabel = computed(() => {
  if (accounts.isPending.value) return 'загрузка…'
  if (account.value?.kind === 'paper') return 'Счёт 1'
  if (account.value) return account.value.name
  return 'не выбран'
})

const accountKind = computed(() => {
  const kind = account.value?.kind
  if (kind === 'paper') return 'виртуальный'
  if (kind === 'registry') {
    return account.value?.registry_kind === 'bcs' ? 'счёт БКС' : 'реестр'
  }
  return ''
})

const marketStatusLabel = computed(() => {
  const status = market.data.value?.status
  if (!status) return 'статус неизвестен'
  if (status === 'ok') return 'актуальны'
  if (status === 'stale') return 'устарели'
  return status
})

const marketStatusTitle = computed(() => {
  const value = market.data.value
  if (!value) return 'Статус рыночных данных'
  const reasons = value.reasons?.length ? `; причины: ${value.reasons.join(', ')}` : ''
  return `Статус рыночных данных: ${marketStatusLabel.value}${reasons}`
})

const marketClock = computed(
  () => market.data.value?.last_closed_bar_at ?? market.data.value?.catalog.updated_at ?? null,
)

const marketClockLabel = computed(() =>
  market.data.value?.last_closed_bar_at ? 'Последний закрытый бар' : 'Каталог обновлён',
)

const datasetLabel = computed(() => (context.manifestId ? 'выбран' : 'не выбран'))

const datasetTitle = computed(() =>
  context.manifestId ? 'Открыть выбранный набор данных' : 'Набор данных не выбран',
)

const modeLabel = computed(() =>
  context.mode === 'replay' ? 'повтор истории' : 'виртуальная торговля',
)
const runningLabel = computed(() =>
  tasks.runningCount > 0 ? `${tasks.runningCount}` : 'нет',
)
const runningTitle = computed(() =>
  tasks.runningCount > 0 ? `Активных задач: ${tasks.runningCount}` : 'Активных задач нет',
)
</script>

<template>
  <footer class="statusbar" aria-label="Строка состояния">
    <div class="statusbar__group">
      <RouterLink :to="{ name: 'accounts' }" class="statusbar__item" title="Выбрать счёт">
        <span class="statusbar__key">счёт</span>
        <span class="statusbar__value">{{ accountLabel }}</span>
        <span v-if="accountKind" class="statusbar__tag">{{ accountKind }}</span>
      </RouterLink>

      <RouterLink :to="{ name: 'data' }" class="statusbar__item" :title="datasetTitle">
        <span class="statusbar__key">набор</span>
        <span class="statusbar__value">{{ datasetLabel }}</span>
      </RouterLink>

      <RouterLink :to="{ name: 'terminal' }" class="statusbar__item" title="Режим торговли">
        <span class="statusbar__key">режим</span>
        <span class="statusbar__value">{{ modeLabel }}</span>
      </RouterLink>
    </div>

    <div class="statusbar__group statusbar__group--right">
      <span class="statusbar__item" :title="marketStatusTitle">
        <span class="statusbar__key">MOEX</span>
        <span class="statusbar__value">{{ marketStatusLabel }}</span>
      </span>

      <span v-if="marketClock" class="statusbar__item" :title="marketClockLabel">
        <Clock :size="11" aria-hidden="true" />
        <span class="statusbar__value u-tabular">{{ formatShortTime(marketClock) }}</span>
        <span class="statusbar__key">{{ formatMsckZoneLabel() }}</span>
      </span>

      <RouterLink :to="{ name: 'jobs' }" class="statusbar__item" :title="runningTitle">
        <span class="statusbar__key">задачи</span>
        <span class="statusbar__value">{{ runningLabel }}</span>
      </RouterLink>

      <ConnectionStatus />
    </div>
  </footer>
</template>

<style scoped>
.statusbar {
  display: flex;
  align-items: center;
  gap: 10px;
  height: var(--statusbar-h);
  padding-inline: 12px;
  font-size: 10.5px;
  color: var(--muted);
  overflow: hidden;
  border-radius: 10px;
  background: var(--glass);
  border: 1px solid var(--border);
  box-shadow: inset 0 1px 0 var(--glass-rim);
  backdrop-filter: blur(var(--blur)) saturate(var(--saturate));
  -webkit-backdrop-filter: blur(var(--blur)) saturate(var(--saturate));
}

:root[data-glass='off'] .statusbar {
  background: var(--surface);
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
}

.statusbar__group {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  flex: 0 1 auto;
  overflow: hidden;
}

.statusbar__group--right {
  margin-inline-start: auto;
  flex: 1 1 auto;
  justify-content: flex-end;
}

.statusbar__item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  color: inherit;
  text-decoration: none;
  white-space: nowrap;
  min-width: 0;
}

a.statusbar__item:hover .statusbar__value {
  color: var(--primary);
  text-decoration: underline;
}

.statusbar__key {
  color: var(--muted);
  text-transform: lowercase;
}

.statusbar__value {
  color: var(--text);
  font-weight: 500;
  max-width: 18ch;
  overflow: hidden;
  text-overflow: ellipsis;
}

.statusbar__tag {
  padding: 0 5px;
  border-radius: 5px;
  background: var(--hover);
  font-size: 9px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
  flex-shrink: 0;
}

@media (max-width: 1100px) {
  .statusbar__tag {
    display: none;
  }
}

@media (max-width: 900px) {
  .statusbar__group:first-child .statusbar__item:nth-child(2),
  .statusbar__group:first-child .statusbar__item:nth-child(3) {
    display: none;
  }
}

@media (max-width: 767px) {
  .statusbar {
    display: none;
  }
}
</style>
