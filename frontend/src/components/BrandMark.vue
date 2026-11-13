<script setup lang="ts">
import { FirstAidKit } from '@element-plus/icons-vue'
defineProps<{ compact?: boolean; inverse?: boolean }>()
</script>

<template>
  <div class="brand" :class="{ inverse }">
    <span class="brand-symbol"><ElIcon :size="24"><FirstAidKit /></ElIcon></span>
    <div v-if="!compact"><strong>PDS <span>影像诊断平台</span></strong><small>MULTIMODAL AI DIAGNOSTICS</small></div>
  </div>
</template>
