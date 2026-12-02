import { computed, reactive, ref } from 'vue'
import { defineStore } from 'pinia'
import { ElMessage } from 'element-plus'
import { imagingApi } from '../api/imaging'
import type { ImagingSummary, ImportJobRecord, Modality } from '../types'
import type { LocalImagingInfo } from '../utils/localImaging'

export type ImportStage = 'packing' | 'uploading' | 'queued' | 'parsing' | 'ready' | 'failed'
export interface ImagingImportTask {
  id: string
  examinationId: number
  patientId: number
  modality: Modality
  stage: ImportStage
  fileCount: number
  fileNames: string[]
  packedCount: number
  packTotal: number
  jobId?: number
  parsedCount: number
  error: string
  notice: string
  local: LocalImagingInfo
}

export function isImportActive(task: ImagingImportTask) {
  return task.stage !== 'ready' && task.stage !== 'failed'
}

// Uploads belong to the application, so closing the dialog or changing routes
// cannot dispose their promises or stop job polling. File objects are released
// after the upload request; the store holds display metadata only.
export const useImagingImportsStore = defineStore('imagingImports', () => {
  const tasks = ref<ImagingImportTask[]>([])
  const revision = ref(0)
  const examinationRevisions = ref<Record<number, number>>({})
  const summaries = ref<Record<number, ImagingSummary>>({})
  const activeTasks = computed(() => tasks.value.filter(isImportActive))
  const timers = new Map<string, ReturnType<typeof setTimeout>>()
  let generation = 0
  let sequence = 0
  const current = (task: ImagingImportTask) => tasks.value.some(item => item === task)
  function changed(examinationId: number) {
    examinationRevisions.value[examinationId] = (examinationRevisions.value[examinationId] || 0) + 1
    revision.value++
  }

  function clearTimer(id: string) {
    const timer = timers.get(id)
    if (timer) clearTimeout(timer)
    timers.delete(id)
  }
  function dismiss(id: string) {
    const task = tasks.value.find(item => item.id === id)
    if (task && !isImportActive(task) && !task.local.series.length) {
      clearTimer(id)
      tasks.value = tasks.value.filter(item => item.id !== id)
    }
  }
  function reset() {
    generation++
    for (const id of timers.keys()) clearTimer(id)
    tasks.value = []
    summaries.value = {}
    examinationRevisions.value = {}
  }
  function acknowledge(ids: string[]) {
    // Clear previews only after a fresh server summary has replaced them.
    for (const task of tasks.value.filter(item => ids.includes(item.id) && !isImportActive(item))) {
      task.local = { series: [], unreadable: 0 }
      if (task.stage === 'ready') dismiss(task.id)
    }
  }
  function schedule(task: ImagingImportTask, delay = 1200) {
    clearTimer(task.id)
    if (current(task) && isImportActive(task)) timers.set(task.id, setTimeout(() => { void poll(task) }, delay))
  }
  function acceptJob(task: ImagingImportTask, job: ImportJobRecord) {
    task.notice = ''
    task.parsedCount = job.parsed_files
    if (job.status === 'ready' || job.status === 'failed') {
      clearTimer(task.id)
      task.stage = job.status
      task.error = job.error || (job.status === 'failed' ? '影像处理失败，请查看序列列表' : '')
      changed(task.examinationId)
      if (task.stage === 'ready') ElMessage.success(`影像导入完成：${job.parsed_files} 个序列`)
      else ElMessage.warning(task.error)
    } else {
      task.stage = job.status === 'parsing' ? 'parsing' : 'queued'
      schedule(task)
    }
  }
  async function poll(task: ImagingImportTask) {
    try {
      const { items } = await imagingApi.jobs(task.examinationId)
      if (!current(task)) return
      const job = items.find(item => item.id === task.jobId)
      if (!job) {
        task.stage = 'failed'
        task.error = '导入任务已不存在，请刷新检查记录核对'
        changed(task.examinationId)
        return
      }
      acceptJob(task, job)
    } catch {
      if (!current(task)) return
      // A polling outage does not mean a server-side conversion has failed.
      task.notice = '暂时无法获取进度，正在自动重试'
      schedule(task, 3000)
    }
  }
  async function upload(task: ImagingImportTask, uploads: File[]) {
    try {
      const result = await imagingApi.uploadPrepared(task.examinationId, task.modality, uploads)
      if (!current(task)) return
      task.jobId = result.job_id
      // Re-entering a page during upload can discover this job from the server.
      const duplicate = tasks.value.find(item => item.id !== task.id && item.jobId === result.job_id)
      if (duplicate) {
        clearTimer(duplicate.id)
        tasks.value = tasks.value.filter(item => item.id !== duplicate.id)
      }
      if (result.status === 'ready') {
        task.stage = 'ready'
        task.parsedCount = result.series.length
        changed(task.examinationId)
        ElMessage.success(`影像导入完成：${task.parsedCount} 个序列`)
      } else {
        task.stage = 'queued'
        void poll(task)
      }
    } catch (error) {
      if (!current(task)) return
      task.stage = 'failed'
      task.error = `${(error as Error).message}；请刷新检查核对导入结果后再重试`
      changed(task.examinationId)
      ElMessage.error(task.error)
    }
  }
  async function start(patientId: number, examinationId: number, modality: Modality, selectedFiles: File[]) {
    const version = generation
    const files = [...selectedFiles]
    const task = reactive<ImagingImportTask>({
      id: `local-${++sequence}`, patientId, examinationId, modality, stage: 'packing',
      fileCount: files.length, fileNames: files.slice(0, 3).map(file => file.webkitRelativePath || file.name),
      packedCount: 0, packTotal: 0, parsedCount: 0, error: '', notice: '',
      local: { series: [], unreadable: 0 },
    })
    tasks.value.push(task)
    try {
      const prepared = await imagingApi.prepareUpload(files, (count, total) => {
        if (current(task)) { task.packedCount = count; task.packTotal = total }
      }, modality)
      if (generation !== version || !current(task)) return
      task.stage = 'uploading'
      task.local = prepared.local
      if (prepared.local.unreadable) ElMessage.info(`已自动过滤 ${prepared.local.unreadable} 个其他模态或无效文件`)
      // Resolve at the packing boundary, not at the end of upload/conversion.
      void upload(task, prepared.uploads)
    } catch (error) {
      tasks.value = tasks.value.filter(item => item.id !== task.id)
      if (generation === version) throw error
    }
  }
  async function resume(patientId: number, examinationId: number) {
    const version = generation
    try {
      const { items } = await imagingApi.jobs(examinationId)
      if (version !== generation) return
      for (const job of items.filter(item => ['uploading', 'queued', 'parsing'].includes(item.status))) {
        if (tasks.value.some(task => task.jobId === job.id)) continue
        const task = reactive<ImagingImportTask>({
          id: `server-${job.id}`, patientId, examinationId, modality: job.modality as Modality,
          stage: job.status === 'parsing' ? 'parsing' : 'queued', fileCount: job.total_files,
          fileNames: [], packedCount: 0, packTotal: 0, parsedCount: job.parsed_files,
          jobId: job.id, error: '', notice: '',
          local: { series: [], unreadable: 0 },
        })
        tasks.value.push(task)
        schedule(task)
      }
    } catch { /* The page already reports loading errors; resume on the next visit. */ }
  }
  if (typeof window !== 'undefined') window.addEventListener('beforeunload', event => {
    if (tasks.value.some(task => task.stage === 'packing' || task.stage === 'uploading')) {
      event.preventDefault()
      event.returnValue = ''
    }
  })
  return { tasks, activeTasks, revision, examinationRevisions, summaries, start, resume, dismiss, reset, acknowledge }
})
