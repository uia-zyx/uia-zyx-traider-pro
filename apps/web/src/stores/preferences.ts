/**
 * UI preferences (Pinia).
 *
 * Persisted keys match the pre-paint script in `index.html`, so the first paint
 * already has the right theme: `traider.theme.mode`, `traider.density`.
 * Additive keys are namespaced the same way. NO secret ever lands here.
 */

import { defineStore } from 'pinia'
import { computed, ref, watch } from 'vue'

export type ThemeMode = 'light' | 'dark' | 'system'
export type Density = 'compact' | 'comfortable'

const KEYS = {
  themeMode: 'traider.theme.mode',
  density: 'traider.density',
  glass: 'traider.glass',
  sidebarCollapsed: 'traider.sidebar.collapsed',
  reducedMotion: 'traider.reducedMotion',
  terminalIndicators: 'traider.terminal.indicators',
} as const

function readString<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  try {
    const raw = localStorage.getItem(key)
    if (raw && (allowed as readonly string[]).includes(raw)) return raw as T
  } catch {
    /* storage can be blocked — fall through to the default */
  }
  return fallback
}

function readBoolean(key: string, fallback: boolean): boolean {
  try {
    const raw = localStorage.getItem(key)
    if (raw === '1' || raw === 'true') return true
    if (raw === '0' || raw === 'false') return false
  } catch {
    /* ignore */
  }
  return fallback
}

function write(key: string, value: string): void {
  try {
    localStorage.setItem(key, value)
  } catch {
    /* quota/private mode: preferences are a convenience, never a requirement */
  }
}

function prefersDark(): boolean {
  if (typeof window === 'undefined' || !window.matchMedia) return false
  return window.matchMedia('(prefers-color-scheme: dark)').matches
}

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || !window.matchMedia) return false
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

/**
 * Read a list of identifiers from storage.
 *
 * Only identifier-shaped strings are accepted: a corrupted entry must not be
 * able to turn into a request path, so anything with a slash, space or an
 * unreasonable length is dropped.
 */
function readIds(key: string, fallback: string[] = []): string[] {
  try {
    const raw = localStorage.getItem(key)
    if (!raw) return fallback
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    return parsed
      .filter((item): item is string => typeof item === 'string')
      .map((item) => item.trim())
      .filter((item) => /^[a-z0-9_]{1,48}$/.test(item))
      .slice(0, 64)
  } catch {
    return []
  }
}

export const usePreferencesStore = defineStore('preferences', () => {
  /* -------- state ------------------------------------------------------- */
  // Obsidian Pro: dark is the primary theme for a new user.
  const themeMode = ref<ThemeMode>(readString(KEYS.themeMode, ['light', 'dark', 'system'] as const, 'dark'))
  const density = ref<Density>(readString(KEYS.density, ['compact', 'comfortable'] as const, 'comfortable'))
  const glass = ref<boolean>(readBoolean(KEYS.glass, true))
  const sidebarCollapsed = ref<boolean>(readBoolean(KEYS.sidebarCollapsed, false))
  const systemPrefersDark = ref<boolean>(prefersDark())
  const systemPrefersReducedMotion = ref<boolean>(prefersReducedMotion())
  /** Indicator ids the terminal draws; identifiers only, never values. */
  const terminalIndicators = ref<string[]>(readIds(KEYS.terminalIndicators, ['ema_price_21','ema_price_50','vwap_price','rsi_14','macd_hist_pct']))

  /* -------- derived ----------------------------------------------------- */
  const resolvedTheme = computed<'light' | 'dark'>(() => {
    if (themeMode.value === 'system') return systemPrefersDark.value ? 'dark' : 'light'
    return themeMode.value
  })

  const reducedMotion = computed(() => systemPrefersReducedMotion.value)

  /* -------- apply to the document -------------------------------------- */
  function applyToDocument(): void {
    if (typeof document === 'undefined') return
    const root = document.documentElement
    root.dataset.theme = resolvedTheme.value
    root.classList.toggle('dark', resolvedTheme.value === 'dark')
    root.style.colorScheme = resolvedTheme.value
    root.dataset.density = density.value
    root.dataset.glass = glass.value ? 'on' : 'off'
    if (sidebarCollapsed.value) root.dataset.rail = 'collapsed'
    else delete root.dataset.rail
  }

  /** Called once from `main.ts` before mount, and by watchers afterwards. */
  function initialize(): void {
    if (typeof window !== 'undefined' && window.matchMedia) {
      const darkQuery = window.matchMedia('(prefers-color-scheme: dark)')
      const motionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
      const onDark = (event: MediaQueryListEvent): void => {
        systemPrefersDark.value = event.matches
      }
      const onMotion = (event: MediaQueryListEvent): void => {
        systemPrefersReducedMotion.value = event.matches
      }
      darkQuery.addEventListener('change', onDark)
      motionQuery.addEventListener('change', onMotion)
      systemPrefersDark.value = darkQuery.matches
      systemPrefersReducedMotion.value = motionQuery.matches
    }
    applyToDocument()
  }

  /* -------- actions ----------------------------------------------------- */
  function setThemeMode(mode: ThemeMode): void {
    themeMode.value = mode
    write(KEYS.themeMode, mode)
    applyToDocument()
  }

  /** Cycles light → dark → system (used by the header toggle button). */
  function cycleThemeMode(): void {
    const order: ThemeMode[] = ['light', 'dark', 'system']
    const index = order.indexOf(themeMode.value)
    setThemeMode(order[(index + 1) % order.length] ?? 'system')
  }

  function toggleTheme(): void {
    setThemeMode(resolvedTheme.value === 'dark' ? 'light' : 'dark')
  }

  function setDensity(next: Density): void {
    density.value = next
    write(KEYS.density, next)
    applyToDocument()
  }

  function setGlass(next: boolean): void {
    glass.value = next
    write(KEYS.glass, next ? '1' : '0')
    applyToDocument()
  }

  function toggleGlass(): void {
    setGlass(!glass.value)
  }

  function setSidebarCollapsed(next: boolean): void {
    sidebarCollapsed.value = next
    write(KEYS.sidebarCollapsed, next ? '1' : '0')
    applyToDocument()
  }

  function toggleSidebar(): void {
    setSidebarCollapsed(!sidebarCollapsed.value)
  }

  /**
   * Remember which indicators the terminal shows.
   *
   * Values are *not* stored: only ids. Storing prices in localStorage was the
   * old failure mode where a stale quote could reappear after a restart.
   */
  function setTerminalIndicators(ids: string[]): void {
    const clean = [...new Set(ids.filter((item) => /^[a-z0-9_]{1,48}$/.test(item)))].slice(0, 64)
    terminalIndicators.value = clean
    write(KEYS.terminalIndicators, JSON.stringify(clean))
  }

  /* -------- persistence safety net ------------------------------------- */
  watch(resolvedTheme, applyToDocument)
  watch(density, applyToDocument)
  watch(glass, applyToDocument)
  watch(sidebarCollapsed, applyToDocument)

  return {
    // state
    themeMode,
    density,
    glass,
    sidebarCollapsed,
    systemPrefersDark,
    systemPrefersReducedMotion,
    terminalIndicators,
    // derived
    resolvedTheme,
    reducedMotion,
    // lifecycle
    initialize,
    applyToDocument,
    // actions
    setThemeMode,
    cycleThemeMode,
    toggleTheme,
    setDensity,
    setGlass,
    toggleGlass,
    setSidebarCollapsed,
    toggleSidebar,
    setTerminalIndicators,
  }
})
