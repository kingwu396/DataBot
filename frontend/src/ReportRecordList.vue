<script setup>
import { computed, ref } from 'vue'
import { ChevronRight, Search } from '@lucide/vue'

const props = defineProps({
  title: String,
  items: Array,
})
const selected = defineModel({ type: String, required: true })
const query = ref('')
const visible = computed(() => {
  const term = query.value.trim().toLowerCase()
  return props.items.filter((item) =>
    [item.ref, item.title, item.level].some((value) => value?.toLowerCase().includes(term)),
  )
})
const current = computed(() => visible.value.find((item) => item.key === selected.value) ?? visible.value[0])
</script>

<template>
  <div class="record-browser">
    <section class="record-list" :class="{ 'single-record': items.length === 1 }" :aria-label="title">
      <div class="record-list-title">
        <h2>{{ title }}</h2>
        <span>{{ items.length }}</span>
      </div>
      <div v-if="items.length > 5" class="finder">
        <Search :size="15" />
        <input v-model="query" type="search" :aria-label="'搜索' + title" placeholder="搜索编号、内容或级别" />
      </div>
      <ul v-if="visible.length" class="record-list-rows">
        <li v-for="item in visible" :key="item.key">
          <button
            type="button"
            class="record-list-item"
            :aria-pressed="item.key === current?.key"
            @click="selected = item.key"
          >
            <span class="record-list-meta"
              ><b>{{ item.ref }}</b
              ><span v-if="item.level" class="badge" :data-level="item.level">{{ item.level }}</span></span
            >
            <span class="record-list-name" :title="item.title">{{ item.title }}</span>
            <ChevronRight :size="16" />
          </button>
        </li>
      </ul>
      <p v-else class="hint">没有匹配的记录</p>
    </section>
    <div class="record-detail" aria-live="polite">
      <slot v-if="current" :record="current.data" />
      <p v-else class="hint">换个关键词试试。</p>
    </div>
  </div>
</template>
