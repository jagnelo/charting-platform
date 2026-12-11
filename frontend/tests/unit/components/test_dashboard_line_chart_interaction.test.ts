import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { ensurePreparation, plots, zoomOptions } = vi.hoisted(() => ({
  ensurePreparation: vi.fn(),
  plots: [] as any[],
  zoomOptions: [] as any[],
}))

vi.mock('@/lib/uplot/plugins/zoom-pan', () => ({
  zoomPanPlugin: (options: unknown) => { zoomOptions.push(options); return { hooks: {} } },
}))

vi.mock('@/lib/api', () => ({ api: { get: vi.fn() } }))
vi.mock('@/lib/instruments', () => ({ ensureKnownInstrumentSymbol: async (s: string) => s }))
vi.mock('@/lib/dataPreparation', () => ({
  dataPreparationCoordinator: { ensure: ensurePreparation },
  PreparationProgressRefreshQueue: class { request(_r: unknown, refresh: () => Promise<void>) { return refresh() } isLatest() { return true } },
  shouldRefreshAnalysisProgress: () => false,
  instrumentHistoryPreparationRequest: (target: unknown, timeframe: string) => ({ target, timeframe }),
  preparationStatusMessage: () => 'Preparing',
}))
vi.mock('uplot', () => ({
  default: class {
    scales: any = { x: { min: null, max: null } }
    data: any
    opts: any
    setScale = vi.fn((key: string, range: { min: number; max: number }) => {
      this.scales[key] = { ...range }
      for (const hook of this.opts.hooks?.setScale ?? []) hook(this, key)
    })
    setData = vi.fn((data: any) => { this.data = data })
    constructor(opts: any, data: any) {
      this.opts = opts
      this.data = data
      this.scales.x = { min: data[0][0], max: data[0][data[0].length - 1] }
      plots.push(this)
    }
    destroy() {}
    setSize() {}
  },
}))

import { api } from '@/lib/api'
import DashboardLineChartWidget, { rebaseValues } from '@/components/dashboard/DashboardLineChartWidget.vue'

const DAY = 86400

function makeBars(count: number, endIso = '2026-11-06T00:00:00Z') {
  const end = Date.parse(endIso)
  return Array.from({ length: count }, (_, i) => ({
    ts: new Date(end - (count - 1 - i) * DAY * 1000).toISOString(),
    open: 100 + i, high: 100 + i, low: 100 + i, close: 100 + i, volume: 1,
  }))
}

async function mountWidget(config: Record<string, any>, type = 'comparison_chart') {
  ensurePreparation.mockResolvedValue({ status: 'ready', completed: 3, total: 3, dependencies: [] })
  ;(api.get as ReturnType<typeof vi.fn>).mockImplementation(async (_p: string, params: any) => makeBars(Math.min(params.limit, 5000)))
  ;(globalThis as any).ResizeObserver = class { observe() {} disconnect() {} }
  const wrapper = mount(DashboardLineChartWidget, { props: { type, config: { timeframe: 'D1', targets: [{ symbol: 'AAPL' }], ...config } } })
  await flushPromises()
  return wrapper
}

const lastPlot = () => plots[plots.length - 1]
const clickWindow = async (wrapper: any, label: string) => {
  await wrapper.findAll('.time-window-btn').find((b: any) => b.text() === label)!.trigger('click')
  await flushPromises()
}

describe('rebaseValues', () => {
  it('rebases to 0% at the first visible non-zero value', () => {
    const xs = [1, 2, 3, 4]
    const col = [100, 110, 121, 132]
    expect(rebaseValues(xs, col, null)).toEqual([0, 10, 21, 32].map(v => expect.closeTo(v, 6)))
    const rebased = rebaseValues(xs, col, { min: 3, max: 4 })
    expect(rebased[2]).toBeCloseTo(0)
    expect(rebased[3]).toBeCloseTo(((132 - 121) / 121) * 100)
    expect(rebased[0]).toBeCloseTo(((100 - 121) / 121) * 100)
  })

  it('skips null prefixes and zeros and keeps nulls', () => {
    expect(rebaseValues([1, 2, 3], [null, 0, 50], null)).toEqual([null, -100, 0])
  })
})

describe('dashboard line chart interaction', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    plots.length = 0
  })

  it('shows all loaded bars by default with ALL active and no refetch', async () => {
    const wrapper = await mountWidget({ normalize: false })
    expect((api.get as any).mock.calls.every((c: any[]) => c[1].limit === 300)).toBe(true)
    expect(wrapper.find('.time-window-btn.active').text()).toBe('All')
    expect(lastPlot().setScale).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('sets the x range for a preset without flipping to Custom and persists it', async () => {
    const wrapper = await mountWidget({ normalize: false })
    await clickWindow(wrapper, '1M')
    const xs = lastPlot().data[0]
    const last = xs[xs.length - 1]
    expect(lastPlot().setScale).toHaveBeenCalledWith('x', { min: last - 31 * DAY, max: last })
    expect(wrapper.find('.time-window-btn.active').text()).toBe('1M')
    expect(wrapper.find('.time-window-custom').exists()).toBe(false)
    expect(wrapper.emitted('patchConfig')?.at(-1)).toEqual([{ timeWindow: '1M' }])
    expect((api.get as any).mock.calls.every((c: any[]) => c[1].limit === 300)).toBe(true)
    wrapper.unmount()
  })

  it('refetches deeper history for a long preset, capped at 5000', async () => {
    const wrapper = await mountWidget({ normalize: false })
    await clickWindow(wrapper, '1Y')
    expect((api.get as any).mock.calls.at(-1)[1].limit).toBeGreaterThanOrEqual(366)
    expect((api.get as any).mock.calls.at(-1)[1].limit).toBeLessThanOrEqual(369)
    await clickWindow(wrapper, '5Y')
    const limits = (api.get as any).mock.calls.map((c: any[]) => c[1].limit)
    expect(limits.at(-1)).toBeGreaterThanOrEqual(1826)
    expect(limits.at(-1)).toBeLessThanOrEqual(1830)
    await clickWindow(wrapper, 'All')
    expect((api.get as any).mock.calls.at(-1)[1].limit).toBe(5000)
    expect(Math.max(...limits)).toBeLessThanOrEqual(5000)
    wrapper.unmount()
  })

  it('does not refetch when loaded bars already reach past the window start', async () => {
    const wrapper = await mountWidget({ normalize: false, barLimit: 400 })
    const before = (api.get as any).mock.calls.length
    await clickWindow(wrapper, '1Y')
    expect(api.get).toHaveBeenCalledTimes(before)
    expect(lastPlot().setScale).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('shows Custom on user zoom and ALL on reset', async () => {
    const wrapper = await mountWidget({ normalize: false })
    await clickWindow(wrapper, '1M')
    const { onUserRange } = zoomOptions.at(-1)
    onUserRange({ min: 1, max: 2 })
    await flushPromises()
    expect(wrapper.find('.time-window-custom').exists()).toBe(true)
    expect(wrapper.find('.time-window-btn.active').exists()).toBe(false)
    onUserRange(null)
    await flushPromises()
    expect(wrapper.find('.time-window-btn.active').text()).toBe('All')
    expect(wrapper.emitted('patchConfig')?.at(-1)).toEqual([{ timeWindow: 'ALL' }])
    wrapper.unmount()
  })

  it('rebases normalized series on visible range change and keeps the scale', async () => {
    const wrapper = await mountWidget({ normalize: true })
    const plot = lastPlot()
    const xs = plot.data[0]
    expect(plot.data[1][0]).toBeCloseTo(0)
    plot.setScale('x', { min: xs[100], max: xs[299] })
    expect(plot.setData).toHaveBeenCalled()
    const [data, reset] = plot.setData.mock.calls.at(-1)
    expect(reset).toBe(false)
    expect(data[1][100]).toBeCloseTo(0)
    expect(data[1][299]).toBeCloseTo(((399 - 200) / 200) * 100 - 0, 0)
    wrapper.unmount()
  })

  it('restores the persisted window on mount', async () => {
    const wrapper = await mountWidget({ normalize: false, timeWindow: '1M' })
    expect(wrapper.find('.time-window-btn.active').text()).toBe('1M')
    const xs = lastPlot().data[0]
    expect(lastPlot().setScale).toHaveBeenCalledWith('x', { min: xs[xs.length - 1] - 31 * DAY, max: xs[xs.length - 1] })
    wrapper.unmount()
  })
})
