<script setup>
import { ShieldAlert } from '@lucide/vue'

defineProps({
  destination: { type: String, required: true },
  notification: Boolean,
})
</script>

<template>
  <div class="notice warn privacy-warning" role="status">
    <ShieldAlert :size="18" aria-hidden="true" />
    <div>
      <strong>未开启脱敏</strong>
      <p>
        <template v-if="notification">{{ destination }}可能收到消息中的账号、访问令牌或业务数据。请核对内容和接收范围。</template>
        <template v-else>日志内容会在未经脱敏的情况下发送给{{ destination }}，可能包含账号、访问令牌或业务数据。请确认这些内容允许发送。</template>
      </p>
    </div>
  </div>
</template>
