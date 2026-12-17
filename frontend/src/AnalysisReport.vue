<script setup>
import { projectUrl } from './project'
import { computed, nextTick, ref, watch, toRef } from 'vue'
import {
  ArrowUpRight,
  Check,
  CircleStop,
  ClipboardList,
  Clock3,
  Download,
  FileText,
  Gauge,
  ListChecks,
  LoaderCircle,
  ScanText,
  Send,
  ShieldCheck,
} from '@lucide/vue'
import { marked } from 'marked'
import DOMPurify from 'dompurify'
import SegmentCoverage from './SegmentCoverage.vue'
import RecognitionCoverage from './RecognitionCoverage.vue'
import FeishuSend from './FeishuSend.vue'
import PrivacyWarning from './PrivacyWarning.vue'
import ReportRecordList from './ReportRecordList.vue'
import ReportLogSnippet from './ReportLogSnippet.vue'
import './analysis-report.css'
import { activeStatuses, statusLabels, formatDate, size } from './tasks'
const props = defineProps({
  job: Object,
  linkedFinding: String,
  stopRequested: Boolean,
  retryDisabled: Boolean,
  retryUnredactedDestination: String,
  request: Function,
  settingsVersion: Number,
})
defineEmits(['stop', 'retry-upload'])
const job = toRef(props, 'job'),
  linkedFinding = toRef(props, 'linkedFinding')
const result = computed(() => job.value.result)
const agents = computed(() => result.value?.agents)
const counts = computed(() => result.value?.counts)
const findings = computed(() => agents.value?.recognition?.findings ?? [])
const findingsById = computed(() => new Map(findings.value.map((item) => [item.id, item])))
const issuesById = computed(
  () => new Map((agents.value?.analysis_report?.issues ?? []).map((item) => [item.finding_id, item])),
)
const evidenceReady = computed(() => result.value?.evidence_backup?.status === 'completed')
const canSend = computed(
  () => job.value.status === 'completed' && !job.value.archived && agents.value && evidenceReady.value,
)
const hasReport = computed(
  () => agents.value?.presentation || agents.value?.analysis || agents.value?.raw_analysis,
)
const tab = ref('analysis')
const issueKey = ref('')
const findingKey = ref('')
const ruleKey = ref('')
const workspace = ref(null)
const sections = computed(() => {
  const items = agents.value
    ? [
        ['analysis', '问题分析', ClipboardList],
        ['findings', '异常识别', ScanText],
      ]
    : []
  items.push(['rules', '规则扫描', ListChecks])
  if (agents.value) items.push(['coverage', '处理详情', Gauge])
  if (hasReport.value) items.push(['report', '完整报告', FileText])
  return items
})
const currentTab = computed(() =>
  (tab.value === 'send' && canSend.value) || sections.value.some(([id]) => id === tab.value)
    ? tab.value
    : sections.value[0][0],
)
function evidenceStatus(finding) {
  if (!finding.evidence_verified) return '证据待定位'
  return finding.severity_review ? '引文可定位' : '引文可定位，判断仍需核查'
}
function severityFacts(finding, analysisQuote) {
  const pending = finding?.severity_review === '待复核'
  const note = finding?.severity_note || (pending ? '请核对原文，确认故障的影响范围。' : '')
  const quote = finding?.impact_quote
  const facts = []
  if (note) facts.push([pending ? '分级说明' : '分级依据', note])
  if (quote && !note.includes(quote) && !analysisQuote?.includes(quote)) {
    facts.push(['分级原文', quote])
  }
  if (analysisQuote && !facts.some(([, text]) => text.includes(analysisQuote))) {
    facts.push(['影响依据', analysisQuote])
  }
  return facts
}
const analysisRows = computed(() =>
  (agents.value?.brief ?? []).map((item) => {
    const finding = findingsById.value.get(item.id)
    const analysis = issuesById.value.get(item.id)
    const facts = severityFacts(finding, analysis?.impact_quote)
    if (analysis?.possible_cause) facts.push(['可能原因', analysis.possible_cause])
    if (item.check_result) facts.push(['如何判断', item.check_result])
    return {
      key: item.id,
      ref: item.id,
      title: item.summary,
      level: item.severity,
      data: { ...item, severity_review: finding?.severity_review, facts },
    }
  }),
)
const findingRows = computed(() =>
  findings.value.map((item, index) => ({
    key: item.id || String(index),
    ref: item.id || (item.line != null ? `第 ${item.line} 行` : '异常'),
    title: item.summary,
    level: item.severity,
    data: item,
  })),
)
const ruleRows = computed(() =>
  (result.value?.examples ?? []).map((item, index) => ({
    key: String(index),
    ref: `第 ${item.line} 行`,
    title: item.exception || item.excerpt,
    level: item.type,
    data: item,
  })),
)
const stats = computed(() =>
  counts.value
    ? [
        { label: '扫描记录', value: counts.value.records },
        { label: '错误记录', value: counts.value.error, tone: 'error-count' },
        { label: '警告记录', value: counts.value.warning, tone: 'warning-count' },
        ...(agents.value ? [{ label: '识别问题', value: findings.value.length }] : []),
      ]
    : [],
)
function openTab(id) {
  tab.value = id
  nextTick(() => workspace.value?.focus({ preventScroll: true }))
}
function viewFinding(id) {
  findingKey.value = id
  openTab('findings')
}
watch(
  linkedFinding,
  (id) => {
    if (id) {
      findingKey.value = id
      tab.value = 'findings'
    }
  },
  { immediate: true },
)
function findingEvidence(id) {
  return projectUrl(`/api/analyses/${job.value.id}/findings/${id}/evidence`)
}
const active = computed(() => activeStatuses.includes(job.value.status))
const steps = ['扫描日志', '异常识别', '问题分析', '证据备份']
const stage = computed(
  () => ({ recognizing: 1, analyzing: 2, rewriting: 2, backing_up: 3 })[job.value.status] ?? 0,
)
const now = ref(Date.now())
const elapsed = computed(() => Math.max(0, Math.floor((now.value - Date.parse(job.value.created_at)) / 1000)))
watch(
  active,
  (running, _, cleanup) => {
    if (!running) return
    const clock = setInterval(() => (now.value = Date.now()), 1000)
    cleanup(() => clearInterval(clock))
  },
  { immediate: true },
)
const failureTitle = computed(
  () =>
    ({
      backing_up: '异常证据备份未完成',
      source_unavailable: '旧日志不可用',
      verifying: '巡检位置未确认',
    })[job.value?.result?.failure_stage] || '分析未完成',
)
const analysisHtml = computed(() =>
  DOMPurify.sanitize(
    marked.parse(job.value?.result?.agents?.presentation || job.value?.result?.agents?.analysis || ''),
    { FORBID_TAGS: ['img', 'style'] },
  ),
)
const originalAnalysisHtml = computed(() =>
  DOMPurify.sanitize(marked.parse(job.value?.result?.agents?.analysis || ''), { FORBID_TAGS: ['img', 'style'] }),
)
</script>

<template>
  <section class="report" id="analysis-result">
    <div class="report-overview">
      <div class="report-overview-top">
        <span class="report-file-icon"><FileText :size="26" /></span>
        <div class="report-identity">
          <div class="report-name">
            <h1>{{ job.filename }}</h1>
            <span class="pill" :class="active ? 'active' : job.status">{{
              statusLabels[job.status] || '进行中'
            }}</span>
          </div>
          <div class="report-meta">
            <span><Clock3 :size="14" />{{ formatDate(job.created_at) }}</span>
            <span>{{
              job.trigger === 'scheduled' ? '定时巡检' : result?.inspection ? '增量巡检' : '手动分析'
            }}</span>
            <span v-if="!active && job.elapsed != null">耗时 {{ job.elapsed }} 秒</span>
          </div>
        </div>
        <div class="report-actions">
          <button v-if="job.upload_retained" class="primary" :disabled="retryDisabled" type="button"
            @click="$emit('retry-upload')">
            重新分析原文件
          </button>
          <a v-if="evidenceReady" class="secondary" :href="projectUrl(`/api/analyses/${job.id}/evidence`)">
            <Download :size="16" />证据 ZIP
          </a>
          <button
            v-if="canSend"
            type="button"
            class="primary"
            :aria-pressed="currentTab === 'send'"
            @click="openTab('send')"
          >
            <Send :size="16" />发送到飞书
          </button>
        </div>
      </div>
      <dl v-if="stats.length && !active" class="report-stats">
        <div v-for="stat in stats" :key="stat.label">
          <dt>{{ stat.label }}</dt>
          <dd :class="stat.value ? stat.tone : undefined">{{ stat.value?.toLocaleString() ?? '—' }}</dd>
        </div>
      </dl>
    </div>
    <PrivacyWarning v-if="job.upload_retained && retryUnredactedDestination" :destination="retryUnredactedDestination" />
    <p v-if="!active && result?.error_audit?.total" :class="result.error_audit.missing ? 'notice warn' : 'hint'">
      明确错误已核对 {{ result.error_audit.covered }} / {{ result.error_audit.total }} 条
      <template v-if="result.error_audit.missing">
        · 仍有 {{ result.error_audit.missing }} 条未确认，涉及原文第 {{ result.error_audit.lines.slice(0, 12).join('、') }}{{ result.error_audit.missing > 12 ? ' 等' : '' }} 行。
        {{ evidenceReady ? '可下载证据 ZIP 查看原文。' : job.upload_retained ? '证据尚未备份，上传原文件已保留。' : '证据尚未备份，请保留源文件。' }}
      </template>
    </p>
    <details v-if="!active && result?.independent_audit?.format_issues" class="result-details">
      <summary>{{ result.independent_audit.format_issues }} 处原文无法核对，巡检位置已保留</summary>
      <ul>
        <li v-for="example in result.independent_audit.examples" :key="example.line">
          原文第 {{ example.line }} 行 · {{ example.reason }}
        </li>
      </ul>
      <p class="hint">{{ evidenceReady ? '证据 ZIP 保留了对应原文。' : '请保留日志源文件供重试。' }}</p>
    </details>
    <p v-if="job?.archived" class="hint">这条结果已从最近分析移出，可通过原链接查看和下载证据。</p>
    <div v-if="job?.result?.inspection" class="hint">
      <p v-if="job.result.inspection.reset_reason">
        {{ job.result.inspection.reset_reason }}，本轮从文件开头读取。
      </p>
      <p v-if="!job.result.inspection.no_new_data">
        {{ result.failure_stage === 'source_unavailable' ? '未确认范围' : result.inspection.retry ? '重试范围' : '本轮增量范围' }}为原文第
        {{ job.result.inspection.first_line.toLocaleString() }}～{{
          job.result.inspection.last_line.toLocaleString()
        }}
        行。<span v-if="['partial', 'failed'].includes(job.status)">读取位置已保留。</span>
      </p>
    </div>
    <div v-if="job.result?.inspection?.no_new_data" class="empty panel">
      <strong>暂无新增完整日志行</strong>
      <p>下一次巡检会从已记录的位置继续。</p>
    </div>

    <div v-else-if="active" class="progress panel">
      <div class="progress-header">
        <LoaderCircle :size="20" class="spin" />
        <strong role="status">{{
          stopRequested || job.status === 'stopping'
            ? '正在停止分析…'
            : job.status === 'rewriting'
              ? '正在整理分析结果'
              : steps[stage] + '中…'
        }}</strong>
        <span>已用 {{ elapsed }} 秒</span>
      </div>
      <ol v-if="job.status !== 'stopping' && !stopRequested" class="steps">
        <li v-for="(name, i) in steps" :key="name" :class="{ done: i < stage, current: i === stage }">
          <b
            ><Check v-if="i < stage" :size="15" /><template v-else>{{ i + 1 }}</template></b
          >{{ name }}
        </li>
      </ol>
      <RecognitionCoverage
        v-if="job.result?.recognition_progress"
        :recognition="job.result.recognition_progress"
        :format-size="size"
      />
      <button
        class="secondary destructive"
        type="button"
        :disabled="stopRequested || job.status === 'stopping'"
        @click="$emit('stop')"
      >
        <CircleStop :size="16" />停止分析
      </button>
    </div>
    <div v-else-if="job.status === 'failed' || job.status === 'cancelled'" class="panel report-failure">
      <strong>{{ job.status === 'cancelled' ? '分析已停止' : failureTitle }}</strong>
      <p v-if="job.error" :class="job.status === 'failed' ? 'error' : 'hint'" role="status">{{ job.error }}</p>
      <p v-if="job.upload_retained" class="hint">上传原文件已保留，可以在本页重新分析。</p>
      <details v-if="job.result?.agents?.analysis" class="result-details">
        <summary>查看已完成的问题分析</summary>
        <div class="analysis-markdown" v-html="originalAnalysisHtml"></div>
      </details>
      <RecognitionCoverage
        v-if="job.result?.recognition_progress"
        :recognition="job.result.recognition_progress"
        :format-size="size"
      />
      <details v-if="job.result?.recognition_progress?.findings?.length" class="result-details">
        <summary>查看已识别的发现（{{ job.result.recognition_progress.findings.length }} 条）</summary>
        <div v-for="(finding, index) in job.result.recognition_progress.findings" :key="index" class="example">
          <strong
            ><span v-if="finding.id">{{ finding.id }} · </span>{{ finding.summary }}</strong
          >
          <p class="hint">
            {{ finding.severity }}<span v-if="finding.severity_review"> · 等级{{ finding.severity_review }}</span>
            · {{ evidenceStatus(finding) }}<span v-if="finding.line != null"> · 第 {{ finding.line }} 行</span>
          </p>
          <dl class="record-facts">
            <div v-for="[label, value] in severityFacts(finding)" :key="label">
              <dt>{{ label }}</dt>
              <dd>{{ value }}</dd>
            </div>
          </dl>
          <p v-if="finding.lines?.length > 1" class="hint">关联日志行：{{ finding.lines.join('、') }}</p>
          <pre>{{ finding.evidence }}</pre>
          <small v-if="finding.evidence_truncated">引文展示已截短，所引用的完整行号见上方。</small>
        </div>
      </details>
      <SegmentCoverage v-if="job.result?.recognition_progress" :recognition="job.result.recognition_progress" />
    </div>

    <template v-else-if="result">
      <p class="notice warn" v-if="job.status === 'partial'">
        本次仅识别了部分日志，请查看处理详情。{{ job.error }}
        <template v-if="job.upload_retained">上传原文件已保留，可以在本页重新分析。</template>
      </p>
      <p class="notice warn" v-if="agents?.recognition.note">{{ agents.recognition.note }}</p>
      <p class="notice warn" v-if="linkedFinding && agents && !findingsById.has(linkedFinding)">
        这条分析记录中找不到告警关联的异常 {{ linkedFinding }}，可查看本轮其他结果。
      </p>

      <nav class="report-nav" aria-label="分析结果视图">
        <button
          v-for="[id, label, Icon] in sections"
          :key="id"
          type="button"
          :aria-pressed="currentTab === id"
          @click="tab = id"
        >
          <component :is="Icon" :size="17" />{{ label }}
        </button>
      </nav>

      <div ref="workspace" class="report-workspace" tabindex="-1">
        <template v-if="currentTab === 'analysis'">
          <p v-if="agents.not_analyzed_findings" class="notice warn">
            另有 {{ agents.not_analyzed_findings }} 条线索未完成详细分析。
            <button class="link" type="button" @click="openTab('findings')">
              查看识别结果<ArrowUpRight :size="15" />
            </button>
          </p>
          <ReportRecordList v-if="analysisRows.length" v-model="issueKey" title="优先排查" :items="analysisRows">
            <template #default="{ record: issue }">
              <div class="record-tags">
                <span class="record-id">{{ issue.id }}</span>
                <span v-if="issue.severity" class="badge" :data-level="issue.severity">{{ issue.severity }}</span>
                <span v-if="issue.severity_review" class="record-tag">等级{{ issue.severity_review }}</span>
                <span v-if="issue.stage" class="record-tag">{{ issue.stage }}</span>
                <span v-if="issue.review_status" class="record-tag">{{ issue.review_status }}</span>
              </div>
              <h2 class="record-title">{{ issue.summary }}</h2>
              <div v-if="issue.next_step" class="recommendation">
                <ClipboardList :size="20" />
                <div>
                  <h3>建议操作</h3>
                  <p>{{ issue.next_step }}</p>
                </div>
              </div>
              <dl v-if="issue.facts.length" class="record-facts">
                <div v-for="[label, value] in issue.facts" :key="label">
                  <dt>{{ label }}</dt>
                  <dd>{{ value }}</dd>
                </div>
              </dl>
              <div class="record-actions" v-if="findingsById.has(issue.id) || evidenceReady">
                <button
                  v-if="findingsById.has(issue.id)"
                  type="button"
                  class="secondary"
                  @click="viewFinding(issue.id)"
                >
                  <FileText :size="16" />查看关联日志
                </button>
                <a v-if="evidenceReady" class="link" :href="findingEvidence(issue.id)">
                  <Download :size="15" />下载 {{ issue.id }} 原文
                </a>
              </div>
              <details v-if="evidenceReady && issue.related_ids?.length">
                <summary>同类证据（{{ issue.related_ids.length }}）</summary>
                <ul>
                  <li v-for="id in issue.related_ids" :key="id">
                    <a :href="findingEvidence(id)">下载 {{ id }} 原文</a>
                  </li>
                </ul>
              </details>
              <details v-if="evidenceReady && issue.related_issues?.length">
                <summary>同一任务的关联线索</summary>
                <ul>
                  <li v-for="relation in issue.related_issues" :key="relation.finding_id">
                    <a :href="findingEvidence(relation.finding_id)"
                      >下载 {{ relation.finding_id }}（第 {{ relation.line }} 行）</a
                    >
                    <p>{{ relation.reason }}</p>
                  </li>
                </ul>
              </details>
            </template>
          </ReportRecordList>
          <div v-else class="empty panel">
            <ClipboardList :size="26" />
            <strong>{{ findings.length ? '暂无排查摘要' : '已处理范围内暂无异常线索' }}</strong>
            <button v-if="findings.length" type="button" class="secondary" @click="openTab('findings')">
              查看已识别的异常
            </button>
            <button v-if="hasReport" type="button" class="link" @click="openTab('report')">查看完整报告</button>
          </div>
        </template>

        <template v-else-if="currentTab === 'findings'">
          <p v-if="agents.recognition.omitted_findings" class="notice warn">
            另有 {{ agents.recognition.omitted_findings }} 条识别结果未纳入后续分析。
          </p>
          <ReportRecordList v-if="findingRows.length" v-model="findingKey" title="异常记录" :items="findingRows">
            <template #default="{ record: finding }">
              <div class="record-tags">
                <span v-if="finding.id" class="record-id">{{ finding.id }}</span>
                <span v-if="finding.severity" class="badge" :data-level="finding.severity">{{
                  finding.severity
                }}</span>
                <span v-if="finding.severity_review" class="record-tag">等级{{ finding.severity_review }}</span>
                <span v-if="finding.kind" class="record-tag">{{ finding.kind }}</span>
                <span v-if="linkedFinding && finding.id === linkedFinding" class="record-tag">告警关联</span>
              </div>
              <h2 class="record-title">{{ finding.summary }}</h2>
              <p class="record-note">{{ evidenceStatus(finding) }}</p>
              <dl class="record-facts">
                <div v-for="[label, value] in severityFacts(finding)" :key="label">
                  <dt>{{ label }}</dt>
                  <dd>{{ value }}</dd>
                </div>
              </dl>
              <ReportLogSnippet
                :text="finding.evidence"
                :line="finding.line"
                :truncated="finding.evidence_truncated"
              />
              <dl class="record-facts">
                <div v-if="finding.lines?.length > 1">
                  <dt>关联日志行</dt>
                  <dd>{{ finding.lines.join('、') }}</dd>
                </div>
                <div v-if="finding.error_record_count > 0">
                  <dt>引用的报错记录</dt>
                  <dd>{{ finding.error_record_count }} 条</dd>
                </div>
                <div v-if="finding.occurrences > 1">
                  <dt>引用原始记录</dt>
                  <dd>{{ finding.occurrences }} 条</dd>
                </div>
                <div v-if="finding.represented_records > finding.occurrences">
                  <dt>所引摘要组</dt>
                  <dd>{{ finding.represented_records.toLocaleString() }} 条日志</dd>
                </div>
                <div v-if="finding.chunk != null">
                  <dt>识别来源</dt>
                  <dd>
                    {{
                      finding.business_observation
                        ? '原文核对'
                        : (agents.recognition.mode === 'summary' ? '摘要批次 ' : '片段 ') + finding.chunk
                    }}
                  </dd>
                </div>
              </dl>
              <div v-if="evidenceReady && finding.id && finding.evidence_verified" class="record-actions">
                <a class="secondary" :href="findingEvidence(finding.id)"
                  ><Download :size="16" />下载此异常的证据 ZIP</a
                >
              </div>
              <details v-if="finding.source_ids?.length" class="source-ids">
                <summary>查看 {{ finding.source_ids.length }} 条来源编号</summary>
                <p>{{ finding.source_ids.join('、') }}</p>
              </details>
            </template>
          </ReportRecordList>
          <div v-else class="empty panel"><ShieldCheck :size="26" /><strong>已处理范围内未识别到异常</strong></div>
        </template>

        <template v-else-if="currentTab === 'rules'">
          <ReportRecordList v-if="ruleRows.length" v-model="ruleKey" title="命中记录" :items="ruleRows">
            <template #default="{ record: rule }">
              <div class="record-tags">
                <span class="badge" :data-level="rule.type">{{ rule.type }}</span>
              </div>
              <h2 class="record-title">第 {{ rule.line.toLocaleString() }} 行</h2>
              <p v-if="rule.exception" class="record-note">{{ rule.exception }}</p>
              <ReportLogSnippet :text="rule.excerpt" :line="rule.line" :truncated="rule.truncated" />
            </template>
          </ReportRecordList>
          <div v-else class="empty panel">
            <ListChecks :size="26" /><strong>未发现符合规则的错误或警告</strong>
            <p>业务异常请结合模型分析核对。</p>
          </div>
          <p v-if="ruleRows.length" class="hint">规则统计可能重叠。本地日志片段可能含敏感信息。</p>
        </template>

        <div v-else-if="currentTab === 'coverage'" class="panel">
          <h2><Gauge :size="19" />处理详情</h2>
          <dl class="record-facts coverage-facts">
            <div v-if="result.scan_elapsed != null">
              <dt>日志扫描</dt>
              <dd>{{ result.scan_elapsed }} 秒</dd>
            </div>
            <div v-if="agents.recognition.elapsed != null">
              <dt>异常识别</dt>
              <dd>{{ agents.recognition.elapsed }} 秒</dd>
            </div>
            <div v-if="agents.analysis_elapsed != null">
              <dt>问题分析</dt>
              <dd>{{ agents.analysis_elapsed }} 秒</dd>
            </div>
            <div v-if="evidenceReady">
              <dt>已备份原始证据</dt>
              <dd>
                {{ result.evidence_backup.records }} 条<span v-if="result.evidence_backup.verified_records"
                  >，已逐条核对</span
                >
              </dd>
            </div>
            <div v-else-if="result.evidence_backup?.status === 'empty'">
              <dt>证据备份</dt>
              <dd>无待备份证据</dd>
            </div>
          </dl>
          <p v-if="result.automatic_selection" class="hint">
            <template v-if="result.local_summary?.raw_input_bytes">
              已自动选择{{ agents.recognition.mode === 'summary' ? '摘要' : '逐段' }}分析。 首轮输入估算为逐段
              {{ size(result.local_summary.raw_input_bytes) }}，摘要
              {{ size(result.local_summary.summary_input_bytes) }}。
            </template>
            <template v-else>本轮记录少或没有可合并的重复记录，已自动选择逐段分析。</template>
          </p>
          <RecognitionCoverage :recognition="agents.recognition" :format-size="size" />
          <SegmentCoverage :recognition="agents.recognition" />
          <details v-if="result.task_continuity?.links?.length" class="result-details">
            <summary>查看跨轮任务关联（{{ result.task_continuity.links.length }}）</summary>
            <p v-if="result.task_continuity.omitted" class="hint">另有 {{ result.task_continuity.omitted }} 组关联未展示。</p>
            <ul class="continuity-list">
              <li v-for="(link, index) in result.task_continuity.links" :key="index">
                <details>
                  <summary>{{ link.operation }} · {{ link.relation }}</summary>
                  <div class="continuity-records">
                    <div v-for="([label, record]) in [['较早巡检', link.previous], ['本轮巡检', link.current]]" :key="label">
                      <strong>{{ label }}</strong>
                      <p class="hint continuity-source">{{ record.filename }}<span v-if="record.time"> · {{ record.time }}</span></p>
                      <ReportLogSnippet :text="record.text" :line="record.original_line" />
                    </div>
                  </div>
                </details>
              </li>
            </ul>
          </details>
        </div>

        <div v-else-if="currentTab === 'report'" class="panel report-document">
          <h2><FileText :size="18" />完整报告</h2>
          <p v-if="agents.presentation" class="hint">以下内容由模型整理，请结合原始分析和日志核查。</p>
          <p v-else-if="['failed', 'skipped'].includes(agents.presentation_status)" class="hint">
            表达优化未完成，当前显示原始分析结果。
          </p>
          <div v-if="analysisHtml" class="analysis-markdown" v-html="analysisHtml"></div>
          <details v-if="agents.presentation" class="result-details">
            <summary>查看原始分析结果</summary>
            <div class="analysis-markdown" v-html="originalAnalysisHtml"></div>
          </details>
          <details v-if="agents.raw_analysis" :open="!analysisHtml">
            <summary>查看模型原始返回</summary>
            <pre>{{ agents.raw_analysis }}</pre>
          </details>
        </div>

        <div v-else-if="currentTab === 'send'" class="panel report-send">
          <FeishuSend :request="request" :job-id="job.id" :settings-version="settingsVersion" />
        </div>
      </div>
    </template>
  </section>
</template>
