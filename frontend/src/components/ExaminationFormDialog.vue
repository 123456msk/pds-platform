<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import { patientsApi } from '../api/patients'
import { formatPatientAge } from '../utils/patientAge'
import { recordEditingState } from '../utils/recordEditing'
const recordReadonly=recordEditingState.readonly
import type { ExaminationRecord, PatientRecord } from '../types'
const visible=defineModel<boolean>({default:false})
const props=defineProps<{patient:PatientRecord}>()
const emit=defineEmits<{saved:[exam:ExaminationRecord]}>()
const form=ref<FormInstance>()
const fields=reactive({exam_date:'', modalities:[] as string[], notes:''})
const busy=ref(false), error=ref('')
const rules:FormRules={exam_date:[{required:true,message:'请选择检查日期',trigger:'change'}]}
watch(visible,value=>{if(value){const date=new Date();Object.assign(fields,{exam_date:`${date.getFullYear()}-${String(date.getMonth()+1).padStart(2,'0')}-${String(date.getDate()).padStart(2,'0')}`,modalities:[],notes:''});error.value=''}})
async function save(){
  if(recordReadonly.value||busy.value||!await form.value?.validate().catch(()=>false))return
  busy.value=true;error.value=''
  try{const exam=await patientsApi.createExamination(props.patient.id,{...fields});ElMessage.success('检查已创建');visible.value=false;emit('saved',exam)}
  catch(e){error.value=(e as Error).message}finally{busy.value=false}
}
</script>
<template>
  <ElDialog v-model="visible" title="新建检查" width="600px" class="business-dialog" destroy-on-close :close-on-click-modal="!busy" :close-on-press-escape="!busy" :show-close="!busy">
    <div class="dialog-patient"><strong>{{ patient.name }}</strong><span>{{ patient.patient_number }} · {{ formatPatientAge(patient.age) }}</span></div>
    <ElForm ref="form" :model="fields" :rules="rules" :disabled="recordReadonly || busy" label-position="top" @submit.prevent="save">
      <ElFormItem label="检查日期" prop="exam_date"><ElDatePicker v-model="fields.exam_date" type="date" value-format="YYYY-MM-DD" placeholder="请选择检查日期" :editable="false" /></ElFormItem>
      <ElFormItem label="检查说明"><ElInput v-model="fields.notes" type="textarea" :rows="4" :maxlength="2000" show-word-limit placeholder="填写本次检查的临床资料或说明，选填" /></ElFormItem>
      <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false" />
    </ElForm>
    <template #footer><ElButton :disabled="busy" @click="visible=false">取消</ElButton><ElButton type="primary" :disabled="recordReadonly" :loading="busy" @click="save">创建检查</ElButton></template>
  </ElDialog>
</template>
