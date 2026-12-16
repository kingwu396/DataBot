<script setup>
import { ref, watch } from 'vue'
import PrivacyWarning from './PrivacyWarning.vue'

const props = defineProps({ jobId: {type:String, required:true}, request: {type:Function, required:true}, settingsVersion:Number })
const url = `/api/analyses/${props.jobId}/feishu`
const redact = ref(true), preview = ref(null), records = ref([])
const profiles = ref([]), profileId = ref('')
const opened = ref(false), preparing = ref(false), loadingProfiles = ref(false), sending = ref(false)
const message = ref(''), error = ref(''), historyError = ref('')
let sequence = 0
let profileSequence = 0
const labels = {sent:'已发送', partial:'部分已发送', failed:'失败', unknown:'送达待确认', sending:'发送中'}
const date = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', month:'numeric', day:'numeric', hour:'2-digit', minute:'2-digit', hourCycle:'h23'})

function post(path, payload) {
  return props.request(`${url}/${path}`, {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload),
  })
}

async function reloadHistory() {
  try { records.value = await props.request(`${url}/history`); historyError.value = '' }
  catch { historyError.value = '无法刷新飞书发送记录。' }
}

async function refreshPreview() {
  const current = ++sequence
  preparing.value = false; preview.value = null; error.value = ''
  if (profiles.value.length && !profileId.value) return
  preparing.value = true
  try {
    const value = await post('preview', {redact:redact.value, profile_id:profileId.value || null})
    if (current === sequence) preview.value = value
  } catch (exc) { if (current === sequence) error.value = exc.message }
  finally { if (current === sequence) preparing.value = false }
}

async function loadDestinations() {
  const current = ++profileSequence
  sequence++
  loadingProfiles.value = true; preparing.value = false; preview.value = null; error.value = ''
  try {
    const value = await props.request('/api/feishu/settings')
    if (current !== profileSequence) return
    profiles.value = value.profiles
    if (!profiles.value.some(profile => profile.id === profileId.value)) {
      profileId.value = profiles.value.length === 1 ? profiles.value[0].id : ''
    }
    await refreshPreview()
  } catch (exc) { if (current === profileSequence) error.value = exc.message }
  finally { if (current === profileSequence) loadingProfiles.value = false }
}

function toggle(event) {
  opened.value = event.target.open
  if (opened.value && !sending.value) { loadDestinations(); reloadHistory() }
}

function changePreview() {
  message.value = ''
  if (opened.value && !loadingProfiles.value) refreshPreview()
}

watch(redact, changePreview)
watch(() => props.settingsVersion, () => { if (opened.value) loadDestinations() })

async function send() {
  if (!preview.value?.configured || !preview.value.messages.length || preparing.value || loadingProfiles.value || sending.value) return
  if (!window.confirm(`立即发送预览中的 ${preview.value.messages.length} 条消息到「${preview.value.group}」？`)) return
  sending.value = true; message.value = ''; error.value = ''
  try {
    const result = await post('send', {redact:redact.value, profile_id:preview.value.profile_id, preview_id:preview.value.preview_id})
    if (result.status === 'sent') message.value = `飞书已接收 ${result.sent} 条消息。`
    else error.value = result.error || '送达状态未确认，请先检查飞书会话。'
  } catch (exc) { error.value = exc.message }
  finally { sending.value = false; await reloadHistory() }
}
</script>

<template>
  <details open class="feishu-send result-details" @toggle="toggle">
    <summary>预览并发送到飞书</summary>
    <div class="preview-body">
      <p class="hint">按自动告警格式发送本次结果。确认后立即发送一般告警和提示摘要。</p>
      <div v-if="profiles.length" class="target-select">
        <label for="feishu-send-profile">选择飞书发送配置</label>
        <select id="feishu-send-profile" v-model="profileId" :disabled="loadingProfiles || sending" @change="changePreview">
          <option value="" disabled>请选择发送目标</option>
          <option v-for="profile in profiles" :key="profile.id" :value="profile.id">{{ profile.name }}{{ profile.group === profile.name ? '' : `（${profile.group}）` }}</option>
        </select>
      </div>
      <p v-if="preview" class="target">发送目标 <strong>{{ preview.group || '尚未配置' }}</strong></p>
      <p v-if="preview && !preview.configured" class="hint">新增<a href="#feishu-settings">飞书机器人配置</a>后即可发送。</p>
      <label class="redact-choice"><input type="checkbox" v-model="redact" :disabled="sending || loadingProfiles">发送前脱敏</label>
      <PrivacyWarning v-if="!redact" destination="飞书接收方" notification />
      <p v-if="preparing || loadingProfiles" class="hint" role="status">{{ preparing ? '正在生成预览…' : '正在读取发送配置…' }}</p>
      <p v-else-if="preview?.configured && !preview.messages.length" class="hint">当前没有符合发送条件的告警。</p>
      <div v-if="preview" class="message-previews" aria-label="飞书消息预览">
        <pre v-for="(text, index) in preview.messages" :key="index" class="message-preview">{{ text }}</pre>
      </div>
      <div class="send-actions">
        <button class="primary" type="button" :disabled="!preview?.configured || !preview.messages.length || preparing || loadingProfiles || sending" @click="send">{{ sending ? '发送中…' : preview ? `立即发送 ${preview.messages.length} 条到飞书` : '发送到飞书' }}</button>
        <button class="refresh-action" type="button" :disabled="preparing || loadingProfiles || sending" @click="loadDestinations">刷新预览</button>
      </div>
      <p v-if="message" class="notice" role="status">{{ message }}</p>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <p v-if="historyError" class="error" role="status">{{ historyError }}</p>
      <details v-if="records.length" class="result-details delivery-history">
        <summary>查看飞书发送记录（{{ records.length }}）</summary>
        <ul>
          <li v-for="record in records" :key="record.id">
            {{ date.format(new Date(record.created_at)) }} · {{ record.target_group }} · {{ labels[record.status] }}
            <span v-if="record.error" class="error">{{ record.error }}</span>
          </li>
        </ul>
      </details>
    </div>
  </details>
</template>

<style scoped>
.preview-body { padding: 12px 0 4px; }
.target-select { margin-bottom: 12px; }
.target { margin: 0; font-size: 13px; color: var(--muted); }
.target strong { margin-left: 8px; color: var(--ink); }
.preview-body .redact-choice { margin: 12px 0; }
.message-previews { max-height: 28rem; overflow: auto; }
.message-preview { font: inherit; font-size: 13px; line-height: 1.65; white-space: pre-wrap; overflow-wrap: anywhere; }
.send-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.refresh-action { border: 0; background: transparent; color: var(--blue); padding: 8px 4px; font-size: 13px; }
.refresh-action:disabled { opacity: .5; }
.delivery-history ul { padding-left: 20px; font-size: 13px; }
.delivery-history li { margin: 8px 0; }
</style>
