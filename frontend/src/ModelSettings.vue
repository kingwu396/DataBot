<script setup>
import { ref, computed, watch } from 'vue'
import { Cpu } from '@lucide/vue'
import PrivacyWarning from './PrivacyWarning.vue'
const props = defineProps({ request: Function, busy: Boolean })
const api = props.request
const emit = defineEmits(['state'])
const saved = ref(null)
const feedbackError = ref(false)
const settings = ref({
  provider: 'openai',
  profiles: {
    ollama: { base_url: 'http://127.0.0.1:11434', model: '' },
    openai: { base_url: 'https://api.openai.com/v1', model: '' },
  },
  redact: true,
  rewrite: false,
  api_key: '',
  has_api_key: false,
})
const settingsMessage = ref(''),
  saving = ref(false),
  testing = ref(false),
  testMessage = ref('')
const models = ref([]),
  loadingModels = ref(false),
  modelsMessage = ref('')
let modelsRequestId = 0
const savedSettings = ref('')

const savedRemoteUrl = ref('')
const keyPlaceholder = computed(() =>
  settings.value.has_api_key &&
  settings.value.profiles.openai.base_url.replace(/\/+$/, '') === savedRemoteUrl.value
    ? '已保存，留空保持不变'
    : '按当前服务要求填写',
)
const configSnapshot = () =>
  JSON.stringify([settings.value.provider, settings.value.profiles, settings.value.redact, settings.value.rewrite])
const hasUnsavedSettings = computed(() => configSnapshot() !== savedSettings.value || !!settings.value.api_key)
watch(
  () => [
    settings.value.provider,
    settings.value.profiles[settings.value.provider].base_url,
    settings.value.api_key,
  ],
  () => {
    modelsRequestId++
    models.value = []
    modelsMessage.value = ''
    loadingModels.value = false
  },
)
function changeProvider() {
  settingsMessage.value = '修改后请保存配置。'
  testMessage.value = ''
}
function selectModel(event) {
  if (event.target.value) settings.value.profiles[settings.value.provider].model = event.target.value
}
async function fetchModels() {
  const requestId = ++modelsRequestId
  models.value = []
  modelsMessage.value = ''
  loadingModels.value = true
  try {
    const result = await api('/api/settings/models', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        provider: settings.value.provider,
        base_url: settings.value.profiles[settings.value.provider].base_url,
        api_key: settings.value.api_key || null,
      }),
    })
    if (requestId !== modelsRequestId) return
    models.value = result.models
    modelsMessage.value = result.models.length
      ? `获取到 ${result.models.length} 个模型，请在下拉列表中选择。`
      : '未获取到可用模型，请手动输入模型名称。'
  } catch (e) {
    if (requestId === modelsRequestId) modelsMessage.value = e.message
  } finally {
    if (requestId === modelsRequestId) loadingModels.value = false
  }
}
async function saveSettings() {
  feedbackError.value = false
  testMessage.value = ''
  saving.value = true
  settingsMessage.value = ''
  try {
    const saved = await api('/api/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(settings.value),
    })
    applyModelSettings(saved)
    settingsMessage.value = '模型配置已保存。'
  } catch (e) {
    feedbackError.value = true
    settingsMessage.value = e.message
  } finally {
    saving.value = false
  }
}
async function testConnection() {
  if (hasUnsavedSettings.value) {
    testMessage.value = '请先保存模型配置。'
    return
  }
  feedbackError.value = false
  settingsMessage.value = ''
  testing.value = true
  testMessage.value = ''
  try {
    await api('/api/settings/test', { method: 'POST' })
    testMessage.value = '连接成功，模型已响应。'
  } catch (e) {
    feedbackError.value = true
    testMessage.value = e.message
  } finally {
    testing.value = false
  }
}
function applyModelSettings(data) {
  saved.value = data
  const snapshot = JSON.parse(JSON.stringify(data))
  settings.value = { ...snapshot, api_key: '' }
  savedSettings.value = configSnapshot()
  savedRemoteUrl.value = data.profiles.openai.base_url.replace(/\/+$/, '')
}

watch(
  hasUnsavedSettings,
  () => {
    testMessage.value = ''
    settingsMessage.value = ''
  },
  { flush: 'sync' },
)
watch([saved, hasUnsavedSettings], () => {
  const value = saved.value
  if (value)
    emit('state', {
      name: value.profiles[value.provider].model,
      provider: value.provider,
      redact: value.redact,
      dirty: hasUnsavedSettings.value,
    })
})
async function load() {
  applyModelSettings(await api('/api/settings'))
}
defineExpose({ load })
</script>
<template>
  <section class="panel model-panel">
    <div class="section-title">
      <div>
        <h2><Cpu />模型服务</h2>
      </div>
      <p v-if="saved && hasUnsavedSettings" class="caution" role="status">修改未保存，保存后可测试连接</p>
      <p v-else>两个 Agent 使用同一配置</p>
    </div>
    <fieldset :disabled="!saved || saving || testing">
      <div class="settings-grid">
        <div>
          <label for="provider">接入方式</label
          ><select id="provider" v-model="settings.provider" @change="changeProvider">
            <option value="openai">外部 OpenAI 兼容 API</option>
            <option value="ollama">本机 Ollama</option>
          </select>
        </div>
        <div>
          <label for="base">服务地址</label
          ><input
            id="base"
            v-model.trim="settings.profiles[settings.provider].base_url"
            placeholder="模型服务地址"
          />
        </div>
        <div>
          <label for="model">模型名称</label
          ><input
            id="model"
            v-model.trim="settings.profiles[settings.provider].model"
            :placeholder="settings.provider === 'ollama' ? '例如 qwen3.5:35b-a3b' : '选择或手动填写模型名称'"
          />
          <div class="model-list-control">
            <select
              aria-label="可用模型"
              :disabled="!models.length"
              :value="
                models.includes(settings.profiles[settings.provider].model)
                  ? settings.profiles[settings.provider].model
                  : ''
              "
              @change="selectModel"
            >
              <option value="">{{ models.length ? '选择模型' : '请先获取模型' }}</option>
              <option v-for="model in models" :key="model" :value="model">{{ model }}</option></select
            ><button
              class="secondary"
              type="button"
              :disabled="loadingModels || busy || saving || testing"
              @click="fetchModels"
            >
              {{ loadingModels ? '获取中…' : '获取模型' }}
            </button>
          </div>
          <p v-if="modelsMessage" class="hint" role="status">{{ modelsMessage }}</p>
        </div>
        <div v-if="settings.provider === 'openai'">
          <label for="key">API 密钥</label
          ><input id="key" v-model="settings.api_key" type="password" :placeholder="keyPlaceholder" />
        </div>
      </div>
      <label class="redact-choice"><input type="checkbox" v-model="settings.redact" />发送给模型前脱敏</label>
      <PrivacyWarning
        v-if="!settings.redact"
        :destination="settings.provider === 'ollama' ? '所选 Ollama 服务' : '所选外部模型服务'"
      />
      <label class="redact-choice">
        <input type="checkbox" v-model="settings.rewrite" />额外调用模型整理表达（增加耗时，默认关闭）
      </label>
      <p class="hint">
        <template v-if="settings.redact">脱敏规则可能无法覆盖所有敏感信息。</template>
        远程 API 密钥以本机受限权限文件保存。切换接入方式不会覆盖另一套配置。
      </p>
    </fieldset>
    <div class="button-row">
      <button class="primary" :disabled="!saved || saving || busy || testing" @click="saveSettings">
        {{ saving ? '保存中…' : '保存配置' }}
      </button>
      <button
        class="secondary"
        :disabled="!saved || saving || busy || testing || hasUnsavedSettings"
        @click="testConnection"
      >
        {{ testing ? '测试中…' : '测试连接' }}</button><button
        v-if="saved && hasUnsavedSettings"
        class="secondary"
        :disabled="saving"
        @click="applyModelSettings(saved)"
      >
        撤销修改
      </button>
    </div>
    <p class="hint">测试连接只发送简短测试文本，不发送日志；远程服务可能产生调用费用。</p>
    <span v-if="settingsMessage" :class="feedbackError ? 'error' : 'notice'" role="status">{{
      settingsMessage
    }}</span
    ><span v-if="testMessage" :class="feedbackError ? 'error' : 'notice'" role="status">{{ testMessage }}</span>
  </section>
</template>
