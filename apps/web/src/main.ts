/**
 * Application entry point.
 *
 * Order matters:
 * 1. install Pinia, restore persisted UI preferences, apply `<html>` attributes;
 * 2. install Vue Query with conservative defaults (no retry storms on mutations);
 * 3. install PrimeVue with an Aura preset re-tinted from the design tokens;
 * 4. mount.
 */

import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { VueQueryPlugin, QueryClient, type VueQueryPluginOptions } from '@tanstack/vue-query'
import PrimeVue from 'primevue/config'
import ToastService from 'primevue/toastservice'
import ConfirmationService from 'primevue/confirmationservice'
import Tooltip from 'primevue/tooltip'
import { definePreset } from '@primeuix/themes'
import Aura from '@primeuix/themes/aura'

import App from './App.vue'
import router from './router'
import { usePreferencesStore } from './stores/preferences'
import { ApiError } from './api/client'
import './styles/main.css'

/* ------------------------------------------------------------------------- */
/* PrimeVue theme                                                            */
/* ------------------------------------------------------------------------- */

/**
 * Aura re-tinted to the Obsidian Pro tokens: primary = #375B9E (light) /
 * #B5C8ED (dark). The token bridge in `styles/main.css` refines the rest.
 */
const TraiderPreset = definePreset(Aura, {
  semantic: {
    primary: {
      50: '#eef2f9',
      100: '#dce5f3',
      200: '#b9cbe8',
      300: '#96b1dc',
      400: '#7397d0',
      500: '#375B9E',
      600: '#2F4F8C',
      700: '#264379',
      800: '#1E3561',
      900: '#162849',
      950: '#0E1A30',
    },
    focusRing: {
      width: '2px',
      style: 'solid',
      color: 'var(--focus)',
      offset: '3px',
    },
    borderRadius: {
      none: '0',
      xs: '6px',
      sm: '8px',
      md: 'var(--radius-md)',
      lg: 'var(--radius-lg)',
      xl: '20px',
    },
  },
})

/* ------------------------------------------------------------------------- */
/* Vue Query                                                                */
/* ------------------------------------------------------------------------- */

function shouldRetryQuery(failureCount: number, error: unknown): boolean {
  if (failureCount >= 2) return false
  if (error instanceof ApiError) {
    if (error.code === 'aborted') return false
    // Never retry contract errors — the endpoint simply is not there.
    if (error.status === 404 || error.status === 405 || error.status === 501) return false
    if (error.status === 401 || error.status === 403) return false
    return error.isNetwork || error.retryable
  }
  return false
}

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // A read is safe to retry twice; the client itself already retries GETs,
      // so keep this small to avoid a retry storm in the browser.
      retry: shouldRetryQuery,
      retryDelay: (attempt) => Math.min(500 * 2 ** attempt, 4000),
      staleTime: 15_000,
      gcTime: 5 * 60_000,
      refetchOnWindowFocus: false,
      refetchOnReconnect: true,
    },
    mutations: {
      // A mutation is never retried automatically: idempotency keys make an
      // explicit user retry safe, an implicit one confusing.
      retry: 0,
    },
  },
})

const vueQueryOptions: VueQueryPluginOptions = { queryClient }

/* ------------------------------------------------------------------------- */
/* App                                                                       */
/* ------------------------------------------------------------------------- */

const app = createApp(App)
const pinia = createPinia()

app.use(pinia)

// Preferences must be applied before the first render so no widget paints in
// the wrong theme.
const preferences = usePreferencesStore(pinia)
preferences.initialize()

app.use(VueQueryPlugin, vueQueryOptions)
app.use(router)
app.use(PrimeVue, {
  theme: {
    preset: TraiderPreset,
    options: {
      darkModeSelector: '[data-theme="dark"]',
      cssLayer: {
        name: 'primevue',
        order: 'theme, base, primevue, components, utilities',
      },
    },
  },
  ripple: false,
  inputVariant: 'outlined',
  locale: {
    accept: 'Да',
    reject: 'Нет',
    choose: 'Выбрать',
    upload: 'Загрузить',
    cancel: 'Отмена',
    clear: 'Очистить',
    completed: 'Завершено',
    dateFormat: 'dd.mm.yy',
    dayNames: ['воскресенье', 'понедельник', 'вторник', 'среда', 'четверг', 'пятница', 'суббота'],
    dayNamesShort: ['вс', 'пн', 'вт', 'ср', 'чт', 'пт', 'сб'],
    dayNamesMin: ['Вс', 'Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб'],
    monthNames: [
      'январь', 'февраль', 'март', 'апрель', 'май', 'июнь',
      'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь',
    ],
    monthNamesShort: [
      'янв', 'фев', 'мар', 'апр', 'май', 'июн',
      'июл', 'авг', 'сен', 'окт', 'ноя', 'дек',
    ],
    today: 'Сегодня',
    weekHeader: 'Нед',
    firstDayOfWeek: 1,
    dateIs: 'Дата',
    noFileChosen: 'Файл не выбран',
    emptyMessage: 'Нет данных',
    emptySelectionMessage: 'Ничего не выбрано',
    searchMessage: 'Найдено: {0}',
    selectionMessage: 'Выбрано: {0}',
    aria: {
      trueLabel: 'Да',
      falseLabel: 'Нет',
      nullLabel: 'Не выбрано',
      pageLabel: 'Страница {page}',
      firstPageLabel: 'Первая страница',
      lastPageLabel: 'Последняя страница',
      nextPageLabel: 'Следующая страница',
      previousPageLabel: 'Предыдущая страница',
      selectLabel: 'Выбрать',
      unselectLabel: 'Снять выбор',
      expandLabel: 'Развернуть',
      collapseLabel: 'Свернуть',
      close: 'Закрыть',
    },
  },
})
app.use(ToastService)
app.use(ConfirmationService)
app.directive('tooltip', Tooltip)

app.config.errorHandler = (error) => {
  // Never let a render error take down the whole app silently. The detail is
  // surfaced through the toast channel by whichever component owns the state.
  console.error('[traider] необработанная ошибка:', error)
}

app.mount('#app')
