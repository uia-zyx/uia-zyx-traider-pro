<script setup lang="ts">
/**
 * Deployments.
 *
 * A deployment connects a model to an account, but nothing here trades: the
 * backend reports ``automatic_worker: false`` and creates outbox *intents* only.
 * The screen therefore never shows a running bot — a deployment in ``running``
 * without a worker is stated as «Ожидает исполнителя», which is the honest
 * reading of the API. Live trading is unavailable by construction.
 *
 * States: skeleton while loading, RetryPanel on error, EmptyState when nothing
 * exists — never a fabricated table.
 */
import { computed } from 'vue'
import Button from 'primevue/button'
import Tag from 'primevue/tag'
import { BotOff, RefreshCw, Rocket } from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { useDeployments } from '@/api/queries'
import { formatDateTime } from '@/lib/format'

const deployments = useDeployments()

const workerAvailable = computed(() => {
  const flag = deployments.data.value?.automatic_worker
  // A record-shaped payload carries the flag inside; a missing flag is "no".
  if (flag && typeof flag === 'object') {
    return Boolean((flag as Record<string, unknown>).automatic_worker)
  }
  return Boolean(flag)
})

const note = computed(() => {
  const payload = deployments.data.value
  if (payload?.note) return payload.note
  return 'Автоматического воркера нет: развёртывание не запускает торговлю само.'
})

const rows = computed(() => deployments.data.value?.items ?? [])

/** What the operator is actually looking at, in plain words. */
function stateLabel(status: string): string {
  switch (status) {
    case 'draft':
      return 'Черновик'
    case 'validated':
      return 'Проверено'
    case 'running':
      return workerAvailable.value ? 'Работает' : 'Ожидает исполнителя'
    case 'paused':
      return 'Приостановлено'
    case 'stopped':
      return 'Остановлено'
    default:
      return status
  }
}

function stateTone(status: string): string {
  if (status === 'stopped') return 'negative'
  if (status === 'paused') return 'warning'
  if (status === 'running') return workerAvailable.value ? 'positive' : 'warning'
  if (status === 'validated') return 'positive'
  return 'idle'
}

function positionMode(row: { config?: Record<string, unknown> }): string {
  const config = row.config ?? {}
  const allowShort = Boolean(config.allow_short)
  const allowLeverage = Boolean(config.allow_leverage)
  if (allowLeverage) return 'Плечо включено'
  return allowShort ? 'Длинные и короткие' : 'Только длинные'
}
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Виртуальная торговля</p>
        <h1>Развёртывания</h1>
        <p class="page-head__lead">
          Модель, счёт и набор в одном контуре. Исполнитель решений отсутствует,
          реальная торговля закрыта.
        </p>
      </div>
      <div class="page-head__actions">
        <Button
          label="Обновить"
          severity="secondary"
          size="small"
          :loading="deployments.isFetching.value"
          @click="deployments.refetch()"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <GlassPanel label="Состояние исполнителя">
      <div class="worker">
        <StatusIndicator
          :status="workerAvailable ? 'ok' : 'warning'"
          :label="workerAvailable ? 'Исполнитель доступен' : 'Ожидает исполнителя'"
        />
        <p class="u-muted">{{ note }}</p>
        <p class="u-muted worker__limit">
          Реальная торговля недоступна: заявки создаются как намерения в очереди,
          а не отправляются брокеру.
        </p>
      </div>
    </GlassPanel>

    <RetryPanel
      v-if="deployments.isError.value"
      :error="deployments.error.value"
      title="Развёртывания недоступны"
      @retry="deployments.refetch()"
    />
    <GlassPanel v-else-if="deployments.isPending.value" label="Развёртывания">
      <SkeletonBlock :lines="6" />
    </GlassPanel>

    <GlassPanel v-else-if="rows.length === 0" label="Развёртывания">
      <EmptyState
        title="Развёртываний пока нет"
        description="Свяжите проверенную модель со счётом и набором инструментов, чтобы подготовить виртуальный контур."
      >
        <RouterLink to="/models" class="empty__link">
          <Rocket :size="14" aria-hidden="true" />
          Перейти к моделям
        </RouterLink>
      </EmptyState>
    </GlassPanel>

    <GlassPanel v-else label="Развёртывания">
      <ul class="deployments">
        <li
          v-for="row in rows"
          :key="row.deployment_id"
          class="deployments__row"
          :data-testid="`deployment-${row.deployment_id}`"
        >
          <div class="deployments__main">
            <p class="deployments__name">{{ row.name }}</p>
            <p class="u-muted deployments__meta">
              модель {{ row.model_id }}
              <template v-if="row.account_id"> · счёт {{ row.account_id }}</template>
              <template v-if="row.universe_id"> · набор {{ row.universe_id }}</template>
            </p>
          </div>

          <Tag
            :value="stateLabel(row.status)"
            :severity="stateTone(row.status) === 'warning' ? 'warn' : undefined"
          />

          <dl class="deployments__facts">
            <div>
              <dt>Позиции</dt>
              <dd>{{ positionMode(row) }}</dd>
            </div>
            <div>
              <dt>Профиль риска</dt>
              <dd>{{ row.risk_profile_id ?? '—' }}</dd>
            </div>
            <div>
              <dt>Обновлено</dt>
              <dd>{{ formatDateTime(row.updated_at) }}</dd>
            </div>
          </dl>

          <p
            v-if="row.status === 'running' && !workerAvailable"
            class="deployments__hint u-muted"
          >
            <BotOff :size="12" aria-hidden="true" />
            Кнопка «запущено» отмечает намерение, но решений никто не подаёт: воркера
            нет.
          </p>
        </li>
      </ul>
    </GlassPanel>
  </div>
</template>

<style scoped>
.worker {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.worker__limit {
  font-size: 11px;
  line-height: 1.5;
}

.deployments {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.deployments__row {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  padding: var(--space-3);
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: var(--space-2) var(--space-3);
  align-items: start;
}

@media (max-width: 720px) {
  .deployments__row {
    grid-template-columns: minmax(0, 1fr);
  }
}

.deployments__name {
  margin: 0;
  font-weight: 600;
  font-size: var(--font-13);
}

.deployments__meta {
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
  word-break: break-word;
}

.deployments__facts {
  margin: 0;
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-2);
  font-size: 11px;
}

@media (max-width: 720px) {
  .deployments__facts {
    grid-template-columns: minmax(0, 1fr);
  }
}

.deployments__facts dt {
  color: var(--muted);
  margin: 0;
}

.deployments__facts dd {
  margin: 0;
  font-weight: 600;
}

.deployments__hint {
  grid-column: 1 / -1;
  margin: 0;
  font-size: 11px;
  line-height: 1.5;
  display: flex;
  align-items: center;
  gap: 6px;
}

.empty__link {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: var(--font-12);
  color: var(--primary);
}
</style>
