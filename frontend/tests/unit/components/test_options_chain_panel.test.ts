import { mount } from '@vue/test-utils'
import { describe, expect, it, vi, beforeEach } from 'vitest'

vi.mock('@/lib/api', () => ({
  api: {
    get: vi.fn(),
  },
}))

import { api } from '@/lib/api'
import OptionsChainPanel from '@/components/options/OptionsChainPanel.vue'

describe('OptionsChainPanel', () => {
  beforeEach(() => {
    vi.mocked(api.get).mockReset()
  })

  it('handles empty option responses without available expirations', async () => {
    vi.mocked(api.get)
      .mockResolvedValueOnce({
        symbol: 'CSCOII',
      } as any)
      .mockResolvedValueOnce({
      symbol: 'CSCOII',
      expiration: null,
      snapshot: null,
      rows: [],
    } as any)

    const wrapper = mount(OptionsChainPanel, {
      props: { symbol: 'CSCOII' },
    })

    await vi.dynamicImportSettled()
    await wrapper.vm.$nextTick()

    expect(wrapper.text()).toContain('No options available')
  })

  it('renders straddle rows and can switch to list mode', async () => {
    vi.mocked(api.get)
      .mockResolvedValueOnce({
        symbol: 'NVDA',
      } as any)
      .mockResolvedValueOnce({
      symbol: 'NVDA',
      expiration: '2026-06-19',
      available_expirations: ['2026-06-19'],
      snapshot: null,
      rows: [
        { instrument_id: 1, symbol: 'NVDA C', right: 'call', strike: 100, expiry_date: '2026-06-19', bid: 2, ask: 2.2, open_interest: 10, implied_vol: 0.3 },
        { instrument_id: 2, symbol: 'NVDA P', right: 'put', strike: 100, expiry_date: '2026-06-19', bid: 1.8, ask: 2.1, open_interest: 11, implied_vol: 0.31 },
      ],
    } as any)

    const wrapper = mount(OptionsChainPanel, {
      props: { symbol: 'NVDA' },
    })

    await vi.dynamicImportSettled()
    await wrapper.vm.$nextTick()

    expect(wrapper.text()).toContain('Straddle')
    expect(wrapper.find('.options-table--straddle').exists()).toBe(true)

    await wrapper.findAll('.view-btn')[1].trigger('click')

    expect(wrapper.find('.options-table--straddle').exists()).toBe(false)
    expect(wrapper.find('.options-table').exists()).toBe(true)
  })

  it('does not publish a late chain response after unmount', async () => {
    let resolveChain!: (value: any) => void
    const chainPromise = new Promise(resolve => {
      resolveChain = resolve
    })
    vi.mocked(api.get).mockImplementation((path: string) => {
      if (path === '/instruments/NVDA') return Promise.resolve({ symbol: 'NVDA' } as any)
      if (path === '/instruments/NVDA/options/chain') return chainPromise
      return Promise.resolve([] as any)
    })

    const wrapper = mount(OptionsChainPanel, { props: { symbol: 'NVDA' } })
    await Promise.resolve()
    wrapper.unmount()
    resolveChain({ symbol: 'NVDA', expiration: null, rows: [] })
    await wrapper.vm.$nextTick()

    expect((wrapper.vm as any).response).toBeNull()
  })

  it('sorts and filters the straddle and list tables', async () => {
    const row = (id: number, right: string, strike: number, bid: number) => ({
      instrument_id: id, symbol: `NVDA ${right}${strike}`, right, strike, expiry_date: '2026-06-19', bid, ask: bid + 0.1, open_interest: 10, implied_vol: 0.3,
    })
    vi.mocked(api.get)
      .mockResolvedValueOnce({ symbol: 'NVDA' } as any)
      .mockResolvedValueOnce({
        symbol: 'NVDA',
        expiration: '2026-06-19',
        available_expirations: ['2026-06-19'],
        snapshot: null,
        rows: [row(1, 'call', 110, 1), row(2, 'call', 100, 5), row(3, 'call', 120, 3)],
      } as any)
    const wrapper = mount(OptionsChainPanel, { props: { symbol: 'NVDA' } })
    await vi.dynamicImportSettled()
    await wrapper.vm.$nextTick()

    const strikes = () => wrapper.findAll('tbody td.strike-col').map(td => td.text())
    expect(strikes()).toEqual(['100.00', '110.00', '120.00'])
    const callBid = wrapper.findAll('th').find(th => th.text().startsWith('Call Bid'))!
    expect(callBid.attributes('aria-sort')).toBe('none')
    await callBid.find('button').trigger('click')
    expect(strikes()).toEqual(['110.00', '120.00', '100.00'])
    expect(callBid.attributes('aria-sort')).toBe('ascending')
    await callBid.find('button').trigger('click')
    expect(strikes()).toEqual(['100.00', '120.00', '110.00'])
    await callBid.find('button').trigger('click')
    expect(strikes()).toEqual(['100.00', '110.00', '120.00'])

    await wrapper.get('.table-filter input').setValue('strike:12')
    expect(strikes()).toEqual(['120.00'])
    await wrapper.get('.table-filter input').setValue('')

    await wrapper.findAll('.view-btn')[1].trigger('click')
    const contracts = () => wrapper.findAll('td.contract-col .contract-main').map(td => td.text())
    expect(contracts()).toEqual(['C 110.00', 'C 100.00', 'C 120.00'])
    await wrapper.findAll('th').find(th => th.text().startsWith('Contract'))!.find('button').trigger('click')
    expect(contracts()).toEqual(['C 100.00', 'C 110.00', 'C 120.00'])
    await wrapper.get('.table-filter input').setValue('strike:110')
    expect(contracts()).toEqual(['C 110.00'])
  })
})
