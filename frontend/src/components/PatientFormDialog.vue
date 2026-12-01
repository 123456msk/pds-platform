<script setup lang="ts">
import { computed, reactive, ref, useId, watch } from 'vue'
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import { patientsApi } from '../api/patients'
import type { PatientRecord, Sex } from '../types'

const visible = defineModel<boolean>({default:false})
const props = defineProps<{ patient?: PatientRecord | null; disabled?: boolean }>()
const editing = computed(() => !!props.patient)
const revision = ref('')
const emit = defineEmits<{saved:[patient:PatientRecord]}>()
const form = ref<FormInstance>()
const formId = useId()
const fields = reactive({ patient_number:'', name:'', sex:'unknown' as Sex, age:undefined as number | undefined, phone:'', notes:'' })
const busy = ref(false)
const error = ref('')
const rules: FormRules = {
  name:[{required:true, whitespace:true, message:'请输入患者姓名', trigger:'blur'}],
  age:[{type:'integer', min:0, max:130, message:'请输入 0–130 岁的整数',trigger:'change'}],
  phone:[{pattern:/^[0-9+() -]{5,24}$/,message:'请输入正确的联系电话',trigger:'blur'}],
}
watch(visible, value => {
  if (!value) return
  const current = props.patient
  Object.assign(fields, {
    patient_number: current?.patient_number ?? '',
    name: current?.name ?? '',
    sex: current?.sex ?? 'unknown',
    age: current?.age ?? undefined,
    phone: current?.phone ?? '',
    notes: current?.notes ?? '',
  })
  revision.value = current?.revision ?? ''
  error.value = ''
})
async function save() {
  if (busy.value || props.disabled || !form.value) return
  busy.value=true; error.value=''
  try {
    fields.name = fields.name.trim()
    fields.phone = fields.phone.trim()
    fields.notes = fields.notes.trim()
    if (!await form.value.validate().catch(() => false)) return
    const patient = props.patient
      ? await patientsApi.update(props.patient.id, {
          name: fields.name, sex: fields.sex, age: fields.age ?? null,
          phone: fields.phone, notes: fields.notes, expected_revision: revision.value,
        })
      : await patientsApi.create({
          name: fields.name, phone: fields.phone || undefined, notes: fields.notes || undefined,
        })
    ElMessage.success(editing.value?'患者资料已更新':'患者已添加'); visible.value=false; emit('saved',patient)
  } catch(e) { error.value=(e as Error).message }
  finally { busy.value=false }
}
</script>
<template>
  <ElDialog v-model="visible" :title="editing?'编辑患者资料':'添加患者'" :width="editing?'600px':'420px'" class="business-dialog" destroy-on-close :close-on-click-modal="!busy" :close-on-press-escape="!busy" :show-close="!busy">
    <ElForm :id="formId" ref="form" :model="fields" :rules="rules" :disabled="busy||disabled" label-position="top" @submit.prevent="save">
      <ElFormItem v-if="editing" label="患者编号"><ElInput :model-value="fields.patient_number" disabled /></ElFormItem>
      <div :class="{ 'form-grid': editing }">
        <ElFormItem label="姓名" prop="name"><ElInput v-model="fields.name" placeholder="请输入患者姓名" :maxlength="50" /></ElFormItem>
        <ElFormItem v-if="editing" label="性别"><ElSelect v-model="fields.sex" aria-label="患者性别"><ElOption label="男" value="male" /><ElOption label="女" value="female" /><ElOption label="未填写" value="unknown" /></ElSelect></ElFormItem>
      </div>
      <div :class="{ 'form-grid': editing }">
        <ElFormItem v-if="editing" label="年龄（岁）" prop="age"><ElInputNumber v-model="fields.age" :min="0" :max="130" :precision="0" controls-position="right" placeholder="选填" /></ElFormItem>
        <ElFormItem label="联系电话" prop="phone"><ElInput v-model="fields.phone" placeholder="选填" :maxlength="24" /></ElFormItem>
      </div>
      <ElFormItem label="备注"><ElInput v-model="fields.notes" type="textarea" :rows="3" placeholder="患者相关补充信息，选填" :maxlength="1000" show-word-limit /></ElFormItem>
      <p v-if="editing" class="muted-text">患者编号固定。修改资料仅用于后续工作，历史分析保留当时的输入。</p>
      <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false" />
    </ElForm>
    <template #footer><ElButton :disabled="busy" @click="visible=false">取消</ElButton><ElButton type="primary" native-type="submit" :form="formId" :loading="busy" :disabled="disabled">{{ editing?'保存修改':'保存患者' }}</ElButton></template>
  </ElDialog>
</template>
