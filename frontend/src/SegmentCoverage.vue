<script setup>
import SourceReview from './SourceReview.vue'
defineProps({ recognition: { type: Object, required: true } })
const labels = {completed: '识别成功', failed: '识别失败', running: '识别中', interrupted: '已中断', pending: '等待识别', unprocessed: '未提交'}
</script>

<template>
  <details v-if="recognition.segments?.length || recognition.unprocessed_from != null" class="result-details">
    <summary>查看{{recognition.mode === 'summary' ? '摘要批次' : '原文片段'}}的识别状态</summary>
    <p v-if="recognition.mode === 'summary'" class="hint">每批含重复记录的汇总与代表原文。单条长记录拆到多批时，全部返回后才计为已处理。</p>
    <p v-else class="hint">范围为原文件字节位置（左闭右开）。</p>
    <div v-for="segment in recognition.segments" :key="segment.number" class="example">
      <strong>{{recognition.mode === 'summary' ? '摘要批次' : '片段'}} {{segment.number}} · {{labels[segment.status] || segment.status}}</strong>
      <p class="hint"><span v-if="recognition.mode === 'summary'">{{segment.group_count}} 组摘要<span v-if="segment.first_ref_line != null"> · 引用范围第 {{segment.first_ref_line}}～{{segment.last_ref_line}} 行</span></span><span v-else>字节 {{segment.start_byte}}～{{segment.end_byte}} · 从第 {{segment.start_line}} 行开始</span> · 调用 {{segment.attempts}} 次<span v-if="segment.error"> · {{segment.error}}</span></p>
      <p v-if="segment.status === 'completed' && !segment.findings.length && !segment.excluded_findings?.length" class="hint">此片段未识别到异常。</p>
      <div v-for="item in segment.excluded_findings" :key="item.source_id">
        <p class="hint">{{item.source_id}} · 第 {{item.line}} 行「{{item.summary}}」已排除。{{item.exclusion_reason}}（第 {{item.review_lines.join('、')}} 行）。</p>
        <SourceReview :finding="item" />
      </div>
      <div v-for="(finding, index) in segment.findings" :key="index">
        <strong>{{finding.summary}}</strong>
        <p class="hint">
          <span v-if="finding.source_id">{{finding.source_id}}<span v-if="finding.finding_id"> → {{finding.finding_id}}</span> · </span>
          {{finding.severity}} · {{finding.evidence_verified ? '引文可定位，判断仍需核查' : '证据待定位'}}
          <span v-if="finding.line != null"> · 第 {{finding.line}} 行</span>
        </p>
        <p v-if="finding.lines?.length > 1" class="hint">关联日志行：{{finding.lines.join('、')}}</p>
        <p v-if="'source_time' in finding" class="hint">
          首条引用时间 {{finding.source_time || '未知'}} · 任务 {{finding.source_task || '未知'}}
          <span v-if="finding.review_status"> · {{finding.review_status}}</span>
          <span v-else-if="finding.needs_review"> · 待复核</span>
        </p>
        <pre>{{finding.evidence}}</pre>
        <small v-if="finding.evidence_truncated">引文展示已截短，所引用的完整行号见上方。</small>
        <SourceReview :finding="finding" />
      </div>
      <p v-if="segment.omitted_findings" class="hint">此片段还有 {{segment.omitted_findings}} 条线索未保存。</p>
    </div>
    <p v-if="recognition.unprocessed_from != null" class="error">未开始识别的范围：字节 {{recognition.unprocessed_from}}～{{recognition.source_end_byte ?? recognition.total_bytes}}。</p>
  </details>
</template>
