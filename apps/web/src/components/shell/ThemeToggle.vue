<script setup lang="ts">
/**
 * Theme toggle: cycles light → dark → system.
 *
 * The button label always names the *current* mode explicitly, because the icon
 * alone (sun/moon/monitor) is ambiguous — "system" especially.
 */
import { computed } from 'vue'
import { Button } from '@/components/design'
import { Sun, Moon, Monitor } from 'lucide-vue-next'
import { usePreferencesStore, type ThemeMode } from '@/stores/preferences'

const preferences = usePreferencesStore()

const MODE_LABEL: Record<ThemeMode, string> = {
  light: 'Светлая тема',
  dark: 'Тёмная тема',
  system: 'Как в системе',
}

const icon = computed(() => {
  if (preferences.themeMode === 'light') return Sun
  if (preferences.themeMode === 'dark') return Moon
  return Monitor
})

const label = computed(() => MODE_LABEL[preferences.themeMode])

const nextLabel = computed(() => {
  const order: ThemeMode[] = ['light', 'dark', 'system']
  const index = order.indexOf(preferences.themeMode)
  const next = order[(index + 1) % order.length] ?? 'system'
  return MODE_LABEL[next]
})
</script>

<template>
  <Button
    severity="secondary"
    text
    size="small"
    :aria-label="`Тема: ${label}. Переключить на «${nextLabel}»`"
    :title="`Тема: ${label}`"
    @click="preferences.cycleThemeMode()"
  >
    <template #icon>
      <component :is="icon" :size="16" aria-hidden="true" />
    </template>
  </Button>
</template>
