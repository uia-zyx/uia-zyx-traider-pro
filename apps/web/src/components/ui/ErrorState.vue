<script setup lang="ts">
/**
 * Error state with a *safe* retry. Only reads may be retried automatically by
 * Vue Query; this component simply re-runs the query the caller owns, so it must
 * never be wired to a mutation.
 */
import { computed, ref } from 'vue'
import { CircleAlert, TriangleAlert, WifiOff } from 'lucide-vue-next'
import Button from 'primevue/button'
import { ApiError } from '@/api/client'

const props = withDefaults(
  defineProps<{
    error: unknown
    /** Short context, e.g. «Не удалось загрузить модели». */
    title?: string
    /** Hide the retry button when the caller handles it elsewhere. */
    hideRetry?: boolean
  }>(),
  { title: 'Не удалось загрузить данные', hideRetry: false },
)

const emit = defineEmits<{ retry: [] }>()

const copied = ref(false)

const apiError = computed<ApiError | null>(() => (props.error instanceof ApiError ? props.error : null))

const message = computed(() => {
  if (apiError.value) return apiError.value.message
  if (props.error instanceof Error) return props.error.message
  return 'Неизвестная ошибка'
})

const code = computed(() => apiError.value?.code ?? '')
const status = computed(() => apiError.value?.status ?? 0)
const requestId = computed(() => apiError.value?.requestId ?? '')
const fieldErrors = computed(() => apiError.value?.fieldErrors ?? [])

const isNetwork = computed(() => apiError.value?.isNetwork === true)
const isContractGap = computed(() => {
  const err = apiError.value
  if (!err) return false
  return err.status === 404 || err.status === 405 || err.status === 501 || err.code === 'not_implemented'
})
const isForbidden = computed(() => apiError.value?.status === 403)

const icon = computed(() => {
  if (isNetwork.value) return WifiOff
  if (isContractGap.value) return TriangleAlert
  return CircleAlert
})

const tone = computed(() => {
  if (isNetwork.value) return 'warning'
  if (isContractGap.value || isForbidden.value) return 'warning'
  return 'negative'
})

const hint = computed(() => {
  if (isNetwork.value) return 'Проверьте, что локальный API запущен, и повторите запрос.'
  if (isForbidden.value) return 'Для этого действия нужен административный доступ.'
  if (isContractGap.value) return 'Этот контракт ещё не опубликован в текущей сборке backend.'
  return ''
})

/** A retry only makes sense for reads, and only when it could plausibly work. */
const canRetry = computed(() => {
  if (props.hideRetry) return false
  if (isContractGap.value || isForbidden.value) return false
  return true
})

async function copyDiagnostics(): Promise<void> {
  const payload = [
    `title: ${props.title}`,
    `code: ${code.value || 'n/a'}`,
    `status: ${status.value || 'n/a'}`,
    `message: ${message.value}`,
    requestId.value ? `request_id: ${requestId.value}` : '',
  ]
    .filter(Boolean)
    .join('\n')
  try {
    await navigator.clipboard.writeText(payload)
    copied.value = true
    setTimeout(() => {
      copied.value = false
    }, 2000)
  } catch {
    copied.value = false
  }
}
</script>

<template>
  <div :class="['error', `error--${tone}`]" role="alert">
    <component :is="icon" :size="24" class="error__icon" aria-hidden="true" />
    <div class="error__content">
      <p class="error__title">{{ isContractGap ? 'Возможность недоступна' : title }}</p>
      <p class="error__message">{{ message }}</p>
      <p v-if="hint" class="error__hint u-muted">{{ hint }}</p>

      <ul v-if="fieldErrors.length" class="error__fields">
        <li v-for="item in fieldErrors" :key="`${item.field}-${item.message}`">
          <span class="error__field-name">{{ item.field || 'значение' }}</span>
          <span class="u-muted"> — {{ item.message }}</span>
        </li>
      </ul>

      <div class="error__meta">
        <code v-if="code" class="u-mono">{{ code }}</code>
        <code v-if="status" class="u-mono">HTTP {{ status }}</code>
        <code v-if="requestId" class="u-mono">id: {{ requestId }}</code>
      </div>

      <div class="error__actions">
        <Button
          v-if="canRetry"
          label="Повторить"
          icon="pi pi-refresh"
          severity="secondary"
          size="small"
          @click="emit('retry')"
        />
        <Button
          v-if="code || requestId"
          :label="copied ? 'Скопировано' : 'Скопировать диагностику'"
          :icon="copied ? 'pi pi-check' : 'pi pi-copy'"
          severity="secondary"
          text
          size="small"
          @click="copyDiagnostics"
        />
        <slot name="actions" />
      </div>
    </div>
  </div>
</template>

<style scoped>
.error {
  display: flex;
  gap: var(--space-3);
  padding: var(--space-4);
  border-radius: var(--radius-lg);
  border: 1px solid var(--border);
  background: var(--surface);
  align-items: flex-start;
  min-width: 0;
}

.error--negative {
  border-color: color-mix(in srgb, var(--negative) 45%, var(--border));
  background: var(--negative-soft);
}

.error--warning {
  border-color: color-mix(in srgb, var(--warning) 40%, var(--border));
  background: var(--warning-soft);
}

.error__icon {
  flex-shrink: 0;
  margin-top: 2px;
}

.error--negative .error__icon {
  color: var(--negative);
}

.error--warning .error__icon {
  color: var(--warning);
}

.error__content {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
  flex: 1 1 auto;
}

.error__title {
  font-weight: 600;
  font-size: var(--font-14);
}

.error__message {
  font-size: var(--font-14);
  line-height: var(--line-base);
  overflow-wrap: anywhere;
}

.error__hint {
  font-size: var(--font-12);
}

.error__fields {
  margin: var(--space-1) 0 0;
  padding-inline-start: var(--space-4);
  font-size: var(--font-12);
}

.error__field-name {
  font-family: var(--font-mono);
  font-feature-settings: 'tnum';
}

.error__meta {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin-top: var(--space-1);
  font-size: 11px;
  color: var(--muted);
}

.error__meta code {
  background: var(--canvas);
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border);
}

.error__actions {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  margin-top: var(--space-2);
}
</style>
