<template>
  <div class="oi-dist" ref="containerRef" v-bind="zoom.attrs.value">
    <button v-if="zoom.isZoomed.value" type="button" class="zoom-reset" @click="zoom.reset()">Reset zoom</button>
    <div class="chart-title">Open Interest Distribution</div>
    <canvas ref="canvasRef" />
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { buildExpirationPalette } from '@/lib/expirationPalette'
import type { ExposureLadderRow } from '@/types'
import { useStrikeZoom } from './useStrikeZoom'

const props = defineProps<{
  ladder: ExposureLadderRow[]
  spot: number | null
  enabledExpirations: Set<string>
  allExpirations: string[]
}>()

const containerRef = ref<HTMLElement | null>(null)
const canvasRef = ref<HTMLCanvasElement | null>(null)
let ro: ResizeObserver | null = null

const zoom = useStrikeZoom({
  strikes: () => props.ladder.map(r => r.strike),
  axis: 'y',
  reversed: () => props.ladder.length > 1 && props.ladder[0].strike > props.ladder[props.ladder.length - 1].strike,
  plot: () => ({ start: 20, size: Math.max(1, visibleRows().length * rowH()) }),
  canvasRef,
  label: 'Open interest distribution',
})

const ROW_H = 18
const PLOT_H = () => props.ladder.length * ROW_H
function visibleRows(): ExposureLadderRow[] {
  const [lo, hi] = zoom.visible.value
  return zoom.isZoomed.value ? props.ladder.filter(r => r.strike >= lo && r.strike <= hi) : props.ladder
}
/** Row height: stretches when zoomed so the chart keeps its full height. */
function rowH(): number {
  const n = visibleRows().length
  return n ? PLOT_H() / n : ROW_H
}

const palette = computed(() => buildExpirationPalette(props.allExpirations))

function draw() {
  const canvas = canvasRef.value
  const container = containerRef.value
  if (!canvas || !container) return

  const dpr = devicePixelRatio || 1
  const W = container.clientWidth
  const H = Math.max(200, props.ladder.length * 18 + 40)
  canvas.width = W * dpr
  canvas.height = H * dpr
  canvas.style.width = W + 'px'
  canvas.style.height = H + 'px'

  const ctx = canvas.getContext('2d')!
  ctx.scale(dpr, dpr)
  ctx.clearRect(0, 0, W, H)

  const PAD_L = 64
  const PAD_R = 12
  const PAD_T = 20
  const PAD_B = 10
  const rowH_ = rowH()
  const barH = Math.min(6, rowH_ - 4)

  const rows = visibleRows()
  if (!rows.length) return

  const enabled = props.enabledExpirations
  const pal = palette.value

  let maxOi = 0
  for (const row of rows) {
    let co = 0, po = 0
    for (const [exp, bd] of Object.entries(row.by_expiry)) {
      if (!enabled.size || enabled.has(exp)) { co += bd.call_oi; po += bd.put_oi }
    }
    maxOi = Math.max(maxOi, co, po)
  }
  if (maxOi === 0) maxOi = 1

  const chartW = W - PAD_L - PAD_R
  const midX = PAD_L + chartW / 2

  // Zero line
  ctx.strokeStyle = '#333'
  ctx.lineWidth = 1
  ctx.beginPath()
  ctx.moveTo(midX, PAD_T)
  ctx.lineTo(midX, H - PAD_B)
  ctx.stroke()

  // Spot indicator
  if (props.spot != null && (!zoom.isZoomed.value || (props.spot >= zoom.visible.value[0] && props.spot <= zoom.visible.value[1]))) {
    const idx = rows.reduce((b, r, i) => Math.abs(r.strike - props.spot!) < Math.abs(rows[b].strike - props.spot!) ? i : b, 0)
    const sy = PAD_T + idx * rowH_ + rowH_ / 2
    ctx.strokeStyle = '#64b5f6'
    ctx.lineWidth = 1
    ctx.setLineDash([4, 3])
    ctx.beginPath()
    ctx.moveTo(PAD_L, sy)
    ctx.lineTo(W - PAD_R, sy)
    ctx.stroke()
    ctx.setLineDash([])
  }

  for (let i = 0; i < rows.length; i++) {
    const row = rows[i]
    const y = PAD_T + i * rowH_

    ctx.fillStyle = '#888'
    ctx.font = '10px monospace'
    ctx.textAlign = 'right'
    ctx.fillText(row.strike.toFixed(0), PAD_L - 4, y + rowH_ / 2 + 4)

    const exps = Object.keys(row.by_expiry).filter(e => !enabled.size || enabled.has(e))
    exps.sort()

    let callOffset = 0
    let putOffset = 0

    for (const exp of exps) {
      const bd = row.by_expiry[exp]
      const color = pal.get(exp) ?? '#666'

      // Calls extend right (above mid)
      const cw = (bd.call_oi / maxOi) * (chartW / 2)
      if (cw > 0) {
        ctx.fillStyle = color
        ctx.fillRect(midX + callOffset, y + (rowH_ / 2) - barH - 1, cw, barH)
        callOffset += cw
      }

      // Puts extend left (below mid)
      const pw = (bd.put_oi / maxOi) * (chartW / 2)
      if (pw > 0) {
        ctx.fillStyle = color
        ctx.fillRect(midX - putOffset - pw, y + (rowH_ / 2) + 1, pw, barH)
        putOffset += pw
      }
    }
  }

  // Labels
  ctx.fillStyle = '#555'
  ctx.font = '9px monospace'
  ctx.textAlign = 'left'
  ctx.fillText('PUT OI ◀', PAD_L + 2, PAD_T - 4)
  ctx.textAlign = 'right'
  ctx.fillText('▶ CALL OI', W - PAD_R - 2, PAD_T - 4)
}

watch(() => [props.ladder, props.enabledExpirations, props.allExpirations, props.spot, zoom.visible.value], draw, {
  deep: true,
  flush: 'post',
})

onMounted(() => {
  ro = new ResizeObserver(draw)
  if (containerRef.value) ro.observe(containerRef.value)
  draw()
})

onUnmounted(() => ro?.disconnect())
</script>

<style scoped>
.oi-dist {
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
