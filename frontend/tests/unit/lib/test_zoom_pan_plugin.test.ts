import { describe, expect, it, vi } from 'vitest'

import { clampRange, zoomPanPlugin, zoomRange } from '@/lib/uplot/plugins/zoom-pan'

describe('range math', () => {
  const extent = { min: 0, max: 100 }

  it('zooms around the anchor', () => {
    expect(zoomRange({ min: 0, max: 100 }, 50, 0.5)).toEqual({ min: 25, max: 75 })
    expect(zoomRange({ min: 0, max: 100 }, 0, 0.5)).toEqual({ min: 0, max: 50 })
  })

  it('keeps the span when clamping into the data', () => {
    expect(clampRange({ min: -10, max: 20 }, extent)).toEqual({ min: 0, max: 30 })
    expect(clampRange({ min: 90, max: 120 }, extent)).toEqual({ min: 70, max: 100 })
  })

  it('never zooms out past the data or in below the minimum span', () => {
    expect(clampRange({ min: -50, max: 200 }, extent)).toEqual(extent)
    expect(clampRange({ min: 40, max: 41 }, extent, 4)).toEqual({ min: 40, max: 44 })
  })
})

function fakePlot() {
  const over = document.createElement('div')
  const root = document.createElement('div')
  root.appendChild(over)
  document.body.appendChild(root)
  Object.defineProperty(over, 'clientWidth', { value: 100 })
  over.getBoundingClientRect = () => ({ left: 0, top: 0, width: 100, height: 50 }) as DOMRect
  const u: any = {
    over,
    root,
    data: [[0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100]],
    scales: { x: { min: 0, max: 100 } },
    posToVal: (left: number) => left,
    setScale: vi.fn((_key: string, range: { min: number; max: number }) => {
      u.scales.x = { ...range }
    }),
  }
  return u
}

describe('zoomPanPlugin', () => {
  it('turns on x-only drag zoom', () => {
    const opts = zoomPanPlugin().opts!({} as any, { cursor: { drag: { y: true } } } as any) as any
    expect(opts.cursor.drag).toMatchObject({ x: true, y: false, setScale: true })
  })

  it('zooms with the wheel, pans with shift-drag and resets on double-click', () => {
    const onUserRange = vi.fn()
    const plugin = zoomPanPlugin({ onUserRange, wheelFactor: 0.5 })
    const u = fakePlot()
    ;(plugin.hooks.ready as any)[0](u)

    u.over.dispatchEvent(new WheelEvent('wheel', { deltaY: -1, clientX: 50, cancelable: true }))
    expect(u.scales.x).toEqual({ min: 25, max: 75 })
    expect(onUserRange).toHaveBeenLastCalledWith({ min: 25, max: 75 })

    u.over.dispatchEvent(new MouseEvent('mousedown', { shiftKey: true, clientX: 50, bubbles: true }))
    window.dispatchEvent(new MouseEvent('mousemove', { clientX: 30 }))
    window.dispatchEvent(new MouseEvent('mouseup'))
    // Dragging left by a fifth of the width moves the view right by a fifth of its span.
    expect(u.scales.x).toEqual({ min: 35, max: 85 })

    u.over.dispatchEvent(new MouseEvent('dblclick'))
    expect(u.scales.x).toEqual({ min: 0, max: 100 })
    expect(onUserRange).toHaveBeenLastCalledWith(null)

    ;(plugin.hooks.destroy as any)[0](u)
  })
})
