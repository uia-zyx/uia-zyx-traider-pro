<script setup lang="ts">
/**
 * Job progress panel.
 *
 * Progress is reported by the server as 0..1. This component:
 * - never animates *past* the last confirmed server value (no fake creep);
 * - labels the stage in Russian from a known map, falling back to the raw value;
 * - announces changes politely (`aria-live="polite"`) but does not spam: the
 *   announcement text is only the stage + integer percent.
 */
import { computed } from 'vue'
import ProgressBar from 'primevue/progressbar'
import { Clock, CircleCheck, CircleX, CircleAlert } from 'lucide-vue-next'
import { formatDuration, formatDateTime } from '@/lib/format'
import type { Job } from '@/api/types'

const props = withDefaults(
  defineProps<{
    job: Job | null
    /** Single-line variant for the drawer. */
    compact?: boolean
    /** Hide the timestamps row. */
    hideTimes?: boolean
  }>(),
  { compact: false, hideTimes: false },
)

/** Known stage names emitted by the backend job handlers. */
const STAGE_LABELS: Record<string, string> = {
  queued: 'В очереди',
  starting: 'Запуск',
  preparing: 'Подготовка данных',
  preflight: 'Проверка конфигурации',
  loading: 'Загрузка данных',
  features: 'Расчёт признаков',
  feature_warmup: 'Прогрев кэша признаков',
  training: 'Обучение',
  fitting: 'Подгонка модели',
  validation: 'Валидация',
  backtest: 'Проверка на историческом периоде',
  evaluating: 'Оценка метрик',
  simulating: 'Симуляция',
  persisting: 'Сохранение результатов',
  artifact: 'Запись артефактов',
  done: 'Готово',
  finished: 'Завершено',
  failed: 'Ошибка',
  cancelled: 'Отменено',
}

const percent = computed(() => {
  const raw = props.job?.progress ?? 0
  if (!Number.isFinite(raw)) return 0
  return Math.min(100, Math.max(0, Math.round(raw * 100)))
})

const stageLabel = computed(() => {
  const stage = props.job?.stage
  if (!stage) return ''
  return STAGE_LABELS[stage] ?? stage
})

const status = computed(() => props.job?.status ?? 'queued')

const isTerminal = computed(() =>
  status.value === 'succeeded' ||
  status.value === 'failed' ||
  status.value === 'cancelled' ||
  status.value === 'interrupted',
)

const statusIcon = computed(() => {
  if (status.value === 'succeeded') return CircleCheck
  if (status.value === 'failed') return CircleX
  if (status.value === 'cancelled' || status.value === 'interrupted') return CircleAlert
  return Clock
})

/** Elapsed time, live only while the job is running. */
const elapsedLabel = computed(() => {
  const started = props.job?.started_at
  if (!started) return ''
  const finished = props.job?.finished_at ?? null
  const start = new Date(started).getTime()
  const end = finished ? new Date(finished).getTime() : Date.now()
  if (Number.isNaN(start) || Number.isNaN(end)) return ''
  return formatDuration(Math.max(0, (end - start) / 1000))
})

const announcement = computed(() => {
  if (!props.job) return ''
  if (isTerminal.value) {
    if (status.value === 'succeeded') return 'Задача завершена успешно'
    if (status.value === 'failed') return 'Задача завершилась с ошибкой'
    return 'Задача отменена'
  }
  return `${stageLabel.value || 'Выполняется'}: ${percent.value} процентов`
})

const errorText = computed(() => {
  const error = props.job?.error
  if (!error) return ''
  if (typeof error === 'object' && 'message' in error && typeof error.message === 'string') {
    return error.message
  }
  return JSON.stringify(error)
})
</script>

<template>
  <div v-if="job" :class="['job-progress', { 'job-progress--compact': compact }]">
    <div class="job-progress__head">
      <component :is="statusIcon" :size="compact ? 13 : 15" aria-hidden="true" class="job-progress__icon" />
      <span class="job-progress__stage">{{ stageLabel || job.message || 'Выполняется' }}</span>
      <span class="job-progress__percent u-tabular">{{ percent }}%</span>
    </div>

    <ProgressBar
      :value="percent"
      :show-value="false"
      :aria-label="`Прогресс задачи: ${percent}%`"
      :class="[
        'job-progress__bar',
        {
          'job-progress__bar--error': status === 'failed',
          'job-progress__bar--done': status === 'succeeded',
        },
      ]"
    />

    <p v-if="job.message && stageLabel" class="job-progress__message u-muted">{{ job.message }}</p>

    <div v-if="!hideTimes && !compact" class="job-progress__meta">
      <span v-if="elapsedLabel">прошло {{ elapsedLabel }}</span>
      <span v-if="job.started_at">начало {{ formatDateTime(job.started_at) }}</span>
      <span v-if="job.finished_at">конец {{ formatDateTime(job.finished_at) }}</span>
      <span v-if="job.attempts > 1">попытка {{ job.attempts }}</span>
    </div>

    <p v-if="errorText" class="job-progress__error">
      <CircleX :size="13" aria-hidden="true" />
      <span>{{ errorText }}</span>
    </p>

    <span class="u-visually-hidden" role="status" aria-live="polite">{{ announcement }}</span>
  </div>
</template>

<style scoped>
.job-progress {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.job-progress--compact {
  gap: var(--space-1);
}

.job-progress__head {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-12);
  min-width: 0;
}

.job-progress__icon {
  flex-shrink: 0;
  color: var(--primary);
}

.job-progress__stage {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 500;
}

.job-progress__percent {
  margin-inline-start: auto;
  font-weight: 600;
  flex-shrink: 0;
}

.job-progress__bar {
  height: 6px;
}

.job-progress__bar--done :deep(.p-progressbar-value) {
  background: var(--positive);
}

.job-progress__bar--error :deep(.p-progressbar-value) {
  background: var(--negative);
}

.job-progress__message {
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.job-progress__meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3);
  font-size: 11px;
  color: var(--muted);
}

.job-progress__error {
  display: flex;
  align-items: flex-start;
  gap: 5px;
  font-size: var(--font-12);
  color: var(--negative);
  background: var(--negative-soft);
  padding: var(--space-2);
  border-radius: var(--radius-sm);
  overflow-wrap: anywhere;
}
</style>
