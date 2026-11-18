<script setup lang="ts">
import { reactive, ref, watch } from 'vue'
import { ElMessage, type FormInstance, type FormRules } from 'element-plus'
import { doctorsApi } from '../api/doctors'
const visible=defineModel<boolean>({default:false}),emit=defineEmits<{saved:[]}>()
const form=ref<FormInstance>(),busy=ref(false),error=ref('')
const fields=reactive({username:'',display_name:'',department:'泌尿外科',facility:'',temporary_password:''})
const rules:FormRules={
  username:[{required:true,message:'请输入医生账号',trigger:'blur'},{pattern:/^[a-zA-Z][a-zA-Z0-9_.-]{2,31}$/,message:'3–32 位，以字母开头，可含数字、点、下划线和短横线',trigger:'blur'}],
  display_name:[{required:true,whitespace:true,message:'请输入医生姓名',trigger:'blur'}],department:[{required:true,whitespace:true,message:'请输入科室',trigger:'blur'}],
  temporary_password:[{required:true,message:'请设置初始密码',trigger:'blur'},{validator:(_rule,value:string,callback)=>callback(value.length>=6&&value.length<=128?undefined:new Error('密码须为 6–128 位')),trigger:'blur'}],
}
watch(visible,value=>{if(value){Object.assign(fields,{username:'',display_name:'',department:'泌尿外科',facility:'',temporary_password:''});error.value=''}})
async function save(){if(busy.value||!await form.value?.validate().catch(()=>false))return;busy.value=true;error.value='';try{await doctorsApi.create({...fields});fields.temporary_password='';ElMessage.success('医生账号已创建，首次登录需修改密码');visible.value=false;emit('saved')}catch(e){error.value=(e as Error).message}finally{busy.value=false}}
</script>
<template>
  <ElDialog v-model="visible" title="添加医生" width="560px" class="business-dialog" destroy-on-close :close-on-click-modal="!busy" :close-on-press-escape="!busy" :show-close="!busy" @closed="fields.temporary_password=''">
    <ElForm ref="form" :model="fields" :rules="rules" label-position="top" @submit.prevent="save">
      <ElFormItem label="账号" prop="username"><ElInput v-model="fields.username" placeholder="医生登录账号" :maxlength="32" autocomplete="off" /></ElFormItem>
      <div class="form-grid"><ElFormItem label="姓名" prop="display_name"><ElInput v-model="fields.display_name" :maxlength="50" placeholder="请输入医生姓名" /></ElFormItem><ElFormItem label="科室" prop="department"><ElInput v-model="fields.department" :maxlength="80" /></ElFormItem></div>
      <ElFormItem label="医疗机构" prop="facility"><ElInput v-model="fields.facility" :maxlength="150" placeholder="请输入医疗机构名称" /></ElFormItem>
      <ElFormItem label="初始密码" prop="temporary_password"><ElInput v-model="fields.temporary_password" type="password" show-password :maxlength="128" autocomplete="new-password" placeholder="6–128 位" /></ElFormItem>
      <ElAlert title="新账号仅分配医生角色，首次登录必须修改初始密码。" type="info" show-icon :closable="false" />
      <ElAlert v-if="error" class="detail-note" :title="error" type="error" show-icon :closable="false" />
    </ElForm>
    <template #footer><ElButton :disabled="busy" @click="visible=false">取消</ElButton><ElButton type="primary" :loading="busy" @click="save">创建医生账号</ElButton></template>
  </ElDialog>
</template>
