<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'

const props = defineProps({ logs: Array, request: Function, busy: Boolean, modelUnsaved: Boolean })
const emit = defineEmits(['open-result', 'run-changed'])
const plan = ref(null)
const draft = ref(null)
const saving = ref(false)
const message = ref('')
const error = ref('')
const endpoint = '/api/inspection-schedule'
let timer, revision = 0, stopped = false

const lastRun = computed(() => plan.value?.last_run)
const lastStatus = computed(() => {
  const run = lastRun.value
  if (!run) return '暂无执行记录'
  if (run.status === 'completed') return run.no_new_data ? '暂无新增日志' : '已完成'
  return { partial:'部分识别', failed:'失败', deleted:'结果已删除' }[run.status] || '进行中'
})

function formatTime(timestamp) {
  return new Intl.DateTimeFormat('zh-CN', {
    timeZone: plan.value.timezone, month: 'long', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).format(timestamp * 1000)
}

function applyPlan(value, resetForm = false) {
  const previous = plan.value?.last_run
  const latest = value.last_run
  plan.value = value
  if (resetForm || !draft.value) {
    const { enabled, filename, mode, run_time } = value
    draft.value = { enabled, filename, mode, run_time }
  }
  if (latest?.job_id !== previous?.job_id || latest?.status !== previous?.status) emit('run-changed')
}

async function refresh() {
  const current = revision
  try {
    if (!saving.value) {
      const value = await props.request(endpoint)
      if (!stopped && current === revision) {
        applyPlan(value)
        error.value = ''
      }
    }
  } catch {
    if (current === revision) error.value = '无法更新巡检状态，请检查后端。'
  } finally {
    if (!stopped) timer = setTimeout(refresh, 3000)
  }
}

async function save() {
  message.value = ''
  if (draft.value.enabled && props.modelUnsaved) {
    message.value = '请先保存模型配置。'
    return
  }
  revision++
  saving.value = true
  try {
    const value = await props.request(endpoint, {
      method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(draft.value),
    })
    applyPlan(value, true)
    error.value = ''
    message.value = value.enabled ? '定时巡检已保存。' : '定时巡检已暂停。'
  } catch (exc) { message.value = exc.message }
  finally { saving.value = false }
}

onMounted(refresh)
onUnmounted(() => { stopped = true; clearTimeout(timer) })
</script>

<template>
  <section class="panel schedule-panel" aria-labelledby="schedule-heading">
    <div class="section-title">
      <h2 id="schedule-heading">定时巡检</h2>
      <p v-if="plan">{{ plan.enabled ? '已启用' : '已暂停' }}</p>
    </div>
    <p v-if="error" class="error" role="status">{{ error }}</p>
    <div v-if="draft" class="schedule-layout">
      <form @submit.prevent="save">
        <fieldset :disabled="saving">
          <div class="schedule-fields">
            <div>
              <label for="scheduled-log">日志文件</label>
              <select id="scheduled-log" v-model="draft.filename" :required="draft.enabled">
                <option value="">选择日志</option>
                <option v-if="draft.filename && !logs.some(item => item.name === draft.filename)" :value="draft.filename">{{ draft.filename }}（文件不存在）</option>
                <option v-for="item in logs" :key="item.name" :value="item.name">{{ item.name }}</option>
              </select>
            </div>
            <div>
              <label for="scheduled-time">每日时间（北京时间）</label>
              <input id="scheduled-time" v-model="draft.run_time" type="time" required>
            </div>
            <div>
              <label for="scheduled-mode">分析方式</label>
              <select id="scheduled-mode" v-model="draft.mode">
                <option value="summary">大日志摘要分析</option>
                <option value="raw">逐段分析原文</option>
              </select>
            </div>
          </div>
          <label class="redact-choice"><input v-model="draft.enabled" type="checkbox">启用每日巡检</label>
          <p class="hint">使用已保存的模型和脱敏设置。关掉网页后仍可运行，后端重启后会补跑一次错过的巡检。</p>
          <button class="secondary" type="submit">{{ saving ? '保存中…' : '保存巡检设置' }}</button>
        </fieldset>
        <p v-if="message" class="hint" role="status">{{ message }}</p>
      </form>
      <div class="schedule-status">
        <dl>
          <dt>下次巡检</dt>
          <dd>{{ plan.waiting_for_log ? '等待这份日志的增量巡检结束' : plan.next_run_at != null ? formatTime(plan.next_run_at) : '暂停中' }}</dd>
          <dt>最近一次</dt>
          <dd>{{ lastStatus }}</dd>
        </dl>
        <p v-if="lastRun" class="hint">{{ formatTime(lastRun.started_at) }}　{{ lastRun.filename }}</p>
        <p v-if="lastRun?.error" class="error">{{ lastRun.error }}</p>
        <button v-if="lastRun?.job_id" class="secondary" type="button" :disabled="busy" @click="emit('open-result', lastRun.job_id)">查看巡检结果</button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.schedule-panel { margin-top: 20px; }
.schedule-layout { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 24px; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.schedule-fields { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr) minmax(0, 1fr); gap: 12px; }
input[type="time"] { width: 100%; min-height: 42px; padding: 8px 12px; border: 1px solid #ccd7e6; border-radius: 8px; color: #273950; background: #fff; font-size: 13px; }
.schedule-status { border-left: 2px solid #dfe7f0; padding-left: 18px; overflow-wrap: anywhere; }
dl { margin: 0; }
dt { color: #536782; font-size: 13px; margin-bottom: 6px; }
dd { margin: 0 0 16px; font-weight: 600; }
dd:last-child { margin-bottom: 0; }
@media (max-width: 760px) {
  .schedule-layout, .schedule-fields { grid-template-columns: 1fr; }
}
</style>
