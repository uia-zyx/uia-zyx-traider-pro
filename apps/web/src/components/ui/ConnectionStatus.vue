<script setup lang="ts">
/**
 * Connectivity + stream health indicator for the status bar and the jobs view.
 * Distinguishes "API unreachable" from "stream degraded to polling" because the
 * two need different user reactions.
 */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { Wifi, WifiOff, RefreshCw, Radio } from 'lucide-vue-next'
import { onConnectivityChange } from '@/api/client'
import { useTasksStore } from '@/stores/tasks'

const tasks = useTasksStore()

const apiReachable = ref<boolean | null>(null)
let unsubscribe: (() => void) | null = null

onMounted(() => {
  unsubscribe = onConnectivityChange((reachable) => {
    apiReachable.value = reachable
  })
})

onBeforeUnmount(() => {
  unsubscribe?.()
})

const streamHealth = computed(() => tasks.streamHealth)

const descriptor = computed(() => {
  if (apiReachable.value === false) {
    return { icon: WifiOff, label: 'Сервер недоступен', tone: 'negative' as const }
  }
  if (streamHealth.value === 'polling') {
    return { icon: RefreshCw, label: 'Обновления с задержкой', tone: 'warning' as const }
  }
  if (streamHealth.value === 'reconnecting') {
    return { icon: RefreshCw, label: 'Переподключение', tone: 'warning' as const }
  }
  if (streamHealth.value === 'open') {
    return { icon: Radio, label: 'Обновления в реальном времени', tone: 'positive' as const }
  }
  if (apiReachable.value === true) {
    return { icon: Wifi, label: 'Сервер доступен', tone: 'positive' as const }
  }
  return { icon: Wifi, label: 'Состояние неизвестно', tone: 'neutral' as const }
})
</script>

<template>
  <span :class="['conn', `conn--${descriptor.tone}`]" role="status" aria-live="polite">
    <component :is="descriptor.icon" :size="13" aria-hidden="true" :class="{ 'conn__spin': streamHealth === 'reconnecting' }" />
    <span class="conn__label">{{ descriptor.label }}</span>
  </span>
</template>

<style scoped>
.conn {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: var(--font-12);
  white-space: nowrap;
}

.conn--positive { color: var(--positive); }
.conn--warning { color: var(--warning); }
.conn--negative { color: var(--negative); }
.conn--neutral { color: var(--muted); }

.conn__label {
  font-weight: 500;
}

.conn__spin {
  animation: conn-spin 1.2s linear infinite;
}

@keyframes conn-spin {
  to {
    transform: rotate(360deg);
  }
}

@media (prefers-reduced-motion: reduce) {
  .conn__spin {
    animation: none;
  }
}

@media (max-width: 767px) {
  .conn__label {
    display: none;
  }
}
</style>
