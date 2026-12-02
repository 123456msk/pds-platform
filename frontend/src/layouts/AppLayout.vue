<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox, type MenuInstance } from 'element-plus'
import { ArrowDown, ArrowLeft, ArrowRight, DataAnalysis, FolderOpened, Lock, Monitor, Setting, SwitchButton, User } from '@element-plus/icons-vue'
import { useAuthStore } from '../stores/auth'
import { useReadingSessionStore } from '../stores/readingSession'
import BrandMark from '../components/BrandMark.vue'
import { useRecordEditingGuard } from '../composables/useRecordEditingGuard'
import { retainPsmaRegionForExamination } from '../utils/reading/psmaRegion'
import { OPEN_WORKSPACE_EVENT, openWorkspacePage, registerWorkspaceTab, releaseWorkspaceTab, workspaceResource } from '../utils/workspaceTabs'

const auth = useAuthStore()
const readingSession = useReadingSessionStore()
const route = useRoute()
const router = useRouter()
const activePage = ref<{ confirmExit?: () => Promise<boolean> }>()
const readingWorkspace = computed(() => route.meta.readingWorkspace === true)
const editingGuard = useRecordEditingGuard()
const recordReadonly = editingGuard.readonly
const editingStatus = editingGuard.status
const recordResource = editingGuard.resource
watch(recordResource, resource => {
  if (resource?.kind === 'examination') retainPsmaRegionForExamination(resource.id)
}, { immediate: true, flush: 'sync' })
const navigationMenu = ref<MenuInstance>()
const activeMenu = computed(() => route.path.endsWith('/reading') ? '/reading' : route.path.startsWith('/patients') ? '/patients' : route.path)
watch(() => route.fullPath, registerWorkspaceTab, { immediate: true, flush: 'post' })
function openWorkspace(path: string) {
  // Element Plus selects the clicked item even when its destination opens in another tab.
  void nextTick(() => navigationMenu.value?.updateActiveIndex(activeMenu.value))
  const destination = workspaceResource(path), current = workspaceResource(route.fullPath)
  if (!destination) return
  if (destination.key === 'cases') {
    void router.push(destination.path).catch(() => ElMessage.error('页面切换失败，请重试'))
    return
  }
  if (destination.key === current?.key) {
    if (destination.key === 'administration' && route.fullPath !== destination.path) void router.push(destination.path).catch(() => ElMessage.error('页面切换失败，请重试'))
    return
  }
  if (!openWorkspacePage(destination.path)) ElMessage.warning('未能打开独立页面，请允许本站打开新标签页后重试')
}
function receiveWorkspaceNavigation(event: Event) {
  const path = (event as CustomEvent<unknown>).detail
  if (typeof path !== 'string') return
  const destination = workspaceResource(path), current = workspaceResource(route.fullPath)
  if (destination?.key === 'administration' && current?.key === destination.key) void router.push(destination.path).catch(() => ElMessage.error('页面切换失败，请重试'))
}
onMounted(() => window.addEventListener(OPEN_WORKSPACE_EVENT, receiveWorkspaceNavigation))
onBeforeUnmount(() => { window.removeEventListener(OPEN_WORKSPACE_EVENT, receiveWorkspaceNavigation); releaseWorkspaceTab() })
const viewVersion = ref(0)
watch(editingStatus, (next, previous) => {
  // A waiting page must fetch a fresh form before it can take over editing.
  if (next === 'editing' && previous === 'readonly') viewVersion.value++
}, { flush: 'sync' })
function focusEditor() {
  if (editingGuard.focusOwner()) ElMessage.info('已通知编辑页；若未自动切换，请从浏览器标签栏进入')
  else ElMessage.info('请从浏览器标签栏切换到已打开的编辑页面')
}

const MIN_WIDTH = 64
const COLLAPSE_WIDTH = 64
const MAX_WIDTH = 360
const COLLAPSE_THRESHOLD = 110

const sidebarWidth = ref(208)
const collapsed = ref(false)
const exiting = ref(false)
const compactViewport = ref(window.matchMedia('(max-width: 760px)').matches)
const menuCollapsed = computed(() => readingWorkspace.value || compactViewport.value || collapsed.value)
const compactMedia = window.matchMedia('(max-width: 760px)')
function updateCompactViewport(event: MediaQueryListEvent) { compactViewport.value = event.matches; stopDrag() }
onMounted(() => compactMedia.addEventListener('change', updateCompactViewport))

// 拖动调整宽度
const dragging = ref(false)
function startDrag(event: MouseEvent) {
  if (readingWorkspace.value || compactViewport.value) return
  dragging.value = true
  document.body.style.cursor = 'col-resize'
  document.body.style.userSelect = 'none'
  document.addEventListener('mousemove', onDrag)
  document.addEventListener('mouseup', stopDrag)
  event.preventDefault()
}
function onDrag(event: MouseEvent) {
  const width = event.clientX
  if (width < COLLAPSE_THRESHOLD) {
    collapsed.value = true
    sidebarWidth.value = COLLAPSE_WIDTH
  } else {
    collapsed.value = false
    sidebarWidth.value = Math.min(MAX_WIDTH, Math.max(MIN_WIDTH, width))
  }
}
function stopDrag() {
  dragging.value = false
  document.body.style.cursor = ''
  document.body.style.userSelect = ''
  document.removeEventListener('mousemove', onDrag)
  document.removeEventListener('mouseup', stopDrag)
}

// 点击收起/展开按钮
function toggleCollapse() {
  if (readingWorkspace.value || compactViewport.value) return
  collapsed.value = !collapsed.value
  if (collapsed.value) sidebarWidth.value = COLLAPSE_WIDTH
  else sidebarWidth.value = 208
}

// 侧边栏实际渲染宽度：收起态固定 64，展开态用拖动值
const asideWidth = computed(() => (menuCollapsed.value ? COLLAPSE_WIDTH : sidebarWidth.value))

onBeforeUnmount(() => { stopDrag(); compactMedia.removeEventListener('change', updateCompactViewport) })

async function command(value: string) {
  if (value === 'password') { openWorkspace('/account'); return }
  if (exiting.value) return
  exiting.value = true
  try {
    const localReading = readingWorkspace.value && !Number(route.params.examinationId || route.query.examinationId || 0)
    const confirmReadingExit = readingWorkspace.value ? activePage.value?.confirmExit : undefined
    if (readingSession.hasUnsavedChanges() && (!localReading || !confirmReadingExit)) {
      try {
        await ElMessageBox.confirm('本地阅片工作区还有未保存的 Mask 修改，退出登录会清除这些修改。请先保存，或确认工作区 ZIP 已下载完成。', '退出登录', {
          type: 'warning', confirmButtonText: '仍然退出', cancelButtonText: '继续编辑',
        })
      } catch { return }
    }
    if (confirmReadingExit && !(await confirmReadingExit())) return
    await auth.logout()
    await router.replace('/login')
  }
  catch (e) { ElMessage.error((e as Error).message) }
  finally { exiting.value = false }
}
</script>

<template>
  <ElContainer class="app-shell" :class="{ 'reading-focused': readingWorkspace }">
    <ElHeader v-if="!readingWorkspace" class="app-header" height="68px">
      <BrandMark />
      <div class="header-right"><ElTag v-if="auth.showDemoHints" type="warning" effect="plain">开发演示 · 虚构数据</ElTag><span class="header-divider" /><ElDropdown trigger="click" @command="command"><button class="user-menu" :disabled="exiting"><span class="avatar"><ElIcon><User /></ElIcon></span><span class="user-identity"><strong>{{ auth.user?.display_name }}</strong><small>{{ auth.roleLabel }} · {{ auth.user?.department }}</small></span><ElIcon><ArrowDown /></ElIcon></button><template #dropdown><ElDropdownMenu><ElDropdownItem command="password" :icon="Lock">修改密码</ElDropdownItem><ElDropdownItem command="logout" :icon="SwitchButton" divided>退出登录</ElDropdownItem></ElDropdownMenu></template></ElDropdown></div>
    </ElHeader>
    <ElContainer class="app-body">
      <ElAside :width="asideWidth + 'px'" class="app-sidebar" :class="{ 'is-collapsed': menuCollapsed }">
        <button v-if="readingWorkspace" class="sidebar-brand" title="PDS 影像诊断平台 · 病例中心" aria-label="PDS 影像诊断平台，打开病例中心" @click="openWorkspace('/patients')"><BrandMark compact /></button>
        <span v-if="!menuCollapsed" class="nav-section-label">工作空间</span>
        <ElMenu ref="navigationMenu" :default-active="activeMenu" :collapse="menuCollapsed" :collapse-transition="false" @select="openWorkspace">
          <ElMenuItem index="/" aria-label="首页" :disabled="auth.user?.must_change_password"><ElIcon><DataAnalysis /></ElIcon><template #title>首页</template></ElMenuItem>
          <ElMenuItem index="/patients" aria-label="病例中心" :disabled="auth.user?.must_change_password"><ElIcon><FolderOpened /></ElIcon><template #title>病例中心</template></ElMenuItem>
          <ElMenuItem index="/reading" aria-label="阅片工作台" :disabled="auth.user?.must_change_password"><ElIcon><Monitor /></ElIcon><template #title>阅片工作台</template></ElMenuItem>
          <ElMenuItem index="/account" aria-label="账号安全"><ElIcon><Lock /></ElIcon><template #title>账号安全</template></ElMenuItem>
          <ElSubMenu v-if="auth.isAdmin && !auth.user?.must_change_password" index="admin-group" aria-label="系统管理">
            <template #title><ElIcon><Setting /></ElIcon><span>系统管理</span></template>
            <ElMenuItem index="/admin" aria-label="医生管理">医生管理</ElMenuItem>
            <ElMenuItem index="/admin/storage" aria-label="存储位置">存储位置</ElMenuItem>
          </ElSubMenu>
        </ElMenu>
        <button v-if="!readingWorkspace && !compactViewport" class="sidebar-collapse" @click="toggleCollapse" :aria-label="collapsed ? '展开导航' : '折叠导航'"><ElIcon><ArrowRight v-if="collapsed" /><ArrowLeft v-else /></ElIcon><span v-if="!collapsed">收起导航</span></button>
        <div v-if="!readingWorkspace && !compactViewport" class="sidebar-resizer" @mousedown="startDrag" :class="{ dragging }" />
      </ElAside>
      <ElMain class="app-content" :class="{ 'examination-content': !!route.params.examinationId && !readingWorkspace }">
        <div v-if="recordReadonly" class="record-editing-notice" role="status">
          <span v-if="editingStatus === 'acquiring'">正在确认编辑权限…</span>
          <span v-else-if="editingStatus === 'lost'">编辑保护已中断，本页仅供查看。请刷新页面后再编辑。</span>
          <span v-else-if="editingStatus === 'unsupported'">无法建立多页编辑保护，本页仅供查看。请检查浏览器是否允许此网站保存本地数据。</span>
          <span v-else>此{{ recordResource?.kind === 'patient' ? '患者' : '检查' }}已在其他标签页编辑，本页仅供查看；编辑页关闭后会自动刷新并接管。</span>
          <ElButton v-if="editingStatus === 'readonly'" link type="primary" @click="focusEditor">返回编辑页</ElButton>
        </div>
        <div class="route-content"><RouterView v-slot="{ Component }"><component :is="Component" ref="activePage" :key="`${route.path}:${viewVersion}`" /></RouterView></div>
      </ElMain>
    </ElContainer>
  </ElContainer>
</template>

<style scoped>
.examination-content { scrollbar-gutter: stable; }
.examination-content > .route-content,
.examination-content > .record-editing-notice { width: 100%; max-width: 2120px; min-width: 0; margin-inline: auto; }
@media (min-width: 1680px) {
  .examination-content > .route-content,
  .examination-content > .record-editing-notice { width: calc(100% - clamp(48px, 5vw, 120px)); }
}
.reading-focused { height: 100dvh; min-height: 0; overflow: hidden; }
.sidebar-brand{display:grid;place-items:center;flex-shrink:0;width:100%;height:48px;padding:0;margin:0 0 13px;border:0;background:transparent;cursor:pointer}.sidebar-brand :deep(.brand-symbol){width:34px;height:34px}.reading-focused .app-sidebar{padding-top:12px;padding-bottom:10px}.reading-focused .app-sidebar>.el-menu{min-height:0;overflow-y:auto;overflow-x:hidden;scrollbar-width:thin}
.reading-focused .app-body { height: 100dvh; }
.reading-focused .app-content { padding: 0; overflow: hidden; background: #090f18; display: flex; flex-direction: column; }
.reading-focused .route-content { flex: 1; min-height: 0; }
.reading-focused :deep(.reading-workspace) { height: 100%; }
.record-editing-notice { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px 18px; flex-shrink: 0; padding: 10px 14px; margin-bottom: 16px; border: 1px solid #dce8f5; border-radius: 5px; background: #eff6fd; color: #54708e; font-size: 12px; line-height: 1.7; }
.record-editing-notice .el-button { font-size: 12px; }
.reading-focused .record-editing-notice { margin: 0; border-radius: 0; }
.app-sidebar.is-collapsed { width: 64px !important; flex-shrink: 0; }
.app-sidebar.is-collapsed :deep(.el-menu--collapse) { width: 48px; margin-inline: auto; }
.app-sidebar.is-collapsed :deep(.el-menu-item),
.app-sidebar.is-collapsed :deep(.el-sub-menu__title) { padding: 0 !important; justify-content: center; border-radius: 5px; }
.app-sidebar.is-collapsed :deep(.el-menu-item .el-menu-tooltip__trigger) { padding: 0 !important; justify-content: center; }
.app-sidebar.is-collapsed :deep(.el-menu .el-icon) { margin-inline: 0 !important; }
.app-sidebar.is-collapsed :deep(.el-sub-menu) { margin-bottom: 6px; }
</style>
