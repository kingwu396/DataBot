<script setup>
import { computed, ref, watch } from 'vue'
import {
  ChartSpline,
  FolderOpen,
  ChevronRight,
  ScanLine,
  ArrowUpRight,
  BellRing,
  CircleCheck,
  CircleAlert,
  Activity,
  Clock3,
} from '@lucide/vue'
import { groupOf, size } from './tasks'

const props = defineProps({ logs: Array, items: Array, pending: Number, directory: String })
const emit = defineEmits(['pick', 'history', 'alerts'])
const span = ref(48)
const cursor = ref(null)
const files = computed(() => props.logs.slice(0, span.value).reverse())
watch(files, () => {
  cursor.value = null
})
const totalSize = computed(() => props.logs.reduce((n, f) => n + f.size, 0))
const scale = computed(() => {
  const max = Math.max(...files.value.map((f) => f.size), 1)
  const unit = max >= 1048576 ? 1048576 : 1024
  const step = 10 ** Math.floor(Math.log10(max / unit / 4))
  return { unit, label: unit === 1024 ? 'KiB' : 'MiB', top: Math.ceil(max / unit / 4 / step) * step * 4 }
})
const points = computed(() =>
  files.value.map((file, i, list) => ({
    x: list.length === 1 ? 500 : (1000 * i) / (list.length - 1),
    y: 200 - (200 * file.size) / scale.value.unit / scale.value.top,
    file,
  })),
)
// Horizontal tangents keep the curve inside the measured range, including adjacent spikes.
const line = computed(() =>
  points.value
    .map(({ x, y }, i, list) => {
      if (!i) return 'M' + x + ',' + y
      const previous = list[i - 1]
      const dx = (x - previous.x) * 0.4
      return 'C' + (previous.x + dx) + ' ' + previous.y + ' ' + (x - dx) + ' ' + y + ' ' + x + ' ' + y
    })
    .join(' '),
)
const selected = computed(() => points.value[cursor.value ?? points.value.length - 1])
function move(e) {
  const { left, width } = e.currentTarget.getBoundingClientRect()
  cursor.value = Math.round(Math.max(0, Math.min(1, (e.clientX - left) / width)) * (points.value.length - 1))
}
function shift(n) {
  cursor.value = Math.max(0, Math.min(points.value.length - 1, (cursor.value ?? points.value.length - 1) + n))
}
function pickAt(event) {
  move(event)
  pick()
}
function pick() {
  if (selected.value) emit('pick', selected.value.file.name)
}
const ticks = computed(() => {
  const last = points.value.length - 1
  const count = Math.min(last, 6)
  return Array.from({ length: count + 1 }, (_, i) => {
    const { file, x } = points.value[Math.round((last * i) / (count || 1))]
    const label = file.name.match(/^\d{4}-(\d\d)-(\d\d)\.log$/)
    return { x, text: label ? label[1] + '/' + label[2] : file.name.replace(/\.log$/, '') }
  })
})
const groups = computed(() => {
  let offset = 0
  return [
    ['completed', '分析成功', 'var(--chart-success)', CircleCheck],
    ['active', '进行中', 'var(--chart-middle)', Activity],
    ['partial', '部分识别', 'var(--amber)', Clock3],
    ['failed', '分析失败', 'var(--red)', CircleAlert],
    ['cancelled', '已停止', 'var(--muted)', ScanLine],
  ]
    .map(([key, name, color, icon]) => {
      const value = props.items.filter((t) => groupOf(t) === key).length
      const fraction = (100 * value) / (props.items.length || 1)
      const start = offset
      offset += fraction
      return { key, name, color, icon, value, start, fraction }
    })
    .filter((s) => s.key !== 'cancelled' || s.value)
})
</script>

<template>
  <section class="telemetry">
    <div class="volume">
      <div class="chart-head">
        <h2 title="按文件名排序，显示末尾一组日志的文件大小。点击曲线选择日志。"><ChartSpline />日志大小</h2>
        <div class="ranges">
          <button v-for="n in [16, 48, 96]" :key="n" :aria-pressed="span === n" @click="span = n">
            {{ n }} 份
          </button>
        </div>
      </div>
      <div class="volume-meta">
        <strong>{{ logs.length.toLocaleString() }}</strong> 份日志
        <span>{{ size(totalSize) }}</span>
        <small :title="directory"><FolderOpen :size="14" />{{ directory }}</small>
      </div>
      <div v-if="points.length" class="plot-wrap">
        <div class="axis-title">{{ scale.label }}</div>
        <div v-for="i in 5" :key="i" class="guide-line" :style="{ top: (i - 1) * 25 + '%' }">
          <span>{{ Number(((scale.top * (5 - i)) / 4).toPrecision(3)) }}</span>
        </div>
        <div
          class="plot"
          role="slider"
          tabindex="0"
          aria-label="按文件名排序的日志大小，左右键选择，回车打开巡检"
          aria-valuemin="1"
          :aria-valuemax="points.length"
          :aria-valuenow="(cursor ?? points.length - 1) + 1"
          :aria-valuetext="selected.file.name + ' ' + size(selected.file.size)"
          @pointermove="move"
          @pointerleave="cursor = null"
          @click="pickAt"
          @keydown.left.prevent="shift(-1)"
          @keydown.right.prevent="shift(1)"
          @keydown.enter.prevent="pick"
          @keydown.home.prevent="cursor = 0"
          @keydown.end.prevent="cursor = points.length - 1"
          @blur="cursor = null"
        >
          <svg viewBox="0 0 1000 200" preserveAspectRatio="none" aria-hidden="true">
            <defs>
              <linearGradient id="trace">
                <stop stop-color="var(--chart-start)" />
                <stop offset=".5" stop-color="var(--chart-middle)" />
                <stop offset="1" stop-color="var(--chart-end)" />
              </linearGradient>
              <linearGradient id="wash" x2="0" y2="1">
                <stop stop-color="#438eff" stop-opacity=".48" />
                <stop offset="1" stop-color="#4776f7" stop-opacity=".02" />
              </linearGradient>
            </defs>
            <path v-if="points.length > 1" :d="line + ' L1000 200 H0 Z'" fill="url(#wash)" />
            <path
              :d="line"
              stroke="url(#trace)"
              stroke-width="2.5"
              fill="none"
              vector-effect="non-scaling-stroke"
            />
          </svg>
          <div class="hairline" :style="{ left: selected.x / 10 + '%' }">
            <i :style="{ top: selected.y / 2 + '%' }"></i>
            <div v-if="cursor !== null" class="readout" :class="{ reverse: selected.x > 500 }">
              {{ selected.file.name }}<br /><b>{{ size(selected.file.size) }}</b
              >　选择巡检
            </div>
          </div>
        </div>
        <div class="x-ticks">
          <span v-for="t in ticks" :key="t.x" :style="{ left: t.x / 10 + '%' }">{{ t.text }}</span>
        </div>
      </div>
      <div v-else class="empty">
        <FolderOpen /><strong>日志目录为空</strong>
        <p>放入 .log 文件后刷新，或<a href="#analysis">上传文件分析</a>。</p>
      </div>
    </div>
    <div class="outcomes">
      <div class="chart-head">
        <h2><Activity />分析状态</h2>
        <button class="icon-button" aria-label="查看分析历史" @click="emit('history', 'all')">
          <ArrowUpRight :size="18" />
        </button>
      </div>
      <div class="ring-layout">
        <button class="ring" @click="emit('history', 'all')" aria-label="查看最近分析">
          <svg viewBox="0 0 160 160" aria-hidden="true">
            <circle cx="80" cy="80" r="66" pathLength="100" fill="none" stroke="var(--track)" stroke-width="12" />
            <circle
              v-for="s in groups"
              :key="s.key"
              cx="80"
              cy="80"
              r="66"
              pathLength="100"
              fill="none"
              :stroke="s.color"
              stroke-width="12"
              :stroke-dasharray="Math.max(0, s.fraction - (s.fraction === 100 ? 0 : 0.55)) + ' 100'"
              :stroke-dashoffset="-s.start"
              transform="rotate(-90 80 80)"
            />
            <circle
              cx="80"
              cy="80"
              r="77"
              pathLength="100"
              fill="none"
              stroke="var(--muted)"
              stroke-width="4"
              stroke-dasharray=".19 .81"
            />
          </svg>
          <span
            ><strong>{{ items.length }}</strong
            >最近任务</span
          >
        </button>
        <div class="legend">
          <button v-for="s in groups" :key="s.key" @click="emit('history', s.key)">
            <component :is="s.icon" :size="15" :style="{ color: s.color }" />{{ s.name }}<b>{{ s.value }}</b>
          </button>
        </div>
      </div>
      <button class="pending-link" @click="emit('alerts')">
        <BellRing :size="16" />待处理告警<b>{{ pending ?? '—' }}</b
        ><ChevronRight :size="15" />
      </button>
    </div>
  </section>
</template>
