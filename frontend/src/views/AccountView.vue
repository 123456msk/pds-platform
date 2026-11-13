<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { Lock } from '@element-plus/icons-vue'
import type { FormInstance, FormRules } from 'element-plus'
import { useAuthStore } from '../stores/auth'
const auth = useAuthStore()
const router = useRouter()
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
  <div class="page-heading"><div><h1>账号安全</h1><p>管理您的登录密码与账号安全。</p></div></div>
  <ElAlert v-if="auth.user?.must_change_password" title="首次登录，请先修改初始密码后进入工作空间。" type="warning" show-icon :closable="false" class="page-alert" />
  <section class="content-panel account-panel"><div class="panel-title"><h2><ElIcon><Lock /></ElIcon>修改密码</h2></div><div class="account-form"><p class="muted-text">账号：{{ auth.user?.username }} · {{ auth.roleLabel }}。修改后全部会话将退出，请重新登录。</p><ElForm ref="form" :model="fields" :rules="rules" label-position="top" @submit.prevent="submit"><ElFormItem label="当前密码" prop="old"><ElInput v-model="fields.old" type="password" show-password autocomplete="current-password" :maxlength="128" /></ElFormItem><ElFormItem label="新密码" prop="next"><ElInput v-model="fields.next" type="password" show-password autocomplete="new-password" :maxlength="128" placeholder="6–128 位" /></ElFormItem><ElFormItem label="确认新密码" prop="confirm"><ElInput v-model="fields.confirm" type="password" show-password autocomplete="new-password" :maxlength="128" /></ElFormItem><ElAlert v-if="error" :title="error" type="error" :closable="false" show-icon class="page-alert" /><ElButton type="primary" native-type="submit" :loading="busy">更新密码</ElButton></ElForm></div></section>
</template>
