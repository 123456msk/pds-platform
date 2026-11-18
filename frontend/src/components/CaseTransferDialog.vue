<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { type TableInstance } from 'element-plus'
import { caseTransferApi, type CaseTransferTask, type TransferRow } from '../api/caseTransfer'
import { useAuthStore } from '../stores/auth'

const visible = defineModel<boolean>({ default: false })
const props = defineProps<{ mode: 'import' | 'export'; patientIds: number[] }>()
const emit = defineEmits<{ changed: [] }>()
const auth = useAuthStore()
const archive = ref<File>(), manifest = ref<File>(), includeFiles = ref(true)
const task = ref<CaseTransferTask>(), busy = ref(false), error = ref(''), selected = ref<number[]>([])
const table = ref<TableInstance>()
const working = computed(() => !!task.value && ['uploading', 'validating', 'queued', 'running'].includes(task.value.status))
const failures = computed(() => task.value?.results.filter(row => row.status === 'failed') || [])
const storageKey = () => `pds-case-transfer-${auth.user?.id || 0}-${props.mode}`
let timer: ReturnType<typeof setTimeout> | undefined, disposed = false, notified = ''
function remember(value: CaseTransferTask) {
  task.value = value
  localStorage.setItem(storageKey(), value.id)
  if (value.status === 'completed' && value.kind === 'import' && notified !== value.id) { notified = value.id; emit('changed') }
  if (working.value) schedule()
}
function schedule() { clearTimeout(timer); timer = setTimeout(() => { void poll() }, 1500) }
async function poll() {
  const id = task.value?.id
  if (!id || disposed) return
  try {
    const value = await caseTransferApi.status(id)
    if (!disposed && task.value?.id === id) {
      const previous = task.value.status
      remember(value)
      if (value.status === 'preview' && previous !== 'preview') {
        await nextTick()
        table.value?.clearSelection()
        value.rows.filter(row => !row.error).forEach(row => table.value?.toggleRowSelection(row, true))
      }
    }
  } catch (cause) { error.value = (cause as Error).message; if (working.value) schedule() }
}
watch(visible, async show => {
  if (!show) return
  error.value = ''; task.value = undefined
  const id = localStorage.getItem(storageKey())
  if (id) {
    try { remember(await caseTransferApi.status(id)) }
    catch { localStorage.removeItem(storageKey()) }
  }
})
function pick(event: Event, kind: 'archive' | 'manifest') {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (kind === 'archive') archive.value = file
  else manifest.value = file
}
async function prepare() {
  busy.value = true; error.value = ''
  try { remember(await caseTransferApi.preview(archive.value, manifest.value)); schedule() }
  catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}
async function exportCases() {
  busy.value = true; error.value = ''
  try { remember(await caseTransferApi.export(props.patientIds, includeFiles.value)); schedule() }
  catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}
async function start() {
  if (!task.value || !selected.value.length) return
  busy.value = true; error.value = ''
  try { remember(await caseTransferApi.start(task.value.id, selected.value)); schedule() }
  catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}
async function retry() {
  if (!task.value) return
  busy.value = true; error.value = ''
  try { remember(await caseTransferApi.retry(task.value.id)); schedule() }
  catch (cause) { error.value = (cause as Error).message }
  finally { busy.value = false }
}
async function reset() {
  if (task.value) {
    busy.value = true
    try { await caseTransferApi.discard(task.value.id) }
    catch (cause) { error.value = (cause as Error).message; return }
    finally { busy.value = false }
  }
  clearTimeout(timer); task.value = undefined; error.value = ''; selected.value = []; archive.value = manifest.value = undefined
  localStorage.removeItem(storageKey())
}
function downloadErrors() {
  const rows = failures.value.map(row => [row.patient_number, row.error].map(value => `"${value.replaceAll('"', '""')}"`).join(','))
  const url = URL.createObjectURL(new Blob(['\ufeff患者编号,失败原因\r\n', rows.join('\r\n')], { type: 'text/csv;charset=utf-8' }))
  const link = document.createElement('a'); link.href = url; link.download = 'case-import-errors.csv'; link.click()
  setTimeout(() => URL.revokeObjectURL(url), 30000)
}
onBeforeUnmount(() => { disposed = true; clearTimeout(timer) })
</script>

<template>
  <ElDialog v-model="visible" :title="mode === 'import' ? '批量导入病例' : '批量导出病例'" width="min(960px, 96vw)" :close-on-click-modal="!busy" :show-close="!busy" class="case-transfer-dialog">
    <ElAlert v-if="error || task?.error" :title="error || task?.error" type="error" :closable="false" />
    <template v-if="!task">
      <template v-if="mode === 'import'">
        <p>上传系统导出的病例 ZIP，或使用 CSV 清单为影像 ZIP 指定患者、检查和模态。已有编号会显示冲突，不会覆盖。</p>
        <div class="transfer-input"><label>病例 / 影像 ZIP<input type="file" accept=".zip" @change="pick($event, 'archive')" /></label><label>CSV 清单（系统病例包无需另选）<input type="file" accept=".csv" @change="pick($event, 'manifest')" /></label></div>
        <p class="transfer-help">CSV 每行对应一个检查的模态路径：path 填 ZIP 内的文件或文件夹路径，modality 填 MRI、CT、PET。同一患者可填写多次检查；仅导入资料时可不填 path。手工清单导入原始影像，完整历史 Mask 与结果请使用系统病例包。</p>
        <a href="/api/case-transfers/template" download>下载 CSV 导入模板</a>
      </template>
      <template v-else>
        <p>已选择 {{ patientIds.length }} 位患者，将导出其全部检查。</p>
        <ElRadioGroup v-model="includeFiles"><ElRadio :value="true">完整病例包：资料、影像、Mask、分析及报告</ElRadio><ElRadio :value="false">仅病例资料与报告文字</ElRadio></ElRadioGroup>
      </template>
    </template>
    <template v-else>
      <div class="transfer-progress"><strong>{{ task.message }}</strong><ElProgress :percentage="task.progress || 0" :status="task.status === 'failed' ? 'exception' : task.status === 'completed' ? 'success' : undefined" /></div>
      <ElAlert v-if="working" title="任务在后台继续处理，关闭窗口后可从同一入口查看进度。" type="info" :closable="false" />
      <ElAlert v-if="task.status === 'preview'" title="导入后的影像需重新核查；既有分析与报告作为历史资料保留，不能直接作为当前已确认结果。" type="info" :closable="false" />
      <ElTable v-if="task.status === 'preview'" ref="table" :data="task.rows" row-key="index" max-height="340" @selection-change="(rows: TransferRow[]) => selected = rows.map(row => row.index)">
        <ElTableColumn type="selection" width="45" :selectable="(row: TransferRow) => !row.error" />
        <ElTableColumn prop="patient_number" label="患者编号" min-width="150" /><ElTableColumn prop="name" label="姓名" width="100" />
        <ElTableColumn prop="examinations" label="检查数" width="80" /><ElTableColumn prop="files" label="文件数" width="80" />
        <ElTableColumn label="预检结果" min-width="240"><template #default="{ row }"><span :class="row.error ? 'transfer-error' : 'transfer-ok'">{{ row.error || row.notice || '可以导入' }}</span></template></ElTableColumn>
      </ElTable>
      <ElTable v-if="task.results.length" :data="task.results" max-height="280"><ElTableColumn prop="patient_number" label="患者编号" min-width="160" /><ElTableColumn label="结果" width="90"><template #default="{ row }">{{ row.status === 'succeeded' ? '成功' : '失败' }}</template></ElTableColumn><ElTableColumn prop="error" label="说明" min-width="260" /></ElTable>
    </template>
    <template #footer>
      <ElButton :disabled="busy" @click="visible = false">{{ working ? '后台继续，关闭窗口' : '关闭' }}</ElButton>
      <ElButton v-if="task && !working" :disabled="busy" @click="reset">新建任务</ElButton>
      <ElButton v-if="!task && mode === 'import'" type="primary" :loading="busy" :disabled="!archive && !manifest" @click="prepare">上传并预检</ElButton>
      <ElButton v-if="!task && mode === 'export'" type="primary" :loading="busy" :disabled="!patientIds.length" @click="exportCases">开始导出</ElButton>
      <ElButton v-if="task?.status === 'preview'" type="primary" :loading="busy" :disabled="!selected.length" @click="start">导入所选 {{ selected.length }} 位患者</ElButton>
      <ElButton v-if="task?.status === 'failed' || (task?.status === 'completed' && failures.length)" :loading="busy" @click="retry">重试失败项目</ElButton>
      <ElButton v-if="failures.length" @click="downloadErrors">下载失败清单</ElButton>
      <a v-if="task?.kind === 'export' && task.status === 'completed'" class="el-button el-button--primary" :href="`/api/case-transfers/${task.id}/download`" download>下载病例 ZIP</a>
    </template>
  </ElDialog>
</template>

<style scoped>
.transfer-input{display:grid;gap:16px;margin:20px 0}.transfer-input label{display:grid;gap:8px;font-size:13px;color:#344054}.transfer-help,p{font-size:13px;line-height:1.7;color:#667085}.transfer-help{background:#f7f9fc;border-radius:8px;padding:12px}.transfer-progress{padding:18px 0}.transfer-progress strong{display:block;font-size:14px;margin-bottom:12px}.transfer-error{color:#b54747}.transfer-ok{color:#21806a}.el-table{margin-top:16px}.el-radio-group{display:grid;gap:10px}.el-radio{white-space:normal;height:auto;min-height:30px}a{color:#2467b2;font-size:13px}.el-button--primary{color:white}
</style>
