/**
 * Background shading for non-regular (extended-hours) sessions on the
 * index-based x-scale. Drawn in `drawClear`, i.e. beneath grid and series.
 */
import type uPlot from 'uplot'
import { nonRegularSpans, type SessionCode, type SessionWindow } from '@/lib/sessions'

export interface SessionShadingSource {
  windows: readonly SessionWindow[]
  /** Epoch milliseconds per bar index (same order as the chart data). */
  barTimesMs: readonly number[]
}

// Fallbacks match the --tc-session-* tokens in styles/workstation-tokens.css (dark theme).
const FALLBACK: Record<Exclude<SessionCode, 'regular'>, string> = {
  pre: 'rgba(104, 182, 233, 0.07)',
  post: 'rgba(104, 182, 233, 0.07)',
  overnight: 'rgba(150, 120, 220, 0.10)',
}
const TOKEN: Record<Exclude<SessionCode, 'regular'>, string> = {
  pre: '--tc-session-extended-bg',
  post: '--tc-session-extended-bg',
  overnight: '--tc-session-overnight-bg',
}

export function sessionShadingPlugin(source: () => SessionShadingSource | null): uPlot.Plugin {
  function colorFor(u: uPlot, code: Exclude<SessionCode, 'regular'>): string {
    try {
      const value = getComputedStyle(u.root).getPropertyValue(TOKEN[code]).trim()
      if (value) return value
    } catch { /* fall through to the fallback */ }
    return FALLBACK[code]
  }

  return {
    hooks: {
      drawClear: [
        (u: uPlot) => {
          const src = source()
          if (!src || !src.windows.length || !src.barTimesMs.length) return
          const spans = nonRegularSpans(src.barTimesMs, src.windows)
          if (!spans.length) return
          const { ctx, bbox } = u
          const half = 0.5
          ctx.save()
          ctx.beginPath()
          ctx.rect(bbox.left, bbox.top, bbox.width, bbox.height)
          ctx.clip()
          for (const span of spans) {
            const x0 = u.valToPos(span.startIdx - half, 'x', true)
            const x1 = u.valToPos(span.endIdx + half, 'x', true)
            if (x1 < bbox.left || x0 > bbox.left + bbox.width) continue
            ctx.fillStyle = colorFor(u, span.session_code)
            ctx.fillRect(x0, bbox.top, x1 - x0, bbox.height)
          }
          ctx.restore()
        },
      ],
    },
  }
}
