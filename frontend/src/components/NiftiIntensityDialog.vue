<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import type { ImagingSeriesRecord } from '../types'
import { imagingApi } from '../api/imaging'
const props = defineProps<{ examinationId: number; disabled?: boolean }>()
const emit = defineEmits<{ changed: [] }>()
const visible = ref(false), busy = ref(false), row = ref<ImagingSeriesRecord>()
const form = reactive({ space: '', slope: undefined as number | undefined, intercept: undefined as number | undefined })
const needsConversion = computed(() => ['ct_raw', 'pet_scaled'].includes(form.space))
function open(value: ImagingSeriesRecord) {
  row.value = value
  Object.assign(form, { space: '', slope: undefined, intercept: undefined }, value.model_input_metadata?.intensity || {})
  visible.value = true
}
async function save() {
  if (props.disabled || !row.value || !form.space || (needsConversion.value && (form.slope == null || form.intercept == null))) return
  busy.value = true
  try {
    await imagingApi.intensity(props.examinationId, row.value.id, { space: form.space, slope: needsConversion.value ? form.slope! : 1, intercept: needsConversion.value ? form.intercept! : 0 })
    emit('changed'); visible.value = false; ElMessage.success('强度设置已保存，已有分析需基于新设置重新执行')
  } catch (e) { ElMessage.error((e as Error).message) }
  finally { busy.value = false }
}
defineExpose({ open })
</script>
<template>
  <ElDialog v-model="visible" :title="`${row?.modality || ''} NIfTI 强度设置`" width="min(560px, 95vw)" append-to-body :close-on-click-modal="!busy" :show-close="!busy">
    <p>{{ row?.series_description }}</p>
    <ElAlert title="这里设置应用 NIfTI 文件头缩放后的强度单位。默认 CT 为 HU，PET 为 Bq/mL。" type="info" :closable="false" />
    <ElForm label-position="top" :disabled="disabled || busy" class="intensity-form">
      <ElFormItem label="文件中的像素值">
        <ElSelect v-model="form.space" placeholder="选择已核实的强度类型">
          <template v-if="row?.modality === 'CT'"><ElOption value="ct_hu" label="已换算为 HU" /><ElOption value="ct_raw" label="原始像素，需要换算为 HU" /></template>
          <template v-else><ElOption value="pet_raw" label="原始 DICOM 像素" /><ElOption value="pet_scaled" label="已换算，且已知与原始像素的转换关系" /><ElOption value="pet_bqml" label="活度浓度 Bq/mL" /><ElOption value="pet_suvbw" label="按体重归一化 SUVbw" /></template>
        </ElSelect>
      </ElFormItem>
      <template v-if="needsConversion">
        <p>{{ row?.modality === 'CT' ? 'HU = 当前像素 × slope + intercept' : '当前像素 = 原始 DICOM 像素 × slope + intercept' }}</p>
        <ElFormItem label="slope（乘数）"><ElInputNumber v-model="form.slope" :min="0.000000000001" :controls="false" placeholder="填写实际换算乘数" /></ElFormItem>
        <ElFormItem label="intercept（偏移量）"><ElInputNumber v-model="form.intercept" :controls="false" placeholder="填写实际偏移量" /></ElFormItem>
      </template>
      <p v-if="row?.modality === 'PET'">色表不改变强度。当前预测模型接口要求原始 PET 像素；BQML 或 SUVbw 可用于阅片与对齐，预测需匹配相应强度的模型。</p>
      <p>更新设置会使已有分析流程失效，需要重新执行。</p>
    </ElForm>
    <template #footer><ElButton :disabled="busy" @click="visible = false">取消</ElButton><ElButton type="primary" :loading="busy" :disabled="disabled || !form.space || (needsConversion && (form.slope == null || form.slope <= 0 || form.intercept == null))" @click="save">确认并保存</ElButton></template>
  </ElDialog>
</template>
<style scoped>.intensity-form{margin-top:20px}p{font-size:13px;color:#7a879a;line-height:1.7}.el-input-number{width:100%}</style>
