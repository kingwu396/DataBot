<script setup>
import { ref, computed, onMounted, onUnmounted, watch } from 'vue'
import {
  ScanText,
  History,
  CalendarClock,
  Bell,
  DatabaseBackup,
  Cpu,
  Send,
  Server,
  ChevronRight,
  PanelLeft,
  BookOpen,
  X,
  Menu,
  CalendarDays,
  Activity,
  ArrowLeft,
  CheckCircle2,
  CircleAlert,
  LoaderCircle,
  SlidersHorizontal,
} from '@lucide/vue'
import InspectionSchedule from './InspectionSchedule.vue'
import DailyBackups from './DailyBackups.vue'
import FeishuSettings from './FeishuSettings.vue'
import AutoAlerts from './AutoAlerts.vue'
import ModelSettings from './ModelSettings.vue'
import LogPicker from './LogPicker.vue'
import AnalysisReport from './AnalysisReport.vue'
import TaskList from './TaskList.vue'
import { activeStatuses, statusLabels, size } from './tasks'

const nav = [
  { id: 'analysis', name: '日志分析', icon: ScanText, desc: '选择一份日志，自动识别异常并生成排查建议。' },
  {
    id: 'history',
    name: '分析历史',
    icon: History,
    desc: '可查询最近 50 条记录。分析成功的日志中也可能存在异常。',
  },
  {
    id: 'schedule',
    name: '定时巡检',
    icon: CalendarClock,
    desc: '每天按北京时间增量检查指定文件，自动记录上次处理的位置。',
  },
  { id: 'alerts', name: '告警中心', icon: Bell, desc: '管理飞书自动通知，查看待处理问题并确认恢复。' },
  {
    id: 'backups',
    name: '数据备份',
    icon: DatabaseBackup,
    desc: '备份演示目录中的业务数据。异常日志证据可在分析结果中下载。',
  },
  { id: 'model', name: '模型配置', icon: Cpu, desc: '配置异常识别和问题分析使用的模型。' },
  { id: 'feishu-settings', name: '飞书机器人', icon: Send, desc: '管理群 Webhook 和企业自建应用的发送目标。' },
]
const groups = [
  { label: '工作台', items: nav.slice(0, 5) },
  { label: '系统配置', items: nav.slice(5) },
]
const modelForm = ref(),
  model = ref(null),
  version = ref(0)
const plan = ref(),
  alerts = ref(),
  backup = ref()
const pending = computed(() => alerts.value?.cases.filter((c) => c.recovered_at === null).length)
const services = computed(() => [
  {
    id: 'schedule',
    label: '定时巡检',
    icon: CalendarClock,
    state: plan.value,
    note: plan.value?.enabled ? '每天 ' + plan.value.run_time : '按计划检查新增日志',
  },
  {
    id: 'alerts',
    label: '自动告警',
    icon: Bell,
    state: alerts.value,
    note: alerts.value?.problem
      ? '请核对飞书配置'
      : pending.value
        ? pending.value + ' 条待处理'
        : '暂无待处理告警',
  },
  {
    id: 'backups',
    label: '每日备份',
    icon: DatabaseBackup,
    state: backup.value,
    note: backup.value?.enabled ? '每天 ' + backup.value.run_time : '备份原始业务数据',
  },
])
const logs = ref([]),
  items = ref([]),
  job = ref(null),
  finding = ref('')
const ready = ref(false),
  loading = ref(false),
  refreshing = ref(false),
  deleting = ref(false)
const busy = ref(false),
  stopRequested = ref(false),
  error = ref(''),
  offline = ref(false)
const page = ref('analysis'),
  collapsed = ref(false),
  mobile = ref(false),
  guide = ref()
const active = computed(() => nav.find((i) => i.id === page.value) || nav[0])
const reporting = computed(() => page.value === 'report')
const notice = ref(null)
const deleteDialog = ref(),
  toDelete = ref([])
const reportId = ref('')
function reportPath() {
  return 'report/' + reportId.value + (finding.value ? '/' + encodeURIComponent(finding.value) : '')
}
const today = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  month: 'long',
  year: 'numeric',
  day: 'numeric',
  weekday: 'long',
}).format(new Date())
let timer,
  toastTimer,
  retryTimer,
  historySequence = 0
function toast(text, warning = false) {
  clearTimeout(toastTimer)
  notice.value = { text, warning }
  toastTimer = setTimeout(() => (notice.value = null), 4500)
}
function navigate() {
  const [id, record, target = ''] = location.hash.slice(1).split('/')
  if (id === 'report' && /^[0-9a-f]{32}$/.test(record)) {
    page.value = 'report'
    if (busy.value && reportId.value && record !== reportId.value) {
      history.replaceState(null, '', '#' + reportPath())
      toast('请先等待当前分析完成，或停止后再查看其他记录。', true)
    } else if (!busy.value && job.value?.id !== record) {
      showResult(record, target)
    } else if (record === reportId.value) finding.value = target
  } else page.value = nav.some((i) => i.id === id) ? id : 'analysis'
  mobile.value = false
  window.scrollTo(0, 0)
  if (page.value === 'history') refreshHistory()
}
function go(id) {
  if (location.hash === '#' + id) navigate()
  else location.hash = id
}
watch(page, () => (document.title = (reporting.value ? '分析结果' : active.value.name) + ' · DataBot'))
async function api(url, opts) {
  let res
  try {
    res = await fetch(url, opts)
  } catch {
    offline.value = true
    throw new Error('无法连接本地服务，请检查后端是否运行。')
  }
  if (res.status === 502 || res.status === 503 || res.status === 504) offline.value = true
  const body = await res.json().catch(() => null)
  if (!body && !res.ok) offline.value = true
  if (res.ok) offline.value = false
  if (!res.ok) throw new Error(typeof body?.detail === 'string' ? body.detail : '请求失败，请检查服务或输入内容。')
  return body
}
async function refreshLogs() {
  loading.value = true
  try {
    logs.value = await api('/api/logs')
  } finally {
    loading.value = false
  }
}
async function refreshHistory() {
  const seq = ++historySequence
  refreshing.value = true
  try {
    const rows = await api('/api/analyses')
    if (seq === historySequence) items.value = rows
  } catch (e) {
    toast(e.message, true)
  } finally {
    if (seq === historySequence) refreshing.value = false
  }
}
function confirmDelete(ids) {
  if (!ids.length || deleting.value) return
  toDelete.value = [...ids]
  deleteDialog.value.showModal()
}
async function deleteHistory() {
  const ids = toDelete.value
  deleteDialog.value.close()
  if (!ids.length || deleting.value) return
  deleting.value = true
  try {
    const { deleted, archived } = await api('/api/analyses/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids }),
    })
    if (ids.includes(job.value?.id)) job.value = null
    toast(
      [deleted && `已删除 ${deleted} 条记录`, archived && `已归档 ${archived} 条记录，原链接仍可打开`]
        .filter(Boolean)
        .join('，'),
    )
  } catch (e) {
    toast(e.message, true)
  } finally {
    await refreshHistory()
    deleting.value = false
  }
}
async function poll(id, started = false) {
  clearTimeout(timer)
  try {
    const current = await api('/api/analyses/' + id)
    job.value = current
    if (activeStatuses.includes(current.status)) {
      timer = setTimeout(() => poll(id, true), 1000)
      return
    }
    busy.value = false
    stopRequested.value = false
    if (started)
      toast(
        current.filename + ' · ' + statusLabels[current.status],
        ['failed', 'partial'].includes(current.status),
      )
    await refreshHistory()
  } catch (e) {
    if (offline.value && started) {
      timer = setTimeout(() => poll(id, true), 3000)
      return
    }
    busy.value = false
    stopRequested.value = false
    error.value = e.message
    if (!job.value) {
      toast(e.message, true)
      go('analysis')
    }
  }
}
async function start({ filename, incremental, file }) {
  if (busy.value || !ready.value || model.value?.dirty) return
  error.value = ''
  busy.value = true
  job.value = null
  reportId.value = ''
  finding.value = ''
  try {
    let task
    if (file) {
      const form = new FormData()
      form.append('file', file)
      task = await api('/api/upload', { method: 'POST', body: form })
    } else
      task = await api('/api/analyze', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ filename, incremental }),
      })
    reportId.value = task.id
    go(reportPath())
    await poll(task.id, true)
  } catch (e) {
    error.value = e.message
    busy.value = false
    toast(e.message, true)
  }
}
async function showResult(id, target = '') {
  if (busy.value) {
    if (job.value?.id === id) go(reportPath())
    return
  }
  busy.value = true
  error.value = ''
  job.value = null
  finding.value = /^F[0-9]+$/.test(target) ? target : ''
  reportId.value = id
  if (location.hash !== '#' + reportPath()) go(reportPath())
  await poll(id)
}
async function stopAnalysis() {
  if (!job.value || !activeStatuses.includes(job.value.status) || stopRequested.value) return
  error.value = ''
  stopRequested.value = true
  try {
    await api('/api/analyses/' + job.value.id + '/stop', { method: 'POST' })
  } catch (e) {
    error.value = e.message
    stopRequested.value = false
  }
}
async function init() {
  clearTimeout(retryTimer)
  try {
    await Promise.all([refreshLogs(), modelForm.value.load(), refreshHistory()])
    ready.value = true
    const params = new URLSearchParams(location.search)
    const analysis = params.get('analysis')
    const running = items.value.find((i) => activeStatuses.includes(i.status))
    if (analysis && /^[0-9a-f]{32}$/.test(analysis) && !location.hash)
      await showResult(analysis, params.get('finding') || '')
    else if (running && !location.hash.startsWith('#report/')) await showResult(running.id)
    else navigate()
  } catch {
    offline.value = true
    retryTimer = setTimeout(init, 5000)
  }
}
onMounted(() => {
  window.addEventListener('hashchange', navigate)
  init()
})
onUnmounted(() => {
  window.removeEventListener('hashchange', navigate)
  clearTimeout(timer)
  clearTimeout(toastTimer)
  clearTimeout(retryTimer)
})
</script>

<template>
  <div class="shell" :class="{ collapsed, mobile }" @keydown.esc="mobile = false">
    <button v-if="mobile" class="scrim" aria-label="关闭菜单" @click="mobile = false"></button>
    <aside>
      <a href="#analysis" class="brand" @click="mobile = false"
        ><img src="./mark.svg" alt="" /><strong>DataBot</strong></a
      >
      <nav aria-label="主导航">
        <div v-for="group in groups" :key="group.label">
          <small>{{ group.label }}</small>
          <a
            v-for="link in group.items"
            :key="link.id"
            :href="'#' + link.id"
            :title="link.name"
            :aria-label="link.name"
            :aria-current="link.id === active.id ? 'page' : undefined"
            @click="mobile = false"
          >
            <component :is="link.icon" :size="19" /><span>{{ link.name }}</span>
            <b v-if="link.id === 'alerts' && pending">{{ pending }}</b>
            <i v-if="link.id === 'model' && model?.dirty" title="未保存"></i>
          </a>
        </div>
      </nav>
      <div class="server" :title="offline ? '本地服务离线' : '本地服务'">
        <Server :size="20" />
        <div>
          本地服务<small
            ><i class="light" :class="{ off: offline }"></i
            >{{ offline ? '连接中断' : ready ? '运行正常' : '连接中' }}</small
          >
        </div>
      </div>
    </aside>
    <div class="workspace">
      <header>
        <button
          class="icon-button desktop"
          :aria-label="collapsed ? '展开侧栏' : '收起侧栏'"
          @click="collapsed = !collapsed"
        >
          <PanelLeft :size="19" />
        </button>
        <button class="icon-button handheld" aria-label="打开菜单" @click="mobile = true">
          <Menu :size="20" />
        </button>
        <div class="crumb">
          <span>{{ groups[1].items.includes(active) ? '系统配置' : '工作台' }}</span
          ><ChevronRight :size="14" />{{ reporting ? '分析结果' : active.name }}
        </div>
        <div class="tools">
          <span><CalendarDays :size="16" />{{ today }}</span>
          <button @click="guide.showModal()"><BookOpen :size="17" />使用指南</button>
        </div>
      </header>
      <main>
        <div v-if="reporting" class="report-back">
          <button class="link" @click="go('analysis')"><ArrowLeft :size="15" />返回日志分析</button>
        </div>
        <div v-else class="page-head">
          <div>
            <h1>{{ active.name }}</h1>
            <p>{{ active.desc }}</p>
          </div>
          <button
            v-if="page === 'analysis'"
            class="model-chip secondary"
            @click="go('model')"
            title="打开模型配置"
          >
            <Cpu :size="17" /><span>{{ model?.dirty ? '模型配置未保存' : model?.name || '配置分析模型' }}</span
            ><SlidersHorizontal :size="15" />
          </button>
        </div>
        <p class="notice warn" role="alert" v-if="offline">
          无法连接本地服务，页面数据可能已过期。请检查启动脚本。
        </p>
        <button class="live" v-if="busy && reportId && !reporting" @click="go(reportPath())">
          <LoaderCircle class="spin" :size="18" />{{ job?.filename || '正在提交日志' }}　查看进度<ChevronRight
            :size="16"
          />
        </button>
        <div v-show="page === 'analysis'">
          <LogPicker
            :logs="logs"
            :format-size="size"
            :loading="loading"
            :busy="busy"
            :dirty="model?.dirty"
            :model="model?.name"
            :redact="model?.redact"
            :ready="ready"
            @refresh="refreshLogs().catch((e) => toast(e.message, true))"
            @start="start"
            @settings="go('model')"
            @clear="error = ''"
          >
            <p class="error" role="alert" v-if="error">{{ error }}</p>
          </LogPicker>
          <div class="overview">
            <TaskList
              compact
              :items="items"
              :busy-id="busy ? reportId || 'submitting' : null"
              :loading="refreshing"
              @open="showResult($event.id)"
              @more="go('history')"
            />
            <section class="panel services">
              <div class="section-title">
                <h2><Activity />自动化状态</h2>
              </div>
              <button v-for="row in services" :key="row.id" @click="go(row.id)">
                <span class="service-icon" :class="row.id"><component :is="row.icon" :size="19" /></span>
                <span
                  >{{ row.label }}<small>{{ row.state ? row.note : '获取状态中…' }}</small></span
                >
                <span class="service-status" :class="{ on: row.state?.enabled && !row.state.problem }">{{
                  !row.state ? '—' : row.state.problem ? '待确认' : row.state.enabled ? '已开启' : '已暂停'
                }}</span>
                <ChevronRight :size="15" />
              </button>
            </section>
          </div>
        </div>
        <TaskList
          v-show="page === 'history'"
          :items="items"
          :deleting="deleting"
          :loading="refreshing"
          :busy-id="busy ? reportId || 'submitting' : null"
          @open="showResult($event.id)"
          @delete="confirmDelete"
          @refresh="refreshHistory"
        />
        <template v-if="reporting">
          <p class="error" role="alert" v-if="error">{{ error }}</p>
          <AnalysisReport
            v-if="job"
            :key="job.id"
            :job="job"
            :linked-finding="finding"
            :stop-requested="stopRequested"
            :request="api"
            :settings-version="version"
            @stop="stopAnalysis"
          />
          <div class="empty panel" v-else><LoaderCircle class="spin" />正在加载分析记录…</div>
        </template>
        <InspectionSchedule
          v-show="page === 'schedule'"
          :logs="logs"
          :request="api"
          :busy="busy"
          :model-unsaved="model?.dirty"
          @update="plan = $event"
          @open-result="showResult"
          @run-changed="refreshHistory"
        />
        <DailyBackups v-show="page === 'backups'" :request="api" @update="backup = $event" />
        <ModelSettings
          v-show="page === 'model'"
          ref="modelForm"
          :busy="busy"
          :request="api"
          @state="model = $event"
        />
        <FeishuSettings v-show="page === 'feishu-settings'" :request="api" @saved="version++" />
        <AutoAlerts
          v-show="page === 'alerts'"
          :request="api"
          :settings-version="version"
          :can-open-analysis="!busy"
          @update="alerts = $event"
          @open-analysis="showResult"
        />
      </main>
    </div>
    <transition name="toast"
      ><div v-if="notice" class="toast" :class="{ warning: notice.warning }" :role="notice.warning ? 'alert' : 'status'">
        <component :is="notice.warning ? CircleAlert : CheckCircle2" :size="18" />{{ notice.text }}
        <button class="icon-button" @click="notice = null" aria-label="关闭提示"><X :size="16" /></button></div
    ></transition>
    <dialog ref="deleteDialog" aria-labelledby="delete-title">
      <div class="guide">
        <h2 id="delete-title">确定清理 {{ toDelete.length }} 条分析记录？</h2>
        <p>普通记录将永久删除，原始日志会保留。与飞书消息或待发告警关联的记录会归档，原链接仍可访问。</p>
        <div class="button-row">
          <button autofocus class="secondary" @click="deleteDialog.close()">取消</button>
          <button class="secondary destructive" @click="deleteHistory">确认清理</button>
        </div>
      </div>
    </dialog>
    <dialog ref="guide" @click.self="guide.close()">
      <div class="guide">
        <div class="section-title">
          <h2><BookOpen />使用指南</h2>
          <button class="icon-button" aria-label="关闭指南" @click="guide.close()"><X /></button>
        </div>
        <h3>选择模型和日志</h3>
        <p>
          在模型配置中保存服务并测试连接。返回日志分析，选择 predict
          目录的日志或上传文件。远程模型可能产生费用，发送前请核对脱敏设置。
        </p>
        <h3>分析整份日志还是只看新增内容？</h3>
        <p>
          默认分析整份文件。开启增量巡检后，第一次从头读，后续只读新增内容并重试未完成的范围。系统会自动选择摘要或逐段分析。
        </p>
        <h3>核对问题并通知负责人</h3>
        <p>
          先看排查建议，再到异常识别和规则扫描核对原文。有证据的完整结果可以预览并发送到飞书。自动告警只处理符合条件的增量巡检和定时巡检。
        </p>
        <h3>保持巡检运行</h3>
        <p>关闭网页后，后端仍可执行定时任务。请保持本机服务运行，计划时间以北京时间为准。</p>
      </div>
    </dialog>
  </div>
</template>
