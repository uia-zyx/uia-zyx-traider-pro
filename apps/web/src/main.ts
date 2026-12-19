/**
 * Application entry point.
 *
 * Order matters:
 * 1. install Pinia, restore persisted UI preferences, apply `<html>` attributes;
 * 2. install Vue Query with conservative defaults (no retry storms on mutations);
 * 3. configure Element Plus and the Russian locale;
 * 4. mount.
 */

import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { VueQueryPlugin, QueryClient, type VueQueryPluginOptions } from '@tanstack/vue-query'
import { ElConfigProvider } from 'element-plus'
import ru from 'element-plus/es/locale/lang/ru'
import { h } from 'vue'
import 'element-plus/dist/index.css'
import 'element-plus/theme-chalk/dark/css-vars.css'

import App from './App.vue'
import router from './router'
import { usePreferencesStore } from './stores/preferences'
import { ApiError } from './api/client'
import './styles/main.css'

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

const app = createApp({ render: () => h(ElConfigProvider, { locale: ru }, () => h(App)) })
const pinia = createPinia()

app.use(pinia)

// Preferences must be applied before the first render so no widget paints in
// the wrong theme.
const preferences = usePreferencesStore(pinia)
preferences.initialize()

app.use(VueQueryPlugin, vueQueryOptions)
app.use(router)
app.config.errorHandler = (error) => {
  // Never let a render error take down the whole app silently. The detail is
  // surfaced through the toast channel by whichever component owns the state.
  console.error('[traider] необработанная ошибка:', error)
}

app.mount('#app')
