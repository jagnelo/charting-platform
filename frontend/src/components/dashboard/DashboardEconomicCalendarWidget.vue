<template>
  <div class="calendar-widget">
    <div v-if="!symbol" class="widget-state">Choose an instrument</div>
    <div v-else-if="loading" class="widget-state">Loading calendar...</div>
    <div v-else-if="error" class="widget-state error">{{ error }}</div>
    <div v-else-if="!events.length" class="widget-state">No calendar events found</div>
    <div v-else class="event-list">
      <TableFilterInput :controls="controls" placeholder="Filter events..." />
      <div class="event-row event-head">
        <SortHeader :controls="controls" column-key="date" label="Date" />
        <SortHeader :controls="controls" column-key="type" label="Type" />
        <SortHeader :controls="controls" column-key="title" label="Title" />
        <SortHeader :controls="controls" column-key="value" label="Value" />
      </div>
      <div v-for="event in controls.visibleRows.value" :key="`${event.date}-${event.event_type}`" class="event-row">
        <span class="event-date">{{ event.date }}</span>
        <span class="event-type">{{ labelFor(event.event_type) }}</span>
        <span class="event-title">{{ event.title }}</span>
        <span class="event-value">{{ valueFor(event) }}</span>
      </div>
      <div v-if="!controls.visibleRows.value.length" class="widget-state">No events match the filter</div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { api } from '@/lib/api'
import SortHeader from '@/components/dashboard/SortHeader.vue'
import TableFilterInput from '@/components/dashboard/TableFilterInput.vue'
import { useTableControls, type TableColumn } from '@/composables/useTableControls'

interface CalendarEvent {
  date: string
  event_type: string
  symbol: string
  title: string
  value?: number | null
  actual?: number | null
  currency?: string | null
  is_estimate: boolean
}

const props = defineProps<{ config: Record<string, any>; overrideSymbol?: string }>()
const emit = defineEmits<{ patchConfig: [patch: Record<string, any>] }>()

const symbol = computed(() =>
  (props.overrideSymbol?.trim() || String(props.config.symbol ?? 'SPY').trim()).toUpperCase()
)
const events = ref<CalendarEvent[]>([])
const loading = ref(false)
const error = ref('')
let loadSeq = 0
let mounted = false

function eventNumber(event: CalendarEvent): number | null {
  const n = event.actual ?? event.value
  return n == null ? null : n
}

const tableColumns: TableColumn<CalendarEvent>[] = [
  { key: 'date', label: 'Date', value: event => (event.date ? new Date(event.date) : null), text: event => event.date },
  { key: 'type', label: 'Type', value: event => event.event_type, text: event => labelFor(event.event_type) },
  { key: 'title', label: 'Title', value: event => event.title },
  { key: 'value', label: 'Value', value: eventNumber, text: event => valueFor(event) },
]
const controls = useTableControls(events, tableColumns, {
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
  if (!symbol.value) {
    events.value = []
    error.value = ''
    loading.value = false
    return
  }
  loading.value = true
  error.value = ''
  try {
    const loaded = await api.get<CalendarEvent[]>(`/calendar/instruments/${encodeURIComponent(symbol.value)}/calendar`)
    if (mounted && seq === loadSeq) events.value = loaded
  } catch (e: any) {
    if (mounted && seq === loadSeq) {
      error.value = e?.message ?? 'Calendar unavailable'
      events.value = []
    }
  } finally {
    if (mounted && seq === loadSeq) loading.value = false
  }
}

function labelFor(type: string) {
  return type.replace(/_/g, ' ')
}

function valueFor(event: CalendarEvent) {
  if (event.actual != null && event.value != null) return `${event.actual.toFixed(2)} / est ${event.value.toFixed(2)}`
  if (event.actual != null) return event.actual.toFixed(2)
  if (event.value != null) return event.value.toFixed(2)
  return event.is_estimate ? 'estimate' : ''
}

watch(symbol, () => {
  if (mounted) void load()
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
.calendar-widget {
  height: 100%;
  min-height: 0;
  overflow: hidden;
}
.event-list {
  height: 100%;
  overflow: auto;
}
.event-row {
  display: grid;
  grid-template-columns: 82px 88px minmax(0, 1fr) auto;
  gap: 8px;
  align-items: center;
  min-height: 28px;
  padding: 5px 0;
  border-bottom: 1px solid #181818;
  font-size: 10px;
}
.event-head { min-height: 20px; position: sticky; top: 0; background: #0d0d0d; }
.event-head > :last-child { justify-self: end; }
.event-date { color: #aaa; }
.event-type {
  color: #64b5f6;
  text-transform: capitalize;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.event-title {
  color: #777;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.event-value { color: #bbb; text-align: right; }
.widget-state {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #555;
  font-size: 12px;
  text-align: center;
}
.widget-state.error { color: #ef5350; font-size: 10px; }
</style>
