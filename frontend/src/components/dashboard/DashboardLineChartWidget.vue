<template>
  <div class="line-chart-widget" ref="rootRef">
    <div v-if="loading && !loadedSeries.length" class="widget-state">{{ loadingMessage || `Preparing ${displayTarget}...` }}</div>
    <div v-else-if="error" class="widget-state error">{{ error }}</div>
    <div v-else-if="!loadedSeries.length" class="widget-state" role="status">
      <span v-if="!targets.length">Choose an instrument</span>
      <span v-else>{{ Object.values(targetStatuses).join(' ') || 'No selected history is available yet.' }}</span>
    </div>
    <template v-else>
      <TimeWindowBar :model-value="selectedWindow" @update:model-value="onSelectWindow" />
      <div ref="chartRef" class="uplot-host" />
      <div v-if="statusEntries.length" class="series-status" role="status">
        <div v-for="item in statusEntries" :key="item.symbol" :title="`${item.symbol}: ${item.message}`">{{ item.symbol }}: {{ item.message }}</div>
      </div>
      <div v-if="tooltip" class="chart-tooltip">
        <span>{{ tooltip.date }}</span>
        <b v-for="item in tooltip.items" :key="item.label" :style="{ color: item.color }">
          {{ item.label }} {{ item.value }}
        </b>
      </div>
    </template>
  </div>
</template>

<script lang="ts">
/**
 * Rebase ``column`` to 0% at the first visible finite, non-zero value.
 * ``range`` is the visible x range; ``null`` means the whole series.
 * Values outside the range are still rebased against the same basis.
 */
export function rebaseValues(
  xs: ArrayLike<number>,
  column: ReadonlyArray<number | null>,
  range: { min: number; max: number } | null,
): Array<number | null> {
  const usable = (v: number | null | undefined): v is number => v != null && Number.isFinite(v) && v !== 0
  let base: number | null = null
  for (let i = 0; i < column.length; i += 1) {
    if (range && (xs[i] < range.min || xs[i] > range.max)) continue
    if (usable(column[i])) { base = column[i] as number; break }
  }
  if (base === null) base = column.find(usable) ?? 1
  const basis = base
  return column.map(v => (v == null || !Number.isFinite(v) ? null : ((v - basis) / basis) * 100))
}
</script>

<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import uPlot from 'uplot'
import 'uplot/dist/uPlot.min.css'
import { api } from '@/lib/api'
import { ensureKnownInstrumentSymbol } from '@/lib/instruments'
import { dataPreparationCoordinator, instrumentHistoryPreparationRequest, preparationStatusMessage, PreparationProgressRefreshQueue, shouldRefreshAnalysisProgress } from '@/lib/dataPreparation'
import { HISTORY_TIMEFRAME_SECONDS } from '@/lib/onDemandAcquisition'
import { zoomPanPlugin } from '@/lib/uplot/plugins/zoom-pan'
import { MAX_WINDOW_BARS, barsForWindow, isTimeWindowId, rangeForWindow, windowStart, type TimeWindowId } from '@/lib/dashboard/timeWindows'
import TimeWindowBar from '@/components/dashboard/TimeWindowBar.vue'
import type { OHLCVBar, Timeframe } from '@/types'

const props = defineProps<{
  type: string
  config: Record<string, any>
  overrideSymbol?: string
}>()

const emit = defineEmits<{ patchConfig: [patch: Record<string, any>] }>()

interface LoadedSeries {
  key: string
  label: string
  color: string
  bars: OHLCVBar[]
  values: number[]
}

const DEFAULT_COLORS = ['#64b5f6', '#81c784', '#ffb74d', '#ba68c8', '#f06292', '#4dd0e1']

const rootRef = ref<HTMLDivElement | null>(null)
const chartRef = ref<HTMLDivElement | null>(null)
const loading = ref(false)
const error = ref<string | null>(null)
const targetStatuses = ref<Record<string, string>>({})
const loadingMessage = ref('')
const loadedSeries = ref<LoadedSeries[]>([])
const tooltip = ref<{ date: string; items: Array<{ label: string; value: string; color: string }> } | null>(null)
let plot: uPlot | null = null
let resizeObserver: ResizeObserver | null = null
let refreshSeq = 0
let refreshController: AbortController | null = null
const selectedWindow = ref<TimeWindowId | null>(isTimeWindowId(props.config.timeWindow) ? props.config.timeWindow : 'ALL')
// Extra bars requested by a deeper window; 0 means just barLimit.
let depthRequest = 0
let loadedLimit = 0
let plotXs: number[] = []
let rawAligned: Array<Array<number | null>> = []
let lastRebaseRange: { min: number; max: number } | null = null
let rebasing = false

const timeframe = computed<Timeframe>(() => props.config.timeframe ?? 'D1')
const barLimit = computed(() => {
  const value = Number(props.config.barLimit ?? 300)
  if (!Number.isFinite(value)) return 300
  return Math.max(50, Math.min(5000, Math.round(value)))
})
const normalize = computed(() =>
  props.type === 'comparison_chart' ? props.config.normalize !== false : props.config.normalize === true
)
const targets = computed(() => {
  if (props.type === 'comparison_chart') {
    const configured = Array.isArray(props.config.targets) ? props.config.targets : []
    if (configured.length) {
      return configured
        .map((target: any, index: number) => ({
          symbol: String(target.symbol ?? '').trim(),
          label: String(target.label ?? target.symbol ?? '').trim(),
          color: String(target.color ?? DEFAULT_COLORS[index % DEFAULT_COLORS.length]),
        }))
        .filter((target: any) => target.symbol)
        .slice(0, 6)
    }
    return String(props.config.symbols ?? 'SPY,QQQ,DIA')
      .split(',')
      .map((symbol, index) => ({
        symbol: symbol.trim(),
        label: symbol.trim(),
        color: DEFAULT_COLORS[index % DEFAULT_COLORS.length],
      }))
      .filter(target => target.symbol)
      .slice(0, 6)
  }
  const symbol = (props.overrideSymbol?.trim() || String(props.config.symbol ?? props.config.expression ?? '').trim())
  return symbol ? [{ symbol, label: symbol, color: props.config.color ?? DEFAULT_COLORS[0] }] : []
})
const displayTarget = computed(() => targets.value.map(t => t.label || t.symbol).join(', '))

// One line per distinct message ("SPY, QQQ: ..."), so several series waiting on
// the same reason do not crowd the chart out of a small widget.
const statusEntries = computed(() => {
  const bySymbols = new Map<string, string[]>()
  for (const [symbol, message] of Object.entries(targetStatuses.value)) {
    if (!message) continue
    bySymbols.set(message, [...(bySymbols.get(message) ?? []), symbol])
  }
  return [...bySymbols].map(([message, symbols]) => ({ symbol: symbols.join(', '), message }))
})

function timeframeSeconds() {
  return HISTORY_TIMEFRAME_SECONDS[timeframe.value] ?? 86400
}

function windowDepth(id: TimeWindowId | null) {
  return id && id !== 'ALL' ? barsForWindow(id, timeframeSeconds()) : 0
}

function limitFor(depth: number) {
  return Math.min(MAX_WINDOW_BARS, Math.max(barLimit.value, depth))
}

function loadedReaches(id: TimeWindowId) {
  if (!plotXs.length) return false
  const start = windowStart(id, new Date(plotXs[plotXs.length - 1] * 1000))
  return start === null || plotXs[0] <= start.getTime() / 1000
}

function onSelectWindow(id: TimeWindowId) {
  selectedWindow.value = id
  emit('patchConfig', { timeWindow: id })
  const target = id === 'ALL' ? MAX_WINDOW_BARS : limitFor(windowDepth(id))
  const longest = Math.max(0, ...loadedSeries.value.map(s => s.values.length))
  const exhausted = longest > 0 && longest < loadedLimit
  const deeper = target > loadedLimit && !exhausted && (id === 'ALL' || !loadedReaches(id))
  if (deeper) {
    depthRequest = target
    void refresh()
    return
  }
  applyWindow(id)
}

function applyWindow(id: TimeWindowId) {
  if (!plot || plotXs.length < 2) return
  const range = rangeForWindow(id, plotXs)
  if (range) plot.setScale('x', range)
}

function displayColumns(range: { min: number; max: number } | null) {
  return normalize.value ? rawAligned.map(col => rebaseValues(plotXs, col, range)) : rawAligned
}

function rebaseVisible(u: uPlot) {
  if (!normalize.value || rebasing) return
  const { min, max } = u.scales.x
  if (min == null || max == null) return
  if (lastRebaseRange && lastRebaseRange.min === min && lastRebaseRange.max === max) return
  lastRebaseRange = { min, max }
  rebasing = true
  try {
    u.setData([plotXs, ...displayColumns(lastRebaseRange)] as uPlot.AlignedData, false)
  } finally {
    rebasing = false
  }
}

function onUserRange(range: { min: number; max: number } | null) {
  if (range === null) {
    selectedWindow.value = 'ALL'
    emit('patchConfig', { timeWindow: 'ALL' })
  } else {
    selectedWindow.value = null
  }
}

async function loadBars(target: string, selectedTimeframe: Timeframe, selectedLimit: number) {
  const raw = await api.get<any[]>(`/ohlcv/${encodeURIComponent(target)}/${selectedTimeframe}`, {
    limit: selectedLimit,
  })
  return {
    symbol: target,
    bars: raw.slice(-selectedLimit).map(b => ({
      ...b,
      open: Number(b.open),
      high: Number(b.high),
      low: Number(b.low),
      close: Number(b.close),
      volume: b.volume != null ? Number(b.volume) : undefined,
      vwap: b.vwap != null ? Number(b.vwap) : undefined,
    })) as OHLCVBar[],
  }
}

async function refresh() {
  const seq = ++refreshSeq
  refreshController?.abort()
  const controller = new AbortController()
  refreshController = controller
  const selectedTargets = targets.value.map(target => ({ ...target }))
  const selectedTimeframe = timeframe.value
  const selectedLimit = limitFor(depthRequest)
  loadedLimit = selectedLimit
  destroyPlot()
  tooltip.value = null
  targetStatuses.value = {}
  loadingMessage.value = ''
  if (!selectedTargets.length) {
    loadedSeries.value = []
    error.value = null
    loading.value = false
    if (refreshController === controller) refreshController = null
    return
  }
  loading.value = true
  error.value = null
  loadedSeries.value = []
  try {
    await Promise.all(selectedTargets.map(async (target, index) => {
      try {
        const symbol = await ensureKnownInstrumentSymbol(target.symbol)
        if (seq !== refreshSeq || controller.signal.aborted) return
        const queue = new PreparationProgressRefreshQueue()
        const isCurrent = () => seq === refreshSeq && !controller.signal.aborted
        const publishBars = async (bars: OHLCVBar[]) => {
          if (!isCurrent()) return
          if (!bars.length) {
            if (!targetStatuses.value[target.symbol]) {
              targetStatuses.value = { ...targetStatuses.value, [target.symbol]: 'No cached history is available for this chart yet.' }
            }
            return
          }
          const rawValues = bars.map(b => b.close)
          const item = {
            key: `${symbol}-${index}`,
            label: target.label || symbol,
            color: target.color,
            bars,
            values: rawValues,
          }
          loadedSeries.value = [...loadedSeries.value.filter(series => series.key !== item.key), item]
          destroyPlot()
          await nextTick()
          if (isCurrent()) buildPlot()
        }
        // Read the local series immediately. A held or still-running durable
        // preparation request must not hide bars already available to this view.
        const initialRead = loadBars(symbol, selectedTimeframe, selectedLimit)
          .then(result => publishBars(result.bars))
          .catch(cause => {
            if (isCurrent()) targetStatuses.value = {
              ...targetStatuses.value,
              [target.symbol]: cause?.message ?? 'Cached history could not be read.',
            }
          })
        const refreshForProgress = (response: import('@/lib/dataPreparation').DataEnsureResponse) =>
          queue.request(response, async () => {
            await initialRead
            if (!isCurrent() || !queue.isLatest(response)) return
            const refreshed = await loadBars(symbol, selectedTimeframe, selectedLimit)
            if (!isCurrent() || !queue.isLatest(response)) return
            await publishBars(refreshed.bars)
          })
        const preparation = dataPreparationCoordinator.ensure(
          instrumentHistoryPreparationRequest({ kind: 'instrument', symbol }, selectedTimeframe),
          {
            signal: controller.signal,
            onProgress: progress => {
              if (!isCurrent()) return
              const message = preparationStatusMessage(progress.response)
              targetStatuses.value = { ...targetStatuses.value, [target.symbol]: message }
              loadingMessage.value = message
              if (shouldRefreshAnalysisProgress(progress.response)) {
                void refreshForProgress(progress.response).catch(() => {
                  if (isCurrent() && !loadedSeries.value.some(series => series.key === `${symbol}-${index}`)) {
                    targetStatuses.value = { ...targetStatuses.value, [target.symbol]: 'Available local history could not be refreshed.' }
                  }
                })
              }
            },
          },
        )
        const prepared = await preparation
        if (!isCurrent()) return
        if (prepared.status !== 'ready') {
          targetStatuses.value = { ...targetStatuses.value, [target.symbol]: preparationStatusMessage(prepared) }
          return
        }
        targetStatuses.value = { ...targetStatuses.value, [target.symbol]: '' }
        await refreshForProgress(prepared)
      } catch (e: any) {
        if (seq === refreshSeq && !controller.signal.aborted) {
          targetStatuses.value = {
            ...targetStatuses.value,
            [target.symbol]: e?.message ?? 'Data preparation or history loading failed.',
          }
        }
      }
    }))
    if (seq !== refreshSeq) return
    loading.value = false
    loadingMessage.value = ''
    if (!loadedSeries.value.length && !statusEntries.value.length) error.value = 'No selected history could be loaded.'
  } finally {
    if (seq === refreshSeq) loading.value = false
    if (refreshController === controller) refreshController = null
  }
}

function buildPlot() {
  if (!chartRef.value || !rootRef.value || !loadedSeries.value.length) return
  const width = Math.max(220, chartRef.value.clientWidth || rootRef.value.clientWidth)
  const height = Math.max(120, chartRef.value.clientHeight || rootRef.value.clientHeight)
  const longest = Math.max(...loadedSeries.value.map(s => s.values.length))
  const base = loadedSeries.value.find(s => s.values.length === longest)!
  plotXs = Array.from({ length: longest }, (_, index) => {
    const seconds = Math.floor(Date.parse(base.bars[index]?.ts ?? '') / 1000)
    return Number.isFinite(seconds) ? seconds : index
  })
  rawAligned = loadedSeries.value.map(series => {
    const offset = longest - series.values.length
    return plotXs.map((_, index) => index < offset ? null : series.values[index - offset])
  })
  const windowId = selectedWindow.value
  const initialRange = windowId && windowId !== 'ALL' && plotXs.length >= 2 ? rangeForWindow(windowId, plotXs) : null
  lastRebaseRange = initialRange
  const data = [plotXs, ...displayColumns(initialRange)] as uPlot.AlignedData
  const opts: uPlot.Options = {
    width,
    height,
    legend: { show: false },
    plugins: [zoomPanPlugin({ onUserRange })],
    cursor: { drag: { x: false, y: false } },
    scales: { x: { time: true }, y: { auto: true } },
    axes: [
      {
        scale: 'x',
        size: 24,
        gap: 3,
        stroke: '#666',
        font: '10px monospace',
        grid: { stroke: '#171717', width: 1 },
        ticks: { stroke: '#242424' },
      },
      {
        scale: 'y',
        side: 1,
        size: 54,
        gap: 5,
        stroke: '#777',
        font: '10px monospace',
        grid: { stroke: '#171717', width: 1 },
        ticks: { stroke: '#242424' },
        values: (_u, ticks) => ticks.map(t => formatValue(Number(t))),
      },
    ],
    series: [
      {},
      ...loadedSeries.value.map(series => ({
        label: series.label,
        stroke: series.color,
        width: 1.6,
        points: { show: false },
      })),
    ],
    hooks: {
      setCursor: [(u) => {
        const idx = u.cursor.idx
        if (idx == null) {
          tooltip.value = null
          return
        }
        const seconds = Number((u.data[0] as ArrayLike<number>)[idx])
        tooltip.value = {
          date: formatTooltipDate(Number.isFinite(seconds) ? new Date(seconds * 1000).toISOString() : undefined),
          items: loadedSeries.value.map((series, index) => {
            const values = u.data[index + 1] as Array<number | null>
            return {
              label: series.label,
              color: series.color,
              value: formatValue(Number(values[idx])),
            }
          }),
        }
      }],
      setScale: [(u, key) => { if (key === 'x') rebaseVisible(u) }],
    },
  }
  plot = new uPlot(opts, data, chartRef.value)
  if (initialRange) plot.setScale('x', initialRange)
}

function destroyPlot() {
  plot?.destroy()
  plot = null
  if (chartRef.value) chartRef.value.innerHTML = ''
}

function resizePlot() {
  if (!rootRef.value) return
  if (!plot) {
    if (loadedSeries.value.length && chartRef.value) buildPlot()
    return
  }
  plot.setSize({
    width: Math.max(220, chartRef.value?.clientWidth || rootRef.value.clientWidth),
    height: Math.max(120, chartRef.value?.clientHeight || rootRef.value.clientHeight),
  })
}

function formatTooltipDate(ts?: string) {
  if (!ts) return ''
  return new Date(ts).toLocaleString(undefined, {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function formatValue(value: number) {
  if (!Number.isFinite(value)) return '-'
  if (normalize.value) return `${value >= 0 ? '+' : ''}${value.toFixed(2)}%`
  if (Math.abs(value) >= 1000) return value.toFixed(0)
  if (Math.abs(value) >= 10) return value.toFixed(2)
  return value.toFixed(4)
}

function configKey() {
  const { timeWindow: _timeWindow, ...rest } = props.config
  return JSON.stringify(rest)
}
watch(() => [props.type, props.overrideSymbol, configKey()], () => {
  depthRequest = windowDepth(selectedWindow.value)
  void refresh()
})
onMounted(() => {
  depthRequest = windowDepth(selectedWindow.value)
  resizeObserver = new ResizeObserver(resizePlot)
  if (rootRef.value) resizeObserver.observe(rootRef.value)
  refresh()
})
onUnmounted(() => {
  refreshSeq++
  refreshController?.abort()
  refreshController = null
  resizeObserver?.disconnect()
  destroyPlot()
})
</script>

<style scoped>
.series-status {
  flex: none;
  max-height: 34px;
  overflow-y: auto;
  padding: 1px 4px;
  font-size: 10px;
  line-height: 15px;
  color: #9aa0a6;
}
.series-status > div { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.line-chart-widget {
  display: flex;
  flex-direction: column;
  position: relative;
  height: 100%;
  min-height: 0;
  overflow: hidden;
}
.uplot-host {
  width: 100%;
  flex: 1 1 auto;
  min-height: 0;
}
.line-chart-widget :deep(.uplot) {
  background: #0d0d0d;
}
.line-chart-widget :deep(.u-over) {
  cursor: crosshair;
}
.chart-tooltip {
  position: absolute;
  top: 30px;
  left: 8px;
  right: 8px;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  pointer-events: none;
  color: #aaa;
  font-size: 10px;
  line-height: 1.35;
}
.chart-tooltip span { color: #777; }
.chart-tooltip b { font-weight: 700; }
.widget-state {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #555;
  font-size: 12px;
  text-align: center;
  padding: 12px;
}
.widget-state.error { color: #ef5350; font-size: 10px; }
</style>
