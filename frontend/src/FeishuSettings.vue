<script setup>
import { Send } from '@lucide/vue'
import { computed, onMounted, ref } from 'vue'

const props = defineProps({ projectName: String, request: {type:Function, required:true} })
const emit = defineEmits(['saved'])
const profiles = ref(null), editor = ref(null), restoreTarget = ref(null)
const message = ref(''), error = ref(''), saving = ref(false), confirmingEdit = ref(false)
const endpoint = '/api/feishu/settings'
const dirty = computed(() => {
  if (!editor.value) return false
  const { profile, draft } = editor.value
  return !profile || draft.name !== profile.name || draft.project !== profile.project || draft.group !== profile.group ||
    !!draft.webhook || !!draft.signing_secret || draft.clear_signing_secret ||
    draft.app_id !== (profile.app_id || '') || draft.chat_id !== (profile.chat_id || '') || !!draft.app_secret
})

async function load() {
  try { profiles.value = (await props.request(endpoint)).profiles }
  catch { error.value = '无法读取飞书配置，请检查后端。' }
}

function begin(profile = null) {
  error.value = ''; message.value = ''; confirmingEdit.value = false
  const draft = {name:profile?.name || '', project:profile?.project || props.projectName || 'DataBot', group:profile?.group || '',
    kind:profile?.kind || 'webhook', webhook:'', signing_secret:'', clear_signing_secret:false,
    app_id:profile?.app_id || '', chat_id:profile?.chat_id || '', app_secret:''}
  editor.value = {profile, draft}
}

function cancel(refresh = false) {
  editor.value = null; restoreTarget.value = null; confirmingEdit.value = false; error.value = ''
  if (refresh) load()
}

function submit() {
  if (!dirty.value || saving.value || confirmingEdit.value) return
  if (editor.value.profile) confirmingEdit.value = true
  else save()
}

async function mutate(path, method, body, success) {
  saving.value = true; error.value = ''; message.value = ''
  try {
    const saved = await props.request(path, {
      method, headers:{'Content-Type':'application/json'}, body:JSON.stringify(body),
    })
    const index = profiles.value.findIndex(profile => profile.id === saved.id)
    if (index < 0) profiles.value.push(saved)
    else profiles.value[index] = saved
    cancel()
    message.value = success
    emit('saved')
  } catch (exc) { error.value = exc.message }
  finally { saving.value = false }
}

function save() {
  if (!editor.value || saving.value) return
  const { profile, draft } = editor.value
  if (profile) return mutate(`${endpoint}/${profile.id}`, 'PUT', {...draft, revision:profile.revision}, '已更新配置，上一版可恢复。')
  return mutate(endpoint, 'POST', draft, '已新增一份飞书配置。')
}

function requestRestore(profile) {
  error.value = ''; message.value = ''
  restoreTarget.value = profile
}

function restore() {
  if (!restoreTarget.value || saving.value) return
  const {id, revision} = restoreTarget.value
  return mutate(`${endpoint}/${id}/restore`, 'POST', {revision}, '已恢复上一版配置。')
}

onMounted(load)
</script>

<template>
  <section class="panel feishu-config" id="feishu-settings">
    <div class="section-title">
      <h2><Send />发送配置</h2>
      <small v-if="profiles">{{ profiles.length ? `${profiles.length} 份已保存` : '尚未配置' }}</small>
    </div>
    <div v-if="profiles" class="profile-body">
      <div class="profile-toolbar">
        <p class="hint">每份配置对应一个发送目标。发送前在分析结果里选择目标。</p>
        <button class="primary" type="button" :disabled="!!editor || !!restoreTarget" @click="begin()">新增配置</button>
      </div>
      <div v-if="!profiles.length && !editor" class="empty"><Send :size="32"/><strong>还没有发送目标</strong>支持群 Webhook 和企业自建应用机器人</div>
      <ul v-else class="profile-list" aria-label="已保存的飞书配置">
        <li v-for="profile in profiles" :key="profile.id">
          <div class="profile-meta">
            <strong>{{ profile.name }}</strong>
            <small>{{ profile.group }} · 项目 {{ profile.project }} · {{ profile.kind === 'app' ? '企业自建应用' : '群 Webhook' }}</small>
          </div>
          <div class="profile-actions">
            <button class="secondary" type="button" :aria-label="`编辑 ${profile.name}`" :disabled="!!editor || !!restoreTarget" @click="begin(profile)">编辑</button>
            <button v-if="profile.previous" class="secondary" type="button" :aria-label="`恢复 ${profile.name} 的上一版`" :disabled="!!editor || !!restoreTarget" @click="requestRestore(profile)">恢复上一版</button>
          </div>
        </li>
      </ul>
      <div v-if="restoreTarget" class="review" role="group" aria-label="确认恢复">
        <p>将「{{ restoreTarget.name }}」恢复为「{{ restoreTarget.previous.name }}」？恢复后的发送目标为「{{ restoreTarget.previous.group }}」，项目为「{{ restoreTarget.previous.project }}」。</p>
        <div class="profile-actions">
          <button class="secondary" type="button" :disabled="saving" @click="restore">确认恢复</button>
          <button class="secondary" type="button" :disabled="saving" @click="cancel(true)">取消</button>
        </div>
      </div>
      <form v-if="editor" class="profile-editor" @submit.prevent="submit">
        <h3>{{ editor.profile ? `编辑 ${editor.profile.name}` : '新增飞书配置' }}</h3>
        <fieldset :disabled="saving || confirmingEdit">
          <div class="settings-grid">
            <div><label for="feishu-kind">接入方式</label><select id="feishu-kind" v-model="editor.draft.kind" :disabled="!!editor.profile"><option value="webhook">群自定义机器人 Webhook</option><option value="app">企业自建应用机器人</option></select></div>
            <div><label for="feishu-name">配置名称</label><input id="feishu-name" v-model.trim="editor.draft.name" placeholder="例如 测试群通知" maxlength="80" required></div>
            <div><label for="feishu-project">项目名称</label><input id="feishu-project" v-model.trim="editor.draft.project" maxlength="80" required></div>
            <div><label for="feishu-group">{{ editor.draft.kind === 'app' ? '会话名称（便于辨认）' : '飞书群名称' }}</label><input id="feishu-group" v-model.trim="editor.draft.group" maxlength="80" required></div>
            <template v-if="editor.draft.kind === 'webhook'">
              <div><label for="feishu-webhook">机器人 Webhook</label><input id="feishu-webhook" v-model.trim="editor.draft.webhook" type="password" autocomplete="off" :required="!editor.profile || editor.draft.group !== editor.profile.group" :placeholder="editor.profile ? '留空保留原地址' : '粘贴群机器人的 Webhook'"></div>
              <div><label for="feishu-sign">签名密钥（可选）</label><input id="feishu-sign" v-model.trim="editor.draft.signing_secret" type="password" autocomplete="off" :disabled="editor.draft.clear_signing_secret" :placeholder="editor.profile?.has_signing_secret && !editor.draft.webhook ? '留空保留原密钥' : '机器人开启签名时填写'"></div>
            </template>
            <template v-else>
              <div><label for="feishu-app-id">App ID</label><input id="feishu-app-id" v-model.trim="editor.draft.app_id" placeholder="cli_..." required></div>
              <div><label for="feishu-app-secret">App Secret</label><input id="feishu-app-secret" v-model.trim="editor.draft.app_secret" type="password" autocomplete="off" :required="!editor.profile || editor.draft.app_id !== editor.profile.app_id" :placeholder="editor.profile ? '留空保留原密钥' : '填写应用密钥'"></div>
              <div><label for="feishu-chat-id">目标会话 ID</label><input id="feishu-chat-id" v-model.trim="editor.draft.chat_id" placeholder="oc_..." required></div>
            </template>
          </div>
          <label v-if="editor.draft.kind === 'webhook' && editor.profile?.has_signing_secret && !editor.draft.webhook && !editor.draft.signing_secret" class="redact-choice"><input type="checkbox" v-model="editor.draft.clear_signing_secret">清除已保存的签名密钥</label>
          <p v-if="editor.draft.kind === 'webhook'" class="hint">实际收件群由 Webhook 决定。更换地址后需要填写新机器人的签名密钥（如果开启了签名）。</p>
          <p v-else class="hint">应用需发布并开通发消息权限。可填与机器人的单聊会话 ID，也可填群 ID。发到群聊时，机器人需已入群且有发言权限。会话名称仅用于显示。</p>
        </fieldset>
        <div v-if="confirmingEdit" class="review" role="group" aria-label="确认修改">
          <p>更新「{{ editor.profile.name }}」？上一版会保留。</p>
          <p class="hint">保存后的配置为「{{ editor.draft.name }}」，发送目标为「{{ editor.draft.group }}」，项目为「{{ editor.draft.project }}」。</p>
          <p v-if="editor.draft.webhook || editor.draft.signing_secret || editor.draft.clear_signing_secret" class="hint">这次修改包含 Webhook 或签名设置。</p>
          <p v-if="editor.draft.kind === 'app'" class="hint">App ID 为 {{ editor.draft.app_id }}，目标会话 ID 为 {{ editor.draft.chat_id }}。{{ editor.draft.app_secret ? '这次将更新应用密钥。' : '' }}</p>
          <div class="profile-actions">
            <button class="secondary" type="button" :disabled="saving" @click="save">确认更新</button>
            <button class="secondary" type="button" :disabled="saving" @click="confirmingEdit = false">返回编辑</button>
            <button class="secondary" type="button" :disabled="saving" @click="cancel(true)">放弃修改</button>
          </div>
        </div>
        <div v-else class="profile-actions">
          <button class="primary" type="submit" :disabled="saving || !dirty">{{ saving ? '保存中…' : editor.profile ? '检查修改' : '保存新配置' }}</button>
          <button class="secondary" type="button" :disabled="saving" @click="cancel(true)">取消</button>
        </div>
      </form>
    </div>
    <p v-if="message" class="notice" role="status">{{ message }}</p>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
  </section>
</template>

<style scoped>
.feishu-config { margin: 0 0 20px; }
small { font-weight: 400; color: var(--muted); }
.profile-body { padding-top: 14px; }
.profile-toolbar, .profile-list li { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.profile-list { display: grid; gap: 8px; margin: 12px 0 0; padding-left: 0; list-style: none; }
.profile-list li { padding: 12px 14px; background: var(--surface-soft); border-radius: 9px; }
.profile-meta { min-width: 0; overflow-wrap: anywhere; }
.profile-meta small { display: block; margin-top: 6px; }
.profile-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.profile-actions button { font-size: 13px; }
button:disabled { opacity: .55; cursor: default; }
.profile-editor { margin-top: 16px; }
.profile-editor h3 { margin: 0 0 14px; }
fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.settings-grid { grid-template-columns: 1fr 1fr; }
.review { margin-top: 12px; padding: 12px 16px; background: var(--surface-hover); border-radius: 9px; }
.review p { margin: 0 0 8px; overflow-wrap: anywhere; }
@media (max-width: 760px) {
  .settings-grid { grid-template-columns: 1fr; }
  .profile-toolbar, .profile-list li { flex-wrap: wrap; }
}
</style>
