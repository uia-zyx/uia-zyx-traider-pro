<script setup lang="ts">
/**
 * Global tasks drawer. Shows every tracked background job with live progress from
 * SSE (`tasks` store) and offers cancel/resume/open.
 *
 * The drawer never invents progress: if the stream is silent it shows the last
 * known server value and flags the connection as degraded.
 */
import { computed, watch } from 'vue'
import { useRouter } from 'vue-router'
import Drawer from 'primevue/drawer'
import Button from 'primevue/button'
import Message from 'primevue/message'
import ProgressBar from 'primevue/progressbar'
import { CircleAlert, ExternalLink, RefreshCw, X } from 'lucide-vue-next'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import JobProgress from '@/components/domain/JobProgress.vue'
import { useTasksStore } from '@/stores/tasks'
import { useActiveJobs } from '@/api/queries'
import { useCancelJob } from '@/api/mutations'
import { formatAge } from '@/lib/format'
import { jobKindLabel, jobStageLabel } from '@/lib/jobKinds'
import type { Job } from '@/api/types'

const tasks = useTasksStore()
const router = useRouter()
const activeJobs = useActiveJobs()

const cancelJob = useCancelJob()

const visible = computed({
  get: () => tasks.drawerOpen,
  set: (value: boolean) => {
    if (value) tasks.openDrawer()
    else tasks.closeDrawer()
  },
})

/**
 * Active jobs first, newest last: the running job must not jump around the
 * list when SSE updates arrive and touch `updatedAt`. Without the stable
 * secondary key the drawer reorders on every progress event.
 */
const tracked = computed(() =>
  [...tasks.jobs].sort((a, b) => {
    const ar = a.job.status === 'running' || a.job.status === 'queued' ? 0 : 1
    const br = b.job.status === 'running' || b.job.status === 'queued' ? 0 : 1
    if (ar !== br) return ar - br
    return b.job.created_at.localeCompare(a.job.created_at)
  }),
)

const orphanActive = computed<Job[]>(() => {
  const trackedIds = new Set(tracked.value.map((entry) => entry.job.job_id))
  return (activeJobs.data.value?.items ?? []).filter((job) => !trackedIds.has(job.job_id))
})

const totalRunning = computed(() => tracked.value.filter((e) => e.job.status === 'running' || e.job.status === 'queued').length)

/** "1 активная", "2 активные", "5 активных" — no "1 активных". */
const runningLabel = computed(() => {
  const count = totalRunning.value
  if (count === 0) return ''
  const mod10 = count % 10
  const mod100 = count % 100
  if (mod10 === 1 && mod100 !== 11) return `${count} активная`
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return `${count} активные`
  return `${count} активных`
})

const streamDegraded = computed(() => tasks.streamHealth === 'polling' || tasks.streamHealth === 'reconnecting')

// Seed the store from the polling endpoint so a page reload keeps history, and
// attach an SSE stream to every still-running job.
watch(
  () => activeJobs.data.value?.items,
  (items) => {
    if (!items) return
    for (const job of items) {
      tasks.upsertJob(job)
      if (!job.terminal) tasks.track(job.job_id, job)
    }
  },
  { immediate: true },
)

function openJob(job: Job): void {
  void router.push({ name: 'jobs', query: { job: job.job_id } })
  tasks.closeDrawer()
}

function cancel(job: Job): void {
  cancelJob.mutate(
    { jobId: job.job_id },
    {
      onSuccess: (updated) => {
        tasks.upsertJob(updated)
        tasks.notifyInfo('Задача отменена', jobKindLabel(job.kind))
      },
      onError: (error) => {
        tasks.notifyError('Не удалось отменить задачу', error.message)
      },
    },
  )
}

function canCancel(job: Job): boolean {
  return job.status === 'queued' || job.status === 'running'
}

function isBusy(jobId: string): boolean {
  return cancelJob.isPending.value && cancelJob.variables.value?.jobId === jobId
}
</script>

<template>
  <Drawer
    v-model:visible="visible"
    position="right"
    :modal="true"
    class="tasks-drawer"
    :pt="{ root: { class: 'glass', 'aria-label': 'Активные задачи' } }"
  >
    <template #header>
      <div class="tasks-drawer__head">
        <h2 class="tasks-drawer__title">Задачи</h2>
        <span v-if="runningLabel" class="tasks-drawer__count u-muted u-tabular">{{ runningLabel }}</span>
      </div>
    </template>

    <div class="tasks-drawer__body">
      <Message v-if="streamDegraded" severity="warn" :closable="false" class="tasks-drawer__message">
        Поток событий недоступен — прогресс обновляется опросом раз в несколько секунд.
      </Message>

      <Message v-if="activeJobs.isError.value" severity="error" :closable="false" class="tasks-drawer__message">
        Не удалось загрузить активные задачи: {{ activeJobs.error.value?.message }}
        <Button label="Повторить" text size="small" @click="activeJobs.refetch()">
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
      </Message>

      <EmptyState
        v-if="tracked.length === 0 && orphanActive.length === 0 && !activeJobs.isPending.value"
        title="Активных задач нет"
        description="Обучение, загрузка данных и скрининг появляются здесь, пока выполняются."
        compact
      />

      <ul v-if="tracked.length > 0" class="tasks-drawer__list">
        <li v-for="entry in tracked" :key="entry.job.job_id" class="tasks-drawer__item">
          <div class="tasks-drawer__item-head">
            <div class="tasks-drawer__item-titles">
              <strong class="tasks-drawer__kind">{{ jobKindLabel(entry.job.kind) }}</strong>
              <code class="tasks-drawer__id u-mono">{{ entry.job.job_id.slice(0, 8) }}</code>
            </div>
            <StatusIndicator :status="entry.job.status" size="sm" />
          </div>

          <JobProgress :job="entry.job" compact />

          <p class="tasks-drawer__meta u-muted">
            <span class="tasks-drawer__meta-text">{{ entry.job.message || jobStageLabel(entry.job.stage) || '—' }}</span>
            <span>·</span>
            <span>{{ formatAge(entry.job.created_at) }}</span>
            <span v-if="entry.status === 'polling'" class="tasks-drawer__flag">
              <CircleAlert :size="11" aria-hidden="true" /> опрос
            </span>
          </p>

          <div class="tasks-drawer__actions">
            <Button
              label="Открыть"
              severity="secondary"
              size="small"
              @click="openJob(entry.job)"
            >
              <template #icon><ExternalLink :size="14" aria-hidden="true" /></template>
            </Button>
            <Button
              v-if="canCancel(entry.job)"
              label="Отменить"
              severity="danger"
              size="small"
              :loading="isBusy(entry.job.job_id)"
              @click="cancel(entry.job)"
            >
              <template #icon><X :size="14" aria-hidden="true" /></template>
            </Button>
          </div>
        </li>
      </ul>

      <div v-if="orphanActive.length > 0" class="tasks-drawer__orphans">
        <p class="u-muted tasks-drawer__orphan-note">
          Задачи на сервере, к которым не подключён поток:
        </p>
        <ul class="tasks-drawer__list">
          <li v-for="job in orphanActive" :key="job.job_id" class="tasks-drawer__item">
            <div class="tasks-drawer__item-head">
              <div class="tasks-drawer__item-titles">
                <strong class="tasks-drawer__kind">{{ jobKindLabel(job.kind) }}</strong>
                <code class="tasks-drawer__id u-mono">{{ job.job_id.slice(0, 8) }}</code>
              </div>
              <StatusIndicator :status="job.status" size="sm" />
            </div>
            <ProgressBar :value="Math.round(job.progress * 100)" :show-value="false" />
            <div class="tasks-drawer__actions">
              <Button label="Подключить" severity="secondary" size="small" @click="tasks.track(job.job_id, job)">
                <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
              </Button>
              <Button label="Открыть" text size="small" @click="openJob(job)" />
            </div>
          </li>
        </ul>
      </div>
    </div>

    <template #footer>
      <div class="tasks-drawer__footer">
        <Button
          label="Завершённые"
          severity="secondary"
          text
          size="small"
          @click="tasks.clearFinished()"
        />
        <Button
          label="Все задачи"
          severity="secondary"
          size="small"
          @click="
            () => {
              void router.push({ name: 'jobs' })
              tasks.closeDrawer()
            }
          "
        />
      </div>
    </template>
  </Drawer>
</template>

<style scoped>
.tasks-drawer__head {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
}

.tasks-drawer__title {
  font-size: var(--font-16);
  font-weight: 600;
}

.tasks-drawer__count {
  font-size: var(--font-12);
}

.tasks-drawer__body {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  min-width: 0;
}

.tasks-drawer__message {
  font-size: var(--font-12);
}

.tasks-drawer__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.tasks-drawer__item {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  min-width: 0;
}

.tasks-drawer__item-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-2);
}

.tasks-drawer__item-titles {
  display: flex;
  align-items: baseline;
  gap: var(--space-2);
  min-width: 0;
}

.tasks-drawer__kind {
  font-size: var(--font-14);
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tasks-drawer__id {
  font-size: 10px;
  color: var(--muted);
}

.tasks-drawer__meta {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  flex-wrap: nowrap;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
}

.tasks-drawer__meta-text {
  overflow: hidden;
  text-overflow: ellipsis;
  min-width: 0;
}

.tasks-drawer__flag {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  color: var(--warning);
}

.tasks-drawer__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
}

.tasks-drawer__orphans {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  border-top: 1px solid var(--border);
  padding-top: var(--space-3);
}

.tasks-drawer__orphan-note {
  font-size: 11px;
}

.tasks-drawer__footer {
  display: flex;
  justify-content: space-between;
  gap: var(--space-2);
}

.tasks-drawer :deep(.p-drawer) {
  width: min(420px, 100vw);
}
</style>
