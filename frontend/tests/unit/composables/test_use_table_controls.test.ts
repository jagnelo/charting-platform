import { describe, expect, it, vi } from 'vitest'
import { nextTick, ref } from 'vue'

import { compareCells, rowMatches, useTableControls, type TableColumn } from '@/composables/useTableControls'

interface Row {
  symbol: string
  name: string
  price: number | null
}

const columns: TableColumn<Row>[] = [
  { key: 'symbol', label: 'Symbol', value: (row) => row.symbol },
  { key: 'name', label: 'Name', value: (row) => row.name },
  { key: 'price', label: 'Price', value: (row) => row.price },
]

const rows = ref<Row[]>([
  { symbol: 'SPY', name: 'S&P 500 ETF', price: 600 },
  { symbol: 'AAPL', name: 'Apple', price: null },
  { symbol: 'QQQ', name: 'Nasdaq 100 ETF', price: 520 },
  { symbol: 'DIA', name: 'Dow ETF', price: 450 },
])

const symbols = (list: Row[]) => list.map((row) => row.symbol)

describe('compareCells', () => {
  it('sorts numbers numerically and text naturally', () => {
    expect(compareCells(9, 10, 'asc')).toBeLessThan(0)
    expect(compareCells('item 9', 'item 10', 'asc')).toBeLessThan(0)
    expect(compareCells('b', 'A', 'asc')).toBeGreaterThan(0)
  })

  it('puts empty cells last in both directions', () => {
    expect(compareCells(null, 1, 'asc')).toBeGreaterThan(0)
    expect(compareCells(null, 1, 'desc')).toBeGreaterThan(0)
    expect(compareCells('', 'a', 'desc')).toBeGreaterThan(0)
  })
})

describe('rowMatches', () => {
  it('needs every term to match some column', () => {
    expect(rowMatches(rows.value[0], columns, 'spy etf')).toBe(true)
    expect(rowMatches(rows.value[0], columns, 'spy apple')).toBe(false)
  })

  it('matches one column with column:text by key or label', () => {
    expect(rowMatches(rows.value[2], columns, 'name:nasdaq')).toBe(true)
    expect(rowMatches(rows.value[2], columns, 'symbol:nasdaq')).toBe(false)
    expect(rowMatches(rows.value[2], columns, 'Price:520')).toBe(true)
  })
})

describe('useTableControls', () => {
  it('cycles ascending, descending and unsorted, keeping empty cells last', () => {
    const controls = useTableControls(rows, columns)
    expect(symbols(controls.visibleRows.value)).toEqual(['SPY', 'AAPL', 'QQQ', 'DIA'])
    controls.toggleSort('price')
    expect(symbols(controls.visibleRows.value)).toEqual(['DIA', 'QQQ', 'SPY', 'AAPL'])
    expect(controls.ariaSort('price')).toBe('ascending')
    controls.toggleSort('price')
    expect(symbols(controls.visibleRows.value)).toEqual(['SPY', 'QQQ', 'DIA', 'AAPL'])
    controls.toggleSort('price')
    expect(controls.sortKey.value).toBeNull()
    expect(symbols(controls.visibleRows.value)).toEqual(['SPY', 'AAPL', 'QQQ', 'DIA'])
  })

  it('filters and sorts together and counts all rows', () => {
    const controls = useTableControls(rows, columns, { initial: { sortKey: 'symbol', sortDir: 'desc' } })
    controls.query.value = 'etf'
    expect(symbols(controls.visibleRows.value)).toEqual(['SPY', 'QQQ', 'DIA'])
    expect(controls.totalCount.value).toBe(4)
  })

  it('persists sort changes at once and debounces typing', async () => {
    vi.useFakeTimers()
    const persist = vi.fn()
    const controls = useTableControls(rows, columns, { persist })
    controls.toggleSort('name')
    await nextTick()
    expect(persist).toHaveBeenLastCalledWith({ sortKey: 'name', sortDir: 'asc', query: '' })
    controls.query.value = 'e'
    await nextTick()
    controls.query.value = 'et'
    await nextTick()
    expect(persist).toHaveBeenCalledTimes(1)
    vi.advanceTimersByTime(400)
    expect(persist).toHaveBeenLastCalledWith({ sortKey: 'name', sortDir: 'asc', query: 'et' })
    vi.useRealTimers()
  })
})
