import { describe, expect, it } from 'vitest'
import { clampRange, minSpanFor, panRange, zoomRange } from '@/components/options/exposure/useStrikeZoom'

const extent: [number, number] = [100, 200]
const minSpan = minSpanFor(extent, 21) // 5 strikes at step 5 -> span 20

describe('strike zoom math', () => {
  it('min span covers ~5 strikes', () => {
    expect(minSpan).toBeCloseTo(20)
    expect(minSpanFor(extent, 4)).toBe(100)
  })
  it('zooms around the anchor', () => {
    const r = zoomRange(extent, extent, 0.5, 0.5, minSpan)
    expect(r[0]).toBeCloseTo(125)
    expect(r[1]).toBeCloseTo(175)
    const edge = zoomRange(extent, extent, 0, 0.5, minSpan)
    expect(edge[0]).toBe(100)
  })
  it('never zooms below min span or beyond extent', () => {
    let r: [number, number] = extent
    for (let i = 0; i < 50; i++) r = zoomRange(r, extent, 0.3, 0.5, minSpan)
    expect(r[1] - r[0]).toBeCloseTo(minSpan)
    expect(zoomRange(extent, extent, 0.5, 3, minSpan)).toEqual(extent)
  })
  it('pans and clamps to extent', () => {
    expect(panRange([120, 150], extent, 10, minSpan)).toEqual([130, 160])
    expect(panRange([120, 150], extent, -100, minSpan)).toEqual([100, 130])
    expect(panRange([120, 150], extent, 1000, minSpan)).toEqual([170, 200])
  })
  it('clampRange keeps range inside', () => {
    expect(clampRange([50, 400], extent, minSpan)).toEqual(extent)
    expect(clampRange([190, 195], extent, minSpan)[1]).toBe(200)
  })
})
