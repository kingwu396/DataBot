<script setup>
import { Bell } from '@lucide/vue'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import PrivacyWarning from './PrivacyWarning.vue'

const props = defineProps({
  request: { type: Function, required: true },
  settingsVersion: { type: Number, default: 0 },
  canOpenAnalysis: { type: Boolean, default: true },
})
const emit = defineEmits(['update', 'open-analysis'])
const endpoint = '/api/alerts'
const state = ref(null), draft = ref(null), profiles = ref([])
const busy = ref(false), error = ref(''), message = ref('')
const tab = ref('open')
let timer, stopped = false, revision = 0

const target = computed(() => profiles.value.find(p => p.id === draft.value?.profile_id))
const open = computed(() => state.value?.cases.filter(item => item.recovered_at === null) ?? [])
const recovered = computed(() => state.value?.cases.filter(item => item.recovered_at !== null) ?? [])
const cases = computed(() => tab.value === 'open' ? open.value : recovered.value)
const kinds = {
  severe: '严重告警', severe_repeat: '严重告警续报', general: '一般告警',
  upgrade: '告警升级', digest: '提示摘要', recovery: '恢复通知', inspection_failure: '巡检故障',
}
const statuses = {pending:'待发送', sending:'发送中', sent:'已发送', failed:'发送失败', unknown:'送达未确认', cancelled:'已取消'}
const timestamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', month:'numeric', day:'numeric',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hourCycle:'h23',
})
const formatTime = seconds => timestamp.format(seconds * 1000)

function caseFinding(item) {
  return [item.finding_id, item.evidence_id].find(id => /^F[0-9]+$/.test(id)) || ''
}

function apply(value, reset = false) {
  state.value = value
  emit('update', value)
  if (!draft.value || reset) {
    const { enabled, profile_id, window_minutes, severe_repeat_minutes = 60, digest_time, redact } = value
    draft.value = { enabled, profile_id, window_minutes, severe_repeat_minutes, digest_time, redact }
  }
}

async function loadProfiles() {
  try { profiles.value = (await props.request('/api/feishu/settings')).profiles }
  catch (exc) { error.value = exc.message }
}

async function refresh() {
  const current = revision
  try {
    if (!busy.value) {
      const value = await props.request(endpoint)
      if (!stopped && current === revision) apply(value)
    }
  } catch {
    if (current === revision) error.value = '无法更新自动告警，请检查后端。'
  } finally {
    if (!stopped) timer = setTimeout(refresh, 3000)
  }
}

async function action(work, success) {
  if (busy.value) return
  busy.value = true; revision++; error.value = ''; message.value = ''
  try {
    await work()
    message.value = success
  } catch (exc) { error.value = exc.message }
  finally { busy.value = false }
}

async function save() {
  const profile = target.value
  const enabled = draft.value.enabled
  if (enabled && !profile) return
  if (enabled && (!state.value.enabled || state.value.problem || state.value.profile_id !== profile.id)
      && !window.confirm(`启用后，符合规则的巡检消息会自动发送至「${profile.group}」。确认启用？`)) return
  const payload = {...draft.value, profile_revision:profile?.revision ?? null}
  await action(async () => {
    apply(await props.request(endpoint, {
      method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload),
    }), true)
  }, enabled ? '自动告警设置已保存。' : '已暂停自动发送。')
}

async function recover(item) {
  const delivery = state.value.enabled && !state.value.problem && item.current_target
    ? `恢复通知将发送至「${item.target_group}」。`
    : `恢复通知已绑定「${item.target_group}」，启用该目标后发送。`
  if (!window.confirm(`确认以下问题已恢复？\n\n${item.summary}\n\n${delivery}`)) return
  await action(async () => {
    await props.request(`${endpoint}/${item.id}/recover`, {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({occurrences:item.occurrences}),
    })
    apply(await props.request(endpoint))
    tab.value = 'recovered'
  }, '已记录恢复确认。')
}

async function retry(item) {
  await action(async () => {
    await props.request(`/api/alert-deliveries/${item.id}/retry`, {method:'POST'})
    apply(await props.request(endpoint))
  }, '已重新排队发送。')
}

watch(() => props.settingsVersion, loadProfiles)
onMounted(() => { loadProfiles(); refresh() })
onUnmounted(() => { stopped = true; clearTimeout(timer) })
</script>

<template>
  <section id="auto-alerts" class="panel" aria-labelledby="auto-alerts-heading">
    <div class="section-title">
      <h2 id="auto-alerts-heading"><Bell />自动告警与恢复</h2>
      <p v-if="state" :class="{error:state.problem}">{{ state.problem ? '等待确认飞书配置' : state.enabled ? '自动发送已开启' : '自动发送已暂停' }}</p>
    </div>
    <p v-if="state?.problem" class="error" role="status">{{ state.problem }}</p>
    <div v-if="draft" class="alert-layout">
      <form @submit.prevent="save">
        <fieldset :disabled="busy">
          <label for="alert-target">飞书机器人配置</label>
          <select id="alert-target" v-model="draft.profile_id">
            <option value="">选择已保存的配置</option>
            <option v-for="profile in profiles" :key="profile.id" :value="profile.id">
              {{ profile.name }}{{ profile.group === profile.name ? '' : ' · ' + profile.group }}
            </option>
          </select>
          <p v-if="!profiles.length" class="hint">请先到<a href="#feishu-settings">飞书机器人</a>添加配置。</p>
          <div class="alert-timing">
            <div>
              <label for="alert-window">一般合并（分钟）</label>
              <input id="alert-window" v-model.number="draft.window_minutes" type="number" required min="1" max="1440">
            </div>
            <div>
              <label for="alert-severe-repeat">严重续报间隔（分钟）</label>
              <input id="alert-severe-repeat" v-model.number="draft.severe_repeat_minutes"
                type="number" required min="1" max="1440" step="1" aria-describedby="alert-severe-repeat-hint">
            </div>
            <div class="alert-digest-time">
              <label for="alert-digest">每日摘要（北京时间）</label>
              <input id="alert-digest" v-model="draft.digest_time" type="time" required>
            </div>
          </div>
          <label class="redact-choice"><input v-model="draft.redact" type="checkbox">发送到飞书前脱敏</label>
          <label class="redact-choice"><input v-model="draft.enabled" type="checkbox">启用自动发送</label>
          <PrivacyWarning v-if="!draft.redact" destination="飞书接收方" notification />
          <button class="primary" type="submit" :disabled="draft.enabled && !target">保存告警设置</button>
        </fieldset>
        <p v-if="state.next_digest_at" class="hint">下次提示摘要：{{ formatTime(state.next_digest_at) }}，有新提示时发送。</p>
        <p id="alert-severe-repeat-hint" class="hint">首次严重故障和升级立即通知。未确认恢复且同一故障继续出现时，按设置的间隔续报。</p>
        <p class="hint">定时巡检和手动增量巡检完整完成后，一般告警合并发送，普通提示进入每日摘要。</p>
        <p class="hint">巡检故障单独提醒。定时巡检的故障原因可在<a href="#schedule">定时巡检</a>查看，手动增量巡检的故障原因可在<a href="#history">分析历史</a>查看。</p>
      </form>
      <div class="alert-records">
        <div class="alert-tabs" aria-label="按恢复状态查看">
          <button type="button" :aria-pressed="tab==='open'" @click="tab='open'">待处理 <span>{{ open.length }}</span></button>
          <button type="button" :aria-pressed="tab==='recovered'" @click="tab='recovered'">已恢复 <span>{{ recovered.length }}</span></button>
        </div>
        <p v-if="!cases.length" class="hint">{{ tab === 'open' ? '暂无待处理告警。' : '暂无人工确认的恢复记录。' }}</p>
        <ul v-else class="alert-list">
          <li v-for="item in cases" :key="item.id">
            <div class="alert-caption"><span class="alert-level" :data-level="item.severity">{{ item.severity }}</span>
              <span>{{ item.project }} · {{ item.target_group }}</span>
            </div>
            <strong>{{ item.summary }}</strong>
            <dl v-if="item.owner || item.stage || item.impact" class="alert-context">
              <template v-if="item.owner">
                <dt>责任人</dt>
                <dd>{{ item.owner }}</dd>
              </template>
              <template v-if="item.stage">
                <dt>故障环节</dt>
                <dd>{{ item.stage }}</dd>
              </template>
              <template v-if="item.impact">
                <dt>影响范围</dt>
                <dd>{{ item.impact }}</dd>
              </template>
            </dl>
            <p>{{ item.next_step }}</p>
            <p class="hint">累计引用 {{ item.occurrences }} 条 · 首次 {{ formatTime(item.first_at) }} · 最近 {{ formatTime(item.latest_at) }}</p>
            <p v-if="item.recovered_at !== null" class="hint">人工确认恢复于 {{ formatTime(item.recovered_at) }}</p>
            <p v-else-if="item.due_at != null" class="hint">
              {{ item.severity === '严重' ? '下次续报' : '合并至' }} {{ formatTime(item.due_at) }} · 本轮新增引用 {{ item.pending_count }} 条
            </p>
            <div class="alert-actions">
              <button v-if="item.analysis_id" type="button" class="evidence-link" :disabled="!canOpenAnalysis"
                @click="emit('open-analysis', item.analysis_id, caseFinding(item))">
                {{ caseFinding(item) ? '查看异常 ' + caseFinding(item) : '查看分析' }}
              </button>
              <button v-if="item.recovered_at === null" type="button" class="secondary" :disabled="busy" @click="recover(item)">确认已恢复</button>
            </div>
          </li>
        </ul>
      </div>
    </div>
    <p v-if="message" class="notice" role="status">{{ message }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <details v-if="state" class="alert-history">
      <summary>查看最近发送记录（{{ state.deliveries.length }}）</summary>
      <p v-if="!state.deliveries.length" class="hint">暂无发送记录。</p>
      <ul v-else class="alert-list">
        <li v-for="item in state.deliveries" :key="item.id">
          <div class="delivery-row">
            <strong>{{ kinds[item.kind] }} · {{ statuses[item.status] }}</strong>
            <span>{{ item.target_group }} · {{ formatTime(item.attempted_at ?? item.created_at) }}<template v-if="item.attempts"> · 尝试 {{ item.attempts }} 次</template></span>
            <button v-if="item.status === 'failed' && item.current_target && state.enabled && !state.problem &&
              (item.kind === 'recovery' || !recovered.some(entry => entry.id === item.case_id))"
              type="button" class="secondary" :disabled="busy" @click="retry(item)">重新发送</button>
          </div>
          <p v-if="item.error" class="error">{{ item.error }}</p>
        </li>
      </ul>
    </details>
  </section>
</template>

<style scoped>
#auto-alerts { margin-top: 20px; }
.alert-layout { display: grid; grid-template-columns: minmax(200px, .8fr) minmax(0, 1.2fr); gap: 24px; }
fieldset { padding: 0; margin: 0; border: 0; min-width: 0; }
.alert-timing { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 12px; }
.alert-digest-time { grid-column: 1 / -1; }
.alert-records { min-width: 0; background: var(--surface-soft); border-radius: 11px; padding: 14px; }
.alert-tabs, .alert-actions, .delivery-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px 14px; }
.alert-tabs { gap: 6px; }
.alert-tabs button:not([aria-pressed="true"]):hover { background: var(--surface); }
.alert-list { display: grid; gap: 8px; list-style: none; padding: 0; margin: 10px 0 0; }
.alert-records .alert-list { max-height: 420px; overflow-y: auto; padding: 4px; margin-inline: -4px; }
.alert-list li { padding: 12px 14px; background: var(--surface-soft); border-radius: 9px; overflow-wrap: anywhere; }
.alert-records .alert-list li { background: var(--surface); }
.alert-list p { margin-block: 6px; font-size: 13px; }
.alert-context { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: 2px 10px; margin: 6px 0; font-size: 13px; }
.alert-context dt { color: var(--muted); }
.alert-context dd { margin: 0; }
.alert-caption { display: flex; flex-wrap: wrap; gap: 8px; color: var(--muted); font-size: 12px; margin-bottom: 5px; }
.alert-level { font-weight: 650; color: var(--blue); }
.alert-level[data-level="严重"] { color: var(--red); }
.alert-level[data-level="一般"] { color: var(--amber); }
.evidence-link { border: 0; background: transparent; padding: 4px 0; color: var(--blue); text-decoration: underline; }
.alert-history { margin-top: 18px; }
.alert-history summary { font-weight: 650; }
.delivery-row span { color: var(--muted); font-size: 13px; }
button:focus-visible { outline: 2px solid var(--blue); outline-offset: 3px; }
@media (max-width: 760px) {
  .alert-layout { grid-template-columns: minmax(0, 1fr); gap: 14px; }
}
</style>
