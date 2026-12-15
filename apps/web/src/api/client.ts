/**
 * HTTP client.
 *
 * - base URL is `''` (same origin): Vite proxies `/api`, `/health`, `/ready`;
 *   in release mode FastAPI serves the SPA and the API from one port.
 * - every failure is normalised into a typed {@link ApiError} carrying the
 *   documented envelope `{error:{code,message,field_errors,retryable,request_id}}`.
 * - the `X-Request-ID` response header is captured into a small ring buffer so a
 *   UI error can print a correlate-able id even when the body omitted one.
 * - only safe GETs are retried, and only when the server says `retryable`.
 *
 * The request surface is intentionally tiny (`apiGet`/`apiPost`/`apiDelete`) so
 * that `scripts/generate-api-types.mjs` can later swap the hand-written DTOs for
 * generated ones without touching call sites.
 */

import type { ApiErrorBody, FieldError } from './types'

/* ------------------------------------------------------------------------- */
/* ApiError                                                                   */
/* ------------------------------------------------------------------------- */

export class ApiError extends Error {
  readonly code: string
  readonly status: number
  readonly fieldErrors: FieldError[]
  readonly retryable: boolean
  readonly requestId: string
  readonly details: Record<string, unknown>

  constructor(init: {
    message: string
    code?: string
    status?: number
    fieldErrors?: FieldError[]
    retryable?: boolean
    requestId?: string
    details?: Record<string, unknown>
    cause?: unknown
  }) {
    super(init.message, init.cause === undefined ? undefined : { cause: init.cause })
    this.name = 'ApiError'
    this.code = init.code ?? 'internal_error'
    this.status = init.status ?? 0
    this.fieldErrors = init.fieldErrors ?? []
    this.retryable = init.retryable ?? false
    this.requestId = init.requestId ?? ''
    this.details = init.details ?? {}
  }

  /** Human-readable one-liner with the traceable request id appended. */
  get displayMessage(): string {
    const base = this.message || 'Неизвестная ошибка'
    return this.requestId ? `${base} · запрос ${this.requestId}` : base
  }

  /** Field errors as `field → message` for inline form display. */
  get fieldErrorMap(): Record<string, string> {
    const map: Record<string, string> = {}
    for (const item of this.fieldErrors) {
      if (!item.field) continue
      map[item.field] = item.message
    }
    return map
  }

  get isNetwork(): boolean {
    return this.status === 0 && this.code === 'network_error'
  }

  get isNotFound(): boolean {
    return this.status === 404 || this.code === 'not_found'
  }

  get isConflict(): boolean {
    return this.status === 409
  }

  get isUnavailable(): boolean {
    return this.status === 503 || this.code === 'provider_unavailable'
  }

  get isValidation(): boolean {
    return this.status === 422 || this.code === 'invalid'
  }

  /** The endpoint does not exist in this backend build (not an empty result). */
  get isContractGap(): boolean {
    if (this.status === 404 || this.status === 405 || this.status === 501) return true
    return this.code === 'not_implemented' || this.code === 'spa_not_built'
  }
}

/* ------------------------------------------------------------------------- */
/* Request id bookkeeping                                                     */
/* ------------------------------------------------------------------------- */

const REQUEST_ID_LIMIT = 40
const recentRequestIds: RequestTrace[] = []

export interface RequestTrace {
  method: string
  path: string
  requestId: string
  at: number
}

/** Most recent request ids, newest first — surfaced in Settings diagnostics. */
export function getRecentRequestIds(): readonly RequestTrace[] {
  return recentRequestIds.slice()
}

export function clearRecentRequestIds(): void {
  recentRequestIds.length = 0
}

function rememberRequestId(method: string, path: string, requestId: string): void {
  if (!requestId) return
  recentRequestIds.unshift({ method, path, requestId, at: Date.now() })
  if (recentRequestIds.length > REQUEST_ID_LIMIT) recentRequestIds.length = REQUEST_ID_LIMIT
}

/** Listener hook so the shell can show an "API reachable" indicator. */
type ConnectivityListener = (reachable: boolean) => void
const connectivityListeners = new Set<ConnectivityListener>()

export function onConnectivityChange(listener: ConnectivityListener): () => void {
  connectivityListeners.add(listener)
  return () => {
    connectivityListeners.delete(listener)
  }
}

function broadcastConnectivity(reachable: boolean): void {
  for (const listener of connectivityListeners) listener(reachable)
}

/* ------------------------------------------------------------------------- */
/* Envelope unwrapping                                                       */
/* ------------------------------------------------------------------------- */

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function asFieldErrors(value: unknown): FieldError[] {
  if (!Array.isArray(value)) return []
  const out: FieldError[] = []
  for (const raw of value) {
    if (!isRecord(raw)) continue
    const field = typeof raw.field === 'string' ? raw.field : ''
    const message = typeof raw.message === 'string' ? raw.message : ''
    if (!message) continue
    const item: FieldError = { field, message }
    if (typeof raw.code === 'string') item.code = raw.code
    out.push(item)
  }
  return out
}

/**
 * Accepts any shape the backend may produce for a failed request and returns a
 * normalised {@link ApiError}.
 */
export function toApiError(input: unknown, fallbackStatus = 0): ApiError {
  if (input instanceof ApiError) return input

  if (input instanceof DOMException && input.name === 'AbortError') {
    return new ApiError({ message: 'Запрос отменён', code: 'aborted', status: 0 })
  }

  if (input instanceof TypeError) {
    return new ApiError({
      message: 'Нет связи с API. Проверьте, что сервер запущен.',
      code: 'network_error',
      status: 0,
      retryable: true,
      cause: input,
    })
  }

  if (isRecord(input)) {
    const envelope = input as Record<string, unknown>

    // Documented shape: { error: { code, message, … } }
    if (isRecord(envelope.error)) {
      const body = envelope.error as unknown as ApiErrorBody
      return new ApiError({
        message: typeof body.message === 'string' && body.message ? body.message : 'Ошибка API',
        code: typeof body.code === 'string' ? body.code : 'internal_error',
        status: fallbackStatus,
        fieldErrors: asFieldErrors(body.field_errors),
        retryable: body.retryable === true,
        requestId: typeof body.request_id === 'string' ? body.request_id : '',
        details: isRecord(body.details) ? body.details : {},
      })
    }

    // Flat shape (FastAPI's own HTTPException body).
    if (typeof envelope.message === 'string') {
      return new ApiError({
        message: envelope.message,
        code: typeof envelope.code === 'string' ? envelope.code : 'http_error',
        status: fallbackStatus,
        fieldErrors: asFieldErrors(envelope.field_errors),
        retryable: envelope.retryable === true,
        requestId: typeof envelope.request_id === 'string' ? envelope.request_id : '',
      })
    }

    // FastAPI default: { detail: "…" } (may be an array for validation errors).
    if (typeof envelope.detail === 'string') {
      return new ApiError({ message: envelope.detail, code: 'http_error', status: fallbackStatus })
    }

    if (Array.isArray(envelope.detail)) {
      const fieldErrors = asFieldErrors(
        envelope.detail.map((item) =>
          isRecord(item)
            ? {
                field: Array.isArray(item.loc) ? item.loc.join('.') : '',
                message: typeof item.msg === 'string' ? item.msg : '',
                code: typeof item.type === 'string' ? item.type : undefined,
              }
            : {},
        ),
      )
      return new ApiError({
        message: fieldErrors[0]?.message ?? 'Данные не прошли проверку',
        code: 'invalid',
        status: fallbackStatus || 422,
        fieldErrors,
      })
    }
  }

  if (typeof input === 'string' && input.trim()) {
    return new ApiError({ message: input, code: 'http_error', status: fallbackStatus })
  }

  return new ApiError({
    message: 'Неизвестная ошибка API',
    code: 'internal_error',
    status: fallbackStatus,
  })
}

const STATUS_FALLBACK_MESSAGES: Record<number, string> = {
  400: 'Некорректный запрос',
  401: 'Требуется авторизация',
  403: 'Действие запрещено',
  404: 'Не найдено',
  405: 'Метод не поддерживается',
  409: 'Конфликт состояния — обновите данные',
  413: 'Слишком большой запрос',
  422: 'Данные не прошли проверку',
  429: 'Слишком много запросов, повторите позже',
  500: 'Внутренняя ошибка сервера',
  501: 'Возможность не реализована',
  503: 'Сервис временно недоступен',
}

export function statusMessage(status: number): string {
  return STATUS_FALLBACK_MESSAGES[status] ?? `Ошибка HTTP ${status}`
}

/* ------------------------------------------------------------------------- */
/* Public option types                                                       */
/* ------------------------------------------------------------------------- */

export interface RequestOptions {
  /** Extra headers (e.g. `Idempotency-Key`). */
  headers?: Record<string, string>
  signal?: AbortSignal
  /** Attempts for retryable GET requests. Default 3. */
  retries?: number
  /** Query string parameters; `undefined`/`null` values are dropped. */
  params?: Record<string, string | number | boolean | null | undefined>
}

const RETRYABLE_GET_ATTEMPTS = 3
const RETRY_BASE_DELAY_MS = 400

function abortableSleep(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(new DOMException('Aborted', 'AbortError'))
      return
    }
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    function onAbort(): void {
      clearTimeout(timer)
      reject(new DOMException('Aborted', 'AbortError'))
    }
    signal?.addEventListener('abort', onAbort, { once: true })
  })
}

function buildQuery(params?: RequestOptions['params']): string {
  if (!params) return ''
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null) continue
    search.append(key, String(value))
  }
  const query = search.toString()
  return query ? `?${query}` : ''
}

function shouldRetry(error: ApiError, attempt: number, maxAttempts: number): boolean {
  if (attempt >= maxAttempts - 1) return false
  if (error.code === 'aborted') return false
  if (error.isNetwork) return true
  return error.retryable && (error.status === 0 || error.status === 429 || error.status >= 500)
}

/* ------------------------------------------------------------------------- */
/* Core request                                                              */
/* ------------------------------------------------------------------------- */

interface RawResponse {
  status: number
  ok: boolean
  requestId: string
  contentType: string
  /** Parsed JSON, raw text, or `undefined` for a 204/empty body. */
  payload: unknown
  /** Set only for binary downloads. */
  blob?: Blob
}

async function rawRequest(
  method: 'GET' | 'POST' | 'DELETE' | 'PATCH' | 'PUT',
  path: string,
  init: {
    body?: unknown
    headers?: Record<string, string>
    signal?: AbortSignal
    params?: RequestOptions['params']
    accept?: string
  },
): Promise<RawResponse> {
  const headers: Record<string, string> = {
    Accept: init.accept ?? 'application/json',
    ...init.headers,
  }

  let body: BodyInit | undefined
  if (init.body !== undefined) {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify(init.body)
  }

  let response: Response
  try {
    response = await fetch(`${path}${buildQuery(init.params)}`, {
      method,
      headers,
      ...(body === undefined ? {} : { body }),
      ...(init.signal ? { signal: init.signal } : {}),
      credentials: 'same-origin',
      // The API is same-origin, so no CORS preflight is involved; `cors` here
      // only documents the intent for the dev proxy case.
      mode: 'cors',
    })
  } catch (error) {
    // AbortError must propagate as-is so Vue Query can ignore it.
    if (error instanceof DOMException && error.name === 'AbortError') throw error
    broadcastConnectivity(false)
    throw new ApiError({
      message: 'Нет связи с API. Проверьте, что сервер запущен.',
      code: 'network_error',
      status: 0,
      retryable: true,
      cause: error,
    })
  }

  broadcastConnectivity(true)

  const requestId = response.headers.get('X-Request-ID') ?? ''
  rememberRequestId(method, path, requestId)

  const contentType = response.headers.get('Content-Type') ?? ''

  if (response.status === 204) {
    return { status: 204, ok: true, requestId, contentType, payload: undefined }
  }

  if (init.accept && init.accept !== 'application/json') {
    const blob = await response.blob()
    return { status: response.status, ok: response.ok, requestId, contentType, payload: undefined, blob }
  }

  const text = await response.text()

  if (!text) {
    return { status: response.status, ok: response.ok, requestId, contentType, payload: undefined }
  }

  let payload: unknown = text
  if (contentType.includes('application/json') || text.startsWith('{') || text.startsWith('[')) {
    try {
      payload = JSON.parse(text)
    } catch {
      payload = text
    }
  }

  return { status: response.status, ok: response.ok, requestId, contentType, payload }
}

function errorFromResponse(response: RawResponse): ApiError {
  const error = toApiError(response.payload, response.status)
  // Backfill a request id from the header when the body omitted it.
  if (!error.requestId && response.requestId) {
    return new ApiError({
      message: error.message && error.message !== 'Неизвестная ошибка API'
        ? error.message
        : statusMessage(response.status),
      code: error.code === 'internal_error' ? 'http_error' : error.code,
      status: response.status,
      fieldErrors: error.fieldErrors,
      retryable: error.retryable,
      requestId: response.requestId,
      details: error.details,
    })
  }
  if (error.message === 'Неизвестная ошибка API') {
    return new ApiError({
      message: statusMessage(response.status),
      code: 'http_error',
      status: response.status,
      retryable: error.retryable,
      requestId: error.requestId,
    })
  }
  return error
}

async function execute<T>(
  method: 'GET' | 'POST' | 'DELETE' | 'PATCH' | 'PUT',
  path: string,
  init: {
    body?: unknown
    headers?: Record<string, string>
    signal?: AbortSignal
    params?: RequestOptions['params']
  },
  retries: number,
): Promise<T> {
  const maxAttempts = method === 'GET' ? Math.max(1, retries) : 1
  let lastError: ApiError | undefined

  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    try {
      const response = await rawRequest(method, path, init)
      if (!response.ok) throw errorFromResponse(response)
      return response.payload as T
    } catch (caught) {
      const apiError = toApiError(caught)
      lastError = apiError
      const isAbort = caught instanceof DOMException && caught.name === 'AbortError'
      if (isAbort) throw apiError
      if (method === 'GET' && shouldRetry(apiError, attempt, maxAttempts)) {
        await abortableSleep(RETRY_BASE_DELAY_MS * 2 ** attempt, init.signal)
        continue
      }
      throw apiError
    }
  }

  throw lastError ?? new ApiError({ message: 'Неизвестная ошибка API' })
}

/* ------------------------------------------------------------------------- */
/* Public helpers                                                            */
/* ------------------------------------------------------------------------- */

export async function apiGet<T>(path: string, options?: RequestOptions): Promise<T> {
  return execute<T>(
    'GET',
    path,
    { headers: options?.headers, signal: options?.signal, params: options?.params },
    options?.retries ?? RETRYABLE_GET_ATTEMPTS,
  )
}

export async function apiPost<T>(path: string, body?: unknown, options?: RequestOptions): Promise<T> {
  return execute<T>(
    'POST',
    path,
    {
      body,
      headers: options?.headers,
      signal: options?.signal,
      params: options?.params,
    },
    1,
  )
}

export async function apiDelete<T>(path: string, options?: RequestOptions): Promise<T> {
  return execute<T>(
    'DELETE',
    path,
    { headers: options?.headers, signal: options?.signal, params: options?.params },
    1,
  )
}

/* ------------------------------------------------------------------------- */
/* Idempotency                                                                */
/* ------------------------------------------------------------------------- */

/** RFC-4122 v4 key; falls back to random hex in insecure contexts. */
export function newIdempotencyKey(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  const bytes = new Uint8Array(16)
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes)
  } else {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256)
  }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-4${hex.slice(13, 16)}-a${hex.slice(17, 20)}-${hex.slice(20, 32)}`
}

/* ------------------------------------------------------------------------- */
/* Download                                                                  */
/* ------------------------------------------------------------------------- */

/**
 * Fetch a binary resource (report export) and hand it to the browser.
 * Errors are normalised exactly like JSON requests.
 */
export async function downloadFile(
  path: string,
  filename: string,
  options?: RequestOptions,
): Promise<void> {
  const response = await rawRequest('GET', path, {
    headers: options?.headers,
    signal: options?.signal,
    params: options?.params,
    accept: 'application/octet-stream',
  })

  if (!response.ok) throw errorFromResponse(response)
  if (!response.blob) throw new ApiError({ message: 'Пустой ответ сервера', code: 'empty_body' })

  const url = URL.createObjectURL(response.blob)
  try {
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    anchor.rel = 'noopener'
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
  } finally {
    // Give the browser a tick to start the download before revoking.
    setTimeout(() => URL.revokeObjectURL(url), 2000)
  }
}

/* ------------------------------------------------------------------------- */
/* Path helpers                                                              */
/* ------------------------------------------------------------------------- */

/** Encode a single path segment (ids may contain characters needing escaping). */
export function seg(value: string): string {
  return encodeURIComponent(value)
}
