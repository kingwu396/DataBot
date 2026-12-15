<script setup>
import { FileCode2 } from '@lucide/vue'

defineProps({
  text: String,
  line: Number,
  truncated: Boolean,
})
</script>

<template>
  <figure class="report-log">
    <figcaption>
      <span><FileCode2 :size="16" />日志原文</span>
      <span v-if="line != null">第 {{ line.toLocaleString() }} 行</span>
    </figcaption>
    <pre><code>{{ text || '暂无可显示的日志原文' }}</code></pre>
    <small v-if="truncated">原文展示已截短，可按日志行号核对完整记录。</small>
  </figure>
</template>
