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
  Layers,
  LayoutDashboard,
  Folders,
  ChevronsUpDown,
  Plus,
  Check,
  RefreshCw,
  Search,
  CircleHelp,
  FolderOpen,
  Activity,
  ArrowLeft,
  CheckCircle2,
  CircleAlert,
  LoaderCircle,
  SlidersHorizontal,
  ListChecks,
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

import LogActivity from './LogActivity.vue'
import ThemeSwitch from './ThemeSwitch.vue'
import ProjectManager from './ProjectManager.vue'
import ProjectRules from './ProjectRules.vue'
import { projectId, projectUrl, switchProject } from './project'
const nav = [
  { id: 'overview', name: '运行总览', icon: LayoutDashboard },
  { id: 'projects', name: '项目管理', icon: Folders },
  { id: 'analysis', name: '日志分析', icon: ScanText },
  {
    id: 'history',
    name: '分析历史',
    icon: History,
  },
  {
    id: 'schedule',
    name: '定时巡检',
    icon: CalendarClock,
  },
  { id: 'alerts', name: '告警中心', icon: Bell },
  {
    id: 'backups',
    name: '数据备份',
    icon: DatabaseBackup,
  },
  { id: 'model', name: '模型配置', icon: Cpu },
  { id: 'feishu-settings', name: '飞书机器人', icon: Send },
  { id: 'project-rules', name: '业务规则', icon: ListChecks },
]
const groups = [
  { label: '工作空间', items: nav.slice(0, 2) },
  { label: '监控与运维', items: nav.slice(2, 7) },
  { label: '项目配置', items: nav.slice(7) },
]
const modelForm = ref(),
  model = ref(null),
  version = ref(0)
const modelDestination = computed(() =>
  model.value?.provider === 'ollama' ? '所选 Ollama 服务' : '所选外部模型服务',
)
const plan = ref(),
  alerts = ref(),
  backup = ref()
const pending = computed(() => alerts.value?.cases.filter((c) => c.recovered_at === null).length)
const scheduleSummary = computed(() => {
  const current = plan.value
  if (!current?.enabled) return '按计划检查新增日志'
  if (current.frequency === 'interval') return `每 ${current.interval_minutes} 分钟`
  if (current.frequency === 'times') return `每天 ${current.run_times.length} 次`
  return `每天 ${current.run_time}`
})
const services = computed(() => [
  {
    id: 'schedule',
    label: '定时巡检',
    icon: CalendarClock,
    state: plan.value,
    note: scheduleSummary.value,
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
const page = ref('overview'),
  collapsed = ref(false),
  mobile = ref(false),
  guide = ref()
const active = computed(() => nav.find((i) => i.id === page.value) || nav[2])
const reporting = computed(() => page.value === 'report')
const notice = ref(null)
const deleteDialog = ref(),
  toDelete = ref([])
const reportId = ref('')
function reportPath() {
  return 'report/' + reportId.value + (finding.value ? '/' + encodeURIComponent(finding.value) : '')
}
const projects = ref([]),
  projectMenu = ref(false),
  manager = ref(),
  picker = ref(),
  historyTable = ref()
const project = computed(() => projects.value.find((p) => p.id === projectId))
const overview = computed(() => page.value === 'overview')
watch(
  [page, () => project.value?.name],
  () => {
    const title = reporting.value ? '分析结果' : active.value.name
    document.title = [title, project.value?.name, 'DataBot']
      .filter((v, i, a) => v && a.indexOf(v) === i)
      .join(' · ')
  },
  { immediate: true },
)
const projectError = ref('')
const palette = ref(),
  search = ref('')
const results = computed(() => {
  const matches = (name) => name.toLowerCase().includes(search.value.trim().toLowerCase())
  return [
    ...nav
      .filter((i) => matches(i.name))
      .map((i) => ({ label: i.name, note: '页面', icon: i.icon, open: () => go(i.id) })),
    ...projects.value
      .filter((p) => !p.archived && !p.unavailable && matches(p.name))
      .map((p) => ({ label: p.name, note: '项目', icon: Folders, open: () => switchProject(p.id) })),
    ...logs.value
      .filter((f) => matches(f.name))
      .slice(0, 8)
      .map((f) => ({ label: f.name, note: size(f.size), icon: FolderOpen, open: () => pickLog(f.name) })),
  ]
})
function closeMenus() {
  mobile.value = false
  projectMenu.value = false
}
function toggleProjects() {
  projectMenu.value = !projectMenu.value
  if (projectMenu.value) refreshProjects().catch(e=>toast(e.message,true))
}
function changeProject(id) {
  closeMenus()
  switchProject(id, reporting.value ? 'overview' : page.value)
}
function openPalette() {
  search.value = ''
  palette.value.showModal()
}
function shortcuts(event) {
  if (
    (event.metaKey || event.ctrlKey) &&
    event.key.toLowerCase() === 'k' &&
    !document.querySelector('dialog[open]')
  ) {
    event.preventDefault()
    openPalette()
  }
}
function selectResult(result) {
  if (!result) return
  palette.value.close()
  result.open()
}
function pickLog(filename) {
  go('analysis')
  picker.value.select(filename)
}
function filteredHistory(tab) {
  historyTable.value.filter(tab)
  go('history')
}
async function refreshProjects() {
  const rows = await api('/api/projects')
  const next = rows.find((row) => row.id === projectId)
  if (ready.value && overview.value && next && project.value) {
    if (next.log_count !== project.value.log_count && !loading.value)
      refreshLogs().catch((e) => toast(e.message, true))
    if (next.last?.id !== items.value[0]?.id || next.last?.status !== items.value[0]?.status) refreshHistory()
  }
  projects.value = rows
}
async function refreshDashboard() {
  try {
    await Promise.all([refreshProjects(), refreshLogs(), refreshHistory()])
  } catch (e) {
    toast(e.message, true)
  }
}
function checkDraft(event) {
  if (model.value?.dirty || document.querySelector('.profile-editor, .project-form:focus-within')) {
    event.preventDefault()
    event.returnValue = true
  }
}
let timer,
  toastTimer,
  retryTimer,
  dashboardTimer,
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
  } else page.value = nav.some((i) => i.id === id) ? id : 'overview'
  projectMenu.value = false
  mobile.value = false
  window.scrollTo(0, 0)
  if (page.value === 'history') refreshHistory()
  if (ready.value && ['projects', 'overview'].includes(page.value))
    refreshProjects().catch((e) => toast(e.message, true))
}
function go(id) {
  if (location.hash === '#' + id) navigate()
  else location.hash = id
}
async function api(url, opts) {
  let res
  try {
    res = await fetch(projectUrl(url), opts)
  } catch {
    offline.value = true
    throw new Error('无法连接本地服务，请检查后端是否运行。')
  }
  if (res.status === 502 || res.status === 503 || res.status === 504) offline.value = true
  const body = await res.json().catch(() => null)
  if (!body && !res.ok) offline.value = true
  if (res.ok) offline.value = false
  if (res.status === 422 && Array.isArray(body?.detail)) throw new Error('输入格式不正确，请核对填写的内容。')
  if (!res.ok)
    throw new Error(typeof body?.detail === 'string' ? body.detail : '请求失败，请检查服务或输入内容。')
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
    if (overview.value || page.value === 'projects') refreshProjects().catch((e) => toast(e.message, true))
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
async function start({ filename, file }) {
  if (busy.value || !ready.value || model.value?.dirty || project.value?.archived) return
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
        body: JSON.stringify({ filename, incremental: true }),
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
async function retryUpload() {
  if (!job.value?.upload_retained || busy.value || model.value?.dirty || project.value?.archived) return
  const id = job.value.id
  error.value = ''
  busy.value = true
  try {
    await api(`/api/analyses/${id}/retry-upload`, { method: 'POST' })
    finding.value = ''
    await poll(id, true)
  } catch (e) {
    error.value = e.message
    busy.value = false
  }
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
    await refreshProjects()
    if (!project.value) {
      projectError.value = '当前项目不存在'
      return
    }
    await Promise.all([
      refreshLogs().catch((e) => toast(e.message, true)),
      modelForm.value.load(),
      refreshHistory(),
    ])
    ready.value = true
    const params = new URLSearchParams(location.search)
    const analysis = params.get('analysis')
    const running = items.value.find((i) => activeStatuses.includes(i.status))
    if (analysis && /^[0-9a-f]{32}$/.test(analysis) && !location.hash)
      await showResult(analysis, params.get('finding') || '')
    else if (running && !location.hash.startsWith('#report/')) {
      navigate()
      busy.value = true
      reportId.value = running.id
      await poll(running.id, true)
    } else navigate()
  } catch {
    offline.value = true
    retryTimer = setTimeout(init, 5000)
  }
}
onMounted(() => {
  window.addEventListener('hashchange', navigate)
  window.addEventListener('beforeunload', checkDraft)
  window.addEventListener('keydown', shortcuts)
  init()
  dashboardTimer = setInterval(() => {
    if (!ready.value || document.hidden || !['overview', 'projects'].includes(page.value)) return
    refreshProjects().catch(() => {
      offline.value = true
    })
  }, 15000)
})
onUnmounted(() => {
  window.removeEventListener('hashchange', navigate)
  window.removeEventListener('beforeunload', checkDraft)
  window.removeEventListener('keydown', shortcuts)
  clearInterval(dashboardTimer)
  clearTimeout(timer)
  clearTimeout(toastTimer)
  clearTimeout(retryTimer)
})
</script>

<template>
  <div
    class="shell"
    :class="{ collapsed, mobile }"
    @keydown.esc="closeMenus"
  >
    <button v-if="mobile" class="scrim" aria-label="关闭菜单" @click="mobile = false"></button>
    <aside>
      <a href="#overview" class="brand" @click="mobile = false"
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
        <div
          class="project-switch"
          @focusout="!$event.currentTarget.contains($event.relatedTarget) && (projectMenu = false)"
        >
          <button
            :aria-expanded="projectMenu"
            aria-label="切换项目"
            @click="toggleProjects"
          >
            <Layers :size="17" /><strong>{{ project?.name || '选择项目' }}</strong
            ><ChevronsUpDown :size="14" />
          </button>
          <div v-if="projectMenu" class="project-menu">
            <small>切换项目</small>
            <button
              v-for="p in projects.filter((p) => !p.archived)"
              :key="p.id"
              :disabled="p.unavailable"
              @mousedown.prevent
              @click="changeProject(p.id)"
            >
              <Folders :size="16" />{{ p.name }}<Check v-if="p.id === projectId" :size="16" />
            </button>
            <button
              @mousedown.prevent
              @click="go('projects')"
            >
              <Plus :size="16" />管理项目
            </button>
          </div>
        </div>
        <div class="crumb"><ChevronRight :size="14" />{{ reporting ? '分析结果' : active.name }}</div>
        <div class="tools">
          <button class="quick" aria-label="快速搜索" @click="openPalette">
            <Search :size="16" /><span>搜索日志、项目或页面</span><kbd>⌘ K</kbd>
          </button>
          <ThemeSwitch />
          <button class="icon-button" @click="go('alerts')" aria-label="查看告警">
            <Bell :size="18" /><i v-if="pending" />
          </button>
          <button class="icon-button" title="使用指南" aria-label="使用指南" @click="guide.showModal()">
            <CircleHelp :size="18" />
          </button>
        </div>
      </header>
      <main>
        <p v-if="projectError" class="error" role="alert">
          {{ projectError }}　<a href="/#projects">返回项目管理</a>
        </p>
        <p v-if="project?.archived" class="notice warn">
          项目已归档，仅供查阅。<a href="/#projects">返回项目管理</a>
        </p>
        <div v-if="reporting" class="report-back">
          <button class="link" @click="go('analysis')"><ArrowLeft :size="15" />返回日志分析</button>
        </div>
        <div v-else class="page-head">
          <h1>{{ active.name }}</h1>
          <div v-if="overview || page === 'projects'" class="button-row">
            <button
              class="icon-button"
              aria-label="刷新总览"
              :disabled="loading || refreshing"
              @click="refreshDashboard"
            >
              <RefreshCw :size="17" :class="{ spin: loading || refreshing }" />
            </button>
            <button :class="overview ? 'secondary' : 'primary'" @click="manager.create()">
              <Plus :size="16" />新建项目
            </button>
            <button v-if="overview" class="primary" @click="go('analysis')">
              <ScanText :size="17" />日志巡检
            </button>
          </div>
          <button
            v-if="page === 'analysis'"
            class="model-chip secondary"
            @click="go('model')"
            title="打开模型配置"
          >
            <Cpu :size="17" /><span>{{
              model?.dirty ? '模型配置未保存' : model?.name || '配置分析模型'
            }}</span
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
        <LogActivity
          v-if="overview"
          :logs="logs"
          :items="items"
          :pending="pending"
          :directory="project?.logs"
          @pick="pickLog"
          @history="filteredHistory"
          @alerts="go('alerts')"
        />
        <ProjectManager
          v-if="overview || page === 'projects'"
          :key="page"
          ref="manager"
          :compact="overview"
          :request="api"
          :rows="projects"
          @changed="refreshProjects().catch((e) => toast(e.message, true))"
          @notify="toast"
        />
        <div v-show="page === 'analysis' || overview">
          <LogPicker
            ref="picker"
            v-show="!overview"
            :directory="project?.logs"
            :logs="logs"
            :format-size="size"
            :loading="loading"
            :busy="busy"
            :dirty="model?.dirty"
            :model="model?.name"
            :redact="model?.redact"
            :model-destination="modelDestination"
            :ready="ready && !project?.archived"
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
          ref="historyTable"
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
            :retry-disabled="busy || model?.dirty || project?.archived"
            :retry-unredacted-destination="model?.name && model.redact === false ? modelDestination : ''"
            :request="api"
            :settings-version="version"
            @stop="stopAnalysis"
            @retry-upload="retryUpload"
          />
          <div class="empty panel" v-else><LoaderCircle class="spin" />正在加载分析记录…</div>
        </template>
        <InspectionSchedule
          v-show="page === 'schedule'"
          :logs="logs"
          :request="api"
          :busy="busy"
          :model-unsaved="model?.dirty"
          :model-redaction-off="!!model?.name && model.redact === false"
          :model-destination="modelDestination"
          @update="plan = $event"
          @open-result="showResult"
          @run-changed="refreshHistory"
        />
        <DailyBackups
          :directory="project?.raw"
          v-show="page === 'backups'"
          :request="api"
          @update="backup = $event"
        />
        <ModelSettings
          v-show="page === 'model'"
          ref="modelForm"
          :busy="busy"
          :request="api"
          @state="model = $event"
        />
        <FeishuSettings
          :project-name="project?.name"
          v-show="page === 'feishu-settings'"
          :request="api"
          @saved="version++"
        />
        <ProjectRules v-show="page === 'project-rules'" :request="api" :read-only="project?.archived" />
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
      ><div
        v-if="notice"
        class="toast"
        :class="{ warning: notice.warning }"
        :role="notice.warning ? 'alert' : 'status'"
      >
        <component :is="notice.warning ? CircleAlert : CheckCircle2" :size="18" />{{ notice.text }}
        <button class="icon-button" @click="notice = null" aria-label="关闭提示">
          <X :size="16" />
        </button></div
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
    <dialog ref="palette" class="palette" @click.self="palette.close()">
      <div class="finder">
        <Search :size="18" /><input
          v-model="search"
          autofocus
          placeholder="查找日志、项目或页面"
          aria-label="搜索工作空间"
          @keydown.enter="selectResult(results[0])"
        /><button @click="palette.close()">Esc</button>
      </div>
      <div class="matches">
        <button v-for="(result, index) in results" :key="index" @click="selectResult(result)">
          <component :is="result.icon" :size="17" />{{ result.label }}<small>{{ result.note }}</small>
        </button>
        <p class="hint" v-if="!results.length">未找到匹配项</p>
      </div>
    </dialog>
    <dialog ref="guide" @click.self="guide.close()">
      <div class="guide">
        <div class="section-title">
          <h2><BookOpen />使用指南</h2>
          <button class="icon-button" aria-label="关闭指南" @click="guide.close()"><X /></button>
        </div>
        <h3>项目管理</h3>
        <p>
          在项目管理中新建项目，按提示放入日志和业务数据。顶部切换项目，每个项目有自己的模型、通知和计划。总览曲线按文件名排序，点击曲线可选中日志。
        </p>
        <h3>选择模型和日志</h3>
        <p>
          在模型配置中保存服务并测试连接。返回日志分析，选择当前项目目录的日志或上传文件。远程模型可能产生费用，发送前请核对脱敏设置。
        </p>
        <h3>巡检会读取哪些日志？</h3>
        <p>
          现有日志统一使用增量巡检，第一次从头读取，后续检查新增内容并重试未完成的范围。上传的文件会整份分析。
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
