<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'
import SegmentCoverage from './SegmentCoverage.vue'
import RecognitionCoverage from './RecognitionCoverage.vue'
import InspectionSchedule from './InspectionSchedule.vue'
import DailyBackups from './DailyBackups.vue'
import FeishuSettings from './FeishuSettings.vue'
import FeishuSend from './FeishuSend.vue'
import AutoAlerts from './AutoAlerts.vue'
const logs = ref([]), selected = ref(''), file = ref(null), source = ref('existing')
const incremental = ref(false)
const job = ref(null), history = ref([]), error = ref(''), busy = ref(false)
const stopRequested = ref(false)
const activeStatuses = ['pending', 'running', 'recognizing', 'analyzing', 'rewriting', 'backing_up', 'stopping']
const statusLabels = {completed:'已完成', partial:'部分识别', failed:'失败', cancelled:'已停止', stopping:'正在停止'}
const linkedFinding = ref('')
const linkedIssue = computed(() => job.value?.result?.agents?.recognition?.findings?.find(item => item.id === linkedFinding.value))
const failureTitle = computed(() => ({
  backing_up: '异常证据备份未完成',
  verifying: '巡检位置未确认',
})[job.value?.result?.failure_stage] || '分析未完成')
const historyTab = ref('completed'), selectedHistory = ref([]), historyMessage = ref(''), deleting = ref(false)
const groups = [{id:'completed',label:'分析成功'}, {id:'partial',label:'部分识别'}, {id:'failed',label:'分析失败'}, {id:'cancelled',label:'已停止'}, {id:'active',label:'进行中'}]
const groupOf = item => activeStatuses.includes(item.status) ? 'active' : item.status
const visibleHistory = computed(() => history.value.filter(item => groupOf(item) === historyTab.value))
const allVisibleSelected = computed(() => visibleHistory.value.length > 0 && visibleHistory.value.every(item => selectedHistory.value.includes(item.id)))
const analysisHtml = computed(() => DOMPurify.sanitize(marked.parse(job.value?.result?.agents?.presentation || job.value?.result?.agents?.analysis || ''), { FORBID_TAGS: ['img', 'style'] }))
const originalAnalysisHtml = computed(() => DOMPurify.sanitize(marked.parse(job.value?.result?.agents?.analysis || ''), { FORBID_TAGS: ['img', 'style'] }))
const settings = ref({provider:'openai', profiles:{ollama:{base_url:'http://127.0.0.1:11434',model:''},openai:{base_url:'https://api.openai.com/v1',model:''}}, redact:true, rewrite:false, api_key:'', has_api_key:false})
const settingsMessage = ref(''), saving = ref(false), testing = ref(false), testMessage = ref('')
const models = ref([]), loadingModels = ref(false), modelsMessage = ref('')
let modelsRequestId = 0
const savedSettings = ref('')
const feishuSettingsVersion = ref(0)
const savedRemoteUrl = ref('')
const keyPlaceholder = computed(() => settings.value.has_api_key && settings.value.profiles.openai.base_url.replace(/\/+$/, '') === savedRemoteUrl.value
  ? '已保存，留空保持不变' : '按当前服务要求填写')
const configSnapshot = () => JSON.stringify([settings.value.provider,settings.value.profiles,settings.value.redact,settings.value.rewrite])
const hasUnsavedSettings = computed(() => configSnapshot() !== savedSettings.value || !!settings.value.api_key)
let timer
const size = n => n >= 1048576 ? `${(n/1048576).toFixed(1)} MiB` : `${(n/1024).toFixed(1)} KiB`
async function api(url, opts) {
  const res = await fetch(url, opts)
  const body = await res.json()
  if (!res.ok) throw new Error(body.detail || '请求失败，请稍后重试')
  return body
}
async function refreshHistory() { history.value = await api('/api/analyses') }
async function refreshScheduledHistory() {
  try { await refreshHistory() }
  catch { historyMessage.value = '无法更新最近分析，请检查后端。' }
}
function changeHistoryTab(id) { historyTab.value = id; selectedHistory.value = []; historyMessage.value = '' }
function selectVisible(event) { selectedHistory.value = event.target.checked ? visibleHistory.value.map(item => item.id) : [] }
async function deleteHistory(ids) {
  if (!ids.length || deleting.value) return
  if (!window.confirm(`确定清理 ${ids.length} 条历史记录？普通记录将永久删除，飞书消息或待发告警关联的结果将归档。`)) return
  deleting.value = true; historyMessage.value = ''
  try {
    const {deleted, archived} = await api('/api/analyses/delete', {
      method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ids})
    })
    if (job.value && ids.includes(job.value.id)) job.value = null
    selectedHistory.value = []
    await refreshHistory()
    const changes = []
    if (deleted) changes.push(`已删除 ${deleted} 条普通记录`)
    if (archived) changes.push(`已归档 ${archived} 条告警相关记录，原链接仍可打开`)
    historyMessage.value = changes.join('，') + '。'
  } catch (e) { historyMessage.value = e.message; await refreshHistory() }
  finally { deleting.value = false }
}
async function poll(id) {
  try {
    job.value = await api(`/api/analyses/${id}`)
    if (activeStatuses.includes(job.value.status)) timer = setTimeout(() => poll(id), 1000)
    else {
      busy.value = false; stopRequested.value = false
      if (job.value.status === 'cancelled') changeHistoryTab('cancelled')
      await refreshHistory()
    }
  } catch (e) { error.value = e.message; busy.value = false; stopRequested.value = false }
}
async function start() {
  error.value = ''
  if (hasUnsavedSettings.value) { error.value = '请先保存模型配置。'; return }
  if (source.value === 'existing' && !selected.value || source.value === 'upload' && !file.value) { error.value = '请先选择一份日志。'; return }
  busy.value = true; job.value = null
  try {
    let task
    if (source.value === 'existing') task = await api('/api/analyze', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({filename:selected.value, incremental:incremental.value})})
    else { const form = new FormData(); form.append('file', file.value); task = await api('/api/upload', {method:'POST', body:form}) }
    await poll(task.id)
  } catch (e) { error.value = e.message; busy.value = false }
}
function showHistory(item) {
  if (busy.value) return
  linkedFinding.value = ''
  if (activeStatuses.includes(item.status)) { showScheduled(item.id); return }
  job.value = item; error.value = ''
}
async function stopAnalysis() {
  if (!job.value || !activeStatuses.includes(job.value.status) || stopRequested.value || job.value.status === 'stopping') return
  stopRequested.value = true; error.value = ''
  try {
    await api(`/api/analyses/${job.value.id}/stop`, {method:'POST'})
  } catch (e) {
    error.value = e.message; stopRequested.value = false
  }
}
async function showScheduled(id) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  document.getElementById('analysis-result')?.scrollIntoView()
  await poll(id)
}
watch(() => [settings.value.provider, settings.value.profiles[settings.value.provider].base_url, settings.value.api_key], () => {
  modelsRequestId++; models.value = []; modelsMessage.value = ''; loadingModels.value = false
})
function changeProvider() { settingsMessage.value = '修改后请保存配置。'; testMessage.value = '' }
function selectModel(event) { if (event.target.value) settings.value.profiles[settings.value.provider].model = event.target.value }
async function fetchModels() {
  const requestId = ++modelsRequestId
  models.value = []; modelsMessage.value = ''; loadingModels.value = true
  try {
    const result = await api('/api/settings/models', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({provider:settings.value.provider, base_url:settings.value.profiles[settings.value.provider].base_url, api_key:settings.value.api_key || null})})
    if (requestId !== modelsRequestId) return
    models.value = result.models
    modelsMessage.value = result.models.length ? `获取到 ${result.models.length} 个模型，请在下拉列表中选择。` : '未获取到可用模型，请手动输入模型名称。'
  } catch (e) { if (requestId === modelsRequestId) modelsMessage.value = e.message }
  finally { if (requestId === modelsRequestId) loadingModels.value = false }
}
async function saveSettings() {
  saving.value = true; settingsMessage.value = ''
  try {
    const saved = await api('/api/settings', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify(settings.value)})
    applyModelSettings(saved); settingsMessage.value = '模型配置已保存。'
  } catch (e) { settingsMessage.value = e.message } finally { saving.value = false }
}
async function testConnection() {
  if (hasUnsavedSettings.value) { testMessage.value = '请先保存模型配置。'; return }
  testing.value = true; testMessage.value = ''
  try { await api('/api/settings/test', {method:'POST'}); testMessage.value = '连接成功，模型已响应。' }
  catch (e) { testMessage.value = e.message } finally { testing.value = false }
}
function applyModelSettings(saved) {
  settings.value = {...saved, api_key:''}
  savedSettings.value = configSnapshot()
  savedRemoteUrl.value = saved.profiles.openai.base_url.replace(/\/+$/, '')
}
onMounted(async () => {
  try {
    logs.value = await api('/api/logs')
    if (logs.value.length) selected.value = logs.value[0].name
    applyModelSettings(await api('/api/settings'))
    await refreshHistory()
    const params = new URLSearchParams(window.location.search)
    const analysis = params.get('analysis')
    if (analysis && /^[0-9a-f]{32}$/.test(analysis)) {
      linkedFinding.value = params.get('finding') || ''
      await showScheduled(analysis)
    } else {
      const active = history.value.find(item => activeStatuses.includes(item.status))
      if (active) await showScheduled(active.id)
    }
  } catch (e) { error.value = '无法连接本地服务，请检查启动脚本。' }
})
onUnmounted(() => clearTimeout(timer))
</script>
<template>
  <div class="shell">
    <header><div class="brand"><span class="mark">D</span><div><strong>DataBot</strong><span>日志分析工作台</span></div></div><span class="status"><i></i>本地演示</span></header>
    <main>
      <div class="intro"><div><p class="eyebrow">日志巡检</p><h1>让日志中的问题<br>更容易被看见。</h1><p class="lead">选择日志，使用两个 Agent 识别和分析异常。</p></div><div class="step-note"><span>分析流程</span><strong>识别 → 分析</strong><p>结果保存在本机，可手动发送到飞书。</p></div></div>
      <section class="panel model-panel"><div class="section-title"><div><span class="number">01</span><h2>模型配置</h2></div><p>两个 Agent 使用同一配置</p></div>
        <div class="settings-grid"><div><label for="provider">接入方式</label><select id="provider" v-model="settings.provider" @change="changeProvider"><option value="openai">外部 OpenAI 兼容 API</option><option value="ollama">本机 Ollama</option></select></div><div><label for="base">服务地址</label><input id="base" v-model.trim="settings.profiles[settings.provider].base_url" placeholder="模型服务地址"></div><div><label for="model">模型名称</label><input id="model" v-model.trim="settings.profiles[settings.provider].model" :placeholder="settings.provider === 'ollama' ? '例如 qwen3.5:35b-a3b' : '选择或手动填写模型名称'"><div class="model-list-control"><select aria-label="可用模型" :disabled="!models.length" :value="models.includes(settings.profiles[settings.provider].model) ? settings.profiles[settings.provider].model : ''" @change="selectModel"><option value="">{{models.length ? '选择模型' : '请先获取模型'}}</option><option v-for="model in models" :key="model" :value="model">{{model}}</option></select><button class="secondary" type="button" :disabled="loadingModels || busy || saving || testing" @click="fetchModels">{{loadingModels ? '获取中…' : '获取模型'}}</button></div><p v-if="modelsMessage" class="hint" role="status">{{modelsMessage}}</p></div><div v-if="settings.provider==='openai'"><label for="key">API 密钥</label><input id="key" v-model="settings.api_key" type="password" :placeholder="keyPlaceholder"></div></div>
        <label class="redact-choice"><input type="checkbox" v-model="settings.redact">发送给模型前脱敏</label><label class="redact-choice"><input type="checkbox" v-model="settings.rewrite">额外调用模型整理表达（增加耗时，默认关闭）</label><p class="hint">{{settings.redact ? '脱敏规则可能无法覆盖所有敏感信息。' : '已关闭脱敏，日志内容将发送给所选模型服务。'}} 远程 API 密钥以本机受限权限文件保存。切换接入方式不会覆盖另一套配置。</p><button class="secondary" :disabled="saving || busy || testing" @click="saveSettings">{{saving ? '保存中…' : '保存配置'}}</button> <button class="secondary" :disabled="saving || busy || testing" @click="testConnection">{{testing ? '测试中…' : '测试连接'}}</button><p class="hint">测试连接只发送简短测试文本，不发送日志；远程服务可能产生调用费用。</p><span v-if="settingsMessage" class="settings-message" role="status">{{settingsMessage}}</span><span v-if="testMessage" class="settings-message" role="status">{{testMessage}}</span>
      </section>
      <FeishuSettings :request="api" @saved="feishuSettingsVersion++" />
      <AutoAlerts :request="api" :settings-version="feishuSettingsVersion"
        :can-open-analysis="!busy" @open-analysis="showScheduled" />
      <div class="layout">
        <section class="panel input-panel"><div class="section-title"><div><span class="number">02</span><h2>选择日志</h2></div><p>每次分析一份文件</p></div>
          <div class="tabs"><button :class="{active:source==='existing'}" @click="source='existing'">现有日志</button><button :class="{active:source==='upload'}" @click="source='upload'">上传文件</button></div>
          <div v-if="source==='existing'"><label for="log">选择 predict 目录中的日志</label><select id="log" v-model="selected"><option v-if="!logs.length" value="">未找到日志</option><option v-for="item in logs" :key="item.name" :value="item.name">{{item.name}}　·　{{size(item.size)}}</option></select><p class="hint">直接读取原始文件，不修改文件内容。</p></div>
          <div v-else><label for="file">选择 .log 或 .txt 文件</label><input id="file" type="file" accept=".log,.txt,text/plain" @change="file=$event.target.files[0]"><p class="hint">上传后在本机分析，最大支持 300 MiB。</p></div>
          <p class="hint">系统自动选择读法。重复内容多时合并分析，其他情况逐段读原文。增量巡检只看本轮新增或待重试的内容。</p>
          <label v-if="source==='existing'" class="redact-choice"><input type="checkbox" v-model="incremental" :disabled="busy">增量巡检</label>
          <p v-if="source==='existing' && incremental" class="hint">首次从头读取，之后处理新增日志。失败的范围会在下次完整重跑。</p>
          <button class="primary" :disabled="busy" @click="start">{{busy ? '正在分析…' : source==='existing' && incremental ? '开始巡检' : '开始分析'}}</button><p v-if="error" class="error" role="alert">{{error}}</p>
        </section>
        <section id="analysis-result" class="panel result-panel"><div class="section-title"><div><span class="number">03</span><h2>分析结果</h2></div><p v-if="job">{{job.filename}}<span v-if="job.trigger === 'scheduled'">　定时巡检</span></p></div>
          <p v-if="job?.archived" class="hint">这条结果已从最近分析移出，可通过原链接查看和下载证据。</p>
          <div v-if="linkedFinding && job?.result?.agents" class="example">
            <template v-if="linkedIssue">
              <strong>{{linkedIssue.id}} · {{linkedIssue.summary}}</strong>
              <p class="hint">{{linkedIssue.severity}} · 告警关联的日志证据</p>
              <p v-if="linkedIssue.severity_note">{{linkedIssue.severity_note}}</p>
              <pre>{{linkedIssue.evidence}}</pre>
              <a v-if="linkedIssue.evidence_verified && job.result.evidence_backup?.status === 'completed'"
                :href="`/api/analyses/${job.id}/findings/${linkedIssue.id}/evidence`">下载此异常的证据 ZIP</a>
            </template>
            <p v-else class="hint">该异常在这条分析记录中不存在。</p>
          </div>
          <div v-if="job?.result?.inspection" class="hint">
            <p v-if="job.result.inspection.reset_reason">{{job.result.inspection.reset_reason}}，本轮从文件开头读取。</p>
            <p v-if="!job.result.inspection.no_new_data">{{job.result.inspection.retry ? '重试范围' : '本轮增量范围'}}为原文第 {{job.result.inspection.first_line.toLocaleString()}}～{{job.result.inspection.last_line.toLocaleString()}} 行。<span v-if="['partial', 'failed'].includes(job.status)">读取位置已保留。</span></p>
            <p v-if="job.status==='failed' && job.result.evidence_backup?.status==='completed'"><a :href="`/api/analyses/${job.id}/evidence`">下载已备份的原文证据 ZIP</a></p>
          </div>
          <div v-if="!job" class="empty"><div class="empty-icon">⌁</div><strong>选择日志，开始第一次分析</strong><p>完成后将在这里显示异常统计与日志片段。</p></div>
          <div v-else-if="job.result?.inspection?.no_new_data" class="empty"><strong>暂无新增完整日志行</strong><p>下一次巡检会从已记录的位置继续。</p></div>
          <div v-else-if="activeStatuses.includes(job.status)" class="empty"><div class="spinner"></div><strong>{{stopRequested || job.status==='stopping' ? '正在停止分析…' : job.status==='recognizing' ? '异常识别 Agent 正在识别' : job.status==='analyzing' ? '问题分析 Agent 正在分析' : job.status==='rewriting' ? '正在整理分析结果' : job.status==='backing_up' ? '正在备份异常证据' : '正在扫描日志'}}</strong><RecognitionCoverage v-if="job.result?.recognition_progress" :recognition="job.result.recognition_progress" :format-size="size" /><button class="secondary" type="button" :disabled="stopRequested || job.status==='stopping'" @click="stopAnalysis">停止分析</button></div>
          <div v-else-if="job.status==='failed' || job.status==='cancelled'"><strong>{{job.status==='cancelled' ? '分析已停止' : failureTitle}}</strong><p class="error">{{job.error}}</p><details v-if="job.result?.agents?.analysis" class="result-details"><summary>查看已完成的问题分析</summary><div class="analysis-markdown" v-html="originalAnalysisHtml"></div></details><RecognitionCoverage v-if="job.result?.recognition_progress" :recognition="job.result.recognition_progress" :format-size="size" /><details v-if="job.result?.recognition_progress?.findings?.length" class="result-details"><summary>查看已识别的发现（{{job.result.recognition_progress.findings.length}} 条）</summary><div v-for="(finding, index) in job.result.recognition_progress.findings" :key="index" class="example"><strong><span v-if="finding.id">{{finding.id}} · </span>{{finding.summary}}</strong><p class="hint">{{finding.severity}} · {{finding.evidence_verified ? '引文可定位，判断仍需核查' : '证据待定位'}}<span v-if="finding.line != null"> · 第 {{finding.line}} 行</span></p><p v-if="finding.lines?.length > 1" class="hint">关联日志行：{{finding.lines.join('、')}}</p><pre>{{finding.evidence}}</pre><small v-if="finding.evidence_truncated">引文展示已截短，所引用的完整行号见上方。</small></div></details><SegmentCoverage v-if="job.result?.recognition_progress" :recognition="job.result.recognition_progress" /></div>
          <div v-else-if="job.result"><div class="result-meta">{{job.status==='partial' ? '部分识别，未覆盖全部日志' : job.result.agents ? '分析已完成' : '规则扫描记录'}} <span>{{job.elapsed}} 秒</span></div><div class="metrics"><div><span>日志记录</span><strong>{{job.result.counts.records.toLocaleString()}}</strong></div><div><span>错误记录</span><strong>{{job.result.counts.error.toLocaleString()}}</strong></div><div><span>警告记录</span><strong>{{job.result.counts.warning.toLocaleString()}}</strong></div></div><p class="hint">规则统计可能重叠；本地展示的片段可能含敏感信息。</p>
            <template v-if="job.result.agents">
              <p v-if="job.result.automatic_selection" class="hint">
                <template v-if="job.result.local_summary?.raw_input_bytes">
                  已自动选择{{job.result.agents.recognition.mode === 'summary' ? '摘要' : '逐段'}}分析。
                  首轮输入估算为逐段 {{size(job.result.local_summary.raw_input_bytes)}}，摘要 {{size(job.result.local_summary.summary_input_bytes)}}。
                </template>
                <template v-else>本轮记录少或没有可合并的重复记录，已自动选择逐段分析。</template>
              </p>
              <RecognitionCoverage :recognition="job.result.agents.recognition" :format-size="size" />
              <p v-if="job.result.evidence_backup?.status === 'completed'" class="hint">
                已备份 {{job.result.evidence_backup.records}} 条原始证据记录<span v-if="job.result.evidence_backup.verified_records">，已逐条核对</span>。
                <a :href="`/api/analyses/${job.id}/evidence`">下载证据 ZIP</a>（包含原文）
              </p>
              <p v-else-if="job.result.evidence_backup?.status === 'empty'" class="hint">本次没有需要备份的证据。</p>
              <p v-if="job.result.agents.recognition.note" class="error">{{job.result.agents.recognition.note}}</p>
              <SegmentCoverage :recognition="job.result.agents.recognition" />
              <h3>问题分析 Agent <span v-if="job.result.agents.analysis_elapsed != null">· {{job.result.agents.analysis_elapsed}} 秒</span></h3>
              <p v-if="job.result.agents.presentation_status === 'failed' || job.result.agents.presentation_status === 'skipped'" class="hint">表达优化未完成，当前显示原始分析结果。</p>
              <p v-if="job.result.agents.presentation" class="hint">以下内容由模型整理，请结合原始分析和日志核查。</p>
              <p v-if="job.result.agents.not_analyzed_findings" class="hint">本次详细分析未覆盖全部线索，另 {{job.result.agents.not_analyzed_findings}} 条可在识别结果中查看。</p>
              <div v-if="job.result.agents.brief?.length">
                <h3>建议先查这些问题</h3>
                <div v-for="item in job.result.agents.brief" :key="item.id" class="example">
                  <strong><span v-if="item.severity === '严重'" class="error">【严重】</span>{{item.id}} · {{item.summary}}</strong>
                  <p v-if="item.stage" class="hint">疑似环节 · {{item.stage}}</p>
                  <p v-if="item.review_status" class="hint">原文复核 · {{item.review_status}}</p>
                  <p>{{item.next_step}}</p>
                  <p v-if="item.check_result">{{item.check_result}}</p>
                  <template v-if="job.result.evidence_backup?.status === 'completed'">
                    <a :href="`/api/analyses/${job.id}/findings/${item.id}/evidence`">下载 {{item.id}} 原文</a>
                    <details v-if="item.related_ids?.length">
                      <summary>查看 {{item.related_ids.length}} 条同类证据</summary>
                      <ul>
                        <li v-for="id in item.related_ids" :key="id">
                          <a :href="`/api/analyses/${job.id}/findings/${id}/evidence`">下载 {{id}} 原文</a>
                        </li>
                      </ul>
                    </details>
                    <details v-if="item.related_issues?.length">
                      <summary>查看相同任务标识的关联线索</summary>
                      <ul>
                        <li v-for="relation in item.related_issues" :key="relation.finding_id">
                          <a :href="`/api/analyses/${job.id}/findings/${relation.finding_id}/evidence`">下载 {{relation.finding_id}}（第 {{relation.line}} 行）</a>
                          · {{relation.reason}}
                        </li>
                      </ul>
                    </details>
                  </template>
                </div>
              </div>
              <FeishuSend v-if="job.status==='completed' && !job.archived && job.result.evidence_backup?.status === 'completed'" :key="job.id"
                :job-id="job.id" :request="api" :settings-version="feishuSettingsVersion" />
              <details><summary>查看完整问题分析和下一步操作</summary><div class="analysis-markdown" v-html="analysisHtml"></div></details>
              <details v-if="job.result.agents.raw_analysis"><summary>查看模型原始返回</summary><pre>{{job.result.agents.raw_analysis}}</pre></details>
              <details v-if="job.result.agents.presentation" class="result-details">
                <summary>查看原始分析结果</summary>
                <div class="analysis-markdown" v-html="originalAnalysisHtml"></div>
              </details>
              <details class="result-details">
                <summary>查看异常识别 Agent 的发现（{{job.result.agents.recognition.findings.length}} 条）</summary>
                <p class="hint"><span v-if="job.result.agents.recognition.elapsed != null">识别耗时 {{job.result.agents.recognition.elapsed}} 秒。</span><span v-if="job.result.agents.recognition.note">{{job.result.agents.recognition.note}}。</span><span v-if="job.result.agents.recognition.omitted_findings">另有 {{job.result.agents.recognition.omitted_findings}} 条识别结果未纳入后续分析。</span></p>
                <p v-if="!job.result.agents.recognition.findings.length" class="hint">已处理范围内未识别到异常。</p>
                <div v-for="finding in job.result.agents.recognition.findings" :key="finding.id" class="example">
                  <p v-if="finding.severity_note" class="hint">{{finding.severity_note}}</p>
                  <details v-if="finding.source_ids?.length" class="hint">
                    <summary>查看 {{finding.source_ids.length}} 条来源编号</summary>
                    <p>{{finding.source_ids.join('、')}}</p>
                  </details>
                  <strong><span v-if="finding.id">{{finding.id}} · </span>{{finding.summary}}</strong><p class="hint">{{finding.severity}} · <template v-if="finding.business_observation">原文核对</template><template v-else>{{job.result.agents.recognition.mode === 'summary' ? '摘要批次' : '片段'}} {{finding.chunk}}</template> · {{finding.evidence_verified ? '引文可定位，判断仍需核查' : '证据待定位'}}<span v-if="finding.line != null"> · 第 {{finding.line}} 行</span><span v-if="finding.error_record_count > 0"> · 引用的报错记录 {{finding.error_record_count}} 条</span><span v-if="finding.occurrences > 1"> · 引用原始记录 {{finding.occurrences}} 条</span><span v-if="finding.represented_records > finding.occurrences"> · 所引摘要组含 {{finding.represented_records.toLocaleString()}} 条日志</span></p><p v-if="finding.lines?.length > 1" class="hint">关联日志行：{{finding.lines.join('、')}}</p><pre>{{finding.evidence}}</pre><small v-if="finding.evidence_truncated">引文展示已截短，所引用的完整行号见上方。</small></div>
              </details>
            </template>
            <details class="result-details">
              <summary>查看规则扫描片段（{{job.result.examples.length}} 条）</summary>
              <p v-if="!job.result.examples.length" class="hint">未发现符合当前规则的错误或警告，不代表业务一定正常。</p>
              <div v-for="(item, index) in job.result.examples" :key="index" class="example"><div><span :class="item.type==='错误'?'badge error-badge':'badge'">{{item.type}}</span><span>第 {{item.line}} 行<span v-if="item.exception"> · {{item.exception}}</span></span></div><pre>{{item.excerpt}}</pre><small v-if="item.truncated">片段已截断</small></div>
            </details>
          </div>
        </section>
      </div>
      <InspectionSchedule :logs="logs" :request="api" :busy="busy" :model-unsaved="hasUnsavedSettings"
        @open-result="showScheduled" @run-changed="refreshScheduledHistory" />
      <DailyBackups :request="api" />
      <section class="history"><div class="section-title"><div><span class="number">04</span><h2>最近分析</h2></div><p>保存在本机，最多显示 50 条</p></div>
        <div class="tabs history-tabs" role="tablist" aria-label="按分析状态查看记录"><button v-for="group in groups" :key="group.id" role="tab" :aria-selected="historyTab === group.id" :class="{active:historyTab === group.id}" @click="changeHistoryTab(group.id)">{{group.label}}（{{history.filter(item => groupOf(item) === group.id).length}}）</button></div>
        <p class="hint">按分析任务的完成状态分类；成功不代表日志没有异常。删除记录不会删除原始日志。</p>
        <div v-if="visibleHistory.length && historyTab !== 'active'" class="history-actions"><label><input type="checkbox" :checked="allVisibleSelected" @change="selectVisible"> 全选当前分类</label><button class="delete-button" :disabled="!selectedHistory.length || deleting" @click="deleteHistory(selectedHistory)">删除所选（{{selectedHistory.length}}）</button></div>
        <p v-if="historyMessage" class="hint" role="status">{{historyMessage}}</p><p v-if="!visibleHistory.length" class="hint">当前分类暂无记录。</p>
        <div v-else class="history-list"><div v-for="item in visibleHistory" :key="item.id" class="history-row"><input v-if="historyTab !== 'active'" type="checkbox" v-model="selectedHistory" :value="item.id" :aria-label="`选择 ${item.filename} ${new Date(item.created_at).toLocaleString('zh-CN')}`"><button class="history-open" @click="showHistory(item)"><span>{{item.filename}}</span><span><template v-if="item.trigger === 'scheduled'">定时巡检　·　</template>{{new Date(item.created_at).toLocaleString('zh-CN')}}　 ·　 {{statusLabels[item.status] || '进行中'}}</span></button><button v-if="historyTab !== 'active'" class="delete-button" :disabled="deleting" :aria-label="`删除 ${item.filename} ${new Date(item.created_at).toLocaleString('zh-CN')}`" @click="deleteHistory([item.id])">删除</button></div></div>
      </section>
    </main>
    <footer>DataBot · 本地日志分析演示</footer>
  </div>
</template>
