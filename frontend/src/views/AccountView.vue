<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Lock } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { request } from '../api/client'
import type { User } from '../types'
import type { FormInstance, FormRules } from 'element-plus'
import { useAuthStore } from '../stores/auth'
const auth = useAuthStore()
const router = useRouter()
const profile = reactive({ display_name: auth.user?.display_name || '', department: auth.user?.department || '', facility: auth.user?.facility || '' })
const profileBusy = ref(false)
const profileError = ref('')
async function saveProfile() {
  if (profileBusy.value) return
  if (!profile.display_name.trim() || !profile.department.trim()) { profileError.value = '请填写医生姓名和科室'; return }
  profileBusy.value = true
  profileError.value = ''
  try {
    auth.user = await request<User>('/auth/profile', { method: 'PATCH', body: JSON.stringify(profile) })
    Object.assign(profile, { display_name: auth.user.display_name, department: auth.user.department, facility: auth.user.facility })
    ElMessage.success('账号资料已保存，新报告将自动带入')
  } catch (e) { profileError.value = (e as Error).message }
  finally { profileBusy.value = false }
}
const form = ref<FormInstance>()
const fields = reactive({ old: '', next: '', confirm: '' })
const busy = ref(false)
const error = ref('')
const rules: FormRules = {
  old: [{ required: true, message: '请输入当前密码', trigger: 'blur' }],
  next: [{ required: true, message: '请输入新密码', trigger: 'blur' }, { validator: (_rule, value: string, callback) => callback(value.length >= 6 && value.length <= 128 ? undefined : new Error('请输入 6–128 位密码')), trigger: 'blur' }],
  confirm: [{ required: true, message: '请再次输入新密码', trigger: 'blur' }, { validator: (_rule, value: string, callback) => callback(value === fields.next ? undefined : new Error('两次密码不一致')), trigger: 'blur' }],
}
async function submit() {
  if (busy.value || !await form.value?.validate().catch(() => false)) return
  busy.value = true
  error.value = ''
  try { await auth.changePassword(fields.old, fields.next); fields.old = fields.next = fields.confirm = ''; await router.replace({ name: 'login', query: { reason: 'password-changed' } }) }
  catch (e) { error.value = (e as Error).message }
  finally { busy.value = false }
}
</script>
<template>
  <div class="page-heading"><div><h1>账号信息与安全</h1><p>管理您的医生资料、医疗机构与登录密码。</p></div></div>
  <section v-if="!auth.user?.must_change_password" class="content-panel account-panel" style="margin-bottom: 24px">
    <div class="panel-title"><h2>医生资料</h2></div>
    <div class="account-form">
      <ElForm :model="profile" label-position="top" @submit.prevent="saveProfile">
        <ElFormItem label="登录账号"><ElInput :model-value="auth.user?.username" disabled /></ElFormItem>
        <ElFormItem label="医生姓名" required><ElInput v-model="profile.display_name" :maxlength="50" /></ElFormItem>
        <ElFormItem label="医疗机构"><ElInput v-model="profile.facility" :maxlength="150" placeholder="请输入医疗机构名称" /></ElFormItem>
        <ElFormItem label="科室" required><ElInput v-model="profile.department" :maxlength="80" /></ElFormItem>
        <ElAlert v-if="profileError" :title="profileError" type="error" :closable="false" show-icon class="page-alert" />
        <ElButton type="primary" native-type="submit" :loading="profileBusy">保存资料</ElButton>
      </ElForm>
    </div>
  </section>
  <ElAlert v-if="auth.user?.must_change_password" title="首次登录，请先修改初始密码后进入工作空间。" type="warning" show-icon :closable="false" class="page-alert" />
  <section class="content-panel account-panel"><div class="panel-title"><h2><ElIcon><Lock /></ElIcon>修改密码</h2></div><div class="account-form"><p class="muted-text">账号：{{ auth.user?.username }} · {{ auth.roleLabel }}。修改后全部会话将退出，请重新登录。</p><ElForm ref="form" :model="fields" :rules="rules" label-position="top" @submit.prevent="submit"><ElFormItem label="当前密码" prop="old"><ElInput v-model="fields.old" type="password" show-password autocomplete="current-password" :maxlength="128" /></ElFormItem><ElFormItem label="新密码" prop="next"><ElInput v-model="fields.next" type="password" show-password autocomplete="new-password" :maxlength="128" placeholder="6–128 位" /></ElFormItem><ElFormItem label="确认新密码" prop="confirm"><ElInput v-model="fields.confirm" type="password" show-password autocomplete="new-password" :maxlength="128" /></ElFormItem><ElAlert v-if="error" :title="error" type="error" :closable="false" show-icon class="page-alert" /><ElButton type="primary" native-type="submit" :loading="busy">更新密码</ElButton></ElForm></div></section>
</template>
