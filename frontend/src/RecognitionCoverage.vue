<script setup>
defineProps({
  recognition: { type: Object, required: true },
  formatSize: { type: Function, required: true },
})
</script>

<template>
  <p v-if="recognition.mode === 'summary'" class="hint">
    本地扫描 {{formatSize(recognition.local_scanned_bytes)}} ·
    模型已处理 {{recognition.processed_batches}} / {{recognition.total_batches}} 批摘要。
    已处理的摘要涉及 {{recognition.summarized_records.toLocaleString()}} / {{recognition.total_records.toLocaleString()}} 条记录，
    其中 {{recognition.representative_records.toLocaleString()}} 条提供了代表原文。
  </p>
  <p v-else class="hint">
    模型原文覆盖 {{formatSize(recognition.processed_bytes)}} / {{formatSize(recognition.total_bytes)}}，
    共 {{recognition.chunks}} 个片段。
  </p>
  <p v-if="recognition.review?.requested" class="hint">
    原文复核 {{recognition.review.checked}} / {{recognition.review.requested}} 项，
    {{recognition.review.excluded}} 项已排除，{{recognition.review.pending}} 项待确认。
  </p>
  <details v-if="recognition.checked_counts?.length" class="result-details">
    <summary>查看本机核对的整组计数</summary>
    <p v-for="item in recognition.checked_counts" :key="item.source_line + item.metric" class="hint">
      {{item.metric}}（第 {{item.source_line.toLocaleString()}} 行所在组） ·
      {{item.zero.toLocaleString()}} 条为 0，{{item.positive.toLocaleString()}} 条大于 0。
    </p>
  </details>
</template>
