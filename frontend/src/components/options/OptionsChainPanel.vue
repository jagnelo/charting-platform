<template>
  <div class="options-panel">
    <div class="options-toolbar">
      <div class="options-title-wrap">
        <strong class="options-title">{{ titleText }}</strong>
        <span v-if="snapshotMeta" class="options-meta" :title="snapshotTitle">
          {{ snapshotMeta.provider || 'provider' }} · {{ snapshotTime }}
        </span>
      </div>
      <div class="options-actions" v-if="symbol">
        <div class="view-toggle">
          <button class="view-btn" :class="{ active: viewMode === 'straddle' }" @click="viewMode = 'straddle'">Straddle</button>
          <button class="view-btn" :class="{ active: viewMode === 'list' }" @click="viewMode = 'list'">List</button>
        </div>
        <select
          v-if="response?.available_expirations?.length"
          :value="selectedExpiration"
          class="options-select"
          @change="onExpirationChange"
        >
          <option v-for="item in response.available_expirations" :key="item" :value="item">{{ item }}</option>
        </select>
        <button class="options-refresh" @click="load(true)">Refresh</button>
      </div>
    </div>

    <div v-if="!symbol" class="options-state">Choose an instrument</div>
    <div v-else-if="loading" class="options-state">Loading options...</div>
    <div v-else-if="error" class="options-state error">{{ error }}</div>
    <div v-else-if="!rows.length" class="options-state">No options available</div>
    <div v-else-if="viewMode === 'straddle'" class="options-table-wrap">
      <TableFilterInput :controls="straddleControls" placeholder="Filter strikes (e.g. 450 or strike:450)..." />
      <table class="options-table options-table--straddle" :class="{ compact }">
        <thead>
          <tr>
            <th :aria-sort="straddleControls.ariaSort('callBid')"><SortHeader :controls="straddleControls" column-key="callBid" label="Call Bid" /></th>
            <th :aria-sort="straddleControls.ariaSort('callAsk')"><SortHeader :controls="straddleControls" column-key="callAsk" label="Call Ask" /></th>
            <th :aria-sort="straddleControls.ariaSort('callOi')"><SortHeader :controls="straddleControls" column-key="callOi" label="Call OI" /></th>
            <th :aria-sort="straddleControls.ariaSort('callIv')"><SortHeader :controls="straddleControls" column-key="callIv" label="Call IV" /></th>
            <th class="strike-col" :aria-sort="straddleControls.ariaSort('strike')"><SortHeader :controls="straddleControls" column-key="strike" label="Strike" /></th>
            <th :aria-sort="straddleControls.ariaSort('putIv')"><SortHeader :controls="straddleControls" column-key="putIv" label="Put IV" /></th>
            <th :aria-sort="straddleControls.ariaSort('putOi')"><SortHeader :controls="straddleControls" column-key="putOi" label="Put OI" /></th>
            <th :aria-sort="straddleControls.ariaSort('putBid')"><SortHeader :controls="straddleControls" column-key="putBid" label="Put Bid" /></th>
            <th :aria-sort="straddleControls.ariaSort('putAsk')"><SortHeader :controls="straddleControls" column-key="putAsk" label="Put Ask" /></th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in straddleControls.visibleRows.value"
            :key="row.strike"
            class="options-row"
          >
            <td class="bullish clickable" @click="row.call && $emit('open-symbol', row.call.symbol)">{{ fmt(row.call?.bid) }}</td>
            <td class="bullish clickable" @click="row.call && $emit('open-symbol', row.call.symbol)">{{ fmt(row.call?.ask) }}</td>
            <td>{{ fmtInt(row.call?.open_interest) }}</td>
            <td>{{ fmtPct(row.call?.implied_vol) }}</td>
            <td class="strike-col">{{ fmt(row.strike, 2) }}</td>
            <td>{{ fmtPct(row.put?.implied_vol) }}</td>
            <td>{{ fmtInt(row.put?.open_interest) }}</td>
            <td class="bearish clickable" @click="row.put && $emit('open-symbol', row.put.symbol)">{{ fmt(row.put?.bid) }}</td>
            <td class="bearish clickable" @click="row.put && $emit('open-symbol', row.put.symbol)">{{ fmt(row.put?.ask) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="options-table-wrap">
      <TableFilterInput :controls="listControls" placeholder="Filter contracts (e.g. call or strike:450)..." />
      <table class="options-table" :class="{ compact }">
        <thead>
          <tr>
            <th :aria-sort="listControls.ariaSort('contract')"><SortHeader :controls="listControls" column-key="contract" label="Contract" /></th>
            <th :aria-sort="listControls.ariaSort('bid')"><SortHeader :controls="listControls" column-key="bid" label="Bid" /></th>
            <th :aria-sort="listControls.ariaSort('ask')"><SortHeader :controls="listControls" column-key="ask" label="Ask" /></th>
            <th :aria-sort="listControls.ariaSort('mark')"><SortHeader :controls="listControls" column-key="mark" label="Mark" /></th>
            <th :aria-sort="listControls.ariaSort('last')"><SortHeader :controls="listControls" column-key="last" label="Last" /></th>
            <th :aria-sort="listControls.ariaSort('volume')"><SortHeader :controls="listControls" column-key="volume" label="Vol" /></th>
            <th :aria-sort="listControls.ariaSort('oi')"><SortHeader :controls="listControls" column-key="oi" label="OI" /></th>
            <th :aria-sort="listControls.ariaSort('iv')"><SortHeader :controls="listControls" column-key="iv" label="IV" /></th>
            <th :aria-sort="listControls.ariaSort('delta')"><SortHeader :controls="listControls" column-key="delta" label="Delta" /></th>
            <th :aria-sort="listControls.ariaSort('gamma')"><SortHeader :controls="listControls" column-key="gamma" label="Gamma" /></th>
            <th :aria-sort="listControls.ariaSort('theta')"><SortHeader :controls="listControls" column-key="theta" label="Theta" /></th>
            <th :aria-sort="listControls.ariaSort('vega')"><SortHeader :controls="listControls" column-key="vega" label="Vega" /></th>
            <th :aria-sort="listControls.ariaSort('rho')"><SortHeader :controls="listControls" column-key="rho" label="Rho" /></th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in listControls.visibleRows.value"
            :key="row.instrument_id"
            class="options-row"
            @click="$emit('open-symbol', row.symbol)"
          >
            <td class="contract-col">
              <div class="contract-main">{{ row.right.toUpperCase().slice(0, 1) }} {{ fmt(row.strike, 2) }}</div>
              <div class="contract-sub">{{ row.expiry_date }}</div>
            </td>
            <td>{{ fmt(row.bid) }}</td>
            <td>{{ fmt(row.ask) }}</td>
            <td>{{ fmt(row.mark) }}</td>
            <td>{{ fmt(row.last) }}</td>
            <td>{{ fmtInt(row.volume) }}</td>
            <td>{{ fmtInt(row.open_interest) }}</td>
            <td>{{ fmtPct(row.implied_vol) }}</td>
            <td>{{ fmtSigned(row.delta) }}</td>
            <td>{{ fmtSigned(row.gamma) }}</td>
            <td>{{ fmtSigned(row.theta) }}</td>
            <td>{{ fmtSigned(row.vega) }}</td>
            <td>{{ fmtSigned(row.rho) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { api } from '@/lib/api'
import SortHeader from '@/components/dashboard/SortHeader.vue'
import TableFilterInput from '@/components/dashboard/TableFilterInput.vue'
import { useTableControls, type TableColumn } from '@/composables/useTableControls'
import { ensureKnownInstrumentSymbol, formatInstrumentLookupError } from '@/lib/instruments'
import type { OptionChainResponse, OptionChainRow } from '@/types'

const props = withDefaults(defineProps<{
  symbol?: string | null
  title?: string
  compact?: boolean
}>(), {
  title: 'Options Chain',
  compact: false,
})

defineEmits<{
  'open-symbol': [symbol: string]
}>()

const loading = ref(false)
const error = ref<string | null>(null)
const response = ref<OptionChainResponse | null>(null)
const selectedExpiration = ref('')
const viewMode = ref<'straddle' | 'list'>('straddle')
let refreshSeq = 0
let lifecycleGeneration = 0

function isCurrentLifecycle(generation: number) {
  return generation === lifecycleGeneration
}

const rows = computed<OptionChainRow[]>(() => response.value?.rows ?? [])
const straddleRows = computed(() => {
  const grouped = new Map<number, { strike: number; call?: OptionChainRow; put?: OptionChainRow }>()
  for (const row of rows.value) {
    const strike = Number(row.strike)
    const current = grouped.get(strike) ?? { strike }
    if (row.right.toLowerCase() === 'call') current.call = row
    if (row.right.toLowerCase() === 'put') current.put = row
    grouped.set(strike, current)
  }
  return [...grouped.values()].sort((a, b) => a.strike - b.strike)
})
type StraddleRow = (typeof straddleRows.value)[number]
const num = (value: unknown): number | null => {
  const n = Number(value)
  return value == null || !Number.isFinite(n) ? null : n
}
// Unsorted keeps strikes ascending (straddleRows) / the API order (list).
const straddleColumns: TableColumn<StraddleRow>[] = [
  { key: 'callBid', label: 'Call Bid', value: r => num(r.call?.bid), filterable: false },
  { key: 'callAsk', label: 'Call Ask', value: r => num(r.call?.ask), filterable: false },
  { key: 'callOi', label: 'Call OI', value: r => num(r.call?.open_interest), filterable: false },
  { key: 'callIv', label: 'Call IV', value: r => num(r.call?.implied_vol), filterable: false },
  { key: 'strike', label: 'Strike', value: r => r.strike },
  { key: 'putIv', label: 'Put IV', value: r => num(r.put?.implied_vol), filterable: false },
  { key: 'putOi', label: 'Put OI', value: r => num(r.put?.open_interest), filterable: false },
  { key: 'putBid', label: 'Put Bid', value: r => num(r.put?.bid), filterable: false },
  { key: 'putAsk', label: 'Put Ask', value: r => num(r.put?.ask), filterable: false },
]
const listColumns: TableColumn<OptionChainRow>[] = [
  {
    key: 'contract',
    label: 'Contract',
    value: r => num(r.strike),
    text: r => `${r.right} ${r.strike} ${r.expiry_date} ${r.symbol}`,
  },
  // Header-less column so `strike:` filters work in list mode too.
  { key: 'strike', label: 'Strike', value: r => num(r.strike), text: r => String(r.strike), filterable: false, sortable: false },
  { key: 'bid', label: 'Bid', value: r => num(r.bid), filterable: false },
  { key: 'ask', label: 'Ask', value: r => num(r.ask), filterable: false },
  { key: 'mark', label: 'Mark', value: r => num(r.mark), filterable: false },
  { key: 'last', label: 'Last', value: r => num(r.last), filterable: false },
  { key: 'volume', label: 'Vol', value: r => num(r.volume), filterable: false },
  { key: 'oi', label: 'OI', value: r => num(r.open_interest), filterable: false },
  { key: 'iv', label: 'IV', value: r => num(r.implied_vol), filterable: false },
  { key: 'delta', label: 'Delta', value: r => num(r.delta), filterable: false },
  { key: 'gamma', label: 'Gamma', value: r => num(r.gamma), filterable: false },
  { key: 'theta', label: 'Theta', value: r => num(r.theta), filterable: false },
  { key: 'vega', label: 'Vega', value: r => num(r.vega), filterable: false },
  { key: 'rho', label: 'Rho', value: r => num(r.rho), filterable: false },
]
const straddleControls = useTableControls(straddleRows, straddleColumns)
const listControls = useTableControls(rows, listColumns)
const snapshotMeta = computed(() => response.value?.snapshot ?? null)
const snapshotTime = computed(() =>
  snapshotMeta.value?.observed_at ? new Date(snapshotMeta.value.observed_at).toLocaleString() : ''
)
const snapshotTitle = computed(() => {
  const snapshot = snapshotMeta.value
  if (!snapshot) return ''
  return [
    `Source: ${snapshot.provider || 'unknown'}`,
    `Observed: ${new Date(snapshot.observed_at).toLocaleString()}`,
    `Fetched: ${new Date(snapshot.fetched_at).toLocaleString()}`,
    `Contracts: ${snapshot.contract_count}`,
  ].join('\n')
})
const titleText = computed(() => props.title || 'Options Chain')

async function load(force = false) {
  const symbol = props.symbol?.trim().toUpperCase()
  const generation = lifecycleGeneration
  const seq = ++refreshSeq
  if (!symbol) {
    response.value = null
    error.value = null
    loading.value = false
    return
  }
  loading.value = true
  error.value = null
  try {
    const targetSymbol = await ensureKnownInstrumentSymbol(symbol)
    if (!isCurrentLifecycle(generation) || seq !== refreshSeq) return
    const loaded = await api.get<OptionChainResponse>(
      `/instruments/${encodeURIComponent(targetSymbol)}/options/chain`,
      {
        expiration: selectedExpiration.value || undefined,
        refresh: force || undefined,
      },
    )
    if (!isCurrentLifecycle(generation) || seq !== refreshSeq) return
    response.value = loaded
    selectedExpiration.value = loaded.expiration ?? loaded.available_expirations?.[0] ?? ''
  } catch (e: any) {
    if (isCurrentLifecycle(generation) && seq === refreshSeq) error.value = formatInstrumentLookupError(symbol, e, 'Options chain')
  } finally {
    if (isCurrentLifecycle(generation) && seq === refreshSeq) loading.value = false
  }
}

function onExpirationChange(event: Event) {
  selectedExpiration.value = (event.target as HTMLSelectElement).value
  load(false)
}

function fmt(value?: number | null, digits = 2) {
  if (value == null || !Number.isFinite(value)) return '—'
  return Number(value).toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
}

function fmtInt(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return '—'
  return Math.round(value).toLocaleString()
}

function fmtPct(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return '—'
  return `${(value * 100).toFixed(2)}%`
}

function fmtSigned(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return '—'
  return `${value >= 0 ? '+' : ''}${value.toFixed(4)}`
}

watch(() => props.symbol, () => {
  selectedExpiration.value = ''
  load(false)
})
onMounted(() => load(false))
onUnmounted(() => {
  lifecycleGeneration += 1
  refreshSeq += 1
})
</script>

<style scoped>
.options-panel {
  height: 100%;
  display: flex;
  flex-direction: column;
  min-height: 0;
  color: #c7c7c7;
}

.options-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 10px;
  border-bottom: 1px solid #191919;
  background: #101010;
}

.options-title-wrap {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.options-title {
  font-size: 11px;
  color: #f2f2f2;
}

.options-meta {
  font-size: 10px;
  color: #6d6d6d;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.options-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  justify-content: flex-end;
}

.view-toggle {
  display: inline-flex;
  border: 1px solid #2b2b2b;
  border-radius: 4px;
  overflow: hidden;
}

.view-btn {
  background: #121212;
  border: none;
  color: #8d8d8d;
  font: inherit;
  font-size: 11px;
  padding: 5px 8px;
  cursor: pointer;
}

.view-btn.active {
  background: #1f1f1f;
  color: #d7d7d7;
}

.options-select,
.options-refresh {
  background: #151515;
  border: 1px solid #2b2b2b;
  color: #c7c7c7;
  border-radius: 4px;
  font: inherit;
  font-size: 11px;
  padding: 5px 8px;
}

.options-refresh {
  cursor: pointer;
}

.options-table--straddle .strike-col {
  color: #f2f2f2;
  font-weight: 700;
}

.clickable {
  cursor: pointer;
}

.bullish {
  color: #67d2a6;
}

.bearish {
  color: #ff8787;
}

.options-table-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
}

.options-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 11px;
}

.options-table.compact {
  font-size: 10px;
}

.options-table th,
.options-table td {
  padding: 7px 8px;
  border-bottom: 1px solid #161616;
  text-align: right;
  white-space: nowrap;
}

.options-table th:first-child,
.options-table td:first-child {
  text-align: left;
}

.options-table thead th {
  position: sticky;
  top: 0;
  z-index: 1;
  background: #111;
  color: #6d6d6d;
  font-weight: 600;
}

.options-row {
  cursor: pointer;
}

.options-row:hover {
  background: #121a23;
}

.contract-col {
  min-width: 98px;
}

.contract-main {
  color: #f0f0f0;
  font-weight: 600;
}

.contract-sub {
  color: #666;
  font-size: 10px;
}

.options-state {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #565656;
  font-size: 12px;
  padding: 12px;
  text-align: center;
}

.options-state.error {
  color: #ef5350;
}
</style>
