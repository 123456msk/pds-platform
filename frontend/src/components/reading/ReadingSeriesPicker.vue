<script setup lang="ts">
import { ref, watch } from 'vue'
import { imagingApi } from '../../api/imaging'
import type { ImagingSeriesRecord } from '../../types'
const visible = defineModel<boolean>({ default: false })
const props = defineProps<{ examinationId: number }>()
const emit = defineEmits<{ selected: [ids: number[]] }>()
const items = ref<ImagingSeriesRecord[]>([]), selected = ref<number[]>([]), busy = ref(false), error = ref('')
let version = 0
watch(() => [visible.value, props.examinationId], async () => {
  const serial = ++version
  if (!visible.value || !props.examinationId) return
  busy.value = true; error.value = ''; selected.value = []; items.value = []
  try { const result = await imagingApi.series(props.examinationId); if (serial === version) items.value = result.items.filter(item => item.conversion_status === 'ready' && !!item.nifti_path) }
  catch (cause) { if (serial === version) error.value = cause instanceof Error ? cause.message : '序列读取失败' }
  finally { if (serial === version) busy.value = false }
}, { immediate: true })
function confirm() { if (selected.value.length) { emit('selected', [...selected.value]); visible.value = false } }
function toggle(id:number){selected.value=selected.value.includes(id)?selected.value.filter(value=>value!==id):[...selected.value,id]}
</script>
<template>
  <ElDialog v-model="visible" title="选择阅片影像" width="min(760px, 94vw)" destroy-on-close>
    <p class="series-hint">仅打开勾选的原始序列。分析结果请从对应阶段的“查看结果”进入。</p>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" />
    <ElCheckboxGroup v-model="selected" v-loading="busy" class="series-choices">
      <div v-for="item in items" :key="item.id" class="series-choice" @click="toggle(item.id)"><ElCheckbox :value="item.id" :aria-label="item.series_description || item.series_type" @click.stop /><span><b>{{ item.series_type.toUpperCase() }}</b> {{ item.series_description || item.protocol_name || `序列 ${item.id}` }}<small>{{ item.width }} × {{ item.height }} × {{ item.slice_count }}</small></span></div>
      <ElEmpty v-if="!busy && !items.length" description="暂无准备完成的影像，请先完成影像导入" :image-size="60" />
    </ElCheckboxGroup>
    <template #footer><ElButton @click="visible = false">取消</ElButton><ElButton type="primary" :disabled="!selected.length || busy" @click="confirm">打开所选 {{ selected.length || '' }} 个序列</ElButton></template>
  </ElDialog>
</template>
<style scoped>
.series-hint{font-size:12px;color:#7e93ad;margin:0 0 16px}.series-choices{max-height:55vh;overflow:auto}.series-choice{display:flex;align-items:center;gap:10px;padding:10px;border-bottom:1px solid var(--el-border-color-light)}.series-choice>span{font-size:13px;line-height:1.5;min-width:0;flex:1;overflow-wrap:anywhere}.series-choice :deep(.el-checkbox){flex-shrink:0;margin-right:0}.series-choices{font-size:13px;line-height:1.5}.series-choice b{font-size:11px;margin-right:8px}.series-choice small{display:block;color:#8194ac;margin-top:5px}
</style>
