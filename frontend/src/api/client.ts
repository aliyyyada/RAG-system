/**
 * HTTP-клиент к backend.
 *
 * Access-токен живёт только в памяти (переменная ниже), не в localStorage: так его не
 * украдёт внедрённый на страницу скрипт. Refresh-токен — в HttpOnly-cookie, JS его не видит.
 * Если backend ответил 401, один раз обновляем сессию через /api/auth/refresh и повторяем
 * запрос. Несколько одновременных 401 ждут одного и того же обновления.
 */
import type { ApiErrorDetail, TokenResponse } from './types'

let accessToken: string | null = null
let refreshing: Promise<TokenResponse | null> | null = null
let onSessionLost: (() => void) | null = null
let onTokens: ((t: TokenResponse) => void) | null = null

export class ApiError extends Error {
  readonly status: number
  readonly detail: ApiErrorDetail

  constructor(status: number, detail: ApiErrorDetail) {
    super(detail.message)
    this.status = status
    this.detail = detail
  }
}

export function setAccessToken(token: string | null): void {
  accessToken = token
}

export function hasAccessToken(): boolean {
  return accessToken !== null
}

/** Колбэки стора авторизации: новые токены и окончательная потеря сессии. */
export function bindSessionHandlers(handlers: {
  tokens: (t: TokenResponse) => void
  lost: () => void
}): void {
  onTokens = handlers.tokens
  onSessionLost = handlers.lost
}

async function parseError(res: Response): Promise<ApiError> {
  let detail: ApiErrorDetail = { code: 'http_' + res.status, message: defaultMessage(res.status) }
  try {
    const body = await res.json()
    if (body?.detail && typeof body.detail === 'object' && !Array.isArray(body.detail)) {
      detail = { ...detail, ...body.detail }
    } else if (Array.isArray(body?.detail)) {
      detail = { code: 'validation', message: 'Проверьте заполнение полей' }
    }
  } catch {
    /* не JSON — оставляем текст по умолчанию */
  }
  return new ApiError(res.status, detail)
}

function defaultMessage(status: number): string {
  if (status === 403) return 'Нет доступа'
  if (status === 404) return 'Не найдено'
  if (status >= 500) return 'Сервер временно недоступен. Попробуйте позже.'
  return 'Не удалось выполнить запрос'
}

/** Обновить access-токен по refresh-cookie. null — сессии нет. */
export function refreshSession(): Promise<TokenResponse | null> {
  if (!refreshing) {
    refreshing = (async () => {
      try {
        const res = await fetch('/api/auth/refresh', {
          method: 'POST',
          credentials: 'same-origin',
        })
        if (!res.ok) return null
        const tokens = (await res.json()) as TokenResponse
        accessToken = tokens.access_token
        onTokens?.(tokens)
        return tokens
      } catch {
        return null
      } finally {
        refreshing = null
      }
    })()
  }
  return refreshing
}

type RequestInit = {
  method?: string
  body?: unknown
  form?: FormData
  requestId?: string
  query?: Record<string, unknown>
  signal?: AbortSignal
}

/** Запрос с access-токеном; при 401 один раз обновляет сессию и повторяет. */
async function request(path: string, init: RequestInit, accept = 'application/json'): Promise<Response> {
  const external = path.startsWith('/checks/integration/')
  const url = new URL('/api' + path, window.location.origin)
  for (const [k, v] of Object.entries(init.query ?? {})) {
    if (v !== undefined && v !== null && v !== '') url.searchParams.set(k, String(v))
  }

  const send = () => {
    const headers: Record<string, string> = { Accept: accept }
    if (init.requestId) headers['Idempotency-Key'] = init.requestId
    if (init.body !== undefined) headers['Content-Type'] = 'application/json'
    if (!external && accessToken) headers.Authorization = `Bearer ${accessToken}`
    // FormData (загрузка файла): Content-Type с границей частей браузер ставит сам.
    const body = init.form ?? (init.body === undefined ? undefined : JSON.stringify(init.body))
    return fetch(url, {
      method: init.method ?? (init.form ? 'POST' : 'GET'),
      headers,
      body,
      credentials: 'same-origin',
      signal: init.signal,
    })
  }

  let res = await send()
  if (!external && res.status === 401 && accessToken) {
    const tokens = await refreshSession()
    if (tokens) {
      res = await send()
    } else {
      accessToken = null
      onSessionLost?.()
    }
  }
  if (!res.ok) throw await parseError(res)
  return res
}

/**
 * POST с потоковым ответом (SSE): ответ модели приходит по кусочку. EventSource не умеет
 * POST и заголовок Authorization, поэтому читаем поток fetch'ем (см. api/sse.ts).
 */
export function streamRequest(path: string, body: unknown, signal: AbortSignal): Promise<Response> {
  return request(path, { method: 'POST', body, signal }, 'text/event-stream')
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await request(path, init)
  if (res.status === 204) return undefined as T
  return (await res.json()) as T
}

/**
 * Скачать файл через API. Обычная ссылка <a href> не годится: access-токен живёт в памяти
 * и в заголовок Authorization попадает только из JS. Поэтому получаем файл fetch'ем
 * и отдаём браузеру как blob.
 */
export async function downloadFile(path: string, filename: string): Promise<void> {
  const res = await request(path, {}, '*/*')
  const blob = await res.blob()
  const href = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = href
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(href), 10_000)
}
