<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { statisticsApi, type DetectionOutcome } from '../api/statistics'

const props = defineProps<{ examinationId: number; disabled?: boolean; reportRevision: number; reportStatus: string; archived: boolean }>()
const emit = defineEmits<{ dirty: [value: boolean]; saving: [value: boolean] }>()
const value = ref<DetectionOutcome>(), loading = ref(false), saving = ref(false), error = ref('')
const saved = ref('')
const dirty = computed(() => !!value.value && JSON.stringify([value.value.outcome, value.value.note]) !== saved.value)
const locked = computed(() => props.disabled || props.archived || !value.value?.editable || loading.value || saving.value)
function accept(data: DetectionOutcome) { value.value = data; saved.value = JSON.stringify([data.outcome, data.note]) }
watch(dirty, next => emit('dirty', next))
watch(saving, next => emit('saving', next))
let version = 0
async function load() {
  const token = ++version
  loading.value = true; error.value = ''
  try { const data = await statisticsApi.outcome(props.examinationId); if (token === version) accept(data) }
  catch (cause) { if (token === version) error.value = (cause as Error).message }
  finally { if (token === version) loading.value = false }
}
async function reload() {
  if (dirty.value) {
    try { await ElMessageBox.confirm('重新加载会放弃未保存的检出结论。', '重新加载结论', { confirmButtonText: '重新加载', cancelButtonText: '继续填写' }) }
    catch { return }
  }
  await load()
}
async function save() {
  if (!value.value || locked.value) return
  saving.value = true
  try { accept(await statisticsApi.saveOutcome(props.examinationId, value.value)); ElMessage.success('检出结论已保存，主页检出率已更新') }
  catch (cause) { ElMessage.error((cause as Error).message) }
  finally { saving.value = false }
}
watch(() => [props.examinationId, props.reportRevision, props.reportStatus, props.archived], () => { void load() }, { immediate: true })
onBeforeUnmount(() => { version++ })
</script>

<template>
  <section class="detection-form" v-loading="loading">
    <div class="detection-heading"><h3>检出结论登记</h3><ElButton link type="primary" :disabled="saving || loading" @click="reload">重新加载</ElButton></div>
    <p>依据医生登记的明确结论统计检出率。阳性 ÷（阳性 + 阴性）；未填写不计入分母，风险等级不自动转换为检出结论。</p>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" />
    <template v-else-if="value">
      <ElAlert v-if="value.stale" title="报告或分析结果已修改，原结论暂不计入统计，请完成报告后重新登记。" type="warning" :closable="false" />
      <ElForm label-position="top" :disabled="locked" class="detection-fields">
        <ElFormItem label="医生明确结论"><ElRadioGroup v-model="value.outcome" aria-label="医生明确结论"><ElRadioButton value="positive">阳性</ElRadioButton><ElRadioButton value="negative">阴性</ElRadioButton><ElRadioButton value="unknown">未填写</ElRadioButton></ElRadioGroup></ElFormItem>
        <ElFormItem label="结论依据 / 备注（选填）"><ElInput v-model="value.note" type="textarea" :autosize="{minRows:2,maxRows:5}" maxlength="500" show-word-limit placeholder="填写结论依据或补充说明" /></ElFormItem>
      </ElForm>
      <div class="detection-actions"><ElButton type="primary" :disabled="locked || !dirty" :loading="saving" @click="save">保存检出结论</ElButton><span v-if="dirty" class="hint">结论尚未保存</span><span v-else-if="value.updated_at" class="hint">已保存 · {{ new Date(value.updated_at).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) }}</span></div>
      <p v-if="!value.editable" class="hint">{{value.blocked_reason}}</p>
    </template>
  </section>
</template>

<style scoped>
.detection-form{margin:24px 0;padding:22px;border:1px solid #dce6ed;border-radius:8px;background:#f8fbfd}.detection-heading{display:flex;justify-content:space-between;align-items:center;gap:12px}.detection-heading h3{font-size:15px;margin:0}.detection-form p,.hint{font-size:12px;color:#718096;line-height:1.7}.detection-fields{display:grid;grid-template-columns:260px minmax(0,1fr);gap:20px;margin-top:16px}.detection-actions{display:flex;align-items:center;flex-wrap:wrap;gap:12px}@media(max-width:650px){.detection-fields{grid-template-columns:1fr;gap:0}}
</style>
