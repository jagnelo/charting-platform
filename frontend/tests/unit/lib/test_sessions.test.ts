import { beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/lib/api', () => ({ api: { get: vi.fn() } }))
import { api } from '@/lib/api'
import {
  classifySessionCode, clearSessionsCache, fetchSessionsForRange, filterBarsBySessionMode,
  nonRegularSpans, sessionToggleAvailable, toSessionsData, zonedParts, type SessionsResponse,
} from '@/lib/sessions'

const get = api.get as unknown as ReturnType<typeof vi.fn>

// Sun 2026-12-06 21:00 ET (EST, UTC-5) overnight belongs to Monday 2026-12-07.
const MONDAY: SessionsResponse = {
  timezone: 'America/New_York', calendar: 'XNYS',
  sessions: [
    { trade_date: '2026-12-07', session_code: 'overnight', opens_at: '2026-12-07T02:00:00Z', closes_at: '2026-12-07T09:00:00Z' },
    { trade_date: '2026-12-07', session_code: 'pre', opens_at: '2026-12-07T09:00:00Z', closes_at: '2026-12-07T14:30:00Z' },
    { trade_date: '2026-12-07', session_code: 'regular', opens_at: '2026-12-07T14:30:00Z', closes_at: '2026-12-07T21:00:00Z' },
    { trade_date: '2026-12-07', session_code: 'post', opens_at: '2026-12-07T21:00:00Z', closes_at: '2026-12-08T01:00:00Z' },
  ],
}
const data = toSessionsData([MONDAY])
const ms = (iso: string) => Date.parse(iso)

beforeEach(() => { get.mockReset(); clearSessionsCache() })

describe('classifySessionCode', () => {
  it('maps Sunday 21:00 ET to the Monday overnight session', () => {
    const w = data.windows.find(x => x.session_code === 'overnight')!
    expect(classifySessionCode(ms('2026-12-07T02:00:00Z'), data.windows)).toBe('overnight')
    expect(w.trade_date).toBe('2026-12-07')
    expect(classifySessionCode(ms('2026-12-07T01:59:00Z'), data.windows)).toBeNull()
  })
  it('uses open-inclusive, close-exclusive boundaries', () => {
    expect(classifySessionCode(ms('2026-12-07T08:59:00Z'), data.windows)).toBe('overnight')
    expect(classifySessionCode(ms('2026-12-07T09:00:00Z'), data.windows)).toBe('pre')
    expect(classifySessionCode(ms('2026-12-07T14:30:00Z'), data.windows)).toBe('regular')
    expect(classifySessionCode(ms('2026-12-07T21:00:00Z'), data.windows)).toBe('post')
    expect(classifySessionCode(ms('2026-12-08T01:00:00Z'), data.windows)).toBeNull()
  })
  it('follows DST: Sunday overnight opens 01:00Z after the spring-forward', () => {
    const dst = toSessionsData([{
      timezone: 'America/New_York', calendar: 'XNYS',
      sessions: [
        { trade_date: '2027-03-15', session_code: 'overnight', opens_at: '2027-03-15T01:00:00Z', closes_at: '2027-03-15T08:00:00Z' },
        { trade_date: '2027-03-15', session_code: 'pre', opens_at: '2027-03-15T08:00:00Z', closes_at: '2027-03-15T13:30:00Z' },
      ],
    }])
    expect(classifySessionCode(ms('2027-03-15T01:00:00Z'), dst.windows)).toBe('overnight')
    expect(classifySessionCode(ms('2027-03-15T00:59:00Z'), dst.windows)).toBeNull()
    expect(classifySessionCode(ms('2027-03-15T13:30:00Z'), dst.windows)).toBeNull()
  })
})

describe('filterBarsBySessionMode', () => {
  const bars = [
    { ts: '2026-12-07T03:00:00Z' }, { ts: '2026-12-07T10:00:00Z' },
    { ts: '2026-12-07T15:00:00Z' }, { ts: '2026-12-07T22:00:00Z' },
  ]
  it('keeps only regular-session bars in regular mode without mutating input', () => {
    const copy = [...bars]
    expect(filterBarsBySessionMode(bars, 'regular', data.windows)).toEqual([{ ts: '2026-12-07T15:00:00Z' }])
    expect(bars).toEqual(copy)
  })
  it('returns every bar in extended mode and when no windows are known', () => {
    expect(filterBarsBySessionMode(bars, 'extended', data.windows)).toBe(bars)
    expect(filterBarsBySessionMode(bars, 'regular', [])).toBe(bars)
  })
  it('groups consecutive non-regular bars into per-session spans', () => {
    const times = [...bars, { ts: '2026-12-07T23:00:00Z' }].map(b => ms(b.ts))
    expect(nonRegularSpans(times, data.windows)).toEqual([
      { session_code: 'overnight', startIdx: 0, endIdx: 0 },
      { session_code: 'pre', startIdx: 1, endIdx: 1 },
      { session_code: 'post', startIdx: 3, endIdx: 4 },
    ])
  })
})

describe('fetchSessionsForRange', () => {
  it('requests the endpoint with ISO bounds and caches identical ranges', async () => {
    get.mockResolvedValue(MONDAY)
    const a = await fetchSessionsForRange(7, ms('2026-12-07T10:00:00Z'), ms('2026-12-07T20:00:00Z'))
    await fetchSessionsForRange(7, ms('2026-12-07T11:00:00Z'), ms('2026-12-07T19:00:00Z'))
    expect(get).toHaveBeenCalledTimes(1)
    expect(get).toHaveBeenCalledWith('/instruments/7/sessions',
      { start: '2026-12-07T00:00:00.000Z', end: '2026-12-08T00:00:00.000Z' }, undefined)
    expect(a.calendar).toBe('XNYS')
    expect(a.windows).toHaveLength(4)
    await fetchSessionsForRange(8, ms('2026-12-07T10:00:00Z'), ms('2026-12-07T20:00:00Z'))
    expect(get).toHaveBeenCalledTimes(2)
  })
  it('chunks ranges under the 120 day limit and merges the results', async () => {
    get.mockResolvedValue({ timezone: null, calendar: null, sessions: [] })
    await fetchSessionsForRange(1, ms('2026-01-01T00:00:00Z'), ms('2026-07-01T00:00:00Z'))
    expect(get.mock.calls.length).toBeGreaterThan(1)
    for (const [, params] of get.mock.calls) {
      const days = (Date.parse(params.end) - Date.parse(params.start)) / 86_400_000
      expect(days).toBeLessThanOrEqual(120)
    }
  })
  it('does not cache failures', async () => {
    get.mockRejectedValueOnce(new Error('boom')).mockResolvedValueOnce(MONDAY)
    await expect(fetchSessionsForRange(3, 0, 1000)).rejects.toThrow('boom')
    await expect(fetchSessionsForRange(3, 0, 1000)).resolves.toMatchObject({ calendar: 'XNYS' })
  })
})

describe('toggle availability and zoned time', () => {
  it('requires an intraday timeframe and a calendar-backed instrument', () => {
    const crypto = toSessionsData([{ timezone: null, calendar: null, sessions: [] }])
    expect(sessionToggleAvailable('M5', data)).toBe(true)
    expect(sessionToggleAvailable('D1', data)).toBe(false)
    expect(sessionToggleAvailable('M5', crypto)).toBe(false)
    expect(sessionToggleAvailable('M5', null)).toBe(false)
  })
  it('formats wall-clock parts in the exchange timezone across DST', () => {
    expect(zonedParts(ms('2027-03-14T06:59:00Z') / 1000, 'America/New_York')).toMatchObject({ day: 14, hour: 1, minute: 59 })
    expect(zonedParts(ms('2027-03-14T07:00:00Z') / 1000, 'America/New_York')).toMatchObject({ day: 14, hour: 3, minute: 0 })
    expect(zonedParts(0, null)).toBeNull()
    expect(zonedParts(0, 'Not/AZone')).toBeNull()
  })
})
