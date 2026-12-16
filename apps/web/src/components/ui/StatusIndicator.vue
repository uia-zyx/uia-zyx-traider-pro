<script setup lang="ts">
/**
 * Status chip. Colour is always paired with an icon and a text label so the
 * meaning survives greyscale, colour-blindness and forced-colours mode.
 */
import { computed } from 'vue'
import {
  CircleCheck,
  CircleX,
  CircleAlert,
  Clock,
  LoaderCircle,
  Ban,
  CirclePause,
  CirclePlay,
  CircleStop,
  Info,
  Trophy,
} from 'lucide-vue-next'

type Tone = 'positive' | 'negative' | 'warning' | 'info' | 'neutral' | 'research' | 'busy'

const props = withDefaults(
  defineProps<{
    /** Machine status from the API (`succeeded`, `running`, `active`, …). */
    status?: string | null
    /** Override the derived label. */
    label?: string
    /** Override the derived tone. */
    tone?: Tone
    /** Render only the dot/icon with the label as a tooltip. */
    dot?: boolean
    size?: 'sm' | 'md'
  }>(),
  { status: null, label: '', tone: undefined, dot: false, size: 'md' },
)

interface Descriptor {
  tone: Tone
  label: string
  icon: typeof CircleCheck
}

const STATUS_MAP: Record<string, Descriptor> = {
  // jobs
  queued: { tone: 'neutral', label: 'В очереди', icon: Clock },
  pending: { tone: 'neutral', label: 'Ожидает', icon: Clock },
  running: { tone: 'busy', label: 'Выполняется', icon: LoaderCircle },
  succeeded: { tone: 'positive', label: 'Успешно', icon: CircleCheck },
  success: { tone: 'positive', label: 'Успешно', icon: CircleCheck },
  completed: { tone: 'positive', label: 'Завершено', icon: CircleCheck },
  failed: { tone: 'negative', label: 'Ошибка', icon: CircleX },
  error: { tone: 'negative', label: 'Ошибка', icon: CircleX },
  cancelled: { tone: 'warning', label: 'Отменено', icon: Ban },
  canceled: { tone: 'warning', label: 'Отменено', icon: Ban },
  interrupted: { tone: 'warning', label: 'Прервано', icon: CircleAlert },
  // accounts / models
  active: { tone: 'positive', label: 'Активен', icon: CircleCheck },
  ready: { tone: 'positive', label: 'Готов', icon: CircleCheck },
  available: { tone: 'positive', label: 'Доступно', icon: CircleCheck },
  approved: { tone: 'positive', label: 'Допущена', icon: CircleCheck },
  candidate: { tone: 'info', label: 'Кандидат', icon: Info },
  draft: { tone: 'neutral', label: 'Черновик', icon: Clock },
  created: { tone: 'neutral', label: 'Создано', icon: Clock },
  planned: { tone: 'neutral', label: 'Запланировано', icon: Clock },
  incompatible: { tone: 'warning', label: 'Несовместимо', icon: CircleAlert },
  suspended: { tone: 'warning', label: 'Приостановлена', icon: CirclePause },
  paused: { tone: 'warning', label: 'Пауза', icon: CirclePause },
  playing: { tone: 'busy', label: 'Повтор истории', icon: CirclePlay },
  stopped: { tone: 'neutral', label: 'Остановлено', icon: CircleStop },
  archived: { tone: 'neutral', label: 'В архиве', icon: Ban },
  rejected: { tone: 'negative', label: 'Отклонено', icon: CircleX },
  validated: { tone: 'info', label: 'Проверена', icon: CircleCheck },
  approved_paper: { tone: 'positive', label: 'Допущена к виртуальной торговле', icon: CircleCheck },
  paper_champion: { tone: 'positive', label: 'Ведущая модель', icon: Trophy },
  // screener / market / datasets
  complete: { tone: 'positive', label: 'Завершён', icon: CircleCheck },
  empty: { tone: 'warning', label: 'Пустой результат', icon: Info },
  stale: { tone: 'warning', label: 'Данные устарели', icon: CircleAlert },
  preparing: { tone: 'busy', label: 'Готовится', icon: LoaderCircle },
  partial: { tone: 'warning', label: 'Частично готов', icon: CircleAlert },
  live: { tone: 'info', label: 'Реальная торговля', icon: CirclePlay },
  paper: { tone: 'info', label: 'Виртуальный счёт', icon: Info },
  registry: { tone: 'neutral', label: 'Счёт БКС', icon: Info },
  replay: { tone: 'research', label: 'Повтор истории', icon: CirclePlay },
  finished: { tone: 'positive', label: 'Завершён', icon: CircleCheck },
  disabled: { tone: 'neutral', label: 'Недоступно', icon: Ban },
  unavailable: { tone: 'warning', label: 'Недоступно', icon: CircleAlert },
  degraded: { tone: 'warning', label: 'Ограничено', icon: CircleAlert },
  ok: { tone: 'positive', label: 'Норма', icon: CircleCheck },
  open: { tone: 'positive', label: 'Открыт', icon: CircleCheck },
  closed: { tone: 'neutral', label: 'Закрыт', icon: Ban },
}

const descriptor = computed<Descriptor>(() => {
  const key = (props.status ?? '').toLowerCase()
  const found = STATUS_MAP[key]
  if (found) {
    return {
      ...found,
      ...(props.label ? { label: props.label } : {}),
      ...(props.tone ? { tone: props.tone } : {}),
    }
  }
  return {
    tone: props.tone ?? 'neutral',
    label: props.label || props.status || 'Неизвестно',
    icon: CircleAlert,
  }
})

const isSpinning = computed(() => descriptor.value.tone === 'busy')
</script>

<template>
  <span
    :class="['status', `status--${descriptor.tone}`, `status--${size}`, { 'status--dot': dot }]"
    :title="dot ? descriptor.label : undefined"
  >
    <component
      :is="descriptor.icon"
      :size="size === 'sm' ? 12 : 14"
      :class="['status__icon', { 'status__icon--spin': isSpinning }]"
      aria-hidden="true"
    />
    <span v-if="!dot" class="status__label">{{ descriptor.label }}</span>
    <span v-if="dot" class="u-visually-hidden">{{ descriptor.label }}</span>
  </span>
</template>

<style scoped>
.status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  border-radius: 999px;
  padding: 2px 9px;
  font-size: var(--font-12);
  font-weight: 600;
  line-height: 1.5;
  white-space: nowrap;
  border: 1px solid transparent;
}

.status--sm {
  font-size: 11px;
  padding: 1px 7px;
  gap: 4px;
}

.status--dot {
  padding: 4px;
  border-radius: 50%;
}

.status--positive {
  color: var(--positive);
  background: var(--positive-soft);
  border-color: color-mix(in srgb, var(--positive) 25%, transparent);
}

.status--negative {
  color: var(--negative);
  background: var(--negative-soft);
  border-color: color-mix(in srgb, var(--negative) 25%, transparent);
}

.status--warning {
  color: var(--warning);
  background: var(--warning-soft);
  border-color: color-mix(in srgb, var(--warning) 28%, transparent);
}

.status--info {
  color: var(--primary);
  background: var(--selected);
  border-color: color-mix(in srgb, var(--primary) 25%, transparent);
}

.status--busy {
  color: var(--primary);
  background: var(--selected);
  border-color: color-mix(in srgb, var(--primary) 25%, transparent);
}

.status--research {
  color: var(--research);
  background: var(--research-soft);
  border-color: color-mix(in srgb, var(--research) 25%, transparent);
}

.status--neutral {
  color: var(--muted);
  background: var(--hover);
  border-color: var(--border);
}

.status__icon {
  flex-shrink: 0;
}

.status__icon--spin {
  animation: status-spin 1s linear infinite;
}

@keyframes status-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .status__icon--spin {
    animation: none;
  }
}
</style>
