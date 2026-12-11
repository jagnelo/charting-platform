<template>
  <div class="iv-skew" ref="containerRef" v-bind="zoom.attrs.value">
    <button v-if="zoom.isZoomed.value" type="button" class="zoom-reset" @click="zoom.reset()">Reset zoom</button>
    <div class="chart-title">IV Skew</div>
    <canvas ref="canvasRef" />
  </div>
</template>

<script setup lang="ts">
import { onMounted, onUnmounted, ref, watch } from 'vue'
import type { ExposureLadderRow } from '@/types'
import { useStrikeZoom } from './useStrikeZoom'

const props = defineProps<{
  ladder: ExposureLadderRow[]
  spot: number | null
}>()

const containerRef = ref<HTMLElement | null>(null)
const canvasRef = ref<HTMLCanvasElement | null>(null)
let ro: ResizeObserver | null = null

const zoom = useStrikeZoom({
  strikes: () => props.ladder.filter(r => r.call_iv != null || r.put_iv != null).map(r => r.strike),
  axis: 'x',
  plot: () => ({ start: 40, size: Math.max(1, (containerRef.value?.clientWidth ?? 0) - 40 - 12) }),
  canvasRef,
  label: 'IV skew',
})

function draw() {
  const canvas = canvasRef.value
  const container = containerRef.value
  if (!canvas || !container) return

  const dpr = devicePixelRatio || 1
  const W = container.clientWidth
  const H = 160
  canvas.width = W * dpr
  canvas.height = H * dpr
  canvas.style.width = W + 'px'
  canvas.style.height = H + 'px'

  const ctx = canvas.getContext('2d')!
  ctx.scale(dpr, dpr)
  ctx.clearRect(0, 0, W, H)

  const allRows = props.ladder.filter(r => r.call_iv != null || r.put_iv != null)
  if (allRows.length < 2) {
    ctx.fillStyle = '#555'
    ctx.font = '12px monospace'
    ctx.textAlign = 'center'
    ctx.fillText('No IV data', W / 2, H / 2)
    return
  }

  const PAD_L = 40
  const PAD_R = 12
  const PAD_T = 16
  const PAD_B = 24

  const [minK, maxK] = zoom.visible.value
  const kRange = maxK - minK || 1
  // Keep one neighbour on each side so lines run to the plot edges; clipped below.
  const rows = allRows.filter(r => r.strike >= minK && r.strike <= maxK)
  const inView = (r: ExposureLadderRow) => r.strike >= minK && r.strike <= maxK
  const lineRows = (key: 'call_iv' | 'put_iv') => {
    const all = allRows.filter(r => r[key] != null)
    return all.filter((r, i) => inView(r) || (all[i - 1] && inView(all[i - 1])) || (all[i + 1] && inView(all[i + 1])))
  }

  const ivVals = (rows.length ? rows : allRows).flatMap(r => [r.call_iv, r.put_iv].filter(v => v != null) as number[])
  const minIV = Math.min(...ivVals) * 0.95
  const maxIV = Math.max(...ivVals) * 1.05
  const ivRange = maxIV - minIV || 0.01

  const chartW = W - PAD_L - PAD_R
  const chartH = H - PAD_T - PAD_B

  function kx(k: number) { return PAD_L + ((k - minK) / kRange) * chartW }
  function vy(v: number) { return PAD_T + (1 - (v - minIV) / ivRange) * chartH }

  // Grid lines
  ctx.strokeStyle = '#1e1e1e'
  ctx.lineWidth = 1
  for (let i = 0; i <= 4; i++) {
    const y = PAD_T + (chartH / 4) * i
    ctx.beginPath()
    ctx.moveTo(PAD_L, y)
    ctx.lineTo(W - PAD_R, y)
    ctx.stroke()
    const iv = maxIV - (ivRange / 4) * i
    ctx.fillStyle = '#555'
    ctx.font = '9px monospace'
    ctx.textAlign = 'right'
    ctx.fillText((iv * 100).toFixed(0) + '%', PAD_L - 3, y + 4)
  }

  // Spot line
  if (props.spot != null && props.spot >= minK && props.spot <= maxK) {
    ctx.strokeStyle = '#64b5f6'
    ctx.lineWidth = 1
    ctx.setLineDash([4, 3])
    const sx = kx(props.spot)
    ctx.beginPath()
    ctx.moveTo(sx, PAD_T)
    ctx.lineTo(sx, H - PAD_B)
    ctx.stroke()
    ctx.setLineDash([])
  }

  ctx.save()
  ctx.beginPath()
  ctx.rect(PAD_L, 0, chartW, H)
  ctx.clip()

  // Call IV line
  const callRows = lineRows('call_iv')
  if (callRows.length >= 2) {
    ctx.strokeStyle = '#26a69a'
    ctx.lineWidth = dpr
    ctx.beginPath()
    callRows.forEach((r, i) => {
      const x = kx(r.strike)
      const y = vy(r.call_iv!)
      i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)
    })
    ctx.stroke()
  }

  // Put IV line
  const putRows = lineRows('put_iv')
  if (putRows.length >= 2) {
    ctx.strokeStyle = '#ef5350'
    ctx.lineWidth = dpr
    ctx.beginPath()
    putRows.forEach((r, i) => {
      const x = kx(r.strike)
      const y = vy(r.put_iv!)
      i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)
    })
    ctx.stroke()
  }

  ctx.restore()

  // Strike axis labels (sampled)
  ctx.fillStyle = '#555'
  ctx.font = '9px monospace'
  ctx.textAlign = 'center'
  const step = Math.ceil(rows.length / 6)
  for (let i = 0; i < rows.length; i += step) {
    ctx.fillText(rows[i].strike.toFixed(0), kx(rows[i].strike), H - PAD_B + 12)
  }

  // Legend
  ctx.font = '9px monospace'
  ctx.fillStyle = '#26a69a'
  ctx.textAlign = 'left'
  ctx.fillText('Call IV', PAD_L, PAD_T - 4)
  ctx.fillStyle = '#ef5350'
  ctx.fillText('Put IV', PAD_L + 50, PAD_T - 4)
}

watch(() => [props.ladder, props.spot, zoom.visible.value], draw, { deep: true, flush: 'post' })

onMounted(() => {
  ro = new ResizeObserver(draw)
  if (containerRef.value) ro.observe(containerRef.value)
  draw()
})

onUnmounted(() => ro?.disconnect())
</script>

<style scoped>
.iv-skew {
  position: relative; width: 100%; overflow: hidden; }
.chart-title {
  font-size: 11px;
  color: #888;
  padding: 4px 8px 2px;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.zoom-reset {
  position: absolute;
  top: 2px;
  right: 6px;
  font-size: 10px;
  padding: 1px 6px;
  color: #aaa;
  background: #1e1e1e;
  border: 1px solid #333;
  border-radius: 3px;
  cursor: pointer;
}
.zoom-reset:hover { color: #fff; }
canvas { display: block; }
</style>
