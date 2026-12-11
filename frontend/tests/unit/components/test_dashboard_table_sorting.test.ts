import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const store = vi.hoisted(() => ({
  watchlists: [{
    id: 1,
    name: 'Primary',
    is_managed: false,
    is_locked: false,
    items: [
      { id: 1, symbol: 'MSFT', name: 'Microsoft', position: 0, left_screener_at: null },
      { id: 2, symbol: 'AAPL', name: 'Apple', position: 1, left_screener_at: null },
      { id: 3, symbol: 'TSLA', name: 'Tesla', position: 2, left_screener_at: null },
    ],
  }],
  priceMap: {
    MSFT: { close: 300, pct: 1.5 },
    AAPL: { close: 150, pct: -0.5 },
    TSLA: { close: 700, pct: 3 },
  } as Record<string, any>,
  fetchPrices: vi.fn(),
  removeItem: vi.fn(),
}))

vi.mock('@/stores/watchlist', () => ({ useWatchlistStore: () => store }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('@/lib/api', () => ({ api: { get: vi.fn(), post: vi.fn() } }))

import { api } from '@/lib/api'
import DashboardWatchlistWidget from '@/components/dashboard/DashboardWatchlistWidget.vue'
import DashboardScreenerWidget from '@/components/dashboard/DashboardScreenerWidget.vue'
import DashboardAlertsWidget from '@/components/dashboard/DashboardAlertsWidget.vue'
import DashboardEconomicCalendarWidget from '@/components/dashboard/DashboardEconomicCalendarWidget.vue'
import DashboardRadarWidget from '@/components/dashboard/DashboardRadarWidget.vue'
import DashboardSeasonalityWidget from '@/components/dashboard/DashboardSeasonalityWidget.vue'
import { useAlertsStore } from '@/stores/alerts'
import { useScreenerAlertsStore } from '@/stores/screener_alerts'

const stubs = {
  DashboardInstrumentSearch: { template: '<div />' },
  Sparkline: { template: '<span />' },
  'router-link': { template: '<a><slot /></a>' },
}

function column(wrapper: VueWrapper, selector: string) {
  return wrapper.findAll(selector).map(node => node.text())
}

async function clickHeader(wrapper: VueWrapper, label: string) {
  const header = wrapper.findAll('button.sort-header').find(node => node.text().startsWith(label))
  expect(header, `header ${label}`).toBeTruthy()
  await header!.trigger('click')
}

async function typeFilter(wrapper: VueWrapper, text: string) {
  await wrapper.get('.table-filter input').setValue(text)
}

function lastPatch(wrapper: VueWrapper) {
  const events = wrapper.emitted('patchConfig') as Array<[Record<string, any>]> | undefined
  return events?.[events.length - 1]?.[0]
}

describe('dashboard table sorting and filtering', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    store.fetchPrices.mockResolvedValue(undefined)
  })

  it('watchlist: sorts, restores manual order, filters and persists', async () => {
    const wrapper = mount(DashboardWatchlistWidget, { props: { config: { watchlistId: 1 } }, global: { stubs } })
    const symbols = () => column(wrapper, '.watchlist-row .row-main b')
    expect(symbols()).toEqual(['MSFT', 'AAPL', 'TSLA'])
    await clickHeader(wrapper, 'Symbol')
    expect(symbols()).toEqual(['AAPL', 'MSFT', 'TSLA'])
    expect(lastPatch(wrapper)).toEqual({ tableSort: { key: 'symbol', dir: 'asc' }, tableFilter: '' })
    await clickHeader(wrapper, 'Last')
    await clickHeader(wrapper, 'Last')
    expect(symbols()).toEqual(['TSLA', 'MSFT', 'AAPL'])
    await clickHeader(wrapper, 'Last')
    expect(symbols()).toEqual(['MSFT', 'AAPL', 'TSLA'])
    await typeFilter(wrapper, 'micro')
    expect(symbols()).toEqual(['MSFT'])
    await vi.waitFor(() => expect(lastPatch(wrapper)?.tableFilter).toBe('micro'))
    wrapper.unmount()

    const restored = mount(DashboardWatchlistWidget, {
      props: { config: { watchlistId: 1, tableSort: { key: 'symbol', dir: 'desc' }, tableFilter: 'T' } },
      global: { stubs },
    })
    expect(column(restored, '.watchlist-row .row-main b')).toEqual(['TSLA', 'MSFT'])
    expect((restored.get('.table-filter input').element as HTMLInputElement).value).toBe('T')
    restored.unmount()
  })

  it('screener: sorts by close numerically, filters, persists', async () => {
    ;(api.get as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url === '/screeners') return Promise.resolve([{ id: 1, name: 'S', timeframe: 'D1' }])
      if (url === '/screeners/1/results') {
        return Promise.resolve([{
          id: 1, screener_id: 1, matched_ids: [1, 2, 3], run_at: '2026-05-01T00:00:00Z',
          result_data: { 1: { close: 9 }, 2: { close: 100 }, 3: { close: 20 } },
        }])
      }
      return Promise.resolve({ items: [
        { id: 1, symbol: 'AAA', name: 'Alpha' },
        { id: 2, symbol: 'BBB', name: 'Beta' },
        { id: 3, symbol: 'CCC', name: 'Gamma' },
      ] })
    })
    const wrapper = mount(DashboardScreenerWidget, { props: { config: { screenerId: 1 } }, global: { stubs } })
    await vi.waitFor(() => expect(wrapper.findAll('.screener-row b').length).toBe(3))
    const symbols = () => column(wrapper, '.screener-row b')
    await clickHeader(wrapper, 'Close')
    await clickHeader(wrapper, 'Close')
    expect(symbols()).toEqual(['BBB', 'CCC', 'AAA'])
    expect(lastPatch(wrapper)).toEqual({ tableSort: { key: 'close', dir: 'desc' }, tableFilter: '' })
    await typeFilter(wrapper, 'name:ga')
    expect(symbols()).toEqual(['CCC'])
    await vi.waitFor(() => expect(lastPatch(wrapper)?.tableFilter).toBe('name:ga'))
    wrapper.unmount()
  })

  it('alerts: sorts, combines type buttons with the filter, persists', async () => {
    setActivePinia(createPinia())
    const alerts = useAlertsStore()
    alerts.alerts = [
      { id: 1, instrument_symbol: 'ZZZ', condition: 'above', threshold_price: 5, status: 'active' },
      { id: 2, instrument_symbol: 'AAA', condition: 'below', threshold_price: 1, status: 'paused' },
    ] as any
    alerts.indicatorAlerts = []
    useScreenerAlertsStore().alerts = [
      { id: 3, screener_name: 'Momentum', trigger_type: 'enter', status: 'active' },
    ] as any
    const wrapper = mount(DashboardAlertsWidget, { props: { config: {} } })
    const titles = () => column(wrapper, '.alert-row:not(.alert-head) b')
    expect(titles()).toEqual(['ZZZ', 'AAA', 'Momentum'])
    await clickHeader(wrapper, 'Title')
    expect(titles()).toEqual(['AAA', 'Momentum', 'ZZZ'])
    expect(lastPatch(wrapper)).toEqual({ tableSort: { key: 'title', dir: 'asc' }, tableFilter: '' })
    await typeFilter(wrapper, 'status:active')
    expect(titles()).toEqual(['Momentum', 'ZZZ'])
    await wrapper.findAll('.alert-filter button').find(b => b.text() === 'Price')!.trigger('click')
    expect(titles()).toEqual(['ZZZ'])
    await vi.waitFor(() => expect(lastPatch(wrapper)?.tableFilter).toBe('status:active'))
    wrapper.unmount()
  })

  it('calendar: sorts dates as dates and values numerically', async () => {
    ;(api.get as ReturnType<typeof vi.fn>).mockResolvedValue([
      { date: '2026-03-10', event_type: 'earnings', symbol: 'SPY', title: 'Q1', value: 9.5, is_estimate: false },
      { date: '2026-01-05', event_type: 'dividend', symbol: 'SPY', title: 'Div', value: 100, is_estimate: false },
      { date: '2026-02-01', event_type: 'split', symbol: 'SPY', title: 'Split', value: null, is_estimate: true },
    ])
    const wrapper = mount(DashboardEconomicCalendarWidget, { props: { config: { symbol: 'SPY' } } })
    await vi.waitFor(() => expect(wrapper.findAll('.event-row:not(.event-head)').length).toBe(3))
    const titles = () => column(wrapper, '.event-row:not(.event-head) .event-title')
    await clickHeader(wrapper, 'Date')
    expect(titles()).toEqual(['Div', 'Split', 'Q1'])
    await clickHeader(wrapper, 'Value')
    expect(titles()).toEqual(['Q1', 'Div', 'Split'])
    await clickHeader(wrapper, 'Value')
    expect(titles()).toEqual(['Div', 'Q1', 'Split'])
    expect(lastPatch(wrapper)).toEqual({ tableSort: { key: 'value', dir: 'desc' }, tableFilter: '' })
    await typeFilter(wrapper, 'type:divid')
    expect(titles()).toEqual(['Div'])
    await vi.waitFor(() => expect(lastPatch(wrapper)?.tableFilter).toBe('type:divid'))
    wrapper.unmount()
  })

  it('radar: sorts by score, filters, keeps selection, persists', async () => {
    const detection = (id: number, symbol: string, score: number, setup: string) => ({
      id, instrument_symbol: symbol, instrument_name: symbol, score, setup_type: setup, state: 'confirmed',
      signal_at: `2026-0${id}-01T00:00:00Z`, observed_at: `2026-0${id}-01T00:00:00Z`, summary: `${symbol} summary`,
    })
    ;(api.get as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
      if (url === '/radar/detections/3') return Promise.resolve(detection(3, 'CCC', 0.8, 'breakout'))
      return Promise.resolve([detection(1, 'AAA', 0.7, 'breakout'), detection(2, 'BBB', 0.9, 'pullback'), detection(3, 'CCC', 0.8, 'breakout')])
    })
    const wrapper = mount(DashboardRadarWidget, { props: { config: { timeframe: 'D1' } } })
    await vi.waitFor(() => expect(wrapper.findAll('.radar-widget-row').length).toBe(3))
    const symbols = () => column(wrapper, '.radar-widget-row strong')
    await clickHeader(wrapper, 'Score')
    await clickHeader(wrapper, 'Score')
    expect(symbols()).toEqual(['BBB', 'CCC', 'AAA'])
    expect(lastPatch(wrapper)).toEqual({ tableSort: { key: 'score', dir: 'desc' }, tableFilter: '' })
    await typeFilter(wrapper, 'setup:breakout')
    expect(symbols()).toEqual(['CCC', 'AAA'])
    await wrapper.findAll('.radar-widget-row')[0].trigger('click')
    await flushPromises()
    expect(wrapper.find('.radar-widget-detail').exists()).toBe(true)
    await vi.waitFor(() => expect(lastPatch(wrapper)?.tableFilter).toBe('setup:breakout'))
    wrapper.unmount()
  })

  it('radar: does not refetch when only the table state changes', async () => {
    ;(api.get as ReturnType<typeof vi.fn>).mockResolvedValue([])
    const wrapper = mount(DashboardRadarWidget, { props: { config: { timeframe: 'D1' } } })
    await flushPromises()
    const calls = (api.get as ReturnType<typeof vi.fn>).mock.calls.length
    await wrapper.setProps({ config: { timeframe: 'D1', tableSort: { key: 'score', dir: 'asc' }, tableFilter: 'x' } })
    await flushPromises()
    expect((api.get as ReturnType<typeof vi.fn>).mock.calls.length).toBe(calls)
    wrapper.unmount()
  })

  it('seasonality: sorts and filters the record table', async () => {
    const record = (year: number, performance: number, range: number, volume: number) => ({
      year, month: 1, open: 1, high: 1, low: 1, close: 1, volume, performance, high_low_range: range, volatility: 0.1,
    })
    ;(api.get as ReturnType<typeof vi.fn>).mockResolvedValue({
      symbol: 'SPY',
      months: Array.from({ length: 12 }, (_, i) => ({
        month: i + 1, label: `M${i + 1}`, sample_count: 3,
        records: [record(2021, 0.05, 0.1, 1000), record(2022, -0.02, 0.2, 5000), record(2023, 0.1, 0.05, 200)],
      })),
    })
    const wrapper = mount(DashboardSeasonalityWidget, { props: { config: { symbol: 'SPY' } } })
    await vi.waitFor(() => expect(wrapper.findAll('.record-row:not(.head)').length).toBe(3))
    const years = () => column(wrapper, '.record-row:not(.head) > span:first-child')
    await clickHeader(wrapper, 'Perf')
    await clickHeader(wrapper, 'Perf')
    expect(years()).toEqual(['2023', '2021', '2022'])
    expect(lastPatch(wrapper)).toEqual({ tableSort: { key: 'perf', dir: 'desc' }, tableFilter: '' })
    await typeFilter(wrapper, 'year:2022')
    expect(years()).toEqual(['2022'])
    await vi.waitFor(() => expect(lastPatch(wrapper)?.tableFilter).toBe('year:2022'))
    wrapper.unmount()
  })
})
