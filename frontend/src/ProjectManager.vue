<script setup>
import { computed, nextTick, ref } from 'vue'
import {
  Folders,
  Plus,
  Pencil,
  Search,
  X,
  Archive,
  RotateCcw,
  ArrowUpRight,
  FolderOpen,
  CalendarClock,
  DatabaseBackup,
  Bell,
  ChevronRight,
  Check,
  Copy,
} from '@lucide/vue'
import { projectId, switchProject } from './project'
import { statusLabels, formatDate } from './tasks'

const props = defineProps({ rows: Array, request: Function, compact: Boolean })
const emit = defineEmits(['changed', 'notify'])
const query = ref(''),
  archived = ref(false),
  dialog = ref(),
  mode = ref(''),
  draft = ref({}),
  saving = ref(false),
  error = ref('')
const visible = computed(() =>
  props.rows.filter(
    (p) =>
      p.archived === archived.value &&
      (props.compact ||
        [p.name, p.owner, p.id].join(' ').toLowerCase().includes(query.value.trim().toLowerCase())),
  ),
)
const paths = computed(() =>
  mode.value === 'create'
    ? {
        logs: 'data/projects/' + (draft.value.id || '项目标识') + '/logs',
        raw: 'data/projects/' + (draft.value.id || '项目标识') + '/raw',
      }
    : draft.value,
)
function open(action, row) {
  mode.value = action
  draft.value = row ? { ...row } : { name: '', owner: '', id: '' }
  error.value = ''
  nextTick(() => dialog.value.showModal())
}
defineExpose({ create: () => open('create') })
const copied = ref('')
async function copyPath(path) {
  try {
    await navigator.clipboard.writeText(path)
    copied.value = path
    setTimeout(() => {
      copied.value = ''
    }, 1600)
  } catch {
    error.value = '请选中路径手动复制'
  }
}
async function save() {
  if (saving.value) return
  if (mode.value !== 'archive' && !draft.value.name.trim()) {
    error.value = '请填写项目名称'
    return
  }
  saving.value = true
  error.value = ''
  const { name, owner, id } = draft.value
  const create = mode.value === 'create',
    archive = mode.value === 'archive'
  try {
    const suffix = create ? '' : '/' + id + (archive ? '/archive' : '')
    await props.request('/api/projects' + suffix, {
      method: create ? 'POST' : 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(
        create ? { name, owner, id } : archive ? { archived: !draft.value.archived } : { name, owner },
      ),
    })
    dialog.value.close()
    if (archive && projectId === id) return switchProject('default', 'projects')
    archived.value = archive && !draft.value.archived
    query.value = ''
    emit('changed')
    emit(
      'notify',
      create
        ? '项目已创建，进入项目后可配置模型和巡检。'
        : archive
          ? archived.value
            ? '项目已归档'
            : '项目已恢复'
          : '项目资料已保存',
    )
  } catch (e) {
    error.value = e.message
  } finally {
    saving.value = false
  }
}
</script>
<template>
  <section class="projects">
    <div class="section-title">
      <h2 v-if="compact">
        <Folders />项目列表<small>{{ visible.length }}</small>
      </h2>
      <div v-else class="report-tabs">
        <button
          v-for="a in [false, true]"
          :key="String(a)"
          :aria-pressed="a === archived"
          @click="archived = a"
        >
          {{ a ? '已归档' : '在用项目' }}<span>{{ rows.filter((r) => r.archived === a).length }}</span>
        </button>
      </div>
      <a v-if="compact" href="#projects" class="link">管理项目 <ChevronRight :size="15" /></a>
      <div v-else class="finder">
        <Search :size="16" /><input
          aria-label="搜索项目"
          placeholder="搜索项目或责任人"
          v-model="query"
          type="search"
        />
      </div>
    </div>
    <div class="project-row project-labels">
      <span>项目名称</span><span>责任人</span><span>日志文件</span><span>每日巡检</span><span>待处理告警</span
      ><span>最近分析</span><span>操作</span>
    </div>
    <div v-for="p in visible" :key="p.id" class="project-row" :class="{ current: p.id === projectId }">
      <button
        class="project-name"
        :disabled="p.unavailable || archived"
        @click="switchProject(p.id, 'analysis')"
      >
        <span class="project-symbol"><Folders :size="19" /></span>
        <span
          ><strong>{{ p.name }}</strong
          ><small>{{ p.id === projectId ? '当前项目' : p.id }}</small></span
        >
      </button>
      <span data-label="责任人">{{ p.owner || '未指定' }}</span>
      <span data-label="日志文件">{{ p.log_count ?? '—' }}</span>
      <button
        data-label="每日巡检"
        :disabled="archived || p.unavailable"
        class="project-plan"
        @click="switchProject(p.id, 'schedule')"
      >
        <i :class="{ enabled: p.schedule }"></i>{{ p.schedule || '已暂停' }}
      </button>
      <button
        data-label="待处理告警"
        :disabled="archived || p.unavailable"
        :class="{ caution: p.pending }"
        @click="switchProject(p.id, 'alerts')"
      >
        {{ p.pending ?? '—' }}
      </button>
      <button
        data-label="最近分析"
        :disabled="!p.last || archived || p.unavailable"
        class="latest"
        @click="switchProject(p.id, 'report/' + p.last.id)"
      >
        <template v-if="p.unavailable">目录不可用</template>
        <template v-else-if="p.last"
          ><span
            >{{ statusLabels[p.last.status] || '进行中'
            }}<small>{{ formatDate(p.last.created_at).slice(5) }}</small></span
          ></template
        >
        <template v-else>暂无记录</template>
      </button>
      <div class="project-buttons">
        <button
          v-if="!archived"
          class="icon-button"
          :aria-label="'编辑 ' + p.name"
          title="编辑项目"
          @click="open('edit', p)"
        >
          <Pencil :size="15" />
        </button>
        <button
          v-if="!compact && p.id !== 'default'"
          class="icon-button"
          :aria-label="(archived ? '恢复 ' : '归档 ') + p.name"
          :title="archived ? '恢复项目' : '归档项目'"
          @click="open('archive', p)"
        >
          <component :is="archived ? RotateCcw : Archive" :size="16" />
        </button>
        <button
          v-if="!archived"
          class="link"
          :disabled="p.unavailable"
          @click="switchProject(p.id, 'analysis')"
        >
          进入<ArrowUpRight :size="15" />
        </button>
      </div>
      <div class="project-info" v-if="!compact && !archived">
        <span><FolderOpen />{{ p.logs }}</span
        ><button :disabled="p.unavailable" @click="switchProject(p.id, 'backups')">
          <DatabaseBackup />{{ p.raw }}{{ p.backup ? '（自动备份）' : '' }}
        </button>
        <button :disabled="p.unavailable" @click="switchProject(p.id, 'schedule')">
          <CalendarClock />{{ p.filename || '选择巡检日志' }}
        </button>
        <button :disabled="p.unavailable" @click="switchProject(p.id, 'alerts')">
          <Bell />自动告警{{ p.notify ? '已启用' : '已暂停' }}
        </button>
      </div>
    </div>
    <div class="empty" v-if="!visible.length">
      <Folders :size="28" />{{ query ? '没有匹配的项目' : archived ? '暂时没有归档项目' : '正在读取项目' }}
    </div>
    <dialog ref="dialog" aria-labelledby="project-title" @cancel="saving && $event.preventDefault()">
      <form class="guide project-form" @submit.prevent="save">
        <div class="section-title">
          <h2 id="project-title">
            <Folders />{{
              mode === 'create'
                ? '新建项目'
                : mode === 'edit'
                  ? '编辑项目'
                  : draft.archived
                    ? '恢复项目'
                    : '归档项目'
            }}
          </h2>
          <button
            class="icon-button"
            type="button"
            :disabled="saving"
            @click="dialog.close()"
            aria-label="关闭"
          >
            <X :size="18" />
          </button>
        </div>
        <p v-if="mode === 'archive'">
          {{
            draft.archived
              ? '恢复后可以继续使用项目，定时任务需自行开启。'
              : '归档将暂停项目使用并保留历史与配置。未发送的告警将保留至恢复并重新启用后。'
          }}确认{{ draft.archived ? '恢复' : '归档' }}「{{ draft.name }}」？
        </p>
        <template v-else>
          <label
            >项目名称<input
              autofocus
              required
              v-model.trim="draft.name"
              maxlength="48"
              placeholder="例如 预测服务"
          /></label>
          <label v-if="mode === 'create'"
            >项目标识<input
              required
              v-model.trim="draft.id"
              maxlength="32"
              pattern="[a-z][a-z0-9_\-]{0,31}"
              placeholder="例如 forecast"
              title="小写字母开头，可使用小写字母、数字、下划线和短横线"
          /></label>
          <small v-if="mode === 'create'">小写字母开头，可用数字、下划线和短横线。创建后标识固定。</small>
          <label>责任人<input v-model.trim="draft.owner" maxlength="48" placeholder="可选" /></label>
          <div v-for="(label, key) in { logs: '日志目录', raw: '数据目录' }" :key="key" class="path-line">
            <span>{{ label }}</span><code>{{ paths[key] }}</code>
            <button
              v-if="mode === 'edit'"
              type="button"
              class="icon-button"
              :aria-label="'复制' + label"
              @click="copyPath(paths[key])"
            >
              <component :is="copied === paths[key] ? Check : Copy" :size="15" />
            </button>
          </div>
          <p class="hint">
            {{
              mode === 'create'
                ? '创建时自动建立两个目录。新项目需单独配置模型和飞书。'
                : '路径相对于 DataBot 根目录。修改名称不会移动文件，也不会改变飞书配置。'
            }}
          </p>
        </template>
        <p v-if="error" class="error" role="alert">{{ error }}</p>
        <div class="button-row">
          <button type="button" class="secondary" :disabled="saving" @click="dialog.close()">取消</button>
          <button class="primary" :disabled="saving">
            <Plus v-if="mode === 'create'" :size="16" />{{
              saving
                ? '保存中…'
                : mode === 'create'
                  ? '创建项目'
                  : mode === 'edit'
                    ? '保存修改'
                    : draft.archived
                      ? '确认恢复'
                      : '确认归档'
            }}
          </button>
        </div>
      </form>
    </dialog>
  </section>
</template>
