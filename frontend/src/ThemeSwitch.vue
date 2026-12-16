<script setup>
import { ref, onMounted, onUnmounted } from 'vue'
import { Sun, Moon } from '@lucide/vue'

const key = 'databot.theme'
const theme = ref(document.documentElement.dataset.theme)
const choices = [
  { value: 'light', label: '浅色模式', icon: Sun },
  { value: 'dark', label: '柔和深色模式', icon: Moon },
]

function apply(value) {
  theme.value = value === 'light' ? 'light' : 'dark'
  document.documentElement.dataset.theme = theme.value
}

function select(value) {
  apply(value)
  try {
    localStorage.setItem(key, value)
  } catch {
    // Keep the in-page preference even if storage is unavailable.
  }
}

function sync(event) {
  if (event.key === key || event.key === null) apply(event.newValue)
}
onMounted(() => window.addEventListener('storage', sync))
onUnmounted(() => window.removeEventListener('storage', sync))
</script>

<template>
  <div class="theme-switch" role="group" aria-label="界面主题">
    <button
      v-for="choice in choices"
      :key="choice.value"
      type="button"
      :aria-label="choice.label"
      :title="choice.label"
      :aria-pressed="theme === choice.value"
      @click="select(choice.value)"
    >
      <component :is="choice.icon" :size="16" aria-hidden="true" />
    </button>
  </div>
</template>

<style scoped>
.theme-switch {
  display: flex;
  flex-shrink: 0;
  padding: 3px;
  border-radius: 20px;
  background: var(--surface-hover);
}
.theme-switch button {
  width: 32px;
  height: 26px;
  border-radius: 16px;
}
.theme-switch button[aria-pressed='true'] {
  background: var(--surface);
  color: var(--blue);
  box-shadow: 0 1px 4px #122b5033;
}
:root[data-theme='dark'] .theme-switch button[aria-pressed='true'] {
  background: #bad6ff;
  color: #213f72;
}
</style>
