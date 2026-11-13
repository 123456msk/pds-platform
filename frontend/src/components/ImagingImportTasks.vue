<script setup lang="ts">
import { computed } from 'vue'
import { Loading } from '@element-plus/icons-vue'
import { isImportActive, useImagingImportsStore } from '../stores/imagingImports'
import type { ImportStage } from '../stores/imagingImports'

const props = defineProps<{ examinationId: number }>()
const imports = useImagingImportsStore()
const tasks = computed(() => imports.tasks.filter(task => task.examinationId === props.examinationId))
const labels: Record<ImportStage, string> = {
  packing: '本地打包中', uploading: '本地打包完成，正在上传', queued: '文件已上传，等待处理',
  parsing: '后端处理中，正在核验序列并转换', ready: '导入完成', failed: '需要处理',
}
</script>

<template>
  <div v-if="tasks.length" class="import-tasks" aria-live="polite" aria-label="影像导入进度">
    <div v-for="task in tasks" :key="task.id" class="import-task" :class="{ 'has-error': task.stage === 'failed' }">
      <div class="task-heading">
        <strong><ElIcon v-if="isImportActive(task)" class="is-loading"><Loading /></ElIcon>{{ task.modality === 'MRI' ? 'MRI' : 'PET/CT' }} · {{ labels[task.stage] }}</strong>
        <ElButton v-if="!isImportActive(task) && !task.local.series.length" link size="small" @click="imports.dismiss(task.id)">收起</ElButton>
      </div>
      <p v-if="task.fileNames.length" class="task-files" :title="task.fileNames.join('、')">{{ task.fileNames[0] }}<span v-if="task.fileCount > 1"> 等 {{ task.fileCount }} 个文件</span></p>
      <p v-else>服务器导入任务 · {{ task.fileCount }} 个上传文件</p>
      <p v-if="task.stage === 'uploading'">可继续浏览页面，请保持当前标签页打开。</p>
      <p v-else-if="task.stage === 'queued' || task.stage === 'parsing'">处理完成后自动更新序列列表，无需停留在导入窗口。</p>
      <p v-else-if="task.stage === 'ready'">已识别 {{ task.parsedCount }} 个序列。</p>
      <p v-if="task.local.unreadable">部分文件的本地信息未能完整读取，待后端核验后补全。</p>
      <p v-if="task.notice" class="task-notice">{{ task.notice }}</p>
      <p v-if="task.error" class="task-error">{{ task.error }}</p>
    </div>
  </div>
</template>

<style scoped>
.import-tasks { display: grid; gap: 10px; margin-bottom: 14px; }
.import-task { padding: 12px 14px; border: 1px solid #dce8f5; border-radius: 8px; background: #f6faff; min-width: 0; }
.task-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
.task-heading strong { display: flex; align-items: center; gap: 7px; color: #2467b2; font-size: 13px; }
.import-task p { margin: 6px 0 0; font-size: 12px; color: #667085; line-height: 1.6; overflow-wrap: anywhere; }
.import-task .task-files { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.import-task.has-error { border-color: #f5d7bd; background: #fffaf5; }
.import-task.has-error strong, .import-task .task-error, .import-task .task-notice { color: #a15c17; }
</style>
