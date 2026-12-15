<script setup lang="ts">
/**
 * Jobs (задачи).
 *
 * A full-page view over the same job queue the drawer shows. The drawer is for
 * glancing at progress; this page is for investigating a failure: the full log,
 * the job's request/result/error payloads and the SSE cursor.
 */
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import Button from 'primevue/button'
import Select from 'primevue/select'
import DataTable from 'primevue/datatable'
import Column from 'primevue/column'
import Tabs from 'primevue/tabs'
import TabList from 'primevue/tablist'
import Tab from 'primevue/tab'
import TabPanels from 'primevue/tabpanels'
import TabPanel from 'primevue/tabpanel'
import Message from 'primevue/message'
import { useConfirm } from 'primevue/useconfirm'
import {
  RefreshCw,
  Ban,
  RotateCcw,
  Trash2,
  Clock,
  Copy,
  Check,
  Activity,
} from 'lucide-vue-next'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import FreshnessIndicator from '@/components/ui/FreshnessIndicator.vue'
import JobProgress from '@/components/domain/JobProgress.vue'
import { useJob, useJobLogs, useJobs } from '@/api/queries'
import { useCancelJob, useDeleteJob, useResumeJob } from '@/api/mutations'
import { useTasksStore, isTerminal } from '@/stores/tasks'
import { ApiError } from '@/api/client'
import { activeSubscriptions } from '@/api/sse'
import {
  durationBetween,
  formatDateTime,
  formatDuration,
  formatTime,
} from '@/lib/format'
import type { Job } from '@/api/types'

const route = useRoute()
const router = useRouter()
const tasks = useTasksStore()
const confirm = useConfirm()

const jobs = useJobs({ limit: 100 })

/* ---------------------------------------------------------------- filters */

const STATUS_FILTERS = [
  { label: 'Все статусы', value: null as string | null },
  { label: 'В очереди', value: 'queued' },
  { label: 'Выполняются', value: 'running' },
  { label: 'Успешно', value: 'succeeded' },
  { label: 'Ошибка', value: 'failed' },
  { label: 'Отменены', value: 'cancelled' },
  { label: 'Прерваны', value: 'interrupted' },
]

const statusFilter = ref<string | null>(null)

/** Human-readable names for the server job kinds. */
const JOB_KIND_LABELS: Record<string, string> = {
  train_experiment: 'Обучение модели',
  screener_run: 'Скрининг',
  data_sync: 'Синхронизация данных',
  market_discovery: 'Обновление справочника',
  replay_session: 'Воспроизведение',
  feature_warmup: 'Прогрев признаков',
  backtest: 'Бэктест',
}

function jobKindLabel(kind: string): string {
  return JOB_KIND_LABELS[kind] ?? kind
}

const filteredJobs = computed(() => {
  const items = jobs.data.value?.items ?? []
  if (!statusFilter.value) return items
  return items.filter((job) => job.status === statusFilter.value)
})

/* --------------------------------------------------------------- selection */

const selectedId = ref<string | null>(null)

watch(
  () => route.query.job,
  (value) => {
    if (typeof value === 'string' && value.length > 0) selectedId.value = value
  },
  { immediate: true },
)

watch(
  () => jobs.data.value?.items,
  (items) => {
    if (!items || items.length === 0) return
    if (selectedId.value && items.some((job) => job.job_id === selectedId.value)) return
    const running = items.find((job) => job.status === 'running' || job.status === 'queued')
    selectedId.value = running?.job_id ?? items[0]?.job_id ?? null
  },
  { immediate: true },
)

const selectedIdRef = computed(() => selectedId.value)
const selectedJob = useJob(selectedIdRef, { refetchInterval: 4000 })
const selectedLogs = useJobLogs(selectedIdRef)

function selectJob(job: Job): void {
  selectedId.value = job.job_id
  void router.replace({ name: 'jobs', query: { job: job.job_id } })
}

const currentJob = computed<Job | null>(
  () => jobs.data.value?.items?.find((job) => job.job_id === selectedId.value) ?? selectedJob.data.value ?? null,
)

/* --------------------------------------------------------------- actions */

const cancelJob = useCancelJob()
const resumeJob = useResumeJob()
const deleteJob = useDeleteJob()

const actionError = ref<ApiError | null>(null)
const actionNotice = ref('')

function requestCancel(): void {
  const job = currentJob.value
  if (!job) return
  confirm.require({
    header: 'Отменить задачу',
    message: `Отменить задачу ${job.kind}? Уже выполненные шаги останутся в журнале.`,
    icon: 'pi pi-exclamation-triangle',
    rejectLabel: 'Оставить',
    acceptLabel: 'Отменить задачу',
    acceptClass: 'p-button-danger',
    accept: () => {
      actionError.value = null
      cancelJob.mutate(
        { jobId: job.job_id },
        {
          onSuccess: () => {
            actionNotice.value = 'Запрошена отмена задачи.'
            void jobs.refetch()
          },
          onError: (error) => {
            actionError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
          },
        },
      )
    },
  })
}

function requestResume(): void {
  const job = currentJob.value
  if (!job) return
  confirm.require({
    header: 'Повторить задачу',
    message:
      'Повтор — это новый запуск с теми же параметрами, а не продолжение с точки остановки. ' +
      'Уже посчитанные артефакты будут переиспользованы из кэша.',
    icon: 'pi pi-replay',
    rejectLabel: 'Отмена',
    acceptLabel: 'Запустить заново',
    accept: () => {
      actionError.value = null
      resumeJob.mutate(
        { jobId: job.job_id },
        {
          onSuccess: (result) => {
            actionNotice.value = `Создана новая задача ${result.job.job_id}. ${result.note}`.trim()
            selectedId.value = result.job.job_id
            void jobs.refetch()
          },
          onError: (error) => {
            actionError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
          },
        },
      )
    },
  })
}

function requestDelete(): void {
  const job = currentJob.value
  if (!job || !isTerminal(job.status)) return
  confirm.require({
    header: 'Удалить задачу',
    message:
      'Запись о задаче и её журнал будут удалены. Результаты (модель, эксперимент) останутся.',
    icon: 'pi pi-trash',
    rejectLabel: 'Отмена',
    acceptLabel: 'Удалить',
    acceptClass: 'p-button-danger',
    accept: () => {
      actionError.value = null
      deleteJob.mutate(
        { jobId: job.job_id },
        {
          onSuccess: () => {
            actionNotice.value = 'Задача удалена.'
            selectedId.value = null
            void jobs.refetch()
          },
          onError: (error) => {
            actionError.value = error instanceof ApiError ? error : new ApiError({ message: String(error) })
          },
        },
      )
    },
  })
}

function toggleTrack(): void {
  const job = currentJob.value
  if (!job) return
  if (tasks.activeJobIds.includes(job.job_id)) {
    tasks.untrack(job.job_id)
    actionNotice.value = 'Задача снята с отслеживания.'
  } else {
    tasks.track(job.job_id, job)
    actionNotice.value = 'Задача добавлена в отслеживание.'
  }
}

function refresh(): void {
  void jobs.refetch()
  if (selectedId.value) {
    void selectedJob.refetch()
    void selectedLogs.refetch()
  }
}

/* --------------------------------------------------------------- derived */

const logEntries = computed(() => selectedLogs.data.value?.items ?? [])
const logCount = computed(() => logEntries.value.length)

const sseCursor = computed(() => {
  // The task store keeps the last seen event sequence per tracked job.
  const entry = selectedId.value ? tasks.getJob(selectedId.value) : undefined
  if (!entry || entry.lastSeq <= 0) return null
  return entry.lastSeq
})

const subscriptions = computed(() => activeSubscriptions())
const isTracked = computed(
  () => Boolean(selectedId.value) && tasks.activeJobIds.includes(selectedId.value ?? ''),
)

const selectedDuration = computed(() => {
  const job = currentJob.value
  if (!job) return null
  if (!job.started_at) return null
  const delta = durationBetween(job.started_at, job.finished_at)
  return delta === null ? null : delta.toNumber()
})

const canCancel = computed(
  () => Boolean(currentJob.value) && !isTerminal(currentJob.value?.status ?? '') && !cancelJob.isPending.value,
)
const canResume = computed(
  () =>
    Boolean(currentJob.value) &&
    (currentJob.value?.status === 'failed' ||
      currentJob.value?.status === 'cancelled' ||
      currentJob.value?.status === 'interrupted') &&
    !resumeJob.isPending.value,
)
const canDelete = computed(
  () => Boolean(currentJob.value) && isTerminal(currentJob.value?.status ?? '') && !deleteJob.isPending.value,
)

/* -------------------------------------------------------- copy to clipboard */

const copied = ref(false)

async function copyJobId(): Promise<void> {
  if (!currentJob.value) return
  try {
    await navigator.clipboard.writeText(currentJob.value.job_id)
    copied.value = true
    window.setTimeout(() => {
      copied.value = false
    }, 1500)
  } catch {
    // Clipboard may be blocked; the id is selectable on screen anyway.
  }
}

/* --------------------------------------------------------- request/result */

const requestJson = computed(() => {
  const request = currentJob.value?.request
  if (!request || Object.keys(request).length === 0) return null
  return JSON.stringify(request, null, 2)
})

const resultJson = computed(() => {
  const result = currentJob.value?.result
  if (!result || Object.keys(result).length === 0) return null
  return JSON.stringify(result, null, 2)
})

const errorJson = computed(() => {
  const error = currentJob.value?.error
  if (!error || Object.keys(error).length === 0) return null
  return JSON.stringify(error, null, 2)
})

const errorMessage = computed(() => {
  const error = currentJob.value?.error
  if (!error) return ''
  const message = (error as Record<string, unknown>).message
  return typeof message === 'string' ? message : ''
})

const activeTab = ref('logs')

watch(selectedId, () => {
  actionError.value = null
  actionNotice.value = ''
})

const logLevelClass = (level: string | undefined): string => {
  const normalized = (level ?? '').toLowerCase()
  if (normalized === 'error') return 'log__level--error'
  if (normalized === 'warning' || normalized === 'warn') return 'log__level--warn'
  if (normalized === 'debug') return 'log__level--debug'
  return ''
}
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Система</p>
        <h1>Задачи</h1>
        <p class="page-head__lead">
          Очередь фоновых задач: обучение, скрининг, загрузка данных и прогрев признаков.
          Журналы и статусы обновляются автоматически.
        </p>
      </div>
      <div class="page-head__actions">
        <Select
          v-model="statusFilter"
          :options="STATUS_FILTERS"
          option-label="label"
          option-value="value"
          placeholder="Статус"
          aria-label="Фильтр по статусу"
          class="jobs__filter"
        />
        <Button
          aria-label="Обновить список задач"
          severity="secondary"
          size="small"
          :loading="jobs.isFetching.value"
          @click="refresh"
        >
          <template #icon><RefreshCw :size="14" aria-hidden="true" /></template>
        </Button>
      </div>
    </div>

    <RetryPanel
      v-if="jobs.isError.value"
      :error="jobs.error.value"
      title="Очередь задач недоступна"
      @retry="jobs.refetch()"
    />

    <SkeletonBlock v-else-if="jobs.isPending.value" :lines="6" />

    <EmptyState
      v-else-if="filteredJobs.length === 0"
      :title="statusFilter ? 'Задач с таким статусом нет' : 'Задач пока нет'"
      :description="
        statusFilter
          ? 'Попробуйте снять фильтр или выбрать другой статус.'
          : 'Задачи появляются при обучении модели, сканировании рынка и загрузке данных.'
      "
      :action-label="statusFilter ? 'Сбросить фильтр' : undefined"
      compact
      @action="statusFilter = null"
    />

    <div v-else class="jobs__body">
      <!-- ------------------------------------------------------- list -->
      <GlassPanel label="Очередь" flush>
        <DataTable
          :value="filteredJobs"
          size="small"
          data-key="job_id"
          scrollable
          scroll-height="520px"
          class="jobs__table"
          selection-mode="single"
          :selection="currentJob"
          @update:selection="(value) => value && selectJob(value)"
        >
          <Column frozen header="Задача" style="min-width: 128px">
            <template #body="{ data }">
              <div class="jobs__job-cell">
                <strong class="jobs__kind">{{ jobKindLabel(data.kind) }}</strong>
                <span class="u-mono jobs__id">{{ data.job_id.slice(0, 10) }}</span>
              </div>
            </template>
          </Column>

          <Column header="Статус" style="min-width: 84px">
            <template #body="{ data }">
              <StatusIndicator :status="data.status" size="sm" />
            </template>
          </Column>

          <Column header="Прогресс" style="min-width: 78px">
            <template #body="{ data }">
              <div class="jobs__progress">
                <div class="jobs__bar" role="presentation">
                  <span
                    class="jobs__bar-fill"
                    :style="{ width: `${Math.round((data.progress ?? 0) * 100)}%` }"
                  />
                </div>
                <span class="u-tabular jobs__pct">{{ Math.round((data.progress ?? 0) * 100) }}%</span>
              </div>
            </template>
          </Column>

          <Column header="Этап" style="min-width: 68px">
            <template #body="{ data }">
              <span class="jobs__stage">{{ data.stage || '—' }}</span>
            </template>
          </Column>

          <Column header="Создана" style="min-width: 76px">
            <template #body="{ data }">
              <FreshnessIndicator :at="data.created_at" compact />
            </template>
          </Column>

          <Column header="Попытки" style="min-width: 56px">
            <template #body="{ data }">
              <span class="u-tabular">{{ data.attempts ?? 1 }}</span>
            </template>
          </Column>
        </DataTable>
      </GlassPanel>

      <!-- ------------------------------------------------------- detail -->
      <div class="jobs__detail">
        <GlassPanel label="Выбранная задача">
          <template v-if="currentJob">
            <div class="jd__head">
              <div class="jd__title">
                <h2>{{ jobKindLabel(currentJob.kind) }}</h2>
                <div class="jd__id-row">
                  <code class="u-mono jd__id">{{ currentJob.job_id }}</code>
                  <Button
                    :aria-label="copied ? 'Идентификатор скопирован' : 'Скопировать идентификатор'"
                    severity="secondary"
                    text
                    size="small"
                    @click="copyJobId"
                  >
                    <template #icon>
                      <Check v-if="copied" :size="13" aria-hidden="true" />
                      <Copy v-else :size="13" aria-hidden="true" />
                    </template>
                  </Button>
                </div>
              </div>
              <StatusIndicator :status="currentJob.status" />
            </div>

            <JobProgress :job="currentJob" />

            <dl class="jd__kv">
              <div class="jd__kv-row">
                <dt>Создана</dt>
                <dd>{{ formatDateTime(currentJob.created_at) }}</dd>
              </div>
              <div class="jd__kv-row">
                <dt>Начата</dt>
                <dd>{{ formatDateTime(currentJob.started_at) }}</dd>
              </div>
              <div class="jd__kv-row">
                <dt>Завершена</dt>
                <dd>{{ formatDateTime(currentJob.finished_at) }}</dd>
              </div>
              <div class="jd__kv-row">
                <dt>Последний сигнал задачи</dt>
                <dd>{{ formatDateTime(currentJob.heartbeat_at) }}</dd>
              </div>
              <div class="jd__kv-row">
                <dt>Длительность</dt>
                <dd class="u-tabular">
                  {{ selectedDuration === null ? '—' : formatDuration(selectedDuration) }}
                </dd>
              </div>
              <div class="jd__kv-row">
                <dt>Вес / приоритет</dt>
                <dd>{{ currentJob.weight }} · {{ currentJob.priority }}</dd>
              </div>
            </dl>

            <Message v-if="errorMessage" severity="error" :closable="false" class="jd__error">
              <strong>Задача завершилась ошибкой.</strong> {{ errorMessage }}
            </Message>

            <div v-if="actionNotice" class="jd__notice" role="status">
              {{ actionNotice }}
            </div>

            <Message v-if="actionError" severity="error" :closable="false" class="jd__alert">
              <strong>Действие не выполнено.</strong> {{ actionError.message }}
            </Message>

            <div class="jd__actions">
              <Button
                v-if="canCancel"
                label="Отменить"
                severity="danger"
                outlined
                size="small"
                :loading="cancelJob.isPending.value"
                @click="requestCancel"
              >
                <template #icon><Ban :size="14" aria-hidden="true" /></template>
              </Button>
              <Button
                v-if="canResume"
                label="Повторить"
                severity="secondary"
                size="small"
                :loading="resumeJob.isPending.value"
                @click="requestResume"
              >
                <template #icon><RotateCcw :size="14" aria-hidden="true" /></template>
              </Button>
              <Button
                v-if="canDelete"
                label="Удалить"
                severity="danger"
                text
                size="small"
                :loading="deleteJob.isPending.value"
                @click="requestDelete"
              >
                <template #icon><Trash2 :size="14" aria-hidden="true" /></template>
              </Button>
              <Button
                v-if="!isTerminal(currentJob.status)"
                :label="isTracked ? 'Снять с отслеживания' : 'Отслеживать'"
                severity="secondary"
                text
                size="small"
                @click="toggleTrack"
              >
                <template #icon><Activity :size="14" aria-hidden="true" /></template>
              </Button>
            </div>

            <p v-if="!isTerminal(currentJob.status) && !isTracked" class="jd__hint u-muted">
              Задача не отслеживается: прогресс обновляется опросом. «Отслеживать» откроет
              поток SSE и панель задач.
            </p>

            <dl class="jd__cursor">
              <div class="jd__kv-row">
                <dt>SSE-курсор</dt>
                <dd>
                  <span v-if="sseCursor !== null" class="u-tabular">seq {{ sseCursor }}</span>
                  <span v-else class="u-muted">
                    {{ isTracked ? 'ожидание событий' : 'не отслеживается' }}
                  </span>
                </dd>
              </div>
              <div class="jd__kv-row">
                <dt>Открытые потоки</dt>
                <dd class="u-tabular">{{ subscriptions.length }}</dd>
              </div>
              <div class="jd__kv-row">
                <dt>URL событий</dt>
                <dd class="u-mono jd__events-url">{{ currentJob.events_url }}</dd>
              </div>
            </dl>
          </template>

          <EmptyState
            v-else
            title="Задача не выбрана"
            description="Выберите строку в очереди, чтобы увидеть журнал и детали."
            compact
          />
        </GlassPanel>

        <!-- logs / payload tabs -->
        <GlassPanel v-if="currentJob" label="Журнал и детали">
          <Tabs v-model:value="activeTab">
            <TabList>
              <Tab value="logs">
                Журнал <span class="jd__count">{{ logCount }}</span>
              </Tab>
              <Tab value="request">Запрос</Tab>
              <Tab value="result">Результат</Tab>
              <Tab value="error">Ошибка</Tab>
            </TabList>

            <TabPanels>
              <TabPanel value="logs">
                <RetryPanel
                  v-if="selectedLogs.isError.value"
                  :error="selectedLogs.error.value"
                  compact
                  title="Журнал недоступен"
                  @retry="selectedLogs.refetch()"
                />
                <SkeletonBlock v-else-if="selectedLogs.isPending.value" :lines="6" />

                <EmptyState
                  v-else-if="logEntries.length === 0"
                  title="Журнал пуст"
                  description="Задача ещё не записала ни одной строки. Строки появятся по мере выполнения."
                  compact
                />

                <div v-else class="log" role="log" aria-label="Журнал задачи">
                  <div v-for="(entry, index) in logEntries" :key="`${index}-${entry.created_at}`" class="log__row">
                    <span class="log__time u-tabular">{{ formatTime(entry.created_at) }}</span>
                    <span :class="['log__level', logLevelClass(entry.level)]">{{ entry.level ?? 'info' }}</span>
                    <span class="log__message">{{ entry.message }}</span>
                  </div>
                </div>
              </TabPanel>

              <TabPanel value="request">
                <pre v-if="requestJson" class="jd__json">{{ requestJson }}</pre>
                <p v-else class="u-muted jd__empty">Запрос не сохранён или пуст.</p>
              </TabPanel>

              <TabPanel value="result">
                <pre v-if="resultJson" class="jd__json">{{ resultJson }}</pre>
                <p v-else class="u-muted jd__empty">Результата пока нет.</p>
              </TabPanel>

              <TabPanel value="error">
                <pre v-if="errorJson" class="jd__json">{{ errorJson }}</pre>
                <p v-else class="u-muted jd__empty">Ошибок нет.</p>
              </TabPanel>
            </TabPanels>
          </Tabs>
        </GlassPanel>
      </div>
    </div>

    <Message severity="info" :closable="false" class="jobs__note">
      <div class="jobs__note-body">
        <Clock :size="15" aria-hidden="true" />
        <div>
          <strong>Повтор — это новый запуск.</strong> «Повторить» создаёт новую задачу с теми
          же параметрами. Промежуточные вычисления не восстанавливаются из контрольной
          точки, но переиспользуются из кэша артефактов.
        </div>
      </div>
    </Message>
  </div>
</template>

<style scoped>
.jobs__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.jobs__title {
  font-size: var(--font-20);
}

.jobs__subtitle {
  font-size: var(--font-12);
  max-width: 72ch;
  line-height: 1.5;
  margin-top: 2px;
}

.jobs__head-actions {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.jobs__filter {
  min-width: 150px;
}

.jobs__body {
  display: grid;
  grid-template-columns: minmax(0, 1.15fr) minmax(0, 1fr);
  gap: var(--space-4);
  align-items: start;
}

.jobs__table {
  font-size: var(--font-12);
}

.jobs__table :deep(.p-datatable-tbody > tr > td),
.jobs__table :deep(.p-datatable-thead > tr > th) {
  padding-inline: 8px;
}

.jobs__table :deep(.p-datatable-tbody > tr) {
  cursor: pointer;
}

.jobs__job-cell {
  display: flex;
  flex-direction: column;
  gap: 0;
  min-width: 0;
}

.jobs__kind {
  font-size: var(--font-12);
}

.jobs__id {
  font-size: 9px;
  color: var(--muted);
}

.jobs__progress {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.jobs__bar {
  flex: 1 1 auto;
  height: 5px;
  border-radius: 3px;
  background: var(--disabled);
  overflow: hidden;
  min-width: 40px;
}

.jobs__bar-fill {
  display: block;
  height: 100%;
  background: var(--primary);
  border-radius: 3px;
  transition: width var(--dur-fast) linear;
}

.jobs__pct {
  font-size: 10px;
  color: var(--muted);
  flex-shrink: 0;
  width: 34px;
  text-align: right;
}

.jobs__stage {
  font-size: 10px;
  color: var(--muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  display: block;
}

.jobs__detail {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  min-width: 0;
}

.jd__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-3);
  flex-wrap: wrap;
}

.jd__title h2 {
  font-size: var(--font-16);
  overflow-wrap: anywhere;
}

.jd__id-row {
  display: flex;
  align-items: center;
  gap: var(--space-1);
}

.jd__id {
  font-size: 10px;
  color: var(--muted);
  overflow-wrap: anywhere;
}

.jd__kv,
.jd__cursor {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.jd__cursor {
  margin-top: var(--space-3);
  padding-top: var(--space-2);
  border-top: 1px solid var(--border);
}

.jd__kv-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-2);
  font-size: 11px;
}

.jd__kv-row dt {
  color: var(--muted);
  flex-shrink: 0;
}

.jd__kv-row dd {
  margin: 0;
  text-align: right;
  overflow-wrap: anywhere;
}

.jd__events-url {
  font-size: 9px;
  max-width: 60%;
}

.jd__error,
.jd__alert {
  margin-top: var(--space-2);
  font-size: 11px;
}

.jd__notice {
  margin-top: var(--space-2);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  background: var(--selected);
  color: var(--primary);
  font-size: 11px;
  line-height: 1.45;
}

.jd__actions {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin-top: var(--space-3);
}

.jd__hint {
  font-size: 10px;
  line-height: 1.4;
  margin-top: var(--space-2);
}

.jd__count {
  font-size: 9px;
  background: var(--canvas);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 0 5px;
  margin-inline-start: 4px;
}

.log {
  display: flex;
  flex-direction: column;
  gap: 1px;
  max-height: 360px;
  overflow-y: auto;
  font-family: var(--font-mono);
  font-size: 10px;
  padding: var(--space-2);
  background: var(--canvas);
  border-radius: var(--radius-sm);
}

.log__row {
  display: grid;
  grid-template-columns: auto auto 1fr;
  gap: var(--space-2);
  align-items: baseline;
  padding-block: 1px;
  line-height: 1.5;
}

.log__time {
  color: var(--muted);
  flex-shrink: 0;
}

.log__level {
  text-transform: uppercase;
  font-size: 9px;
  font-weight: 700;
  color: var(--muted);
  flex-shrink: 0;
  width: 42px;
}

.log__level--error {
  color: var(--negative);
}

.log__level--warn {
  color: var(--warning);
}

.log__level--debug {
  color: var(--muted);
  opacity: 0.7;
}

.log__message {
  overflow-wrap: anywhere;
  white-space: pre-wrap;
}

.jd__json {
  margin: 0;
  padding: var(--space-3);
  background: var(--canvas);
  border-radius: var(--radius-sm);
  font-family: var(--font-mono);
  font-size: 10px;
  line-height: 1.55;
  max-height: 360px;
  overflow: auto;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.jd__empty {
  font-size: 11px;
  padding: var(--space-4);
  text-align: center;
}

.jobs__note {
  font-size: var(--font-12);
}

.jobs__note-body {
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  line-height: 1.5;
}

@media (max-width: 1279px) {
  .jobs__body {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
