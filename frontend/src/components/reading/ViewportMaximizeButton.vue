<script setup lang="ts">
import { CopyDocument, FullScreen } from '@element-plus/icons-vue'
defineProps<{ expanded: boolean; label: string }>()
</script>

<template>
  <button type="button" class="maximize-window" :aria-label="label" :title="label" :aria-pressed="expanded">
    <component :is="expanded ? CopyDocument : FullScreen" aria-hidden="true" />
  </button>
</template>

<style scoped>
.maximize-window{display:inline-grid;place-items:center;box-sizing:border-box;flex:none;width:24px;height:22px;padding:0;border:1px solid #ffffff45;border-radius:3px;background:#0002;color:inherit;line-height:1;cursor:pointer}
.maximize-window:hover{background:#ffffff20}
.maximize-window svg{display:block;width:14px;height:14px;fill:currentColor}
</style>
