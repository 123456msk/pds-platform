<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { ArrowRight, Plus, RefreshRight, Search, Upload } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { doctorsApi } from '../api/doctors'
import { useAuthStore } from '../stores/auth'
import DoctorFormDialog from '../components/DoctorFormDialog.vue'
import DoctorImportDialog from '../components/DoctorImportDialog.vue'
import type { Page, User } from '../types'
const auth=useAuthStore(),query=ref(''),searchText=ref(''),page=ref(1),loading=ref(false),error=ref(''),adding=ref(false),importing=ref(false)
const result=ref<Page<User>>({items:[],total:0})
const unlocking=ref<number>(),clock=ref(Date.now())
let lockDeadlines=new Map<number,number>(),timer=0
// 重置密码弹窗
const resetVisible=ref(false),resetLoading=ref(false),resetId=ref(0),resetTarget=ref(''),resetPwd=ref('')
let version=0
async function load(){const current=++version;loading.value=true;error.value='';try{const data=await doctorsApi.list(query.value,page.value);if(current===version){clock.value=Date.now();lockDeadlines=new Map(data.items.map(row=>[row.id,clock.value+(row.login_retry_after||0)*1000]));result.value=data}}catch(e){if(current===version)error.value=(e as Error).message}finally{if(current===version)loading.value=false}}
function remaining(row:User){return Math.max(0,Math.ceil(((lockDeadlines.get(row.id)||0)-clock.value)/1000))}
async function unlock(row:User){if(unlocking.value!==undefined)return;unlocking.value=row.id;try{await doctorsApi.unlock(row.id);ElMessage.success('已解除登录限制，医生可使用原密码重新登录');await load()}catch(e){ElMessage.error((e as Error).message)}finally{unlocking.value=undefined}}
function search(){query.value=searchText.value.trim();page.value=1;void load()}
function saved(){page.value=1;void load()}
function time(value:string|null){return value?new Date(value.endsWith('Z')||/[+-]\d{2}:\d{2}$/.test(value)?value:`${value}Z`).toLocaleString('zh-CN',{hour12:false}):'尚未登录'}
async function toggleStatus(row:User){
  const enabling=!row.active
  const action=enabling?'启用':'停用'
  try{await ElMessageBox.confirm(`确定${action}账号「${row.display_name}（${row.username}）」吗？${enabling?'启用后可正常登录。':'停用后将立即注销其全部会话，无法再登录。'}`,'确认操作',{type:'warning',confirmButtonText:action,cancelButtonText:'取消'})}catch{return}
  try{await doctorsApi.setStatus(row.id,!row.active);ElMessage.success(`已${action}`);await load()}catch(e){ElMessage.error((e as Error).message)}
}
function openReset(row:User){resetId.value=row.id;resetTarget.value=`${row.display_name}（${row.username}）`;resetPwd.value='';resetVisible.value=true}
async function doReset(){
  if(resetPwd.value.length<6||resetPwd.value.length>128){ElMessage.warning('密码须为 6–128 位');return}
  resetLoading.value=true
  try{await doctorsApi.resetPassword(resetId.value,resetPwd.value);ElMessage.success('密码已重置，该账号下次登录需修改密码');resetVisible.value=false;await load()}catch(e){ElMessage.error((e as Error).message)}finally{resetLoading.value=false}
}
async function removeDoctor(row:User){
  try{await ElMessageBox.confirm(`确定删除账号「${row.display_name}（${row.username}）」吗？其名下患者、检查等业务数据将保留（创建人置空），仅删除账号本身，不可恢复。`,'删除账号',{type:'warning',confirmButtonText:'删除',cancelButtonText:'取消',confirmButtonClass:'el-button--danger'})}catch{return}
  try{await doctorsApi.remove(row.id);ElMessage.success('账号已删除');if(result.value.items.length===1&&page.value>1)page.value--;await load()}catch(e){ElMessage.error((e as Error).message)}
}
onMounted(()=>{void load();timer=window.setInterval(()=>{clock.value=Date.now()},1000)})
onUnmounted(()=>window.clearInterval(timer))
</script>
<template>
  <div class="page-breadcrumb">系统管理 <ElIcon><ArrowRight /></ElIcon><span>医生管理</span></div>
  <div class="page-heading"><div><h1>医生管理</h1><p>由管理员统一创建医生账号，支持单个添加、批量导入与账号生命周期管理。</p></div><div class="heading-actions"><ElButton :icon="Upload" @click="importing=true">批量导入</ElButton><ElButton type="primary" :icon="Plus" @click="adding=true">添加医生</ElButton></div></div>
  <ElAlert v-if="auth.showDemoHints" title="开发演示：当前为演示数据库；添加的账号仍使用真实登录校验。" type="warning" show-icon :closable="false" class="page-alert" />
  <section class="content-panel" aria-label="医生列表"><div class="panel-title"><h2>医生列表 <span>{{ result.total }}</span></h2><ElButton :icon="RefreshRight" :loading="loading" @click="load">刷新</ElButton></div>
    <div class="table-filters patient-filters"><ElForm inline @submit.prevent="search"><ElFormItem><ElInput v-model="searchText" placeholder="搜索账号 / 姓名 / 科室" :prefix-icon="Search" clearable :maxlength="80" aria-label="搜索医生" @clear="search" /></ElFormItem><ElFormItem><ElButton type="primary" native-type="submit" :loading="loading">查询</ElButton><ElButton @click="searchText='';search()">重置</ElButton></ElFormItem></ElForm></div>
    <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false"><template #default><ElButton link type="primary" @click="load">重新加载</ElButton></template></ElAlert>
    <ElTable v-else :data="result.items" v-loading="loading" row-key="id" class="case-table" :empty-text="query?'未找到匹配医生':'暂无医生账号，请单个添加或批量导入'">
      <ElTableColumn prop="username" label="账号" min-width="160" /><ElTableColumn prop="display_name" label="姓名" min-width="120" /><ElTableColumn prop="facility" label="医疗机构" min-width="160" /><ElTableColumn prop="department" label="科室" min-width="130" /><ElTableColumn label="角色" width="90"><template #default>医生</template></ElTableColumn><ElTableColumn label="账号状态" width="100"><template #default="{row}"><ElTag :type="row.active?'success':'info'">{{ row.active?'已启用':'已停用' }}</ElTag></template></ElTableColumn><ElTableColumn label="密码状态" min-width="140"><template #default="{row}"><ElTag v-if="row.must_change_password" type="warning">首次登录需修改</ElTag><span v-else>已设置</span></template></ElTableColumn><ElTableColumn label="最近登录" min-width="170"><template #default="{row}">{{ time(row.last_login_at) }}</template></ElTableColumn>
      <ElTableColumn label="登录限制" width="130"><template #default="{row}"><ElTag v-if="remaining(row)" type="warning">锁定 {{ remaining(row) }} 秒</ElTag><span v-else>正常</span></template></ElTableColumn>
      <ElTableColumn label="操作" width="310" fixed="right">
        <template #default="{row}">
          <ElButton link :type="row.active?'danger':'success'" @click="toggleStatus(row)">{{ row.active?'停用':'启用' }}</ElButton>
          <ElButton link type="primary" @click="openReset(row)">重置密码</ElButton>
          <ElButton v-if="remaining(row)||(row.failed_login_attempts||0)>0" link type="primary" :loading="unlocking===row.id" :disabled="unlocking!==undefined" @click="unlock(row)">解除限制</ElButton>
          <ElButton link type="danger" @click="removeDoctor(row)">删除</ElButton>
        </template>
      </ElTableColumn>
    </ElTable><div class="table-footer"><span>共 {{ result.total }} 位医生</span><ElPagination v-model:current-page="page" :total="result.total" :page-size="10" layout="prev, pager, next" background @current-change="load" /></div>
  </section>
  <DoctorFormDialog v-model="adding" @saved="saved" /><DoctorImportDialog v-model="importing" @saved="saved" />
  <ElDialog v-model="resetVisible" title="重置密码" width="min(440px, 95vw)" destroy-on-close>
    <p class="reset-target">账号：{{ resetTarget }}</p>
    <ElForm label-position="top"><ElFormItem label="新的临时密码"><ElInput v-model="resetPwd" type="password" :maxlength="128" show-password placeholder="6–128 位" @keyup.enter="doReset" /></ElFormItem></ElForm>
    <p class="reset-hint">重置后该账号下次登录需修改密码，且现有会话全部失效。</p>
    <template #footer><ElButton @click="resetVisible=false">取消</ElButton><ElButton type="primary" :loading="resetLoading" @click="doReset">确认重置</ElButton></template>
  </ElDialog>
</template>
<style scoped>
.reset-target { margin: 0 0 12px; color: #344054; font-size: 13px; }
.reset-hint { margin: 0; color: #98a2b3; font-size: 12px; }
</style>
