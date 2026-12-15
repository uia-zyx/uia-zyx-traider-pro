<script setup lang="ts">
/**
 * Settings.
 *
 * Everything on this page is either a local preference (persisted) or a
 * read-only diagnostic. The service has no authentication: there is no token
 * to enter or store anywhere.
 */
import { computed, ref } from 'vue'
import Button from 'primevue/button'
import SelectButton from 'primevue/selectbutton'
import ToggleSwitch from 'primevue/toggleswitch'
import Tag from 'primevue/tag'
import GlassPanel from '@/components/ui/GlassPanel.vue'
import GlassCard from '@/components/ui/GlassCard.vue'
import StatusIndicator from '@/components/ui/StatusIndicator.vue'
import RetryPanel from '@/components/ui/RetryPanel.vue'
import SkeletonBlock from '@/components/ui/SkeletonBlock.vue'
import { usePreferencesStore, type Density, type ThemeMode } from '@/stores/preferences'
import { useCapabilities, useHealth, useReady, useAlgorithms } from '@/api/queries'
import { getRecentRequestIds, clearRecentRequestIds } from '@/api/client'
import { activeSubscriptions } from '@/api/sse'
import { formatDateTime } from '@/lib/format'

const preferences = usePreferencesStore()
const health = useHealth({ refetchInterval: 30_000 })
const ready = useReady()
const capabilities = useCapabilities()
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

/** Refreshed on demand so the list reflects the last actions, not a stale copy. */
const requestIds = ref(getRecentRequestIds())

function refreshDiagnostics(): void {
  requestIds.value = getRecentRequestIds()
  health.refetch()
  ready.refetch()
}

function clearDiagnostics(): void {
  clearRecentRequestIds()
  requestIds.value = []
}

const subscriptions = computed(() => activeSubscriptions())

const features = computed(() => {
  const entries = Object.entries(capabilities.data.value?.features ?? {})
  return entries.sort(([a], [b]) => a.localeCompare(b))
})

/** Russian labels for capability flags — no flag is displayed under a raw key. */
const FEATURE_LABELS: Record<string, string> = {
  paper_trading: 'Виртуальная торговля',
  replay: 'Сессии воспроизведения',
  screener: 'Скринер',
  feature_graph: 'Графы признаков',
  training: 'Обучение моделей',
  bcs_live: 'Реальная торговля через БКС',
  bcs_sandbox: 'Песочница БКС',
  outbox: 'Очередь исходящих заявок',
}

function featureLabel(key: string): string {
  return FEATURE_LABELS[key] ?? key
}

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

const enabledFeatures = computed(() =>
  features.value.filter(([, enabled]) => enabled).map(([key]) => featureLabel(key)),
)
</script>

<template>
  <div class="workspace">
    <div class="page-head">
      <div class="page-head__title">
        <p class="page-head__eyebrow">Система</p>
        <h1>Настройки</h1>
        <p class="page-head__lead">Оформление, плотность и локальное окружение.</p>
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
            Планировщик локального сервера, время МСК.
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

        <GlassPanel label="Брокер">
          <div class="broker">
            <div class="broker__status">
              <StatusIndicator status="unavailable" label="Не подключён" />
              <p class="u-muted">Только виртуальные счета и история MOEX.</p>
            </div>
            <Button
              label="Подключить БКС"
              severity="secondary"
              disabled
              aria-describedby="bcs-reason"
            />
            <p id="bcs-reason" class="broker__reason u-muted">
              Недоступно: интеграция с БКС не реализована на сервере.
            </p>
          </div>
        </GlassPanel>
      </div>

      <div class="u-stack">
        <GlassPanel label="Состояние окружения">
          <div class="u-row u-row--nowrap">
            <p class="u-grow section-title">Окружение</p>
            <Button
              aria-label="Обновить диагностику"
              severity="secondary"
              text
              size="small"
              @click="refreshDiagnostics"
            >
              <template #icon><span class="pi pi-refresh" aria-hidden="true" /></template>
            </Button>
          </div>

          <RetryPanel
            v-if="health.isError.value"
            :error="health.error.value"
            compact
            title="Health недоступен"
            @retry="health.refetch()"
          />

          <SkeletonBlock v-else-if="health.isPending.value" :lines="3" />

          <dl v-else class="kv">
            <div class="kv__row">
              <dt>Состояние</dt>
              <dd><StatusIndicator :status="health.data.value?.status" /></dd>
            </div>
            <div class="kv__row">
              <dt>Версия API</dt>
              <dd class="u-mono">{{ health.data.value?.version ?? '—' }}</dd>
            </div>
            <div class="kv__row">
              <dt>Время сервера</dt>
              <dd class="u-tabular">{{ formatDateTime(health.data.value?.time) }}</dd>
            </div>
          </dl>

          <h3 class="section-title">Готовность</h3>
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
              <span v-if="check.detail" class="checks__detail u-muted">{{ check.detail }}</span>
            </li>
            <li v-if="(ready.data.value?.checks ?? []).length === 0" class="u-muted">
              Сервер не вернул ни одной проверки.
            </li>
          </ul>

          <h3 class="section-title">Возможности</h3>
          <RetryPanel
            v-if="capabilities.isError.value"
            :error="capabilities.error.value"
            compact
            title="Список возможностей недоступен"
            @retry="capabilities.refetch()"
          />
          <SkeletonBlock v-else-if="capabilities.isPending.value" :lines="4" />
          <p v-if="features.length === 0" class="u-muted">Флаги возможностей не опубликованы.</p>
          <p v-else class="features-line">
            <template v-for="(label, index) in enabledFeatures" :key="label">
              <span>{{ label }}</span><span v-if="index < enabledFeatures.length - 1" class="u-muted"> · </span>
            </template>
          </p>

          <div class="caps">
            <Tag :value="`среда: ${capabilities.data.value?.environment ?? '—'}`" severity="secondary" />
            <Tag :value="`рынок: ${capabilities.data.value?.market ?? '—'}`" severity="secondary" />
            <Tag
              :value="`live: ${capabilities.data.value?.live_trading ? 'вкл' : 'выкл'}`"
              :severity="capabilities.data.value?.live_trading ? 'danger' : 'success'"
            />
          </div>

          <p v-if="capabilities.data.value?.live_reason" class="broker__reason u-muted">
            {{ capabilities.data.value.live_reason }}
          </p>
        </GlassPanel>

        <GlassCard title="Алгоритмы" subtitle="Из каталога research-движка">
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

        <GlassCard title="Диагностика" subtitle="Идентификаторы последних запросов">
          <p class="u-muted diag__hint">
            Идентификаторы помогают сопоставить действие в интерфейсе с записью в журнале
            сервера. Они не содержат секретов.
          </p>

          <div class="diag__actions">
            <Button label="Обновить" severity="secondary" size="small" @click="refreshDiagnostics" />
            <Button
              label="Очистить"
              severity="secondary"
              text
              size="small"
              :disabled="requestIds.length === 0"
              @click="clearDiagnostics"
            />
          </div>

          <ul v-if="requestIds.length > 0" class="diag__list">
            <li v-for="trace in requestIds.slice(0, 10)" :key="`${trace.at}-${trace.requestId}`" class="diag__item">
              <code class="u-mono diag__method">{{ trace.method }}</code>
              <span class="diag__path u-truncate">{{ trace.path }}</span>
              <code class="u-mono diag__id">{{ trace.requestId.slice(0, 8) }}</code>
            </li>
          </ul>
          <p v-else class="u-muted diag__empty">
            Запросов пока не было или идентификаторы очищены.
          </p>

          <hr class="u-divider" />

          <h3 class="section-title">Потоки событий</h3>
          <p v-if="subscriptions.length === 0" class="u-muted diag__empty">
            Нет открытых потоков событий (SSE).
          </p>
          <ul v-else class="diag__list">
            <li v-for="id in subscriptions" :key="id" class="diag__item">
              <code class="u-mono">{{ id }}</code>
            </li>
          </ul>
        </GlassCard>

        <GlassCard title="Безопасность" subtitle="Что и где хранится">
          <ul class="security">
            <li>
              <strong>Настройки интерфейса</strong> — тема, плотность, выбранный счёт —
              хранятся в <code>localStorage</code> этого браузера.
            </li>
            <li>
              <strong>Секретов и входа нет.</strong> Сервис локальный и
              однопользовательский: логин, пароль и токены не требуются. Доступ к API
              ограничен привязкой к <code>127.0.0.1</code> и проверкой
              <code>Origin</code> для изменяющих запросов.
            </li>
            <li>
              <strong>Данные не покидают машину.</strong> Сервер работает локально,
              наружу уходят только запросы к MOEX ISS.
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
