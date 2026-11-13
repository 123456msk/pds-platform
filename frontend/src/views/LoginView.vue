<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowRight, CircleCheck, InfoFilled, Lock, Monitor, RefreshRight, User, Warning } from '@element-plus/icons-vue'
import type { FormInstance, FormRules, InputInstance } from 'element-plus'
import { useAuthStore } from '../stores/auth'
import { ApiError } from '../api/client'
import BrandMark from '../components/BrandMark.vue'
import LoginFeatureShowcase from '../components/LoginFeatureShowcase.vue'

const auth = useAuthStore()
const route = useRoute()
const router = useRouter()
const form = ref<FormInstance>()
const usernameInput = ref<InputInstance>()
const fields = reactive({ username: '', password: '' })
const busy = ref(false)
const error = ref('')
const capsLock = ref(false)
const retryUntil = ref(0), clock = ref(Date.now())
const restrictionCode = ref('')
const retrySeconds = computed(() => Math.max(0, Math.ceil((retryUntil.value - clock.value) / 1000)))
let countdown = 0
const rules: FormRules = {
  username: [{ required: true, whitespace: true, message: '请输入账号', trigger: 'blur' }, { max: 32, message: '账号不能超过 32 位', trigger: 'blur' }],
  password: [{ required: true, message: '请输入密码', trigger: 'blur' }, { max: 128, message: '密码不能超过 128 位', trigger: 'blur' }],
}
const notice = computed(() => route.query.reason === 'invalidated' ? '登录状态已失效，账号可能已在其他位置登录，请重新登录。' : route.query.reason === 'changed' ? '登录账号或会话已在其他标签页变更，请重新登录。' : route.query.reason === 'expired' ? '会话已过期，请重新登录。' : route.query.reason === 'password-changed' ? '密码已更新，请使用新密码登录。' : route.query.reason === 'unavailable' ? '暂时无法确认登录状态，请检查服务后重试。' : '')

onMounted(() => {
  // Desktop only: avoid popping the soft keyboard on phones and tablets.
  if (window.matchMedia('(pointer: fine)').matches) usernameInput.value?.focus()
  countdown = window.setInterval(() => { clock.value = Date.now() }, 500)
})
onUnmounted(() => window.clearInterval(countdown))

function syncVisibleCredentials() {
  // Some password managers fill DOM values without dispatching Vue input
  // events. Submit the values the user can actually see, never stale state.
  const element = form.value?.$el
  if (!(element instanceof HTMLFormElement)) return
  const visible = new FormData(element)
  const username = visible.get('username'), password = visible.get('password')
  if (typeof username === 'string') fields.username = username
  if (typeof password === 'string') fields.password = password
}

async function submit() {
  if (busy.value) return
  busy.value = true
  try {
    syncVisibleCredentials()
    const valid = await form.value?.validate().catch(() => false)
    if (!valid) return
    error.value = ''
    await auth.login(fields.username.trim(), fields.password)
    fields.password = ''
    retryUntil.value = 0
    await router.replace(auth.user?.must_change_password ? '/account' : '/patients')
  } catch (e) {
    error.value = (e as Error).message
    retryUntil.value = e instanceof ApiError && e.retryAfter ? Date.now() + e.retryAfter * 1000 : 0
    restrictionCode.value = e instanceof ApiError ? e.code : ''
    clock.value = Date.now()
  }
  finally { busy.value = false }
}
function fillDemo(username: string) {
  if (!auth.showDemoHints || busy.value) return
  fields.username = username
  fields.password = 'PdsDemo2026!'
  error.value = ''
  form.value?.clearValidate()
}
function trackCaps(event: KeyboardEvent) { capsLock.value = event.getModifierState?.('CapsLock') ?? false }
</script>

<template>
  <div class="signin-page">
    <div class="signin-backdrop" aria-hidden="true" />
    <header class="signin-header">
      <BrandMark />
      <span class="signin-intranet"><span class="status-dot" />院内部署 · 安全访问</span>
    </header>
    <main class="signin-main">
      <section class="signin-story" aria-label="平台介绍">
        <div class="signin-caption"><span />多模态影像 · 临床协同</div>
        <h1>让影像更清晰，<br />让诊断<span>更从容。</span></h1>
        <p class="signin-description">连接医学影像与临床工作，让每一次检查更清晰。</p>
        <LoginFeatureShowcase />
        <div class="signin-trust">
          <!-- <span>医生 / 管理员双角色</span> -->
          <span>患者与检查集中管理</span>
          <span>院内网络部署</span>
        </div>
      </section>
      <section class="signin-card" aria-labelledby="login-title">
        <div class="signin-eyebrow"><span>工作空间</span><i>/</i>SIGN IN</div>
        <h2 id="login-title">欢迎登录</h2>
        <p class="signin-subtitle">使用您的院内账号，进入工作空间</p>
        <ElAlert v-if="notice" :title="notice" :type="route.query.reason === 'password-changed' ? 'success' : 'warning'" show-icon :closable="false" class="login-alert" />
        <ElAlert v-if="auth.configError" title="登录服务暂不可用" type="error" :closable="false" show-icon class="login-alert"><template #default>{{ auth.configError }} <ElButton link type="primary" :icon="RefreshRight" @click="auth.loadConfig">重试</ElButton></template></ElAlert>
        <ElForm ref="form" :model="fields" :rules="rules" label-position="top" size="large" @submit.prevent="submit" hide-required-asterisk>
          <ElFormItem label="账号" prop="username">
            <ElInput ref="usernameInput" v-model="fields.username" name="username" autocomplete="username" placeholder="请输入院内账号" :prefix-icon="User" :maxlength="32" :disabled="busy" @input="error = ''" />
          </ElFormItem>
          <ElFormItem label="密码" prop="password">
            <ElInput v-model="fields.password" name="password" type="password" autocomplete="current-password" placeholder="请输入登录密码" :prefix-icon="Lock" show-password :maxlength="128" :disabled="busy" @input="error = ''" @keydown="trackCaps" @keyup="trackCaps" @blur="capsLock = false" />
          </ElFormItem>
          <p v-if="capsLock" class="signin-caps"><ElIcon><Warning /></ElIcon>大写锁定已开启，请注意密码大小写</p>
          <div class="signin-form-help">
            <span><ElIcon><InfoFilled /></ElIcon>账号由管理员统一分配</span>
            <ElPopover placement="top" :width="245" trigger="click" content="请联系院内系统管理员核实账号或重置密码。"><template #reference><ElButton link type="primary">忘记密码？</ElButton></template></ElPopover>
          </div>
          <div v-if="error" class="form-error" role="alert"><ElIcon><Warning /></ElIcon>{{ retrySeconds ? (restrictionCode === 'network_limited' ? `当前网络尝试过多，约 ${retrySeconds} 秒后可重试。` : `账号暂时锁定，约 ${retrySeconds} 秒后可重试；管理员解除后可立即登录。`) : retryUntil ? '等待时间已结束，可以重新登录。' : error }}</div>
          <ElButton type="primary" native-type="submit" class="signin-submit" :loading="busy" :disabled="Boolean(auth.configError)">{{ busy ? '正在验证账号…' : '登 录' }}<ElIcon v-if="!busy"><ArrowRight /></ElIcon></ElButton>
        </ElForm>
        <div class="signin-security"><ElIcon><CircleCheck /></ElIcon><span>仅限院内人员访问，请妥善保管您的账号信息</span></div>
        <div v-if="auth.showDemoHints" class="signin-demo">
          <div class="signin-demo-heading"><ElIcon><Monitor /></ElIcon><strong>开发演示</strong><i /><span>虚构账号与病例，仅用于功能预览</span></div>
          <div class="signin-demo-buttons"><ElButton size="small" :disabled="busy" @click="fillDemo('doctor')">填入医生账号</ElButton><ElButton size="small" :disabled="busy" @click="fillDemo('admin')">填入管理员账号</ElButton></div>
        </div>
        <div class="signin-assistance"><span>需要开通账号？</span><ElPopover placement="top" :width="250" trigger="click" content="院内账号由系统管理员统一创建，请联系管理员申请开通。"><template #reference><ElButton link type="primary">请联系系统管理员</ElButton></template></ElPopover></div>
      </section>
    </main>
    <footer class="signin-footer"><span>PDS 影像诊断平台 <i /> 多模态影像 · 临床协同</span><span>院内专用系统 <i /> v0.1.0</span></footer>
  </div>
</template>

<style src="../styles/login.css" scoped />
