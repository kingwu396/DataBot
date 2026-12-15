<script setup>
import { DatabaseBackup } from '@lucide/vue'
import { computed, onMounted, onUnmounted, ref } from 'vue'

const props = defineProps({ request: { type: Function, required: true } })
const emit = defineEmits(['update'])
const endpoint = '/api/daily-backups'
const state = ref(null)
const draft = ref(null)
const submitting = ref(false)
const message = ref('')
const saveFailed = ref(false)
const error = ref('')
let timer, stopped = false, revision = 0

const last = computed(() => state.value?.runs[0])
const running = computed(() => state.value?.runs.some(run => ['pending', 'running'].includes(run.status)))
const labels = { pending:'等待开始', running:'正在备份', completed:'已完成', failed:'失败' }
const timeLabel = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', month:'long', day:'numeric', hour:'2-digit', minute:'2-digit', hourCycle:'h23',
})
const formatTime = seconds => timeLabel.format(seconds * 1000)

function apply(value, reset = false) {
  state.value = value
  emit('update', value)
  if (!draft.value || reset) draft.value = { enabled:value.enabled, run_time:value.run_time }
}

async function refresh() {
  const current = revision
  try {
    if (!submitting.value) {
      const value = await props.request(endpoint)
      if (!stopped && current === revision) { apply(value); error.value = '' }
    }
  } catch {
    if (current === revision) error.value = '无法读取备份状态，请检查后端。'
  } finally {
    if (!stopped) timer = setTimeout(refresh, 2500)
  }
}

async function save() {
  if (submitting.value) return
  submitting.value = true; revision++; message.value = ''; saveFailed.value = false
  try {
    apply(await props.request(endpoint, {
      method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(draft.value),
    }), true)
    message.value = '备份计划已保存。'
  } catch (exc) { saveFailed.value = true; message.value = exc.message }
  finally { submitting.value = false }
}

async function start() {
  if (submitting.value || running.value) return
  submitting.value = true; revision++; message.value = ''; saveFailed.value = false
  try {
    await props.request(`${endpoint}/run`, {method:'POST'})
    apply(await props.request(endpoint))
    message.value = '已提交备份任务。'
  } catch (exc) { saveFailed.value = true; message.value = exc.message }
  finally { submitting.value = false }
}

onMounted(refresh)
onUnmounted(() => { stopped = true; clearTimeout(timer) })
</script>

<template>
  <section class="panel daily-backup" aria-labelledby="daily-backup-heading">
    <div class="section-title">
      <h2 id="daily-backup-heading"><DatabaseBackup />每日备份</h2>
      <p v-if="state">{{ state.enabled ? '定时已启用' : '定时已暂停' }}</p>
    </div>
    <p v-if="error" class="error" role="status">{{ error }}</p>
    <div v-if="draft" class="backup-layout">
      <div>
        <p class="hint">放进 <code>data/raw</code> 的演示文件会完整备份。保留当月及前两个月各一份。</p>
        <form @submit.prevent="save">
          <fieldset :disabled="submitting">
            <label for="backup-time">每日时间（北京时间）</label>
            <input id="backup-time" v-model="draft.run_time" type="time" required>
            <label class="redact-choice"><input v-model="draft.enabled" type="checkbox">启用每日备份</label>
            <p v-if="state.enabled" class="hint">下次执行：{{ formatTime(state.next_run_at) }}。停机错过时，重启后补一次。</p>
            <div class="backup-actions">
              <button class="primary" type="submit">保存备份计划</button>
              <button class="secondary" type="button" :disabled="running" @click="start">{{ running ? '备份处理中…' : '立即备份' }}</button>
            </div>
          </fieldset>
        </form>
        <p v-if="message" :class="saveFailed ? 'error' : 'notice'" :role="saveFailed ? 'alert' : 'status'">{{ message }}</p>
        <p v-if="last" class="hint">最近一次：{{ formatTime(last.started_at) }} · {{ labels[last.status] }}</p>
        <p v-if="last?.error" class="error">{{ last.error }}</p>
        <details v-if="state.runs.length">
          <summary>查看备份记录</summary>
          <ul class="backup-runs">
            <li v-for="run in state.runs" :key="run.id">
              {{ formatTime(run.started_at) }} · {{ run.trigger === 'manual' ? '手动' : '定时' }} · {{ labels[run.status] }}
              <span v-if="run.error" class="error">{{ run.error }}</span>
              <span v-else-if="run.elapsed != null"> · {{ run.elapsed }} 秒</span>
            </li>
          </ul>
        </details>
      </div>
      <div class="backup-archives">
        <h3>可恢复的月度版本</h3>
        <p v-if="!state.versions.length" class="hint">暂无归档。放入演示文件后，可点「立即备份」试跑。</p>
        <ul v-else>
          <li v-for="version in state.versions" :key="version.id">
            <span><strong>{{ version.month }}</strong><small>{{ formatTime(version.started_at) }} · {{ version.files }} 个文件</small></span>
            <a :href="`${endpoint}/${version.id}/archive`" :aria-label="`下载 ${version.month} 备份 ZIP`">下载 ZIP</a>
          </li>
        </ul>
        <p v-if="state.versions.length" class="hint">恢复时，把 ZIP 解压到一个空目录。</p>
        <p v-if="state.cleanup_pending" class="error">旧备份暂未清理，程序会在重启或下次备份时重试。</p>
      </div>
    </div>
  </section>
</template>

<style scoped>
.daily-backup { margin-top: 20px; }
.daily-backup .section-title { margin-bottom: 12px; }
.backup-layout { display: grid; grid-template-columns: 1fr 1fr; gap: 26px; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
input[type="time"] { min-height: 42px; padding: 8px 12px; border: 1px solid #ccd7e6; border-radius: 8px; color: #273950; background: #fff; font-size: 13px; }
.backup-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
h3 { margin-top: 10px; }
ul { list-style: none; padding: 0; margin: 0; }
.backup-archives ul { display: grid; gap: 8px; }
.backup-archives li { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; padding: 10px 12px; background: #fff; border-radius: 8px; font-size: 14px; }
small { display: block; color: #536782; margin-top: 4px; }
a { font-weight: 600; color: #315cc8; }
.backup-runs { margin-top: 8px; font-size: 13px; }
.backup-runs li { margin: 6px 0; }
@media (max-width: 760px) {
  .backup-layout { grid-template-columns: 1fr; gap: 14px; }
}
</style>
