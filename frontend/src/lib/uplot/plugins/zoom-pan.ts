/**
 * Zoom and pan for time-series uPlot charts.
 *
 * - Mouse wheel zooms the x axis around the pointer.
 * - Drag selects a range and zooms to it (uPlot's own drag zoom).
 * - Shift+drag or middle-button drag pans.
 * - Double-click resets to the full data range.
 *
 * The range never leaves the loaded data. ``onUserRange`` reports each user
 * change (``null`` for a reset) so a preset selector can show "custom".
 * Programmatic ``setScale`` calls are not reported.
 */
import type uPlot from 'uplot'

export interface XRange {
  min: number
  max: number
}

export interface ZoomPanOptions {
  onUserRange?: (range: XRange | null) => void
  /** Span multiplier per wheel notch when zooming in (default 0.8). */
  wheelFactor?: number
}

function dataExtent(u: uPlot): XRange | null {
  const xs = u.data[0] as ArrayLike<number> | undefined
  if (!xs || xs.length < 2) return null
  return { min: xs[0], max: xs[xs.length - 1] }
}

function minimumSpan(u: uPlot): number {
  const xs = u.data[0] as ArrayLike<number>
  let step = Infinity
  for (let index = 1; index < Math.min(xs.length, 64); index += 1) {
    const diff = xs[index] - xs[index - 1]
    if (diff > 0 && diff < step) step = diff
  }
  return Number.isFinite(step) ? step * 2 : 1
}

/** Clamp ``[min, max]`` into ``extent`` keeping the span where possible. */
export function clampRange(range: XRange, extent: XRange, minSpan = 0): XRange {
  const fullSpan = extent.max - extent.min
  const span = Math.max(range.max - range.min, Math.min(minSpan, fullSpan))
  if (span >= fullSpan) return { ...extent }
  let min = range.min
  let max = min + span
  if (min < extent.min) {
    min = extent.min
    max = min + span
  }
  if (max > extent.max) {
    max = extent.max
    min = max - span
  }
  return { min, max }
}

/** Zoom ``range`` around ``anchor`` by ``factor`` (<1 zooms in). */
export function zoomRange(range: XRange, anchor: number, factor: number): XRange {
  return {
    min: anchor - (anchor - range.min) * factor,
    max: anchor + (range.max - anchor) * factor,
  }
}

export function zoomPanPlugin(options: ZoomPanOptions = {}): uPlot.Plugin {
  const wheelFactor = options.wheelFactor ?? 0.8
  let cleanup: (() => void) | null = null

  function currentRange(u: uPlot): XRange | null {
    const { min, max } = u.scales.x
    return min == null || max == null ? null : { min, max }
  }

  function apply(u: uPlot, range: XRange) {
    const extent = dataExtent(u)
    if (!extent) return
    const next = clampRange(range, extent, minimumSpan(u))
    u.setScale('x', next)
    options.onUserRange?.(next)
  }

  return {
    opts: (_u, opts) => {
      const cursor = opts.cursor ?? {}
      opts.cursor = {
        ...cursor,
        drag: { ...(cursor.drag ?? {}), x: true, y: false, setScale: true },
      }
      return opts
    },
    hooks: {
      ready: [
        (u: uPlot) => {
          const over = u.over
          let pan: { startX: number; range: XRange } | null = null
          let dragStart: { range: XRange; x: number } | null = null

          const onWheel = (event: WheelEvent) => {
            const range = currentRange(u)
            if (!range || !dataExtent(u)) return
            event.preventDefault()
            const left = event.clientX - over.getBoundingClientRect().left
            const anchor = u.posToVal(left, 'x')
            const factor = event.deltaY < 0 ? wheelFactor : 1 / wheelFactor
            apply(u, zoomRange(range, anchor, factor))
          }

          const onPanMove = (event: MouseEvent) => {
            if (!pan) return
            const width = over.clientWidth || 1
            const shift = ((event.clientX - pan.startX) / width) * (pan.range.max - pan.range.min)
            apply(u, { min: pan.range.min - shift, max: pan.range.max - shift })
          }

          const endPan = () => {
            pan = null
            window.removeEventListener('mousemove', onPanMove)
            window.removeEventListener('mouseup', endPan)
          }

          // Capture on the root so a pan gesture never starts uPlot's drag select.
          const onMouseDown = (event: MouseEvent) => {
            if (!over.contains(event.target as Node)) return
            const range = currentRange(u)
            if (!range) return
            if (event.shiftKey || event.button === 1) {
              event.preventDefault()
              event.stopPropagation()
              pan = { startX: event.clientX, range }
              window.addEventListener('mousemove', onPanMove)
              window.addEventListener('mouseup', endPan)
              return
            }
            if (event.button === 0) dragStart = { range, x: event.clientX }
          }

          // A plain drag zooms through uPlot; report it once the scale settled.
          const onMouseUp = (event: MouseEvent) => {
            const start = dragStart
            dragStart = null
            // A click (or each click of a double-click reset) is not a drag zoom.
            if (!start || Math.abs(event.clientX - start.x) < 3) return
            const before = start.range
            requestAnimationFrame(() => {
              const after = currentRange(u)
              if (after && (after.min !== before.min || after.max !== before.max)) {
                options.onUserRange?.(after)
              }
            })
          }

          const onDoubleClick = () => {
            const extent = dataExtent(u)
            if (!extent) return
            u.setScale('x', extent)
            options.onUserRange?.(null)
          }

          over.addEventListener('wheel', onWheel, { passive: false })
          u.root.addEventListener('mousedown', onMouseDown, true)
          window.addEventListener('mouseup', onMouseUp)
          over.addEventListener('dblclick', onDoubleClick)
          cleanup = () => {
            endPan()
            over.removeEventListener('wheel', onWheel)
            u.root.removeEventListener('mousedown', onMouseDown, true)
            window.removeEventListener('mouseup', onMouseUp)
            over.removeEventListener('dblclick', onDoubleClick)
          }
        },
      ],
      destroy: [
        () => {
          cleanup?.()
          cleanup = null
        },
      ],
    },
  }
}
