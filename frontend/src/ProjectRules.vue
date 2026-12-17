<script setup>
import { onMounted, ref } from 'vue'

const props = defineProps({
  request: { type: Function, required: true },
  readOnly: Boolean,
})

const endpoint = '/api/project-rules'
const maxRules = 8
const maxRuleLength = 64
const fields = [
  { key: 'critical_tasks', label: '关键任务', example: '例如：预测导出' },
  { key: 'expected_ranges', label: '预期范围', example: '例如：转化率 0%–100%' },
  { key: 'ignorable_warnings', label: '可忽略的警告', example: '例如：已跳过重复数据' },
]
const draft = ref(null)
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const notice = ref('')

function apply(value) {
  draft.value = Object.fromEntries(fields.map(({ key }) => [key, (value[key] ?? []).join('\n')]))
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    apply(await props.request(endpoint))
  } catch (exc) {
    error.value = exc.message
  } finally {
    loading.value = false
  }
}

async function save() {
  if (saving.value || props.readOnly) return
  error.value = ''
  notice.value = ''
  const rules = Object.fromEntries(fields.map(({ key }) => [
    key, [...new Set(draft.value[key].split(/\r?\n/).map(line => line.replace(/[\p{Cc}\p{Cf}\p{Cs}\s]+/gu, ' ').trim()).filter(Boolean))],
  ]))
  const tooMany = fields.find(({ key }) => rules[key].length > maxRules)
  if (tooMany) {
    error.value = `「${tooMany.label}」最多填写 ${maxRules} 条规则。`
    return
  }
  const tooLong = fields.find(({ key }) => rules[key].some(rule => Array.from(rule).length > maxRuleLength))
  if (tooLong) {
    error.value = `「${tooLong.label}」每条规则最多 ${maxRuleLength} 个字符。`
    return
  }
  saving.value = true
  try {
    apply(await props.request(endpoint, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(rules),
    }))
    notice.value = '业务规则已保存。'
  } catch (exc) {
    error.value = exc.message
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<template>
  <section class="panel project-rules" aria-label="项目业务规则">
    <p id="project-rules-hint" class="hint">
      规则用于分析当前项目的日志。每行一条，每类最多 {{ maxRules }} 条，每条最多 {{ maxRuleLength }} 个字符。留空可清除该类规则。明确的 <code>ERROR</code> 记录始终保留供核对。
    </p>
    <p v-if="loading" class="hint" role="status">正在读取业务规则…</p>
    <form v-if="draft" aria-describedby="project-rules-hint" @submit.prevent="save">
      <fieldset :disabled="saving">
        <div v-for="field in fields" :key="field.key" class="project-rule">
          <label :for="'project-rule-' + field.key">{{ field.label }}</label>
          <p v-if="field.key === 'ignorable_warnings'" id="project-warning-hint" class="hint">填写能准确识别已知 <code>WARNING</code> 的关键词或完整提示。</p>
          <textarea :id="'project-rule-' + field.key" v-model="draft[field.key]"
            :placeholder="field.example" :readonly="readOnly"
            :aria-describedby="field.key === 'ignorable_warnings' ? 'project-warning-hint' : undefined" rows="3"></textarea>
        </div>
        <button v-if="!readOnly" type="submit" class="primary">{{ saving ? '保存中…' : '保存业务规则' }}</button>
      </fieldset>
    </form>
    <p v-if="notice" class="notice" role="status">{{ notice }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <button v-if="!draft && error && !loading" class="secondary" type="button" @click="load">重新读取</button>
  </section>
</template>

<style scoped>
.project-rules { max-width: 800px; }
.project-rules > .hint:first-child { margin-top: 0; }
.project-rule { margin: 16px 0; }
.project-rule .hint { margin: 0 0 8px; }
.project-rule textarea {
  display: block;
  width: 100%;
  padding: 10px 12px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--surface);
  color: var(--ink);
  font: inherit;
  resize: vertical;
}
.project-rule textarea::placeholder { color: var(--muted); }
.project-rule textarea:focus-visible { outline: 2px solid var(--blue); outline-offset: 2px; }
</style>
