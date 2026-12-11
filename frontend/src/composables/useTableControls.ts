import { computed, onUnmounted, ref, unref, watch, type MaybeRef } from 'vue'

export type SortDirection = 'asc' | 'desc'
export type CellValue = string | number | boolean | Date | null | undefined

export interface TableColumn<T> {
  key: string
  label: string
  /** The value to sort by; also the filter text unless ``text`` is given. */
  value: (row: T) => CellValue
  /** Text matched by the filter; defaults to the stringified ``value``. */
  text?: (row: T) => string
  /** Excluded from the text filter when false (default true). */
  filterable?: boolean
  /** Not sortable when false (default true). */
  sortable?: boolean
}

export interface TableControlsState {
  sortKey: string | null
  sortDir: SortDirection
  query: string
}

export interface TableControlsOptions {
  initial?: Partial<TableControlsState>
  /** Called (debounced for typing) whenever the sort or filter changes. */
  persist?: (state: TableControlsState) => void
  persistDelayMs?: number
}

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })

function comparable(value: CellValue): number | string | null {
  if (value === null || value === undefined) return null
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value.getTime()
  if (typeof value === 'boolean') return value ? 1 : 0
  if (typeof value === 'number') return Number.isFinite(value) ? value : null
  const text = String(value).trim()
  return text === '' ? null : text
}

/** Compare two cells; empty cells sort last in both directions. */
export function compareCells(a: CellValue, b: CellValue, dir: SortDirection): number {
  const left = comparable(a)
  const right = comparable(b)
  if (left === null && right === null) return 0
  if (left === null) return 1
  if (right === null) return -1
  let result: number
  if (typeof left === 'number' && typeof right === 'number') result = left - right
  else result = collator.compare(String(left), String(right))
  return dir === 'asc' ? result : -result
}

function cellText<T>(column: TableColumn<T>, row: T): string {
  if (column.text) return column.text(row)
  const value = column.value(row)
  if (value === null || value === undefined) return ''
  if (value instanceof Date) return value.toISOString()
  return String(value)
}

/**
 * Filter terms are whitespace separated and all must match. ``column:term``
 * matches one column by key or label; a bare term matches any filterable column.
 */
export function rowMatches<T>(row: T, columns: readonly TableColumn<T>[], query: string): boolean {
  const terms = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  if (!terms.length) return true
  const searchable = columns.filter((column) => column.filterable !== false)
  return terms.every((term) => {
    const separator = term.indexOf(':')
    if (separator > 0) {
      const name = term.slice(0, separator)
      const needle = term.slice(separator + 1)
      const column = columns.find(
        (candidate) =>
          candidate.key.toLowerCase() === name || candidate.label.toLowerCase() === name,
      )
      if (column) return !needle || cellText(column, row).toLowerCase().includes(needle)
    }
    return searchable.some((column) => cellText(column, row).toLowerCase().includes(term))
  })
}

export function useTableControls<T>(
  rows: MaybeRef<readonly T[]>,
  columns: MaybeRef<readonly TableColumn<T>[]>,
  options: TableControlsOptions = {},
) {
  const sortKey = ref<string | null>(options.initial?.sortKey ?? null)
  const sortDir = ref<SortDirection>(options.initial?.sortDir === 'desc' ? 'desc' : 'asc')
  const query = ref(options.initial?.query ?? '')

  const visibleRows = computed<T[]>(() => {
    const allColumns = unref(columns)
    const filtered = unref(rows).filter((row) => rowMatches(row, allColumns, query.value))
    const column = allColumns.find((candidate) => candidate.key === sortKey.value)
    if (!column || column.sortable === false) return filtered
    // Stable: equal cells keep their incoming order.
    return filtered
      .map((row, index) => ({ row, index }))
      .sort(
        (a, b) =>
          compareCells(column.value(a.row), column.value(b.row), sortDir.value) ||
          a.index - b.index,
      )
      .map((entry) => entry.row)
  })

  /** Cycle a column: ascending, then descending, then unsorted. */
  function toggleSort(key: string) {
    if (sortKey.value !== key) {
      sortKey.value = key
      sortDir.value = 'asc'
    } else if (sortDir.value === 'asc') {
      sortDir.value = 'desc'
    } else {
      sortKey.value = null
      sortDir.value = 'asc'
    }
  }

  function ariaSort(key: string): 'ascending' | 'descending' | 'none' {
    if (sortKey.value !== key) return 'none'
    return sortDir.value === 'asc' ? 'ascending' : 'descending'
  }

  function reset() {
    sortKey.value = null
    sortDir.value = 'asc'
    query.value = ''
  }

  let timer: ReturnType<typeof setTimeout> | null = null
  if (options.persist) {
    const persist = options.persist
    watch([sortKey, sortDir, query], ([key, dir, text], [, , previousText]) => {
      if (timer) clearTimeout(timer)
      const state = { sortKey: key, sortDir: dir, query: text }
      if (text === previousText) {
        persist(state)
        return
      }
      timer = setTimeout(() => persist(state), options.persistDelayMs ?? 400)
    })
    onUnmounted(() => {
      if (timer) clearTimeout(timer)
    })
  }

  return {
    sortKey,
    sortDir,
    query,
    visibleRows,
    totalCount: computed(() => unref(rows).length),
    toggleSort,
    ariaSort,
    reset,
  }
}

export type TableControls = ReturnType<typeof useTableControls>
