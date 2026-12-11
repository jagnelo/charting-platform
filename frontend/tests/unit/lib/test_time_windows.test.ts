import { describe, expect, it } from 'vitest'

import {
  MAX_WINDOW_BARS,
  TIME_WINDOWS,
  barsForWindow,
  isTimeWindowId,
  rangeForWindow,
  windowStart,
} from '@/lib/dashboard/timeWindows'

const iso = (date: Date | null) => date?.toISOString() ?? null
// Wednesday 2026-12-09 15:30 UTC
const anchor = new Date('2026-12-09T15:30:00Z')

describe('windowStart', () => {
  it.each([
    ['1D', '2026-12-08T15:30:00.000Z'],
    ['WTD', '2026-12-07T00:00:00.000Z'],
    ['1W', '2026-12-02T15:30:00.000Z'],
    ['MTD', '2026-12-01T00:00:00.000Z'],
    ['1M', '2026-11-09T15:30:00.000Z'],
    ['3M', '2026-09-09T15:30:00.000Z'],
    ['6M', '2026-06-09T15:30:00.000Z'],
    ['YTD', '2026-01-01T00:00:00.000Z'],
    ['1Y', '2025-12-09T15:30:00.000Z'],
    ['3Y', '2023-12-09T15:30:00.000Z'],
    ['5Y', '2021-12-09T15:30:00.000Z'],
  ] as const)('%s starts at %s', (id, expected) => {
    expect(iso(windowStart(id, anchor))).toBe(expected)
  })

  it('leaves All unbounded', () => {
    expect(windowStart('ALL', anchor)).toBeNull()
  })

  it('starts week to date on Monday, also when the anchor is a Sunday or Monday', () => {
    expect(iso(windowStart('WTD', new Date('2026-12-13T10:00:00Z')))).toBe('2026-12-07T00:00:00.000Z')
    expect(iso(windowStart('WTD', new Date('2026-12-07T10:00:00Z')))).toBe('2026-12-07T00:00:00.000Z')
  })

  it('clamps month arithmetic to the shorter month', () => {
    expect(iso(windowStart('1M', new Date('2026-03-31T00:00:00Z')))).toBe('2026-02-28T00:00:00.000Z')
    expect(iso(windowStart('1Y', new Date('2028-02-29T00:00:00Z')))).toBe('2027-02-28T00:00:00.000Z')
  })
})

describe('barsForWindow', () => {
  it('requests enough bars for the window at the bar width', () => {
    expect(barsForWindow('1M', 86_400, anchor)).toBe(32)
    expect(barsForWindow('1D', 900, anchor)).toBe(98)
  })

  it('caps deep windows at the API limit', () => {
    expect(barsForWindow('5Y', 900, anchor)).toBe(MAX_WINDOW_BARS)
    expect(barsForWindow('ALL', 86_400, anchor)).toBe(MAX_WINDOW_BARS)
  })
})

describe('rangeForWindow', () => {
  const day = 86_400
  const start = Date.UTC(2026, 0, 1) / 1000
  const xs = Array.from({ length: 400 }, (_, index) => start + index * day)
  const last = xs[xs.length - 1]

  it('ends at the newest bar and starts at the window start', () => {
    const range = rangeForWindow('MTD', xs)
    expect(range?.max).toBe(last)
    expect(new Date(range!.min * 1000).toISOString()).toBe('2027-02-01T00:00:00.000Z')
  })

  it('never starts before the loaded data', () => {
    expect(rangeForWindow('5Y', xs)).toEqual({ min: xs[0], max: last })
    expect(rangeForWindow('ALL', xs)).toEqual({ min: xs[0], max: last })
  })

  it('shows the newest two bars when the window holds fewer', () => {
    expect(rangeForWindow('1D', [start, start + 7 * day])).toEqual({ min: start, max: start + 7 * day })
  })

  it('returns null without data', () => {
    expect(rangeForWindow('1Y', [])).toBeNull()
  })
})

describe('isTimeWindowId', () => {
  it('accepts every preset and rejects other values', () => {
    for (const preset of TIME_WINDOWS) expect(isTimeWindowId(preset.id)).toBe(true)
    expect(isTimeWindowId('2Y')).toBe(false)
    expect(isTimeWindowId(undefined)).toBe(false)
  })
})
