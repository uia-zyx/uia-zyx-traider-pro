/**
 * Working context (Pinia).
 *
 * The single place that knows "what the user is currently looking at": the
 * selected paper account, the selected dataset/manifest, the market mode and the
 * instrument under the cursor. Views read from here instead of passing props
 * through five levels, and the shell can show the context in the status bar.
 *
 * Persistence is intentional but limited to *identifiers* — never money, never
 * credentials. A stale id is validated against the server before it is used.
 */

import { defineStore } from 'pinia'
import { computed, ref, watch } from 'vue'

export type MarketMode = 'paper' | 'replay'

const KEYS = {
  accountId: 'traider.context.accountId',
  manifestId: 'traider.context.manifestId',
  mode: 'traider.context.mode',
  intervalMin: 'traider.context.intervalMin',
  symbol: 'traider.context.symbol',
} as const

function read(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function write(key: string, value: string | null): void {
  try {
    if (value === null || value === '') localStorage.removeItem(key)
    else localStorage.setItem(key, value)
  } catch {
    /* ignore — context is a convenience */
  }
}

export const useContextStore = defineStore('context', () => {
  /* -------- state ------------------------------------------------------- */
  const accountId = ref<string | null>(read(KEYS.accountId))
  const manifestId = ref<string | null>(read(KEYS.manifestId))
  const mode = ref<MarketMode>(read(KEYS.mode) === 'replay' ? 'replay' : 'paper')
  const intervalMin = ref<number>(Number(read(KEYS.intervalMin)) || 60)
  const instrumentId = ref<string | null>(null)
  const symbol = ref<string | null>(read(KEYS.symbol))
  /** Hand-off channel between views: screener → lab, screener → data, model → terminal. */
  const pendingUniverse = ref<string[]>([])
  const pendingModelId = ref<string | null>(null)
  /** Instruments picked in the screener and waiting to be downloaded on the Data screen. */
  const pendingDataInstrumentIds = ref<string[]>([])
  const pendingDataInstrumentLabels = ref<Record<string, string>>({})

  /* -------- derived ----------------------------------------------------- */
  const hasAccount = computed(() => Boolean(accountId.value))
  const hasDataset = computed(() => Boolean(manifestId.value))
  const contextLabel = computed(() => {
    if (symbol.value) return symbol.value
    if (instrumentId.value) return instrumentId.value
    return 'инструмент не выбран'
  })

  /* -------- actions ----------------------------------------------------- */
  function setAccountId(next: string | null): void {
    accountId.value = next
  }

  function setManifestId(next: string | null): void {
    manifestId.value = next
  }

  function setMode(next: MarketMode): void {
    mode.value = next
  }

  function setIntervalMin(next: number): void {
    intervalMin.value = Number.isFinite(next) && next > 0 ? next : 60
  }

  function selectInstrument(nextInstrumentId: string | null, nextSymbol?: string | null): void {
    instrumentId.value = nextInstrumentId
    symbol.value = nextInstrumentId ? (nextSymbol ?? null) : null
  }

  function setPendingUniverse(instrumentIds: string[]): void {
    pendingUniverse.value = [...instrumentIds]
  }

  function consumePendingUniverse(): string[] {
    const value = pendingUniverse.value
    pendingUniverse.value = []
    return value
  }

  function setPendingModel(modelId: string | null): void {
    pendingModelId.value = modelId
  }

  function consumePendingModel(): string | null {
    const value = pendingModelId.value
    pendingModelId.value = null
    return value
  }

  /** Hand instruments from the screener to the Data screen's download form. */
  function setPendingDataInstruments(ids: string[], labels: Record<string, string> = {}): void {
    pendingDataInstrumentIds.value = [...ids]
    pendingDataInstrumentLabels.value = { ...labels }
  }

  function consumePendingDataInstruments(): { ids: string[]; labels: Record<string, string> } {
    const value = {
      ids: [...pendingDataInstrumentIds.value],
      labels: { ...pendingDataInstrumentLabels.value },
    }
    pendingDataInstrumentIds.value = []
    pendingDataInstrumentLabels.value = {}
    return value
  }

  function clearPendingDataInstruments(): void {
    pendingDataInstrumentIds.value = []
    pendingDataInstrumentLabels.value = {}
  }

  function reset(): void {
    accountId.value = null
    manifestId.value = null
    instrumentId.value = null
    symbol.value = null
    pendingUniverse.value = []
    pendingModelId.value = null
    pendingDataInstrumentIds.value = []
    pendingDataInstrumentLabels.value = {}
    mode.value = 'paper'
    intervalMin.value = 60
  }

  watch(accountId, (value) => write(KEYS.accountId, value))
  watch(manifestId, (value) => write(KEYS.manifestId, value))
  watch(mode, (value) => write(KEYS.mode, value))
  watch(intervalMin, (value) => write(KEYS.intervalMin, String(value)))
  watch(symbol, (value) => write(KEYS.symbol, value))

  return {
    // state
    accountId,
    manifestId,
    mode,
    intervalMin,
    instrumentId,
    symbol,
    pendingUniverse,
    pendingModelId,
    pendingDataInstrumentIds,
    pendingDataInstrumentLabels,
    // derived
    hasAccount,
    hasDataset,
    contextLabel,
    // actions
    setAccountId,
    setManifestId,
    setMode,
    setIntervalMin,
    selectInstrument,
    setPendingUniverse,
    consumePendingUniverse,
    setPendingModel,
    consumePendingModel,
    setPendingDataInstruments,
    consumePendingDataInstruments,
    clearPendingDataInstruments,
    reset,
  }
})
