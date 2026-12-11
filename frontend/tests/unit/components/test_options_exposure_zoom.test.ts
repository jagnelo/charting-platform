import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import GexLadder from '@/components/options/exposure/GexLadder.vue'
import DexLadder from '@/components/options/exposure/DexLadder.vue'
import OiDistribution from '@/components/options/exposure/OiDistribution.vue'
import IvSkew from '@/components/options/exposure/IvSkew.vue'
import type { ExposureLadderRow } from '@/types'

function row(strike: number): ExposureLadderRow {
  return {
    strike, call_gex: 10, put_gex: -5, net_gex: 5, call_dex: 3, put_dex: -2, net_dex: 1,
    call_oi: 100, put_oi: 80, call_iv: 0.2 + strike / 10000, put_iv: 0.25, call_mark: 1, put_mark: 1,
    by_expiry: { '2026-12-18': { call_gex: 10, put_gex: -5, call_dex: 3, put_dex: -2, call_oi: 100, put_oi: 80 } as never },
  }
}
const ladder = Array.from({ length: 21 }, (_, i) => row(100 + i * 5))

const baseProps = { ladder, spot: 150, enabledExpirations: new Set<string>(), allExpirations: ['2026-12-18'] }

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} unobserve() {} })
  const ctx = new Proxy({}, { get: () => () => undefined, set: () => true })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(ctx as never)
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', { configurable: true, get: () => 400 })
  vi.spyOn(HTMLCanvasElement.prototype, 'getBoundingClientRect').mockReturnValue(
    { left: 0, top: 0, width: 400, height: 400, right: 400, bottom: 400, x: 0, y: 0, toJSON: () => ({}) },
  )
})
afterEach(() => vi.restoreAllMocks())

const cases = [
  ['GexLadder', GexLadder, baseProps],
  ['DexLadder', DexLadder, baseProps],
  ['OiDistribution', OiDistribution, baseProps],
  ['IvSkew', IvSkew, { ladder, spot: 150 }],
] as const

describe.each(cases)('%s zoom', (_name, comp, props) => {
  it('is focusable, zooms on wheel, resets via button and double-click', async () => {
    const w = mount(comp as never, { props: props as never })
    const root = w.find('[tabindex="0"]')
    expect(root.exists()).toBe(true)
    expect(root.attributes('aria-label')).toBeTruthy()
    expect(w.find('.zoom-reset').exists()).toBe(false)

    await root.trigger('wheel', { deltaY: -100 })
    expect(w.find('.zoom-reset').exists()).toBe(true)

    await w.find('.zoom-reset').trigger('click')
    expect(w.find('.zoom-reset').exists()).toBe(false)

    await root.trigger('keydown', { key: '+' })
    expect(w.find('.zoom-reset').exists()).toBe(true)
    await root.trigger('dblclick')
    expect(w.find('.zoom-reset').exists()).toBe(false)
  })

  it('does not zoom out past the full range', async () => {
    const w = mount(comp as never, { props: props as never })
    await w.find('[tabindex="0"]').trigger('keydown', { key: '-' })
    expect(w.find('.zoom-reset').exists()).toBe(false)
  })
})
