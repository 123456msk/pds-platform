import { createRouter, createWebHistory } from 'vue-router'
import { useAuthStore } from '../stores/auth'
import { ElMessage } from 'element-plus'
import { workflowApi, canEnterAnalysis } from '../api/workflow'
import { useImagingImportsStore } from '../stores/imagingImports'

export const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/login', name: 'login', component: () => import('../views/LoginView.vue'), meta: { title: '账号登录', public: true } },
    { path: '/', component: () => import('../layouts/AppLayout.vue'), children: [
      { path: '', component: () => import('../views/HomeView.vue'), meta: { title: '首页' } },
      { path: 'statistics', redirect: '/' },
      { path: 'cases', redirect: '/patients' },
      { path: 'patients', component: () => import('../views/PatientsView.vue'), meta: { title: '病例中心' } },
      { path: 'reading', component: () => import('../views/ReadingWorkspaceView.vue'), meta: { title: '阅片工作台', readingWorkspace: true } },
      { path: 'patients/:patientId/examinations/:examinationId/reading', component: () => import('../views/ReadingWorkspaceView.vue'), meta: { title: '阅片工作台', readingWorkspace: true } },
      { path: 'patients/:patientId', component: () => import('../views/PatientDetailView.vue'), meta: { title: '患者详情' } },
      { path: 'patients/:patientId/examinations/:examinationId', component: () => import('../views/ExaminationDetailView.vue'), meta: { title: '检查详情' } },
      { path: 'patients/:patientId/examinations/:examinationId/analysis', component: () => import('../views/AnalysisView.vue'), meta: { title: '影像分析', requiresReviewedImages: true } },
      { path: 'patients/:patientId/examinations/:examinationId/report', component: () => import('../views/ReportWorkflowView.vue'), meta: { title: '诊断报告' } },
      { path: 'patients/:patientId/examinations/:examinationId/archive', component: () => import('../views/ReportWorkflowView.vue'), meta: { title: '检查归档' } },
      { path: 'account', component: () => import('../views/AccountView.vue'), meta: { title: '账号安全' } },
      { path: 'admin', component: () => import('../views/AdminView.vue'), meta: { title: '医生管理', admin: true } },
      { path: 'admin/storage', component: () => import('../views/StorageView.vue'), meta: { title: '存储位置', admin: true } },
    ] },
    { path: '/:pathMatch(.*)*', redirect: '/patients' },
  ],
})

router.beforeEach(async to => {
  const auth = useAuthStore()
  try { await auth.restore() }
  catch { return to.name === 'login' ? true : { name: 'login', query: { reason: 'unavailable' } } }
  if (!to.meta.public && !auth.user) return { name: 'login' }
  if (auth.user?.must_change_password && to.path !== '/account') return '/account'
  if (to.name === 'login' && auth.user) return '/'
  if (to.meta.admin && !auth.isAdmin) return '/patients'
  if (to.meta.requiresReviewedImages) {
    const examinationId = Number(to.params.examinationId)
    const imagesPath = `/patients/${to.params.patientId}/examinations/${examinationId}`
    try {
      const workflow = await workflowApi.get(examinationId)
      const importing = useImagingImportsStore().activeTasks.some(task => task.examinationId === examinationId)
      if (!canEnterAnalysis(workflow, importing)) {
        ElMessage.info(workflow.images_reviewed ? '分析影像尚未就绪，请先核对序列' : '请先完成本次检查的全部影像核查')
        return imagesPath
      }
    } catch (error) {
      ElMessage.error((error as Error).message)
      return imagesPath
    }
  }
  document.title = `${String(to.meta.title || '病例中心')} · PDS 影像诊断平台`
})
