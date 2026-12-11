import { computed, ref, type Ref } from 'vue'

export type StrikeRange = [number, number]

export const MIN_VISIBLE_STRIKES = 5

/** Smallest allowed span: ~5 strikes at the average strike spacing. */
export function minSpanFor(extent: StrikeRange, count: number): number {
  const full = extent[1] - extent[0]
  if (count <= MIN_VISIBLE_STRIKES) return full
  return Math.min(full, ((MIN_VISIBLE_STRIKES - 1) * full) / (count - 1))
}

/** Clamp a range into the extent, preserving span where possible. */
export function clampRange(range: StrikeRange, extent: StrikeRange, minSpan: number): StrikeRange {
  const full = extent[1] - extent[0]
  let span = Math.max(Math.min(range[1] - range[0], full), Math.min(minSpan, full))
  if (!(span < full)) return [extent[0], extent[1]]
  let lo = range[0]
  if (lo < extent[0]) lo = extent[0]
  if (lo + span > extent[1]) lo = extent[1] - span
  return [lo, lo + span]
}

/** Zoom by `factor` (<1 zooms in) keeping the strike at `anchorFrac` (0..1 of the span) fixed. */
export function zoomRange(
  range: StrikeRange, extent: StrikeRange, anchorFrac: number, factor: number, minSpan: number,
): StrikeRange {
  const span = range[1] - range[0]
  const f = Math.min(1, Math.max(0, anchorFrac))
  const anchor = range[0] + f * span
  const newSpan = Math.min(extent[1] - extent[0], Math.max(minSpan, span * factor))
  const lo = anchor - f * newSpan
  return clampRange([lo, lo + newSpan], extent, minSpan)
}

/** Shift the range by `delta` strike units, staying inside the extent. */
export function panRange(range: StrikeRange, extent: StrikeRange, delta: number, minSpan: number): StrikeRange {
  return clampRange([range[0] + delta, range[1] + delta], extent, minSpan)
}

export interface StrikeZoomOptions {
  /** Strikes of the chart data (any order). */
  strikes: () => number[]
  /** Axis along which strikes run on screen. */
  axis: 'x' | 'y'
  /** True when strikes grow towards the start of the axis (e.g. descending ladder top-to-bottom). */
  reversed?: () => boolean
  /** Plot area along the axis, in CSS px relative to the canvas. */
  plot: () => { start: number, size: number }
  canvasRef: Ref<HTMLCanvasElement | null>
  /** Accessible name of the focusable wrapper. */
  label?: string
}

export function useStrikeZoom(opts: StrikeZoomOptions) {
  const range = ref<StrikeRange | null>(null)

  const extent = computed<StrikeRange>(() => {
    const s = opts.strikes()
    if (!s.length) return [0, 1]
    return [Math.min(...s), Math.max(...s)]
  })
  const minSpan = computed(() => minSpanFor(extent.value, opts.strikes().length))
  const visible = computed<StrikeRange>(() =>
    range.value ? clampRange(range.value, extent.value, minSpan.value) : extent.value,
  )
  const isZoomed = computed(() =>
    visible.value[0] > extent.value[0] || visible.value[1] < extent.value[1],
  )

  function set(r: StrikeRange) {
    const c = clampRange(r, extent.value, minSpan.value)
    range.value = c[0] <= extent.value[0] && c[1] >= extent.value[1] ? null : c
  }
  function reset() { range.value = null }
  const rev = () => (opts.reversed?.() ?? false)

  /** Pointer position as 0..1 of the plot area, in strike order (low -> high). */
  function fracAt(clientX: number, clientY: number): number {
    const rect = opts.canvasRef.value?.getBoundingClientRect()
    const { start, size } = opts.plot()
    if (!rect || size <= 0) return 0.5
    const pos = opts.axis === 'x' ? clientX - rect.left : clientY - rect.top
    const f = Math.min(1, Math.max(0, (pos - start) / size))
    return rev() ? 1 - f : f
  }

  function zoomBy(factor: number, frac = 0.5) {
    set(zoomRange(visible.value, extent.value, frac, factor, minSpan.value))
  }
  function panBy(fraction: number) {
    const span = visible.value[1] - visible.value[0]
    set(panRange(visible.value, extent.value, fraction * span, minSpan.value))
  }

  function onWheel(e: WheelEvent) {
    if (!e.deltaY) return
    e.preventDefault()
    zoomBy(e.deltaY < 0 ? 0.85 : 1 / 0.85, fracAt(e.clientX, e.clientY))
  }

  let drag: { pos: number, range: StrikeRange } | null = null
  function onPointerDown(e: PointerEvent) {
    if (e.button !== undefined && e.button > 0) return
    if ((e.target as HTMLElement | null)?.closest?.('button')) return
    if (!isZoomed.value) return
    drag = { pos: opts.axis === 'x' ? e.clientX : e.clientY, range: [...visible.value] as StrikeRange }
    try { (e.currentTarget as HTMLElement).setPointerCapture?.(e.pointerId) } catch { /* ignore */ }
  }
  function onPointerMove(e: PointerEvent) {
    if (!drag) return
    const { size } = opts.plot()
    if (size <= 0) return
    const px = (opts.axis === 'x' ? e.clientX : e.clientY) - drag.pos
    const span = drag.range[1] - drag.range[0]
    // Dragging content towards +px reveals lower strikes (unless reversed).
    const delta = (-px / size) * span * (rev() ? -1 : 1)
    set(panRange(drag.range, extent.value, delta, minSpan.value))
  }
  function onPointerUp() { drag = null }

  function onKeyDown(e: KeyboardEvent) {
    switch (e.key) {
      case '+': case '=': e.preventDefault(); zoomBy(0.8); break
      case '-': case '_': e.preventDefault(); zoomBy(1.25); break
      case '0': case 'Escape': if (isZoomed.value) { e.preventDefault(); reset() } break
      case 'ArrowLeft': case 'ArrowUp': case 'ArrowRight': case 'ArrowDown': {
        if (!isZoomed.value) return
        e.preventDefault()
        const dir = e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? -1 : 1
        panBy(0.2 * dir * (rev() ? -1 : 1))
        break
      }
    }
  }

  /** Spread onto the focusable wrapper element. */
  const attrs = computed(() => ({
    tabindex: 0,
    role: 'group',
    'aria-label': `${opts.label ?? 'Strike chart'}. Scroll or +/- to zoom, drag or arrow keys to pan, double-click to reset.`,
    style: { touchAction: isZoomed.value ? 'none' : 'auto', cursor: isZoomed.value ? 'grab' : undefined },
    onWheel,
    onPointerdown: onPointerDown,
    onPointermove: onPointerMove,
    onPointerup: onPointerUp,
    onPointercancel: onPointerUp,
    onDblclick: reset,
    onKeydown: onKeyDown,
  }))

  return { range, extent, visible, isZoomed, reset, zoomBy, panBy, attrs }
}
