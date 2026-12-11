import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'

import DashboardAdvancedChartWidget from '@/components/dashboard/DashboardAdvancedChartWidget.vue'
import { usePanelStore } from '@/stores/chart'

const { resolveSymbol, ensurePreparation, setVisibleTimeRange } = vi.hoisted(() => ({
  resolveSymbol: vi.fn(), ensurePreparation: vi.fn(), setVisibleTimeRange: vi.fn(),
}))

vi.mock('@/lib/instruments', () => ({ ensureKnownInstrumentSymbol: resolveSymbol }))
vi.mock('@/lib/api', () => ({ api: { get: vi.fn().mockResolvedValue([]) } }))
vi.mock('@/lib/dataPreparation', () => ({
  dataPreparationCoordinator: { ensure: ensurePreparation },
  PreparationProgressRefreshQueue: class { request(_r: unknown, refresh: () => Promise<void>) { return refresh() } isLatest() { return true } },
  shouldRefreshAnalysisProgress: () => false,
  instrumentHistoryPreparationRequest: (target: unknown, timeframe: string) => ({ target, timeframe }),
  preparationStatusMessage: () => '',
}))

const ChartStub = defineComponent({
  name: 'UPlotChart',
  emits: ['user-range-change'],
  setup(_p, { expose }) {
    expose({ setVisibleTimeRange })
    return () => null
  },
})

function dailyBars(endIso: string, count: number) {
  const end = Date.parse(endIso)
  return Array.from({ length: count }, (_, i) => ({
    ts: new Date(end - (count - 1 - i) * 86400_000).toISOString(),
    open: 1, high: 2, low: 1, close: 1.5, volume: 1,
  }))
}

async function setup(config: Record<string, unknown>, bars: any[]) {
  const pinia = createPinia()
  setActivePinia(pinia)
  const store = usePanelStore('dashboard-1')
  vi.spyOn(store, 'loadBars').mockImplementation(async (symbol, timeframe, type) => {
    store.symbol = symbol; store.timeframe = timeframe; store.barType = type; store.bars = bars as any
  })
  const wrapper = mount(DashboardAdvancedChartWidget, {
    props: { widgetId: 1, config: { symbol: 'AAPL', timeframe: 'D1', ...config } },
    global: { plugins: [pinia], stubs: { UPlotChart: ChartStub, 'router-link': { template: '<a><slot /></a>' } } },
  })
  await flushPromises()
  return { wrapper, store }
}

const button = (wrapper: any, label: string) =>
  wrapper.findAll('.time-window-btn').find((b: any) => b.text() === label)!

describe('DashboardAdvancedChartWidget time windows', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    resolveSymbol.mockImplementation(async (s: string) => s)
    ensurePreparation.mockResolvedValue({ status: 'ready' })
    setVisibleTimeRange.mockReturnValue(true)
  })

  it('applies a preset through setVisibleTimeRange and persists it', async () => {
    const bars = dailyBars('2026-12-10T00:00:00Z', 400)
    const { wrapper, store } = await setup({}, bars)
    vi.spyOn(store, 'loadMoreBars').mockResolvedValue(undefined)
    await button(wrapper, '1M').trigger('click')
    await flushPromises()
    const last = Date.parse('2026-12-10T00:00:00Z') / 1000
    expect(setVisibleTimeRange).toHaveBeenCalledWith(Date.parse('2026-11-10T00:00:00Z') / 1000, last)
    expect(wrapper.emitted('patch-config')![0]).toEqual([{ timeWindow: '1M' }])
    expect(button(wrapper, '1M').classes()).toContain('active')
  })

  it('loads deeper history, capped, when the window start is not loaded', async () => {
    const { wrapper, store } = await setup({}, dailyBars('2026-12-10T00:00:00Z', 30))
    const spy = vi.spyOn(store, 'loadMoreBars').mockImplementation(async () => {
      store.bars = [...dailyBars('2026-11-10T00:00:00Z', 500).slice(0, 0), ...dailyBars('2026-12-10T00:00:00Z', store.bars.length + 500)] as any
    })
    await button(wrapper, '1Y').trigger('click')
    await flushPromises()
    expect(spy).toHaveBeenCalled()
    expect(spy.mock.calls.length).toBeLessThanOrEqual(10)
    expect(setVisibleTimeRange).toHaveBeenCalled()
  })

  it('stops loading when history is exhausted', async () => {
    const { wrapper, store } = await setup({}, dailyBars('2026-12-10T00:00:00Z', 30))
    const spy = vi.spyOn(store, 'loadMoreBars').mockResolvedValue(undefined)
    await button(wrapper, '5Y').trigger('click')
    await flushPromises()
    expect(spy).toHaveBeenCalledTimes(1)
    expect(setVisibleTimeRange).toHaveBeenCalledTimes(1)
  })

  it('switches to Custom on user zoom/pan', async () => {
    const { wrapper } = await setup({ timeWindow: '3M' }, dailyBars('2026-12-10T00:00:00Z', 400))
    expect(button(wrapper, '3M').classes()).toContain('active')
    wrapper.findComponent(ChartStub).vm.$emit('user-range-change')
    await flushPromises()
    expect(wrapper.find('.time-window-custom').exists()).toBe(true)
    expect(wrapper.find('.time-window-btn.active').exists()).toBe(false)
  })

  it('restores a persisted window on mount and ignores invalid values', async () => {
    await setup({ timeWindow: '6M' }, dailyBars('2026-12-10T00:00:00Z', 400))
    expect(setVisibleTimeRange).toHaveBeenCalledWith(Date.parse('2026-06-10T00:00:00Z') / 1000, Date.parse('2026-12-10T00:00:00Z') / 1000)
    setVisibleTimeRange.mockClear()
    const { wrapper } = await setup({ timeWindow: 'bogus' }, dailyBars('2026-12-10T00:00:00Z', 400))
    expect(setVisibleTimeRange).not.toHaveBeenCalled()
    // The chart keeps its default view, which is not a preset: nothing is highlighted.
    expect(wrapper.find('.time-window-btn.active').exists()).toBe(false)
    expect(wrapper.find('.time-window-custom').exists()).toBe(false)
  })
})
