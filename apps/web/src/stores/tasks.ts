/**
 * Background task tracker (Pinia).
 *
 * Owns the SSE subscriptions for active jobs and keeps a small in-memory map of
 * live job state so the header badge, the tasks drawer and the on-page progress
 * panels all read the same numbers. Server truth still comes from Vue Query;
 * this store only merges streamed deltas between refetches.
 */

import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { close as closeStream, subscribe, activeSubscriptions } from '@/api/sse'
import type { Job, JobEvent } from '@/api/types'

export interface LiveJob {
  job: Job
  /** Highest SSE `seq` applied — the reconnect cursor. */
  lastSeq: number
  /** Stream health for the ConnectionStatus chip. */
  status: 'connecting' | 'open' | 'reconnecting' | 'polling' | 'closed'
  updatedAt: number
}

export interface AppToast {
  id: string
  severity: 'success' | 'info' | 'warn' | 'error'
  summary: string
  detail?: string
  life: number
}

const TERMINAL = new Set(['succeeded', 'failed', 'cancelled', 'interrupted'])

function isTerminal(status: string): boolean {
  return TERMINAL.has(status)
}

function coerceNumber(value: unknown, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback
}

function coerceString(value: unknown, fallback: string): string {
  return typeof value === 'string' && value ? value : fallback
}

/** Merge a partial server/stream payload into an existing job. */
function mergeJob(previous: Job, patch: Partial<Job>): Job {
  return {
    ...previous,
    ...patch,
    // Never let a partial stream event regress progress or status backwards.
    progress: patch.progress !== undefined ? Math.max(previous.progress, patch.progress) : previous.progress,
  }
}

export const useTasksStore = defineStore('tasks', () => {
  /* -------- state ------------------------------------------------------- */
  const live = ref<Record<string, LiveJob>>({})
  const drawerOpen = ref(false)
  const toasts = ref<AppToast[]>([])
  const lastError = ref<string | null>(null)

  /* -------- derived ----------------------------------------------------- */
  const jobs = computed<LiveJob[]>(() =>
    Object.values(live.value).sort((a, b) => b.updatedAt - a.updatedAt),
  )

  const runningJobs = computed(() =>
    jobs.value.filter((entry) => entry.job.status === 'running' || entry.job.status === 'queued'),
  )

  const runningCount = computed(() => runningJobs.value.length)

  const hasRunning = computed(() => runningCount.value > 0)

  /** Worst stream health among running jobs — drives the status bar chip. */
  const streamHealth = computed<'idle' | 'open' | 'reconnecting' | 'polling'>(() => {
    const states = runningJobs.value.map((entry) => entry.status)
    if (states.length === 0) return 'idle'
    if (states.includes('polling')) return 'polling'
    if (states.includes('reconnecting') || states.includes('connecting')) return 'reconnecting'
    return 'open'
  })

  const activeJobIds = computed(() => runningJobs.value.map((entry) => entry.job.job_id))

  function getJob(jobId: string): LiveJob | undefined {
    return live.value[jobId]
  }

  /* -------- job tracking ------------------------------------------------ */

  function upsertJob(job: Job): void {
    const existing = live.value[job.job_id]
    live.value = {
      ...live.value,
      [job.job_id]: {
        job: existing ? mergeJob(existing.job, job) : job,
        lastSeq: existing?.lastSeq ?? 0,
        status: existing?.status ?? 'connecting',
        updatedAt: Date.now(),
      },
    }
  }

  function applyEvent(jobId: string, event: JobEvent): void {
    const entry = live.value[jobId]
    if (!entry) return

    const data = event.data
    const patch: Partial<Job> = {}

    if (typeof data.status === 'string') patch.status = data.status
    if (typeof data.stage === 'string') patch.stage = data.stage
    if (typeof data.message === 'string') patch.message = data.message
    if (typeof data.progress === 'number') patch.progress = Math.min(1, Math.max(0, data.progress))
    if (typeof data.heartbeat_at === 'string') patch.heartbeat_at = data.heartbeat_at
    if (typeof data.finished_at === 'string') patch.finished_at = data.finished_at
    if (data.result && typeof data.result === 'object') patch.result = data.result as Record<string, unknown>
    if (data.error && typeof data.error === 'object') patch.error = data.error as Record<string, unknown>

    if (patch.status && isTerminal(patch.status)) {
      patch.terminal = true
      patch.progress = 1
    }

    live.value = {
      ...live.value,
      [jobId]: {
        job: mergeJob(entry.job, patch),
        lastSeq: Math.max(entry.lastSeq, event.seq),
        status: entry.status,
        updatedAt: Date.now(),
      },
    }
  }

  function setStatus(jobId: string, status: LiveJob['status']): void {
    const entry = live.value[jobId]
    if (!entry) return
    live.value = { ...live.value, [jobId]: { ...entry, status, updatedAt: Date.now() } }
  }

  /** Attach an SSE stream to a job (idempotent — replaces an existing one). */
  function track(jobId: string, seed?: Job): () => void {
    if (seed) upsertJob(seed)
    const cursor = live.value[jobId]?.lastSeq ?? 0

    const unsub = subscribe(jobId, {
      lastEventId: cursor > 0 ? cursor : null,
      onStatus: (status) => setStatus(jobId, status),
      onEvent: (event) => applyEvent(jobId, event),
      onSnapshot: (job) => {
        upsertJob(job)
        setStatus(jobId, 'polling')
      },
      onError: (error) => {
        lastError.value = error.message
      },
      onDone: () => {
        setStatus(jobId, 'closed')
      },
    })

    return () => {
      unsub()
      setStatus(jobId, 'closed')
    }
  }

  function untrack(jobId: string): void {
    closeStream(jobId)
    const { [jobId]: _removed, ...rest } = live.value
    live.value = rest
  }

  function clearFinished(): void {
    const next: Record<string, LiveJob> = {}
    for (const [jobId, entry] of Object.entries(live.value)) {
      if (!isTerminal(entry.job.status)) next[jobId] = entry
    }
    live.value = next
  }

  function clearAll(): void {
    for (const jobId of Object.keys(live.value)) closeStream(jobId)
    live.value = {}
  }

  /* -------- drawer ------------------------------------------------------ */

  function openDrawer(): void {
    drawerOpen.value = true
  }

  function closeDrawer(): void {
    drawerOpen.value = false
  }

  function toggleDrawer(): void {
    drawerOpen.value = !drawerOpen.value
  }

  /* -------- toasts (aria-live driven by the Toast component) ------------ */

  let toastSeq = 0

  function pushToast(toast: Omit<AppToast, 'id'>): string {
    toastSeq += 1
    const id = `toast-${toastSeq}`
    toasts.value = [...toasts.value, { ...toast, id }]
    return id
  }

  function dismissToast(id: string): void {
    toasts.value = toasts.value.filter((toast) => toast.id !== id)
  }

  function notifySuccess(summary: string, detail?: string): void {
    pushToast({ severity: 'success', summary, ...(detail ? { detail } : {}), life: 4000 })
  }

  function notifyInfo(summary: string, detail?: string): void {
    pushToast({ severity: 'info', summary, ...(detail ? { detail } : {}), life: 4000 })
  }

  function notifyWarn(summary: string, detail?: string): void {
    pushToast({ severity: 'warn', summary, ...(detail ? { detail } : {}), life: 6000 })
  }

  function notifyError(summary: string, detail?: string): void {
    pushToast({ severity: 'error', summary, ...(detail ? { detail } : {}), life: 8000 })
  }

  /* -------- diagnostics ------------------------------------------------- */

  const subscriptionIds = computed(() => activeSubscriptions())

  return {
    // state
    live,
    drawerOpen,
    toasts,
    lastError,
    // derived
    jobs,
    runningJobs,
    runningCount,
    hasRunning,
    streamHealth,
    activeJobIds,
    subscriptionIds,
    // job tracking
    getJob,
    upsertJob,
    applyEvent,
    setStatus,
    track,
    untrack,
    clearFinished,
    clearAll,
    // drawer
    openDrawer,
    closeDrawer,
    toggleDrawer,
    // toasts
    pushToast,
    dismissToast,
    notifySuccess,
    notifyInfo,
    notifyWarn,
    notifyError,
  }
})

/** Re-exported helpers used by views that read raw job payloads. */
export { isTerminal, coerceNumber, coerceString }
