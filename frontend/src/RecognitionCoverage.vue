<script setup>
defineProps({
  recognition: { type: Object, required: true },
  formatSize: { type: Function, required: true },
})
</script>

<template>
  <p v-if="recognition.mode === 'summary'" class="hint">
    摘要分析 · 本地扫描 {{formatSize(recognition.local_scanned_bytes)}} ·
    模型已处理 {{recognition.processed_batches}} / {{recognition.total_batches}} 批摘要。
    已处理的摘要涉及 {{recognition.summarized_records.toLocaleString()}} / {{recognition.total_records.toLocaleString()}} 条记录，
    其中 {{recognition.representative_records.toLocaleString()}} 条提供了代表原文。
  </p>
  <p v-else class="hint">
    逐段分析 · 模型原文覆盖 {{formatSize(recognition.processed_bytes)}} / {{formatSize(recognition.total_bytes)}}，
    共 {{recognition.chunks}} 个片段。
  </p>
  <p v-if="recognition.tier_groups" class="hint">
    摘要共 {{recognition.total_groups.toLocaleString()}} 组，按检查顺序分为故障候选 {{recognition.tier_groups['故障候选'] || 0}} 组、
    业务线索 {{recognition.tier_groups['业务线索'] || 0}} 组、常规记录 {{recognition.tier_groups['常规'] || 0}} 组。
    分组只决定检查顺序，实际异常见模型判断。
  </p>
  <p v-if="recognition.review?.requested" class="hint">
    原文复核 {{recognition.review.checked}} / {{recognition.review.requested}} 项 ·
    {{recognition.review.excluded}} 项已排除 · {{recognition.review.pending}} 项待确认
    <span v-if="recognition.review.recovered"> · {{recognition.review.recovered}} 项报错后完成</span>
    <span v-if="recognition.review.final_failed"> · {{recognition.review.final_failed}} 项确认最终失败</span>
  </p>
  <p v-if="recognition.analysis_progress" class="hint">
    <span v-if="recognition.cited_records != null">首次识别共引用 {{recognition.cited_records.toLocaleString()}} 条不同原文。</span>
    模型发现 {{recognition.source_count}} 条，另有本地线索 {{recognition.local_count}} 条。
    复核合并后，已分析 {{recognition.analysis_progress.analyzed}} / {{recognition.analysis_progress.total}} 个问题。
    <span v-if="recognition.analysis_progress.analyzed < recognition.analysis_progress.total">
      剩余 {{recognition.analysis_progress.total - recognition.analysis_progress.analyzed}} 个。
    </span>
  </p>
  <p v-if="recognition.analysis_progress?.unconfirmed_batches" class="hint">
    还有 {{recognition.analysis_progress.unconfirmed_batches}} 批未返回完整的问题分析。
  </p>
  <details v-if="recognition.analysis_progress?.failures?.length" class="result-details">
    <summary>查看问题分析失败的批次</summary>
    <p v-for="item in recognition.analysis_progress.failures" :key="item.first_id" class="hint">
      {{item.first_id}}<span v-if="item.first_id !== item.last_id"> 至 {{item.last_id}}</span> · {{item.error}}
    </p>
  </details>
  <details v-if="recognition.analysis_progress?.completed_issues?.length" class="result-details">
    <summary>查看中断前已分析的问题</summary>
    <div v-for="item in recognition.analysis_progress.completed_issues" :key="item.finding_id" class="example">
      <strong>{{item.finding_id}} · 待确认原因</strong>
      <p v-if="item.stage && item.stage !== '待确认'" class="hint">疑似环节 · {{item.stage}}</p>
      <p>{{item.possible_cause}}</p>
      <p>{{item.next_step}}</p>
      <p v-if="item.check_result">{{item.check_result}}</p>
    </div>
  </details>
  <details v-if="recognition.checked_counts?.length" class="result-details">
    <summary>查看本机核对的整组计数</summary>
    <p v-for="item in recognition.checked_counts" :key="item.source_line + item.metric" class="hint">
      {{item.metric}}（第 {{item.source_line.toLocaleString()}} 行所在组） ·
      {{item.zero.toLocaleString()}} 条为 0，{{item.positive.toLocaleString()}} 条大于 0。
    </p>
  </details>
</template>
