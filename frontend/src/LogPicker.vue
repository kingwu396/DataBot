<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import {
  FileText,
  FolderOpen,
  CloudUpload,
  ChevronDown,
  RefreshCw,
  Search,
  Check,
  X,
  Play,
  ScanLine,
  ShieldCheck,
  ShieldAlert,
  LoaderCircle,
} from '@lucide/vue'
import PrivacyWarning from './PrivacyWarning.vue'
const props = defineProps({
  logs: Array,
  directory: String,
  busy: Boolean,
  loading: Boolean,
  formatSize: Function,
  redact: Boolean,
  modelDestination: String,
  model: String,
  dirty: Boolean,
  ready: Boolean,
})
const emit = defineEmits(['start', 'refresh', 'settings', 'clear'])
const source = ref('existing'),
  selected = ref(''),
  file = ref(null)
const expanded = ref(false),
  search = ref(''),
  input = ref(),
  trigger = ref(),
  upload = ref(),
  dragging = ref(false)
const warning = ref(''),
  index = ref(0),
  list = ref()
const current = computed(() => props.logs.find((item) => item.name === selected.value))
const filtered = computed(() =>
  props.logs.filter((item) => item.name.toLowerCase().includes(search.value.trim().toLowerCase())),
)
watch(
  () => props.logs,
  (logs) => {
    if (!selected.value) selected.value = logs[0]?.name || ''
  },
  { immediate: true },
)
watch([source, file, selected], () => {
  emit('clear')
  warning.value = ''
})
watch(filtered, () => {
  index.value = 0
})
function open() {
  expanded.value = !expanded.value
  search.value = ''
  if (expanded.value) nextTick(() => input.value?.focus())
}
function close() {
  expanded.value = false
  trigger.value?.focus()
}
function choose(item) {
  if (!item) return
  selected.value = item.name
  close()
}
defineExpose({ select(name) {
  source.value = 'existing'
  selected.value = name
  nextTick(() => trigger.value?.focus())
} })
function move(direction) {
  index.value = Math.max(0, Math.min(index.value + direction, filtered.value.length - 1))
  list.value?.children[index.value]?.scrollIntoView({ block: 'nearest' })
}
function pick(selection) {
  const files = Array.from(selection)
  dragging.value = false
  if (!files.length) return
  upload.value.value = ''
  const item = files[0]
  if (files.length !== 1 || !/\.(log|txt)$/i.test(item.name) || item.size > 300 * 1024 * 1024) {
    file.value = null
    nextTick(() => (warning.value = '请选择一个不超过 300 MiB 的 .log 或 .txt 文件。'))
    return
  }
  file.value = item
}
function submit() {
  if (props.dirty || !props.model) return emit('settings')
  if (source.value === 'existing' && !current.value) return open()
  if (source.value === 'upload' && !file.value) return upload.value.click()
  emit('start', {
    filename: selected.value,
    file: source.value === 'upload' ? file.value : null,
  })
}
</script>
<template>
  <section class="launcher panel" aria-label="新建分析">
    <div class="launch-body">
      <div class="source-tabs">
        <button v-for="s in ['existing', 'upload']" :key="s" :aria-pressed="source === s" @click="source = s">
          <component :is="s === 'existing' ? FolderOpen : CloudUpload" :size="18" />{{
            s === 'existing' ? '现有日志' : '上传文件'
          }}
        </button>
      </div>
      <div class="launch-row">
        <div
          v-if="source === 'existing'"
          class="picker"
          @keydown.esc="close"
          @focusout="!$event.currentTarget.contains($event.relatedTarget) && (expanded = false)"
        >
          <button
            ref="trigger"
            class="pick-trigger"
            :aria-expanded="expanded"
            aria-haspopup="listbox"
            aria-label="选择日志文件"
            @click="open"
            @keydown.down.prevent="!expanded && open()"
          >
            <FileText :size="20" /><span>{{
              current?.name || (loading ? '加载中…' : logs.length ? '请选择日志文件' : '暂无日志，可上传文件')
            }}</span>
            <small v-if="current">{{ formatSize(current.size) }}</small><ChevronDown :size="17" />
          </button>
          <div v-if="expanded" class="picker-menu">
            <div class="finder">
              <Search :size="16" /><input
                ref="input"
                aria-label="搜索日志"
                v-model="search"
                placeholder="搜索文件名"
                @keydown.down.prevent="move(1)"
                @keydown.up.prevent="move(-1)"
                @keydown.enter.prevent="choose(filtered[index])"
              />
              <button class="icon-button" aria-label="刷新文件列表" :disabled="loading" @click="$emit('refresh')">
                <RefreshCw :class="{ spin: loading }" :size="15" />
              </button>
            </div>
            <small>{{ directory }} · {{ filtered.length }} 份日志</small>
            <div ref="list" role="listbox" aria-label="现有日志">
              <button
                v-for="(item, i) in filtered"
                :key="item.name"
                role="option"
                :aria-selected="item.name === selected"
                :class="{ highlight: i === index }"
                @mouseenter="index = i"
                @mousedown.prevent
                @click="choose(item)"
              >
                <span>{{ item.name }}</span><small>{{ formatSize(item.size) }}</small
                ><Check v-if="item.name === selected" :size="15" />
              </button>
            </div>
            <p v-if="!filtered.length" class="hint">没有匹配的日志，可刷新列表或切换到上传文件。</p>
          </div>
        </div>
        <div
          v-else
          class="drop"
          :class="{ dragging }"
          @dragover.prevent="dragging = true"
          @dragleave="dragging = false"
          @drop.prevent="pick($event.dataTransfer.files)"
        >
          <input ref="upload" type="file" hidden accept=".log,.txt" @change="pick($event.target.files)" />
          <button class="pick-trigger" @click="upload.click()">
            <CloudUpload :size="20" /><span>{{ file?.name || '点击选择或拖入文件' }}</span
            ><small v-if="file">{{ formatSize(file.size) }}</small>
          </button>
          <button v-if="file" class="icon-button" aria-label="移除文件" @click="file = null">
            <X :size="16" />
          </button>
        </div>
        <button class="primary start" :disabled="busy || !ready" @click="submit">
          <LoaderCircle v-if="busy" class="spin" :size="17" /><Play v-else :size="15" fill="currentColor" />
          {{
            busy
              ? '分析中'
              : dirty || !model
                ? '配置模型'
                : source === 'existing'
                  ? '开始巡检'
                  : '开始分析'
          }}
        </button>
      </div>
      <div class="options">
        <span v-if="source === 'existing'" class="inspection-mode"><ScanLine :size="16" />自动增量巡检</span>
        <span v-else>整份分析 · .log 或 .txt，最大 300 MiB</span>
        <template v-if="model">
          <i />
          <button class="privacy" :class="{ caution: !redact }" @click="$emit('settings')">
            <component :is="redact ? ShieldCheck : ShieldAlert" :size="16" />{{
              redact ? '发送前脱敏' : '查看脱敏设置'
            }}
          </button>
        </template>
      </div>
      <p v-if="source === 'existing'" class="hint">
        <template v-if="logs.length">首次全量，之后读取新增并重试未完成的范围。开启自动告警后，符合条件的异常会发到飞书。</template>
        <template v-else>将 .log 文件放入 <code>{{ directory }}</code> 后刷新，或切换至上传文件。</template>
      </p>
      <PrivacyWarning v-if="model && !redact" :destination="modelDestination" />
      <p class="error" role="alert" v-if="warning">{{ warning }}</p>
      <p class="hint caution" v-if="dirty">模型配置有未保存的修改，请先保存或撤销。</p>
      <p class="hint" v-else-if="ready && !model">首次使用，请先选择模型并保存配置。</p>
      <slot />
    </div>
  </section>
</template>
