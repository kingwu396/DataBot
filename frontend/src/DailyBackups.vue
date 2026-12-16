<script setup>
import { size } from './tasks'
import { projectUrl } from './project'
import {
  CalendarClock,
  DatabaseBackup,
  FolderOpen,
  Download,
  Archive,
  History,
  LoaderCircle,
} from '@lucide/vue'
import { computed, onMounted, onUnmounted, ref } from 'vue'

const props = defineProps({ directory: String, request: { type: Function, required: true } })
const emit = defineEmits(['update'])
const endpoint = '/api/daily-backups'
const state = ref(null)
const draft = ref(null)
const submitting = ref(false)
const message = ref('')
const saveFailed = ref(false)
const error = ref('')
let timer,
  stopped = false,
  revision = 0

const last = computed(() => state.value?.runs[0])
const running = computed(() => state.value?.runs.some((run) => ['pending', 'running'].includes(run.status)))
const labels = { pending: '等待开始', running: '正在备份', completed: '已完成', failed: '失败' }
const timeLabel = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  month: 'long',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
  hourCycle: 'h23',
})
const formatTime = (seconds) => timeLabel.format(seconds * 1000)

function apply(value, reset = false) {
  state.value = value
  emit('update', value)
  if (!draft.value || reset) draft.value = { enabled: value.enabled, run_time: value.run_time }
}

async function refresh() {
  const current = revision
  try {
    if (!submitting.value) {
      const value = await props.request(endpoint)
      if (!stopped && current === revision) {
        apply(value)
        error.value = ''
      }
    }
  } catch {
    if (current === revision) error.value = '无法读取备份状态，请检查后端。'
  } finally {
    if (!stopped) timer = setTimeout(refresh, 2500)
  }
}

async function save() {
  if (submitting.value) return
  submitting.value = true
  revision++
  message.value = ''
  saveFailed.value = false
  try {
    apply(
      await props.request(endpoint, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(draft.value),
      }),
      true,
    )
    message.value = '备份计划已保存。'
  } catch (exc) {
    saveFailed.value = true
    message.value = exc.message
  } finally {
    submitting.value = false
  }
}

async function start() {
  if (submitting.value || running.value) return
  submitting.value = true
  revision++
  message.value = ''
  saveFailed.value = false
  try {
    await props.request(`${endpoint}/run`, { method: 'POST' })
    apply(await props.request(endpoint))
    message.value = '已提交备份任务。'
  } catch (exc) {
    saveFailed.value = true
    message.value = exc.message
  } finally {
    submitting.value = false
  }
}

onMounted(refresh)
onUnmounted(() => {
  stopped = true
  clearTimeout(timer)
})
</script>

<template>
  <section class="panel daily-backup" aria-label="业务数据备份">
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <template v-if="draft">
      <div class="backup-overview">
        <div>
          <h2><FolderOpen />业务数据目录</h2>
          <code>{{ directory }}</code>
          <small>完整备份目录内的文件。异常日志证据请到分析结果下载。</small>
        </div>
        <div>
          <h2><CalendarClock />下次备份</h2>
          <strong>{{ state.enabled ? formatTime(state.next_run_at) : '已暂停' }}</strong>
          <small>{{
            last ? '最近一次　' + formatTime(last.started_at) + '　' + labels[last.status] : '尚未执行备份'
          }}</small>
        </div>
        <button class="primary" type="button" :disabled="running || submitting" @click="start">
          <LoaderCircle v-if="running" :size="16" class="spin" /><DatabaseBackup v-else :size="17" />{{
            running ? '备份处理中…' : '立即备份'
          }}
        </button>
      </div>
      <p v-if="last?.error" class="error">{{ last.error }}</p>
      <p v-if="message" :class="saveFailed ? 'error' : 'notice'" :role="saveFailed ? 'alert' : 'status'">
        {{ message }}
      </p>
      <div class="backup-layout">
        <div>
          <div class="section-title">
            <h2><Archive />月度归档</h2>
            <small>当前月及前两个月各留一份</small>
          </div>
          <div v-if="!state.versions.length" class="empty">
            <Archive :size="28" />放入业务文件并立即备份，即可下载 ZIP。
          </div>
          <div class="archive-version" v-for="version in state.versions" :key="version.id">
            <span
              ><strong>{{ version.month }}</strong
              ><small>{{ formatTime(version.started_at) }}</small></span
            >
            <span
              >{{ version.files }} 个文件<small>{{ size(version.bytes) }}</small></span
            >
            <a
              class="secondary"
              :href="projectUrl(endpoint + '/' + version.id + '/archive')"
              :aria-label="'下载 ' + version.month + ' 备份 ZIP'"
              ><Download :size="15" />下载 ZIP</a
            >
          </div>
          <p v-if="state.versions.length" class="hint">
            当月只保留最近一次成功版本。恢复时将 ZIP 解压到空目录。
          </p>
          <p v-if="state.cleanup_pending" class="error">旧版本清理未完成，重启或下次备份时将重试。</p>
        </div>
        <form @submit.prevent="save">
          <h2><CalendarClock />每日计划</h2>
          <fieldset :disabled="submitting">
            <label class="redact-choice"><input v-model="draft.enabled" type="checkbox" />启用每日备份</label>
            <label for="backup-time">执行时间（北京时间）</label>
            <input id="backup-time" v-model="draft.run_time" type="time" required />
            <p class="hint">停机期间错过的计划会在重启后补一次。</p>
            <button class="secondary" type="submit">保存备份计划</button>
          </fieldset>
        </form>
      </div>
      <div class="section-title">
        <h2><History />执行记录</h2>
        <small>最近 10 次</small>
      </div>
      <p v-if="!state.runs.length" class="hint">暂无备份记录</p>
      <div class="backup-run" v-for="run in state.runs" :key="run.id">
        <span>{{ formatTime(run.started_at) }}</span>
        <span>{{ run.trigger === 'manual' ? '手动备份' : '定时备份' }}</span>
        <span class="pill" :class="run.status">{{ labels[run.status] }}</span>
        <span>{{ run.elapsed == null ? '—' : run.elapsed + ' 秒' }}</span>
        <span v-if="run.error" class="error">{{ run.error }}</span>
      </div>
    </template>
  </section>
</template>

<style scoped>
.backup-overview {
  display: grid;
  grid-template-columns: minmax(0, 1.6fr) 1fr auto;
  align-items: center;
  gap: 22px;
  padding: 25px 28px;
  background: var(--summary-bg);
  border-radius: 12px;
}
.backup-overview code,
.backup-overview strong {
  display: block;
  margin: 15px 0 5px;
  color: var(--ink);
  font-size: 20px;
  overflow-wrap: anywhere;
}
.backup-overview code {
  font-size: 17px;
  line-height: 1.82;
}
.backup-overview button {
  justify-self: start;
}
.backup-layout {
  display: grid;
  grid-template-columns: minmax(0, 1.5fr) minmax(250px, 1fr);
  gap: 8%;
  margin: 34px 0;
}
.archive-version,
.backup-run {
  display: grid;
  gap: 14px;
  align-items: center;
  justify-items: start;
  padding: 12px 0;
}
.archive-version {
  grid-template-columns: 1fr 1fr auto;
}
.archive-version small {
  display: block;
  margin-top: 4px;
}
.backup-run {
  grid-template-columns: minmax(128px, 1.6fr) 1fr 1fr 0.9fr;
  font-size: 13px;
}
.backup-run .error {
  grid-column: 1/-1;
}
.backup-run:hover {
  background: var(--surface-soft);
}
@media (max-width: 760px) {
  .backup-layout,
  .backup-overview {
    grid-template-columns: minmax(0, 1fr);
    gap: 22px;
  }
  .backup-run {
    grid-template-columns: 1fr 1fr;
  }
  .backup-overview {
    padding: 18px;
  }
  .backup-layout {
    margin: 24px 0;
  }
  .archive-version {
    gap: 8px;
  }
  .archive-version a {
    padding-inline: 8px;
  }
}
</style>
