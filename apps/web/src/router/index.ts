/**
 * Router.
 *
 * Every route is lazily imported so the initial bundle stays small (charts and
 * Vue Flow are only pulled in by the screens that need them). `meta.title` and
 * `meta.nav` drive the document title, the sidebar highlight and the bottom nav.
 */

import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'

declare module 'vue-router' {
  interface RouteMeta {
    /** Short title used in the document title and the header breadcrumb. */
    title: string
    /** Longer description for the header subtitle. */
    subtitle?: string
    /** Sidebar / bottom-nav identity; omitted for non-navigational routes. */
    nav?: 'ai-agents' | 'overview' | 'screener' | 'lab' | 'models' | 'simulations' | 'deployments' | 'terminal' | 'accounts' | 'data' | 'jobs' | 'settings' | 'reports'
    /** Icon name resolved by the shell (see `AppSidebar`). */
    icon?: string
    /** Hide the page header (the Terminal docks its own toolbar). */
    bare?: boolean
  }
}

const routes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'overview',
    component: () => import('@/views/OverviewView.vue'),
    meta: { title: 'Обзор', subtitle: 'Состояние рынка, задач и моделей', nav: 'overview', icon: 'House' },
  },
  {
    path: '/ai-agents',
    name: 'ai-agents',
    component: () => import('@/views/AiAgentsView.vue'),
    meta: { title: 'AI-агенты', subtitle: 'Новости и виртуальные заявки', nav: 'ai-agents', icon: 'Bot' },
  },
  {
    path: '/screener',
    name: 'screener',
    component: () => import('@/views/ScreenerView.vue'),
    meta: {
      title: 'Скринер',
      subtitle: 'Отбор акций MOEX по ожидаемой доходности',
      nav: 'screener',
      icon: 'Funnel',
    },
  },
  {
    path: '/lab',
    name: 'lab',
    component: () => import('@/views/LabView.vue'),
    meta: {
      title: 'Лаборатория',
      subtitle: 'Обучение и проверка моделей',
      nav: 'lab',
      icon: 'FlaskConical',
    },
  },
  {
    path: '/models',
    name: 'models',
    component: () => import('@/views/ModelsView.vue'),
    meta: {
      title: 'Модели',
      subtitle: 'Сравнение, проверка и допуск к paper-торговле',
      nav: 'models',
      icon: 'Layers',
    },
  },
  {
    path: '/simulations',
    name: 'simulations',
    component: () => import('@/views/SimulationsView.vue'),
    meta: {
      title: 'Симуляции',
      subtitle: 'Replay без доступа к будущим данным',
      nav: 'simulations',
      icon: 'CirclePlay',
    },
  },
  {
    path: '/deployments',
    name: 'deployments',
    component: () => import('@/views/DeploymentsView.vue'),
    meta: {
      title: 'Развёртывания',
      subtitle: 'Модель, счёт и набор; исполнителя нет',
      nav: 'deployments',
      icon: 'Bot',
    },
  },
  {
    path: '/terminal',
    name: 'terminal',
    component: () => import('@/views/TerminalView.vue'),
    meta: {
      title: 'Терминал',
      subtitle: 'График, стакан заявок и виртуальные сделки',
      nav: 'terminal',
      icon: 'ChartCandlestick',
      bare: true,
    },
  },
  {
    path: '/reports',
    name: 'reports',
    component: () => import('@/views/ReportsView.vue'),
    meta: {
      title: 'Отчёты',
      subtitle: 'Результаты прогонов и выгрузка',
      nav: 'reports',
      icon: 'FileText',
    },
  },
  {
    path: '/accounts',
    name: 'accounts',
    component: () => import('@/views/AccountsView.vue'),
    meta: {
      title: 'Счета',
      subtitle: 'Виртуальные счета и сверка журнала операций',
      nav: 'accounts',
      icon: 'Wallet',
    },
  },
  {
    path: '/data',
    name: 'data',
    component: () => import('@/views/DataView.vue'),
    meta: {
      title: 'Данные',
      subtitle: 'Загрузка MOEX, покрытие и кэш',
      nav: 'data',
      icon: 'Database',
    },
  },
  {
    path: '/jobs',
    name: 'jobs',
    component: () => import('@/views/JobsView.vue'),
    meta: {
      title: 'Задачи',
      subtitle: 'Очередь, журналы и повторные запуски',
      nav: 'jobs',
      icon: 'ListChecks',
    },
  },
  {
    path: '/settings',
    name: 'settings',
    component: () => import('@/views/SettingsView.vue'),
    meta: {
      title: 'Настройки',
      subtitle: 'Тема, плотность и состояние окружения',
      nav: 'settings',
      icon: 'Settings',
    },
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/views/NotFoundView.vue'),
    meta: { title: 'Страница не найдена' },
  },
]

export const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes,
  scrollBehavior(to, _from, savedPosition) {
    if (savedPosition) return savedPosition
    if (to.hash) return { el: to.hash, behavior: 'smooth' }
    return { top: 0 }
  },
})

const APP_NAME = 'Traider Pro'

router.afterEach((to) => {
  const title = to.meta.title
  document.title = title ? `${title} · ${APP_NAME}` : APP_NAME
})

export { routes }
export default router
