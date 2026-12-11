<template>
  <div class="dash-screener">
    <div class="screener-toolbar">
      <select :value="selectedId || ''" @change="selectScreener">
        <option value="">Select screener...</option>
        <option v-for="screener in screeners" :key="screener.id" :value="screener.id">
          {{ screener.name }}
        </option>
      </select>
      <button :disabled="!selectedId || running" @click="runScreener">
        {{ running ? 'Running' : 'Run' }}
      </button>
      <router-link class="toolbar-link" to="/screener">Open</router-link>
    </div>
    <div v-if="latest" class="screener-meta">
      <span>{{ latest.matched_ids.length }} matches</span>
      <span>{{ new Date(latest.run_at).toLocaleString() }}</span>
    </div>
    <div v-if="loading" class="empty-small">Loading screener...</div>
    <div v-else-if="error" class="empty-small error">{{ error }}</div>
    <div v-else class="screener-list">
      <TableFilterInput v-if="matchedIds.length" :controls="controls" placeholder="Filter results..." />
      <div v-if="matchedIds.length" class="screener-row screener-head">
        <SortHeader :controls="controls" column-key="rank" label="#" />
        <SortHeader :controls="controls" column-key="symbol" label="Symbol" />
        <SortHeader :controls="controls" column-key="name" label="Name" />
        <SortHeader :controls="controls" column-key="close" label="Close" />
      </div>
      <div v-for="row in controls.visibleRows.value" :key="row.id" class="screener-row">
        <span>{{ row.rank }}</span>
        <b>{{ row.symbol }}</b>
        <small>{{ row.name }}</small>
        <em>{{ formatValue(row.close) }}</em>
      </div>
      <div v-if="!matchedIds.length" class="empty-small">No screener results yet.</div>
      <div v-else-if="!controls.visibleRows.value.length" class="empty-small">No results match the filter.</div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '@/lib/api'
import SortHeader from '@/components/dashboard/SortHeader.vue'
import TableFilterInput from '@/components/dashboard/TableFilterInput.vue'
import { useTableControls, type TableColumn } from '@/composables/useTableControls'

interface ScreenerOut {
  id: number
  name: string
  timeframe: string
}

interface ScreenerResultOut {
  id: number
  screener_id: number
  result_data: Record<string, any>
  matched_ids: number[]
  run_at: string
}

interface InstrumentInfo {
  id: number
  symbol: string
  name: string
}

const props = defineProps<{ config: Record<string, any> }>()
const emit = defineEmits<{ patchConfig: [patch: Record<string, any>] }>()

const screeners = ref<ScreenerOut[]>([])
const latest = ref<ScreenerResultOut | null>(null)
const instrumentMap = ref<Record<number, InstrumentInfo>>({})
const running = ref(false)
const loading = ref(false)
const error = ref('')
let loadSeq = 0
let mounted = false

const selectedId = computed(() => Number(props.config.screenerId) || screeners.value[0]?.id || null)
const matchedIds = computed(() => latest.value?.matched_ids.slice(0, 80) ?? [])

const tableRows = computed(() =>
  matchedIds.value.map((id, index) => {
    const close = Number(latest.value?.result_data[String(id)]?.close)
    return {
      id,
      rank: index + 1,
      symbol: String(instrumentMap.value[id]?.symbol ?? id),
      name: instrumentMap.value[id]?.name ?? 'Loading...',
      close: Number.isFinite(close) ? close : null,
    }
  }),
)
type ScreenerRow = (typeof tableRows.value)[number]
const tableColumns: TableColumn<ScreenerRow>[] = [
  { key: 'rank', label: 'Rank', value: row => row.rank, filterable: false },
  { key: 'symbol', label: 'Symbol', value: row => row.symbol },
  { key: 'name', label: 'Name', value: row => row.name },
  { key: 'close', label: 'Close', value: row => row.close, text: row => (row.close == null ? '' : formatValue(row.close)) },
]
const controls = useTableControls(tableRows, tableColumns, {
  initial: {
    sortKey: props.config.tableSort?.key ?? null,
    sortDir: props.config.tableSort?.dir,
    query: typeof props.config.tableFilter === 'string' ? props.config.tableFilter : '',
  },
  persist: state => emit('patchConfig', {
    tableSort: state.sortKey ? { key: state.sortKey, dir: state.sortDir } : null,
    tableFilter: state.query,
  }),
})

async function load() {
  const seq = ++loadSeq
  loading.value = true
  error.value = ''
  try {
    const loadedScreeners = await api.get<ScreenerOut[]>('/screeners')
    if (!mounted || seq !== loadSeq) return
    screeners.value = loadedScreeners
    if (selectedId.value) await loadResults(selectedId.value, seq)
  } catch (e: any) {
    if (mounted && seq === loadSeq) error.value = e?.message ?? 'Screener unavailable'
  } finally {
    if (mounted && seq === loadSeq) loading.value = false
  }
}

async function loadResults(id: number, seq = ++loadSeq) {
  loading.value = true
  error.value = ''
  try {
    const results = await api.get<ScreenerResultOut[]>(`/screeners/${id}/results`, { limit: 1 })
    if (!mounted || seq !== loadSeq) return
    latest.value = results[0] ?? null
    if (latest.value?.matched_ids.length) await loadInstrumentInfo(latest.value.matched_ids, seq)
  } catch (e: any) {
    if (mounted && seq === loadSeq) {
      error.value = e?.message ?? 'Screener unavailable'
      latest.value = null
    }
  } finally {
    if (mounted && seq === loadSeq) loading.value = false
  }
}

async function loadInstrumentInfo(ids: number[], seq = loadSeq) {
  const missing = ids.filter(id => !instrumentMap.value[id])
  if (!missing.length) return
  const resp = await api.get<{ items: InstrumentInfo[] }>('/instruments/browse', {
    ids: missing.join(','),
    page_size: Math.min(200, missing.length),
    page: 1,
  })
  if (!mounted || seq !== loadSeq) return
  for (const item of resp.items) instrumentMap.value[item.id] = item
}

function selectScreener(event: Event) {
  const id = Number((event.target as HTMLSelectElement).value) || null
  emit('patchConfig', { screenerId: id })
}

async function runScreener() {
  if (!selectedId.value) return
  running.value = true
  error.value = ''
  const seq = ++loadSeq
  try {
    const result = await api.post<ScreenerResultOut>(`/screeners/${selectedId.value}/run`, {})
    if (!mounted || seq !== loadSeq) return
    latest.value = result
    if (latest.value.matched_ids.length) await loadInstrumentInfo(latest.value.matched_ids, seq)
  } catch (e: any) {
    if (mounted && seq === loadSeq) error.value = e?.message ?? 'Screener run failed'
  } finally {
    if (mounted && seq === loadSeq) running.value = false
  }
}

function formatValue(value: unknown) {
  const n = Number(value)
  if (!Number.isFinite(n)) return '-'
  return n >= 1000 ? n.toFixed(0) : n.toFixed(2)
}

watch(selectedId, id => {
  if (id && mounted) void loadResults(id)
  else latest.value = null
})
onMounted(() => {
  mounted = true
  void load()
})
onBeforeUnmount(() => {
  mounted = false
  loadSeq += 1
})
</script>

<style scoped>
.dash-screener {
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.screener-toolbar {
  display: flex;
  gap: 5px;
  align-items: center;
  flex-shrink: 0;
}
.screener-toolbar select {
  min-width: 0;
  flex: 1;
  background: #050505;
  color: #ccc;
  border: 1px solid #282828;
  border-radius: 4px;
  padding: 5px 7px;
  font-family: inherit;
  font-size: 10px;
}
.screener-toolbar button,
.toolbar-link {
  background: #151515;
  color: #aaa;
  border: 1px solid #282828;
  border-radius: 4px;
  padding: 5px 6px;
  font-family: inherit;
  font-size: 9px;
  cursor: pointer;
  text-decoration: none;
}
.screener-toolbar button:disabled { opacity: 0.45; cursor: default; }
.screener-meta {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  color: #777;
  font-size: 10px;
  flex-shrink: 0;
}
.screener-list {
  min-height: 0;
  flex: 1;
  overflow: auto;
}
.screener-row {
  display: grid;
  grid-template-columns: 28px 72px 1fr auto;
  gap: 7px;
  align-items: center;
  min-height: 28px;
  border-bottom: 1px solid #181818;
  font-size: 10px;
}
.screener-head { min-height: 20px; position: sticky; top: 0; background: #0d0d0d; }
.screener-row span,
.screener-row small { color: #777; }
.screener-row b { color: #64b5f6; }
.screener-row small {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.screener-row em { color: #ccc; font-style: normal; }
.empty-small {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #555;
  font-size: 12px;
  text-align: center;
}
.empty-small.error { color: #ef5350; font-size: 10px; }
</style>
