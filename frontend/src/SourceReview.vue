<script setup>
defineProps({ finding: { type: Object, required: true } })
</script>

<template>
  <div v-if="finding.review_status || finding.review_records?.length">
    <p v-if="finding.review_reason" class="hint">{{finding.review_reason}}</p>
    <details v-if="finding.review_records?.length" class="result-details">
      <summary>查看回查原文</summary>
      <div v-for="record in finding.review_records" :key="record.line">
        <p class="hint">原文第 {{record.line}} 行<span v-if="record.conclusion"> · 状态依据</span></p>
        <pre>{{record.text}}</pre>
      </div>
    </details>
  </div>
</template>
