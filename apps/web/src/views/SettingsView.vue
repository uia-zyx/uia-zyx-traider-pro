<script setup lang="ts">
/**
 * Settings.
 *
 * Everything on this page is either a local preference (persisted) or a
 * read-only diagnostic. The service has no authentication: there is no token
 * to enter or store anywhere.
 */
import { computed } from 'vue'
import SelectButton from 'primevue/selectbutton'
import ToggleSwitch from 'primevue/toggleswitch'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import GlassCard from '@/components/ui/GlassCard.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import { usePreferencesStore, type Density, type ThemeMode } from '@/stores/preferences'
import { useReady, useAlgorithms } from '@/api/queries'

const preferences = usePreferencesStore()
const ready = useReady()
const algorithms = useAlgorithms()

const THEME_OPTIONS: Array<{ label: string; value: ThemeMode }> = [
  { label: 'Светлая', value: 'light' },
  { label: 'Тёмная', value: 'dark' },
  { label: 'Системная', value: 'system' },
]

const DENSITY_OPTIONS: Array<{ label: string; value: Density }> = [
  { label: 'Комфортная', value: 'comfortable' },
  { label: 'Компактная', value: 'compact' },
]

const themeValue = computed({
  get: () => preferences.themeMode,
  set: (value: ThemeMode) => preferences.setThemeMode(value),
})

const densityValue = computed({
  get: () => preferences.density,
  set: (value: Density) => preferences.setDensity(value),
})

const schedules = [
  {
    name: 'Справочник инструментов',
    cadence: 'каждые 30 минут',
  },
  {
    name: 'Догрузка свечей после закрытия бара',
    cadence: 'каждые 5 минут',
  },
]

/** Compactly label the readiness checks the server really runs. */
const READY_LABELS: Record<string, string> = {
  'sqlite:jobs': 'База задач',
  'sqlite:market': 'База рынка',
  'sqlite:models': 'База моделей',
  'sqlite:oms': 'База заявок',
  cache_dir: 'Каталог кэша',
}

function readyLabel(name: string): string {
  return READY_LABELS[name] ?? name
}
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Система</p>
        <h1>Настройки</h1>
        <p class="page-head__lead">Оформление, плотность и хранение данных.</p>
      </div>
    </div>

    <div class="panes-2">
      <div class="u-stack">
        <GlassPanel label="Оформление">
          <div class="setting">
            <div class="setting__text">
              <label id="theme-label" class="setting__label">Тема</label>
              <p class="setting__hint u-muted">Системная — как в операционной системе.</p>
            </div>
            <SelectButton
              v-model="themeValue"
              :options="THEME_OPTIONS"
              option-label="label"
              option-value="value"
              :allow-empty="false"
              aria-labelledby="theme-label"
            />
          </div>

          <div class="setting">
            <div class="setting__text">
              <label id="density-label" class="setting__label">Плотность интерфейса</label>
              <p class="setting__hint u-muted">Компактная — больше строк без прокрутки.</p>
            </div>
            <SelectButton
              v-model="densityValue"
              :options="DENSITY_OPTIONS"
              option-label="label"
              option-value="value"
              :allow-empty="false"
              aria-labelledby="density-label"
            />
          </div>

          <div class="setting">
            <div class="setting__text">
              <label for="glass-toggle" class="setting__label">Стеклянные панели</label>
              <p class="setting__hint u-muted">Размытие шапки, меню и диалогов.</p>
            </div>
            <ToggleSwitch
              id="glass-toggle"
              :model-value="preferences.glass"
              @update:model-value="(value) => preferences.setGlass(Boolean(value))"
            />
          </div>

          <p v-if="preferences.reducedMotion" class="setting__note u-muted">
            Уменьшение движения включено системой — анимации отключены.
          </p>
        </GlassPanel>

        <GlassPanel label="Расписание фоновых задач">
          <p class="u-muted">
            Что и как часто обновляется само, время московское.
          </p>
          <ul class="schedules">
            <li v-for="item in schedules" :key="item.name" class="schedules__item">
              <div>
                <strong>{{ item.name }}</strong>
                <p class="u-muted">{{ item.cadence }}</p>
              </div>
            </li>
          </ul>
        </GlassPanel>

        <GlassPanel label="Реальная торговля">
          <div class="broker">
            <div class="broker__status">
              <StatusIndicator status="unavailable" label="Недоступна" />
              <p class="u-muted">
                Реальная торговля через БКС пока недоступна. Доступны виртуальные счета
                и история торгов MOEX.
              </p>
            </div>
          </div>
        </GlassPanel>
      </div>

      <div class="u-stack">
        <GlassPanel label="Готовность">
          <RetryPanel
            v-if="ready.isError.value"
            :error="ready.error.value"
            compact
            title="Проверка готовности недоступна"
            @retry="ready.refetch()"
          />
          <SkeletonBlock v-else-if="ready.isPending.value" :lines="2" />
          <ul v-else class="checks">
            <li v-for="check in ready.data.value?.checks ?? []" :key="check.name" class="checks__item">
              <StatusIndicator :status="check.ok ? 'ok' : 'failed'" size="sm" :label="check.ok ? 'Норма' : 'Сбой'" />
              <span class="checks__name">{{ readyLabel(check.name) }}</span>
            </li>
            <li v-if="(ready.data.value?.checks ?? []).length === 0" class="u-muted">
              Проверки готовности не выполнились.
            </li>
          </ul>
        </GlassPanel>

        <GlassCard title="Алгоритмы" subtitle="Из каталога алгоритмов">
          <RetryPanel
            v-if="algorithms.isError.value"
            :error="algorithms.error.value"
            compact
            @retry="algorithms.refetch()"
          />
          <SkeletonBlock v-else-if="algorithms.isPending.value" :lines="5" />
          <ul v-else class="algos">
            <li
              v-for="algorithm in algorithms.data.value ?? []"
              :key="algorithm.algorithm_id"
              class="algos__item"
            >
              <StatusIndicator :status="algorithm.status" size="sm" />
              <span class="algos__name">{{ algorithm.label }}</span>
              <span class="algos__family u-muted">{{ algorithm.family }}</span>
            </li>
          </ul>
        </GlassCard>

        <GlassCard title="Хранение данных" subtitle="Всё остаётся на этом компьютере">
          <ul class="security">
            <li>
              <strong>Настройки интерфейса</strong> — тема, плотность, выбранный счёт —
              сохраняются в этом браузере.
            </li>
            <li>
              <strong>Входа и паролей нет.</strong> Сервис работает только на этом
              компьютере и не требует логина.
            </li>
            <li>
              <strong>Данные не покидают компьютер.</strong> Наружу уходят только запросы
              к MOEX.
            </li>
          </ul>
        </GlassCard>
      </div>
    </div>
  </div>
</template>

<style scoped>
.setting {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--space-4);
  padding-block: var(--space-3);
  border-bottom: 1px solid var(--border);
  flex-wrap: wrap;
}

.setting:last-of-type {
  border-bottom: 0;
}

.setting__text {
  min-width: 0;
  flex: 1 1 220px;
}

.setting__label {
  font-weight: 600;
  font-size: var(--font-14);
}

.setting__hint {
  font-size: var(--font-12);
  margin-top: 2px;
  max-width: 52ch;
}

.setting__note {
  font-size: var(--font-12);
  margin-top: var(--space-2);
}

.section-title {
  font-size: var(--font-12);
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--muted);
  font-weight: 700;
}

.schedules {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.schedules__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  font-size: var(--font-12);
  flex-wrap: wrap;
}

.schedules__item code {
  color: var(--muted);
  font-size: 10px;
}

.broker {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  align-items: flex-start;
}

.broker__status {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  font-size: var(--font-12);
}

.broker__reason {
  font-size: 11px;
  max-width: 56ch;
}

.kv {
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.kv__row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-3);
  font-size: var(--font-12);
}

.kv__row dt {
  color: var(--muted);
}

.kv__row dd {
  margin: 0;
  font-weight: 500;
}

.checks,
.features,
.algos {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.checks__item,
.features__item,
.algos__item {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--font-12);
  min-width: 0;
}

.checks__name {
  font-weight: 500;
}

.checks__detail {
  margin-inline-start: auto;
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 50%;
}

.algos__name {
  font-weight: 500;
}

.algos__family {
  margin-inline-start: auto;
  font-size: 11px;
}

.caps {
  display: flex;
  gap: var(--space-2);
  flex-wrap: wrap;
  margin-top: var(--space-2);
}

.diag__hint {
  font-size: 11px;
  line-height: 1.5;
}

.diag__actions {
  display: flex;
  gap: var(--space-2);
}

.diag__list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
}

.diag__item {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  padding: 2px 0;
  min-width: 0;
}

.diag__method {
  color: var(--muted);
  flex-shrink: 0;
  width: 42px;
}

.diag__path {
  min-width: 0;
  flex: 1 1 auto;
}

.diag__id {
  flex-shrink: 0;
  color: var(--muted);
}

.diag__empty {
  font-size: 11px;
}

.security {
  margin: 0;
  padding-inline-start: var(--space-4);
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  font-size: var(--font-12);
  line-height: 1.5;
}

.security code {
  background: var(--canvas);
  padding: 1px 4px;
  border-radius: 3px;
  border: 1px solid var(--border);
}
</style>
