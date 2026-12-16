<script setup>
import { computed, ref, watch } from 'vue'
import { FileText, ChevronRight, ArrowRight, Trash2, Search, RefreshCw, Inbox, History } from '@lucide/vue'
import { formatDate, statusLabels, groupOf } from './tasks'
const props = defineProps({ items: Array, compact: Boolean, loading: Boolean, deleting: Boolean, busyId: String })
const emit = defineEmits(['open', 'more', 'delete', 'refresh'])
const tab = ref('all'),
  query = ref(''),
  selected = ref([])
const groups = {
  all: '全部',
  active: '进行中',
  completed: '分析成功',
  partial: '部分识别',
  failed: '分析失败',
  cancelled: '已停止',
}
const rows = computed(() =>
  props.compact
    ? props.items.slice(0, 5)
    : props.items.filter(
        (item) =>
          (tab.value === 'all' || groupOf(item) === tab.value) &&
          item.filename.toLowerCase().includes(query.value.trim().toLowerCase()),
      ),
)
const removable = computed(() => rows.value.filter((item) => groupOf(item) !== 'active').map((item) => item.id))
watch([tab, query], () => (selected.value = []))
watch(removable, (ids) => (selected.value = selected.value.filter((id) => ids.includes(id))))
defineExpose({filter(key) { tab.value = key; query.value = '' }})
function findings(item) {
  if (item.result?.inspection?.no_new_data) return '无新增'
  const count = item.result?.agents?.recognition?.findings?.length
  return count == null ? '—' : count + ' 项'
}
</script>
<template>
  <section class="panel tasks" :class="{ compact }">
    <div v-if="compact" class="section-title">
      <h2><History />最近分析</h2>
      <button class="link" @click="emit('more')">查看全部<ArrowRight :size="15" /></button>
    </div>
    <template v-else>
      <div class="table-actions">
        <div class="finder">
          <Search :size="17" /><input
            v-model="query"
            type="search"
            aria-label="搜索分析记录"
            placeholder="按文件名搜索"
          />
        </div>
        <button class="secondary" :disabled="loading" @click="emit('refresh')">
          <RefreshCw :size="15" :class="{ spin: loading }" />刷新
        </button>
        <button
          class="secondary destructive"
          :disabled="!selected.length || deleting"
          @click="emit('delete', selected)"
        >
          <Trash2 :size="15" />删除所选 {{ selected.length || '' }}
        </button>
      </div>
      <div class="report-tabs">
        <button v-for="(name, id) in groups" :key="id" @click="tab = id" :aria-pressed="tab === id">
          {{ name }}<span>{{ id === 'all' ? items.length : items.filter((i) => groupOf(i) === id).length }}</span>
        </button>
      </div>
    </template>
    <div v-if="rows.length" class="row-layout">
      <div class="task-row headings">
        <input
          v-if="!compact"
          type="checkbox"
          :disabled="!removable.length || deleting"
          :checked="!!removable.length && removable.length === selected.length"
          :indeterminate="!!selected.length && selected.length < removable.length"
          @change="selected = $event.target.checked ? removable : []"
          aria-label="全选可删除记录"
        />
        <span>日志文件</span><span v-if="!compact">来源</span><span class="when">分析时间</span
        ><span>识别问题</span><span>状态</span><span v-if="!compact">操作</span>
      </div>
      <div class="task-row" v-for="item in rows" :key="item.id" :class="{ selected: selected.includes(item.id) }">
        <input
          v-if="!compact"
          v-model="selected"
          :value="item.id"
          type="checkbox"
          :disabled="groupOf(item) === 'active' || deleting"
          :aria-label="'选择 ' + item.filename"
        />
        <button class="task-open" :disabled="!!busyId && item.id !== busyId" @click="emit('open', item)">
          <span class="file-name"
            ><FileText :size="17" /><span :title="item.filename">{{ item.filename }}</span></span
          >
          <span v-if="!compact">{{
            item.trigger === 'scheduled' ? '定时巡检' : item.result?.inspection ? '增量巡检' : '手动分析'
          }}</span>
          <span class="when">{{ formatDate(item.created_at) }}</span>
          <span :class="{ problem: item.result?.agents?.recognition?.findings?.length }">{{
            findings(item)
          }}</span>
          <span class="pill" :class="groupOf(item)">{{ statusLabels[item.status] || '进行中' }}</span>
          <ChevronRight v-if="compact" :size="15" /><span v-else class="link">查看</span>
        </button>
        <button
          v-if="!compact"
          class="icon-button destructive"
          :disabled="deleting || groupOf(item) === 'active'"
          :aria-label="'删除 ' + item.filename"
          @click="emit('delete', [item.id])"
        >
          <Trash2 :size="16" />
        </button>
      </div>
    </div>
    <div class="empty" v-else>
      <Inbox :size="32" /><strong>{{
        loading ? '正在加载…' : items.length ? '没有匹配的记录' : '还没有分析记录'
      }}</strong>
      <p v-if="!loading">
        {{ items.length ? '换个文件名或状态试试。' : '选择一份日志开始分析，结果会保存在本机。' }}
      </p>
    </div>
  </section>
</template>
