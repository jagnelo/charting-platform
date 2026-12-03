/**
 * Trading-session metadata (US equities 23/5: overnight, pre, regular, post).
 *
 * Typed client for `GET /instruments/{id}/sessions`, a per-range cache, and pure
 * helpers to classify bar timestamps and filter bars by display mode.
 */
import { api, type ApiRequestOptions } from '@/lib/api'

export type SessionCode = 'overnight' | 'pre' | 'regular' | 'post'
export type IntradaySessionMode = 'regular' | 'extended'

export const INTRADAY_SESSION_MODES: readonly IntradaySessionMode[] = ['regular', 'extended']

export interface TradingSession {
  trade_date: string
  session_code: SessionCode
  opens_at: string
  closes_at: string
}

export interface SessionsResponse {
  timezone: string | null
  calendar: string | null
  sessions: TradingSession[]
}

/** Sessions with pre-parsed epoch-millisecond bounds, sorted by open time. */
export interface SessionWindow {
  trade_date: string
  session_code: SessionCode
  opensMs: number
  closesMs: number
}

export interface SessionsData {
  timezone: string | null
  calendar: string | null
  windows: SessionWindow[]
}

/** The API rejects ranges above 120 days; stay safely below it. */
export const SESSIONS_MAX_CHUNK_DAYS = 90
const DAY_MS = 86_400_000

const cache = new Map<string, Promise<SessionsResponse>>()

export function clearSessionsCache(): void {
  cache.clear()
}

function isoDay(ms: number): string {
  return new Date(ms).toISOString()
}

export async function fetchSessions(
  instrumentId: number,
  startMs: number,
  endMs: number,
  options?: ApiRequestOptions,
): Promise<SessionsResponse> {
  const start = isoDay(startMs)
  const end = isoDay(endMs)
  const key = `${instrumentId}|${start}|${end}`
  const hit = cache.get(key)
  if (hit) return hit
  const pending = api
    .get<SessionsResponse>(`/instruments/${instrumentId}/sessions`, { start, end }, options)
    .catch(error => {
      cache.delete(key)
      throw error
    })
  cache.set(key, pending)
  return pending
}

export function toSessionsData(responses: SessionsResponse[]): SessionsData {
  let timezone: string | null = null
  let calendar: string | null = null
  const seen = new Set<string>()
  const windows: SessionWindow[] = []
  for (const response of responses) {
    timezone = timezone ?? response.timezone ?? null
    calendar = calendar ?? response.calendar ?? null
    for (const session of response.sessions ?? []) {
      const key = `${session.trade_date}|${session.session_code}|${session.opens_at}`
      if (seen.has(key)) continue
      seen.add(key)
      const opensMs = Date.parse(session.opens_at)
      const closesMs = Date.parse(session.closes_at)
      if (!Number.isFinite(opensMs) || !Number.isFinite(closesMs)) continue
      windows.push({ trade_date: session.trade_date, session_code: session.session_code, opensMs, closesMs })
    }
  }
  windows.sort((a, b) => a.opensMs - b.opensMs)
  return { timezone, calendar, windows }
}

/**
 * Fetch sessions covering [startMs, endMs], chunked on UTC-day-aligned
 * boundaries (so cache keys are stable as the visible range grows by whole
 * chunks) and merged.
 */
export async function fetchSessionsForRange(
  instrumentId: number,
  startMs: number,
  endMs: number,
  options?: ApiRequestOptions,
): Promise<SessionsData> {
  if (!(endMs >= startMs)) return { timezone: null, calendar: null, windows: [] }
  const chunkMs = SESSIONS_MAX_CHUNK_DAYS * DAY_MS
  const first = Math.floor(startMs / DAY_MS) * DAY_MS
  const last = (Math.floor(endMs / DAY_MS) + 1) * DAY_MS
  const requests: Array<Promise<SessionsResponse>> = []
  for (let from = first; from < last; from += chunkMs) {
    requests.push(fetchSessions(instrumentId, from, Math.min(from + chunkMs, last), options))
  }
  return toSessionsData(await Promise.all(requests))
}

/** Whether a sessions payload describes a session-aware (calendar-backed) instrument. */
export function hasSessionCalendar(data: Pick<SessionsData, 'calendar' | 'windows'> | null | undefined): boolean {
  return !!data && !!data.calendar && data.windows.length > 0
}

/** Session containing `tsMs` (open inclusive, close exclusive), or null in a gap. */
export function classifySession(tsMs: number, windows: readonly SessionWindow[]): SessionWindow | null {
  let lo = 0
  let hi = windows.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    const w = windows[mid]
    if (tsMs < w.opensMs) hi = mid - 1
    else if (tsMs >= w.closesMs) lo = mid + 1
    else return w
  }
  return null
}

export function classifySessionCode(tsMs: number, windows: readonly SessionWindow[]): SessionCode | null {
  return classifySession(tsMs, windows)?.session_code ?? null
}

export function isDailyOrHigherTimeframe(timeframe: string): boolean {
  return timeframe === 'D1' || timeframe === 'W1' || timeframe === 'MN'
}

/** The toggle is only meaningful for intraday charts of calendar-backed instruments. */
export function sessionToggleAvailable(timeframe: string, data: SessionsData | null | undefined): boolean {
  return !isDailyOrHigherTimeframe(timeframe) && hasSessionCalendar(data)
}

/**
 * Display filter: in `regular` mode keep only bars inside a regular session;
 * `extended` keeps everything. Source bars are never mutated; the original
 * array is returned when nothing is filtered.
 */
export function filterBarsBySessionMode<T extends { ts: string }>(
  bars: readonly T[],
  mode: IntradaySessionMode,
  windows: readonly SessionWindow[],
): readonly T[] {
  if (mode === 'extended' || windows.length === 0) return bars
  const kept = bars.filter(bar => classifySessionCode(Date.parse(bar.ts), windows) === 'regular')
  return kept.length === bars.length ? bars : kept
}

export interface SessionSpan {
  session_code: Exclude<SessionCode, 'regular'>
  startIdx: number
  endIdx: number
}

/** Contiguous runs of bars (by index) sharing the same non-regular session. */
export function nonRegularSpans(
  barTimesMs: readonly number[],
  windows: readonly SessionWindow[],
): SessionSpan[] {
  const spans: SessionSpan[] = []
  let current: (SessionSpan & { key: string }) | null = null
  for (let i = 0; i < barTimesMs.length; i++) {
    const w = classifySession(barTimesMs[i], windows)
    if (!w || w.session_code === 'regular') {
      current = null
      continue
    }
    const key = `${w.trade_date}|${w.session_code}`
    if (current && current.key === key && current.endIdx === i - 1) {
      current.endIdx = i
    } else {
      current = { session_code: w.session_code, startIdx: i, endIdx: i, key }
      spans.push(current)
    }
  }
  return spans.map(({ session_code, startIdx, endIdx }) => ({ session_code, startIdx, endIdx }))
}

// ── Time-zone aware formatting ───────────────────────────────────────────────

export interface ZonedParts {
  year: number
  month: number // 0-11
  day: number
  hour: number
  minute: number
}

const formatters = new Map<string, Intl.DateTimeFormat | null>()

function formatterFor(timeZone: string): Intl.DateTimeFormat | null {
  if (formatters.has(timeZone)) return formatters.get(timeZone) ?? null
  let fmt: Intl.DateTimeFormat | null = null
  try {
    fmt = new Intl.DateTimeFormat('en-US', {
      timeZone, hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric',
    })
  } catch {
    fmt = null
  }
  formatters.set(timeZone, fmt)
  return fmt
}

/** Wall-clock parts of `tsSeconds` in `timeZone`; null when the zone is unknown/invalid. */
export function zonedParts(tsSeconds: number, timeZone: string | null | undefined): ZonedParts | null {
  if (!timeZone) return null
  const fmt = formatterFor(timeZone)
  if (!fmt) return null
  const parts: Record<string, number> = {}
  for (const part of fmt.formatToParts(new Date(tsSeconds * 1000))) {
    if (part.type !== 'literal') parts[part.type] = Number(part.value)
  }
  return {
    year: parts.year, month: parts.month - 1, day: parts.day,
    hour: parts.hour % 24, minute: parts.minute,
  }
}
