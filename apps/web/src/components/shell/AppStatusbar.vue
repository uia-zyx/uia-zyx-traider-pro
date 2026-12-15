<script setup lang="ts">
/**
 * Bottom status bar (28px). Shows the persistent, ambient facts a trading UI must
 * never hide: selected account, dataset, market clock, stream health, mode.
 *
 * It only reads; every value is a link to the screen where it can be changed.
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
  if (account.value) return account.value.name
  return 'счёт не выбран'
})

const accountKind = computed(() => {
  const kind = account.value?.kind
  if (kind === 'paper') return 'виртуальный'
  if (kind === 'registry') {
    return account.value?.registry_kind === 'bcs' ? 'реестр БКС' : 'реестр'
  }
  return ''
})

const marketStatusLabel = computed(() => {
  const status = market.data.value?.status
  if (!status) return 'статус неизвестен'
  if (status === 'ok') return 'данные актуальны'
  if (status === 'stale') return 'данные устарели'
  return status
})

const marketStatusTitle = computed(() => {
  const value = market.data.value
  if (!value) return 'Статус рыночных данных'
  const reasons = value.reasons?.length ? `; причины: ${value.reasons.join(', ')}` : ''
  return `Статус рыночных данных: ${value.status}${reasons}`
})

const catalogTag = computed(() => {
  const catalog = market.data.value?.catalog
  if (!catalog) return ''
  const pieces: string[] = []
  if (typeof catalog.instruments === 'number') pieces.push(`${catalog.instruments} инстр.`)
  if (catalog.updated_at) pieces.push(`обн. ${formatShortTime(catalog.updated_at)}`)
  return pieces.join(' · ')
})

const marketClock = computed(
  () => market.data.value?.last_closed_bar_at ?? market.data.value?.catalog.updated_at ?? null,
)

const marketClockLabel = computed(() =>
  market.data.value?.last_closed_bar_at ? 'последний закрытый бар' : 'каталог обновлён',
)

const datasetLabel = computed(() => {
  const id = context.manifestId
  return id ? `набор ${id.slice(0, 8)}` : 'набор не выбран'
})

const modeLabel = computed(() => (context.mode === 'replay' ? 'replay' : 'paper'))
const runningLabel = computed(() =>
  tasks.runningCount > 0 ? `${tasks.runningCount} задач` : 'нет активных задач',
)
</script>

<template>
  <footer class="statusbar" aria-label="Строка состояния">
    <div class="statusbar__group">
      <RouterLink :to="{ name: 'accounts' }" class="statusbar__item" :title="'Выбрать счёт'">
        <span class="statusbar__key">счёт</span>
        <span class="statusbar__value">{{ accountLabel }}</span>
        <span v-if="accountKind" class="statusbar__tag">{{ accountKind }}</span>
      </RouterLink>

      <RouterLink :to="{ name: 'data' }" class="statusbar__item" title="Выбрать набор данных">
        <span class="statusbar__key">данные</span>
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
        <span v-if="catalogTag" class="statusbar__tag">{{ catalogTag }}</span>
      </span>

      <span v-if="marketClock" class="statusbar__item" :title="marketClockLabel">
        <Clock :size="11" aria-hidden="true" />
        <span class="statusbar__value u-tabular">{{ formatShortTime(marketClock) }}</span>
        <span class="statusbar__key">{{ formatMsckZoneLabel() }}</span>
      </span>

      <RouterLink :to="{ name: 'jobs' }" class="statusbar__item" title="Открыть очередь задач">
        <span class="statusbar__key">задачи</span>
        <span class="statusbar__value">{{ runningLabel }}</span>
      </RouterLink>

      <ConnectionStatus />

      <span class="statusbar__env u-muted">локально · live-торговля выключена</span>
    </div>
  </footer>
</template>

<style scoped>
.statusbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  height: var(--statusbar-h);
  padding-inline: var(--space-3);
  border-top: 1px solid var(--border);
  background: var(--surface);
  font-size: 11px;
  color: var(--muted);
  overflow: hidden;
}

.statusbar__group {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
  overflow: hidden;
}

.statusbar__group--right {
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
  max-width: 22ch;
  overflow: hidden;
  text-overflow: ellipsis;
}

.statusbar__tag {
  padding: 0 4px;
  border-radius: 3px;
  background: var(--hover);
  font-size: 9px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.statusbar__env {
  white-space: nowrap;
}

@media (max-width: 1199px) {
  .statusbar__env {
    display: none;
  }
}

@media (max-width: 1023px) {
  .statusbar__item:nth-child(2),
  .statusbar__item:nth-child(3) {
    display: none;
  }
}

@media (max-width: 767px) {
  .statusbar {
    display: none;
  }
}
</style>
