<script setup>
import { CalendarClock } from '@lucide/vue'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import PrivacyWarning from './PrivacyWarning.vue'

const props = defineProps({
  logs: Array,
  request: Function,
  busy: Boolean,
  modelUnsaved: Boolean,
  modelRedactionOff: Boolean,
  modelDestination: String,
})
const emit = defineEmits(['update', 'open-result', 'run-changed'])
const plan = ref(null)
const draft = ref(null)
const saving = ref(false)
const message = ref('')
const saveFailed = ref(false)
const error = ref('')
const endpoint = '/api/inspection-schedule'
let timer, revision = 0, stopped = false

const lastRun = computed(() => plan.value?.last_run)
const lastRunFailed = computed(() => ['failed', 'partial'].includes(lastRun.value?.status))
const lastStatus = computed(() => {
  const run = lastRun.value
  if (!run) return '暂无执行记录'
  if (run.status === 'completed') return run.no_new_data ? '暂无新增日志' : '已完成'
  return { partial:'部分识别', failed:'失败', stopping:'正在停止', cancelled:'已停止', deleted:'结果已删除' }[run.status] || '进行中'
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
  emit('update', value)
  if (resetForm || !draft.value) {
    const {
      enabled, source_mode = 'fixed', filename = '', pattern = '',
      frequency = 'daily', run_time, interval_minutes = 60, run_times = [],
    } = value
    draft.value = { enabled, source_mode, filename, pattern, frequency, run_time, interval_minutes, run_times: [...run_times] }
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

function addRunTime() {
  const { run_times, run_time } = draft.value
  run_times.push(run_times.length ? '' : run_time)
}

async function save() {
  message.value = ''; saveFailed.value = false
  if (draft.value.enabled && props.modelUnsaved) {
    saveFailed.value = true
    message.value = '请先保存模型配置。'
    return
  }
  const { enabled, source_mode, filename, pattern, frequency, run_time, interval_minutes, run_times } = draft.value
  if (enabled && frequency === 'times' && !run_times.length) {
    saveFailed.value = true
    message.value = '请添加至少一个巡检时间。'
    return
  }
  revision++
  saving.value = true
  try {
    const value = await props.request(endpoint, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        enabled, source_mode, frequency,
        run_time: frequency === 'daily' ? run_time : plan.value.run_time,
        interval_minutes: frequency === 'interval' ? interval_minutes : plan.value.interval_minutes,
        run_times: frequency === 'times' ? run_times : plan.value.run_times,
        filename: source_mode === 'fixed' ? filename : '',
        pattern: source_mode === 'pattern' ? pattern : '',
      }),
    })
    applyPlan(value, true)
    error.value = ''
    message.value = value.enabled ? '定时巡检已保存。' : '定时巡检已暂停。'
  } catch (exc) { saveFailed.value = true; message.value = exc.message }
  finally { saving.value = false }
}

onMounted(refresh)
onUnmounted(() => { stopped = true; clearTimeout(timer) })
</script>

<template>
  <section class="panel schedule-panel" aria-labelledby="schedule-heading">
    <div class="section-title">
      <h2 id="schedule-heading"><CalendarClock />巡检计划</h2>
      <p v-if="plan">{{ plan.enabled ? '已启用' : '已暂停' }}</p>
    </div>
    <p v-if="error" class="error" role="status">{{ error }}</p>
    <div v-if="draft" class="schedule-layout">
      <form @submit.prevent="save">
        <fieldset :disabled="saving">
          <div class="schedule-fields">
            <div class="schedule-options">
              <div>
                <label for="scheduled-source">日志来源</label>
                <select id="scheduled-source" v-model="draft.source_mode" :aria-describedby="draft.source_mode === 'date' ? 'scheduled-date-hint' : undefined">
                  <option value="fixed">固定文件</option>
                  <option value="date">按日期查找</option>
                  <option value="pattern">按文件名匹配</option>
                </select>
              </div>
              <div v-if="draft.source_mode === 'fixed'">
                <label for="scheduled-log">日志文件</label>
                <select id="scheduled-log" v-model="draft.filename" :required="draft.enabled">
                  <option value="">选择日志</option>
                  <option v-if="draft.filename && !logs.some(item => item.name === draft.filename)" :value="draft.filename">{{ draft.filename }}（文件不存在）</option>
                  <option v-for="item in logs" :key="item.name" :value="item.name">{{ item.name }}</option>
                </select>
              </div>
              <p v-else-if="draft.source_mode === 'date'" id="scheduled-date-hint" class="hint">
                在项目日志目录查找北京时间当天及更早的 <code>YYYY-MM-DD.log</code>，例如 <code>2026-12-17.log</code>。
              </p>
              <div v-else-if="draft.source_mode === 'pattern'">
                <label for="scheduled-pattern">文件名匹配规则</label>
                <input id="scheduled-pattern" v-model.trim="draft.pattern" type="text" placeholder="predict-*.log"
                  autocapitalize="none" spellcheck="false" aria-describedby="scheduled-pattern-hint" :required="draft.enabled">
                <p id="scheduled-pattern-hint" class="hint">用 <code>*</code> 匹配字符，例如 <code>predict-*.log</code>。</p>
              </div>
            </div>
            <div class="schedule-options">
              <div>
                <label for="scheduled-frequency">巡检频率</label>
                <select id="scheduled-frequency" v-model="draft.frequency">
                  <option value="daily">每天一次</option>
                  <option value="interval">固定间隔</option>
                  <option value="times">每天多个时间</option>
                </select>
              </div>
              <div v-if="draft.frequency === 'daily'">
                <label for="scheduled-time">每日时间（北京时间）</label>
                <input id="scheduled-time" v-model="draft.run_time" type="time" required>
              </div>
              <div v-else-if="draft.frequency === 'interval'">
                <label for="scheduled-interval">间隔（分钟）</label>
                <input id="scheduled-interval" v-model.number="draft.interval_minutes"
                  type="number" min="5" max="1440" step="1" required aria-describedby="scheduled-interval-hint">
                <p id="scheduled-interval-hint" class="hint">设置 5 到 1440 分钟。</p>
              </div>
              <fieldset v-else-if="draft.frequency === 'times'" class="schedule-times">
                <legend>每日时间（北京时间）</legend>
                <div v-for="(_, index) in draft.run_times" :key="index" class="schedule-time-row">
                  <input v-model="draft.run_times[index]" type="time" :aria-label="`第 ${index + 1} 个巡检时间`" required>
                  <button class="secondary" type="button" :aria-label="`移除第 ${index + 1} 个巡检时间`"
                    @click="draft.run_times.splice(index, 1)">移除</button>
                </div>
                <button class="secondary" type="button" :disabled="draft.run_times.length >= 24"
                  aria-describedby="scheduled-times-hint" @click="addRunTime">添加时间</button>
                <p id="scheduled-times-hint" class="hint">最多 24 个时间。重复时间合并为一次。</p>
              </fieldset>
            </div>
          </div>
          <div v-if="draft.frequency === 'daily'" class="timeline" aria-label="选择每日整点时间">
            <button type="button" v-for="hour in 24" :key="hour" :title="String(hour-1).padStart(2,'0')+':00'" :aria-label="'每天 '+(hour-1)+' 点'" :aria-pressed="Number(draft.run_time?.split(':')[0])===hour-1" @click="draft.run_time=String(hour-1).padStart(2,'0')+':00'">
              <span v-if="(hour-1)%4===0">{{String(hour-1).padStart(2,'0')}}</span>
            </button>
          </div>
          <label class="redact-choice"><input v-model="draft.enabled" type="checkbox">启用定时巡检</label>
          <p class="hint">每个文件独立记录进度。重跑的失败范围确认后，本轮继续检查同一文件的新增内容。</p>
          <p class="hint">使用当前项目的模型和脱敏设置。重启后补跑一次错过的巡检。</p>
          <PrivacyWarning v-if="modelRedactionOff && (plan.enabled || draft.enabled)" :destination="modelDestination" />
          <button class="primary" type="submit">{{ saving ? '保存中…' : '保存巡检设置' }}</button>
        </fieldset>
        <p v-if="message" :class="saveFailed ? 'error' : 'notice'" :role="saveFailed ? 'alert' : 'status'">{{ message }}</p>
      </form>
      <div class="schedule-status">
        <dl>
          <dt>下次巡检</dt>
          <dd>{{ plan.waiting_for_log ? '等待日志的增量巡检结束' : plan.next_run_at != null ? formatTime(plan.next_run_at) : '暂停中' }}</dd>
          <dt>最近一次</dt>
          <dd :class="{ 'schedule-failure': lastRunFailed }">{{ lastStatus }}</dd>
        </dl>
        <p v-if="lastRun" class="hint">{{ formatTime(lastRun.started_at) }}　{{ lastRun.filename }}</p>
        <p v-if="lastRun?.error" class="error">{{ lastRun.error }}</p>
        <button v-if="lastRun?.job_id" class="secondary" type="button" :disabled="busy" @click="emit('open-result', lastRun.job_id)">查看巡检结果</button>
        <p class="hint">定时巡检和手动增量巡检失败或部分完成时，使用<a href="#alerts">告警中心</a>已启用的飞书配置提醒。首次故障尽快通知，同一文件的同类故障持续时每 4 小时最多提醒一次。该文件完整巡检成功后，再次发生的故障按首次提醒。</p>
      </div>
    </div>
  </section>
</template>

<style scoped>
.schedule-panel { margin-top: 20px; }
.schedule-layout { display: grid; grid-template-columns: minmax(0, 2fr) minmax(0, 1fr); gap: 24px; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.schedule-fields { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr); gap: 12px; }
.schedule-options, .schedule-times { display: grid; align-content: start; gap: 12px; }
.schedule-options .hint { margin: 0; }
.schedule-options input + .hint { margin-top: 6px; }
.schedule-times legend { padding: 0; margin-bottom: 8px; font-size: 13px; font-weight: 550; color: var(--ink); }
.schedule-times > button { justify-self: start; }
.schedule-time-row { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 8px; }
.schedule-fields + .redact-choice { margin-top: 16px; }
input[type="time"] { width: 100%; min-height: 42px; padding: 8px 12px; border: 1px solid var(--line); border-radius: 8px; color: var(--ink); background: var(--surface); font-size: 13px; }
.schedule-status { overflow-wrap: anywhere; }
.schedule-failure { color: var(--red); }
dl { margin: 0; }
dt { color: var(--muted); font-size: 13px; margin-bottom: 6px; }
dd { margin: 0 0 16px; font-weight: 600; }
dd:last-child { margin-bottom: 0; }
@media (max-width: 760px) {
  .schedule-layout, .schedule-fields { grid-template-columns: 1fr; }
}
.timeline { display:grid; grid-template-columns:repeat(24,1fr); gap:4px; margin:28px 4px 38px; }
.timeline button {position:relative; height:30px; border-radius:3px; background:var(--track); }
.timeline button:hover {background:var(--blue)}
.timeline button[aria-pressed=true] {background:var(--chart-middle); box-shadow:0 0 14px #548aff44}
.timeline span {position:absolute;top:34px; font-size:11px; color:var(--muted)}
</style>
