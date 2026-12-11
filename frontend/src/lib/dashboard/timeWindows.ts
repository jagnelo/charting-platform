/**
 * Preset time windows for dashboard charts.
 *
 * Windows are anchored to the newest loaded bar (not the wall clock), so a
 * weekend or a stale feed still shows the latest complete week, month or year.
 * All calendar arithmetic is UTC, matching bar timestamps.
 */

export type TimeWindowId =
  | '1D'
  | 'WTD'
  | '1W'
  | 'MTD'
  | '1M'
  | '3M'
  | '6M'
  | 'YTD'
  | '1Y'
  | '3Y'
  | '5Y'
  | 'ALL'

export interface TimeWindowPreset {
  id: TimeWindowId
  label: string
  title: string
}

export const TIME_WINDOWS: readonly TimeWindowPreset[] = [
  { id: '1D', label: '1D', title: 'Last day' },
  { id: 'WTD', label: 'WTD', title: 'Week to date' },
  { id: '1W', label: '1W', title: 'Last week' },
  { id: 'MTD', label: 'MTD', title: 'Month to date' },
  { id: '1M', label: '1M', title: 'Last month' },
  { id: '3M', label: '3M', title: 'Last 3 months' },
  { id: '6M', label: '6M', title: 'Last 6 months' },
  { id: 'YTD', label: 'YTD', title: 'Year to date' },
  { id: '1Y', label: '1Y', title: 'Last year' },
  { id: '3Y', label: '3Y', title: 'Last 3 years' },
  { id: '5Y', label: '5Y', title: 'Last 5 years' },
  { id: 'ALL', label: 'All', title: 'All loaded history' },
]

/** The most bars one history request may ask for (backend `limit` cap). */
export const MAX_WINDOW_BARS = 5000

export function isTimeWindowId(value: unknown): value is TimeWindowId {
  return typeof value === 'string' && TIME_WINDOWS.some((preset) => preset.id === value)
}

function utcMidnight(date: Date): Date {
  return new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), date.getUTCDate()))
}

function minusMonths(date: Date, months: number): Date {
  const result = new Date(date.getTime())
  const day = result.getUTCDate()
  result.setUTCDate(1)
  result.setUTCMonth(result.getUTCMonth() - months)
  // Clamp to the target month's length (31 March minus one month is 28/29 Feb).
  const lastDay = new Date(
    Date.UTC(result.getUTCFullYear(), result.getUTCMonth() + 1, 0),
  ).getUTCDate()
  result.setUTCDate(Math.min(day, lastDay))
  return result
}

/** Inclusive window start for ``id`` ending at ``anchor``; ``null`` means unbounded. */
export function windowStart(id: TimeWindowId, anchor: Date): Date | null {
  const day = 24 * 60 * 60 * 1000
  switch (id) {
    case '1D':
      return new Date(anchor.getTime() - day)
    case 'WTD': {
      const midnight = utcMidnight(anchor)
      const sinceMonday = (midnight.getUTCDay() + 6) % 7
      return new Date(midnight.getTime() - sinceMonday * day)
    }
    case '1W':
      return new Date(anchor.getTime() - 7 * day)
    case 'MTD':
      return new Date(Date.UTC(anchor.getUTCFullYear(), anchor.getUTCMonth(), 1))
    case '1M':
      return minusMonths(anchor, 1)
    case '3M':
      return minusMonths(anchor, 3)
    case '6M':
      return minusMonths(anchor, 6)
    case 'YTD':
      return new Date(Date.UTC(anchor.getUTCFullYear(), 0, 1))
    case '1Y':
      return minusMonths(anchor, 12)
    case '3Y':
      return minusMonths(anchor, 36)
    case '5Y':
      return minusMonths(anchor, 60)
    case 'ALL':
      return null
  }
}

/**
 * Bars to request so the window is covered, for a bar ``timeframeSeconds`` wide.
 * Calendar time over-counts trading bars, which only errs towards enough data.
 */
export function barsForWindow(
  id: TimeWindowId,
  timeframeSeconds: number,
  anchor: Date = new Date(),
): number {
  const start = windowStart(id, anchor)
  if (start === null || timeframeSeconds <= 0) return MAX_WINDOW_BARS
  const spanSeconds = (anchor.getTime() - start.getTime()) / 1000
  return Math.min(MAX_WINDOW_BARS, Math.max(2, Math.ceil(spanSeconds / timeframeSeconds) + 2))
}

/**
 * The x range (unix seconds) a chart shows for ``id`` over ascending ``xs``.
 * ``null`` when there is no data. The range never extends past the data.
 */
export function rangeForWindow(
  id: TimeWindowId,
  xs: ArrayLike<number>,
): { min: number; max: number } | null {
  if (!xs.length) return null
  const first = xs[0]
  const last = xs[xs.length - 1]
  const start = windowStart(id, new Date(last * 1000))
  const min = start === null ? first : Math.max(first, Math.floor(start.getTime() / 1000))
  const previous = xs.length > 1 ? xs[xs.length - 2] : last - 1
  // Fewer than two bars inside the window: show the newest two bars.
  return { min: Math.min(min, previous), max: last }
}
