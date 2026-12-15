/**
 * SSE service for job progress.
 *
 * Contract (spec §11/§15, backend `routers/jobs.py`):
 * - `GET /api/v1/jobs/{id}/events` is a `text/event-stream`;
 * - every event carries a monotonic `seq` (also usable as `Last-Event-ID`);
 * - on reconnect the browser sends `Last-Event-ID` so no event is lost;
 * - we dedupe by `seq` because a proxy may replay the last event;
 * - after 3 consecutive failures we stop trusting SSE and fall back to polling
 *   `GET /api/v1/jobs/{id}`, then retry SSE at a slow cadence.
 *
 * The service is framework-agnostic: `subscribe()` hands back an unsubscribe
 * function, and the Pinia task store owns the subscription lifecycle.
 */

import { apiGet } from './client'
import type { Job, JobEvent } from './types'

export type SseStatus = 'connecting' | 'open' | 'reconnecting' | 'polling' | 'closed'

export interface SseHandlers {
  /** A parsed event with a fresh (not yet seen) `seq`. */
  onEvent?: (event: JobEvent) => void
  /** Coarse connection state, useful for the ConnectionStatus indicator. */
  onStatus?: (status: SseStatus) => void
  /** Called when the stream ends because the job reached a terminal state. */
  onDone?: () => void
  /** Non-fatal error surfaced to the UI (SSE broken, polling still works). */
  onError?: (error: Error) => void
  /** Polling fallback delivered a fresh job snapshot. */
  onSnapshot?: (job: Job) => void
}

export interface SubscribeOptions extends SseHandlers {
  /** Resume cursor; normally the last seen `seq` restored from the store. */
  lastEventId?: number | null
  /** Max consecutive SSE failures before switching to polling. Default 3. */
  maxFailures?: number
  /** Polling interval while in fallback mode. Default 3000ms. */
  pollIntervalMs?: number
}

interface ActiveSubscription {
  jobId: string
  close: () => void
}

const subscriptions = new Map<string, ActiveSubscription>()

/** Terminal job statuses — no further events are expected. */
const TERMINAL_STATUSES = new Set(['succeeded', 'failed', 'cancelled', 'interrupted'])

function isTerminal(status: string | undefined | null): boolean {
  return status ? TERMINAL_STATUSES.has(status) : false
}

function eventsUrl(jobId: string): string {
  return `/api/v1/jobs/${encodeURIComponent(jobId)}/events`
}

function parseEvent(raw: MessageEvent<string>, eventName: string): JobEvent | null {
  let data: Record<string, unknown> = {}
  try {
    const parsed: unknown = raw.data ? JSON.parse(raw.data) : {}
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      data = parsed as Record<string, unknown>
    }
  } catch {
    return null
  }
  const seqRaw = data.seq ?? raw.lastEventId
  const seq = typeof seqRaw === 'number' ? seqRaw : Number(seqRaw)
  if (!Number.isFinite(seq)) return null
  return {
    seq,
    id: raw.lastEventId || String(seq),
    event: eventName || (typeof data.event === 'string' ? data.event : 'message'),
    data,
    created_at: typeof data.created_at === 'string' ? data.created_at : new Date().toISOString(),
  }
}

/**
 * Subscribe to a job's event stream.
 *
 * Returns an unsubscribe function; calling it twice is safe. Subscribing to the
 * same job twice replaces the previous subscription (single-flight per job).
 */
export function subscribe(jobId: string, options: SubscribeOptions = {}): () => void {
  close(jobId)

  const maxFailures = options.maxFailures ?? 3
  const pollIntervalMs = options.pollIntervalMs ?? 3_000

  let closed = false
  let source: EventSource | null = null
  let failures = 0
  let pollTimer: ReturnType<typeof setTimeout> | null = null
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let lastSeq = options.lastEventId ?? 0
  const seen = new Set<number>()

  const emitStatus = (status: SseStatus): void => {
    if (!closed) options.onStatus?.(status)
  }

  const emitEvent = (event: JobEvent): void => {
    if (closed) return
    if (seen.has(event.seq)) return
    seen.add(event.seq)
    if (event.seq > lastSeq) lastSeq = event.seq
    options.onEvent?.(event)

    const status = typeof event.data.status === 'string' ? event.data.status : undefined
    if (isTerminal(status) || event.event === 'done' || event.event === 'finished') {
      finish()
    }
  }

  const stopPolling = (): void => {
    if (pollTimer !== null) {
      clearTimeout(pollTimer)
      pollTimer = null
    }
  }

  const closeSource = (): void => {
    if (source) {
      source.onopen = null
      source.onerror = null
      source.onmessage = null
      source.close()
      source = null
    }
  }

  const finish = (): void => {
    if (closed) return
    closed = true
    stopPolling()
    if (retryTimer !== null) {
      clearTimeout(retryTimer)
      retryTimer = null
    }
    closeSource()
    subscriptions.delete(jobId)
    emitStatus('closed')
    options.onDone?.()
  }

  /** Poll the canonical snapshot endpoint — the guaranteed-safe fallback. */
  const schedulePoll = (): void => {
    if (closed) return
    stopPolling()
    pollTimer = setTimeout(async () => {
      if (closed) return
      try {
        const job = await apiGet<Job>(`/api/v1/jobs/${encodeURIComponent(jobId)}`)
        if (closed) return
        failures = 0
        options.onSnapshot?.(job)
        if (isTerminal(job.status)) {
          finish()
          return
        }
      } catch (error) {
        if (closed) return
        options.onError?.(error instanceof Error ? error : new Error(String(error)))
      }
      schedulePoll()
    }, pollIntervalMs)
  }

  const enterPolling = (): void => {
    emitStatus('polling')
    closeSource()
    schedulePoll()
    // Keep trying SSE occasionally so a recovered server streams again.
    retryTimer = setTimeout(() => {
      retryTimer = null
      if (closed) return
      failures = 0
      connect()
    }, Math.max(pollIntervalMs * 4, 12_000))
  }

  const onFailure = (): void => {
    if (closed) return
    failures += 1
    if (failures >= maxFailures) {
      enterPolling()
      return
    }
    emitStatus('reconnecting')
    closeSource()
    const delay = Math.min(1_000 * 2 ** (failures - 1), 15_000)
    if (retryTimer !== null) clearTimeout(retryTimer)
    retryTimer = setTimeout(() => {
      retryTimer = null
      if (closed) return
      connect()
    }, delay)
  }

  function connect(): void {
    if (closed) return
    closeSource()
    emitStatus(failures > 0 ? 'reconnecting' : 'connecting')

    // EventSource cannot set custom headers, so the cursor is passed as a
    // query parameter as well; the server honours both forms.
    const url = lastSeq > 0 ? `${eventsUrl(jobId)}?last_event_id=${lastSeq}` : eventsUrl(jobId)
    const es = new EventSource(url)
    source = es

    es.onopen = () => {
      if (closed) return
      failures = 0
      emitStatus('open')
    }

    es.onmessage = (raw) => {
      const parsed = parseEvent(raw, 'message')
      if (parsed) emitEvent(parsed)
    }

    // Named events used by the backend handler (`progress`, `log`, `done`, …).
    for (const name of ['progress', 'stage', 'log', 'status', 'done', 'finished', 'error']) {
      es.addEventListener(name, (raw) => {
        const parsed = parseEvent(raw as MessageEvent<string>, name)
        if (parsed) emitEvent(parsed)
      })
    }

    es.onerror = () => {
      if (closed) return
      onFailure()
    }
  }

  subscriptions.set(jobId, { jobId, close: finish })
  connect()

  return () => {
    if (!closed) {
      closed = true
      stopPolling()
      if (retryTimer !== null) clearTimeout(retryTimer)
      closeSource()
      subscriptions.delete(jobId)
    }
  }
}

/** Close one job stream (no-op when not subscribed). */
export function close(jobId: string): void {
  subscriptions.get(jobId)?.close()
}

/** Close every stream — used on logout / unmount of the shell. */
export function closeAll(): void {
  for (const subscription of [...subscriptions.values()]) subscription.close()
  subscriptions.clear()
}

/** Currently subscribed job ids (diagnostics in Settings/Jobs views). */
export function activeSubscriptions(): string[] {
  return [...subscriptions.keys()]
}
