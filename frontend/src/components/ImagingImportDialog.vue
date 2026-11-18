<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { FolderOpened, UploadFilled } from '@element-plus/icons-vue'
import { useImagingImportsStore } from '../stores/imagingImports'
import { recordEditingState } from '../utils/recordEditing'
const recordReadonly = recordEditingState.readonly
import type { Modality } from '../types'

const visible = defineModel<boolean>({ default: false })
const props = defineProps<{ patientId: number; examinationId: number; modality: Modality; slotLabel?: string }>()
const imports = useImagingImportsStore()
let mounted = true
onBeforeUnmount(() => { mounted = false })

const files = ref<File[]>([])
const busy = ref(false)
const error = ref('')
const dragging = ref(false)
const inputRef = ref<HTMLInputElement>()
const folderInputRef = ref<HTMLInputElement>()
const skippedCount = ref(0)
const phase = computed(() => {
  const task = imports.tasks.find(task => task.examinationId === props.examinationId && task.modality === props.modality && task.stage === 'packing')
  return task?.packTotal ? `本地打包 ${task.packedCount}/${task.packTotal}…` : '正在准备…'
})

const modalityLabel: Record<Modality, string> = { MRI: 'MRI', CT: 'CT', PET: 'PSMA PET/CT' }
const hintText: Record<Modality, string> = {
  MRI: '支持 DICOM（.dcm / .ima / 无扩展名）与 NIfTI（.nii / .nii.gz），可打包为 ZIP',
  CT: '支持 DICOM 与 NIfTI，可打包为 ZIP。PET/CT 混合目录会保留并区分 CT 与 PET 序列',
  PET: '支持同时导入 CT 与 PET 的 DICOM、NIfTI 或 ZIP，自动区分序列；PET 的 DICOM 模态通常标记为 PT',
}

// 支持的影像格式：DICOM（.dcm/.ima/无扩展名）、NIfTI（.nii/.nii.gz）、ZIP 归档
const DICOM_SUFFIXES = new Set(['.dcm', '.ima', '.dicom'])
function isSupportedFile(name: string): boolean {
  const lowered = name.toLowerCase()
  if (lowered.endsWith('.zip')) return true
  if (lowered.endsWith('.nii') || lowered.endsWith('.nii.gz')) return true
  const dot = lowered.lastIndexOf('.')
  if (/^[0-9]+(?:\.[0-9]+)+$/.test(lowered)) return true
  if (dot < 0) return true // 无扩展名视为 DICOM
  const ext = lowered.slice(dot)
  return DICOM_SUFFIXES.has(ext)
}

watch(visible, (value) => { if (value && !busy.value) { files.value = []; error.value = ''; skippedCount.value = 0 } })

function onPick() { if (!busy.value && !recordReadonly.value) inputRef.value?.click() }
function onPickFolder() { if (!busy.value && !recordReadonly.value) folderInputRef.value?.click() }
function onInputChange(event: Event) {
  const target = event.target as HTMLInputElement
  if (target.files) addFiles(Array.from(target.files))
  target.value = ''
}
function onFolderChange(event: Event) {
  const target = event.target as HTMLInputElement
  if (target.files) addFiles(Array.from(target.files))
  target.value = ''
}
function addFiles(list: File[]) {
  if (busy.value || recordReadonly.value) return
  const existingKeys = new Set(files.value.map(file => `${file.webkitRelativePath || file.name}:${file.size}`))
  const added: File[] = []
  for (const f of list) {
    const name = f.webkitRelativePath || f.name
    if (!isSupportedFile(f.name)) { skippedCount.value++; continue }
    const key = `${name}:${f.size}`
    if (!existingKeys.has(key)) { added.push(f); existingKeys.add(key) }
  }
  files.value = [...files.value, ...added]
}
function onDrop(event: DragEvent) {
  dragging.value = false
  if (event.dataTransfer?.files) addFiles(Array.from(event.dataTransfer.files))
}
function removeFile(index: number) { if (!busy.value) files.value.splice(index, 1) }

async function submit() {
  if (busy.value || recordReadonly.value) return
  if (!files.value.length) { error.value = '请先选择要导入的影像文件'; return }
  busy.value = true; error.value = ''
  try {
    await imports.start(props.patientId, props.examinationId, props.modality, files.value)
    files.value = []
    if (mounted) visible.value = false
  } catch (e) { if (mounted) error.value = (e as Error).message }
  finally { busy.value = false }
}

function humanSize(bytes: number) {
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}
</script>

<template>
  <ElDialog v-model="visible" :title="`导入 ${slotLabel || modalityLabel[modality]} 影像`" width="min(640px, 95vw)" destroy-on-close :close-on-click-modal="!busy" :close-on-press-escape="!busy" :show-close="!busy">
    <div
      class="drop-zone"
      :class="{ dragging, 'has-files': files.length }"
      @click="onPick"
      @dragover.prevent="dragging = true"
      @dragleave="dragging = false"
      @drop.prevent="onDrop"
    >
      <ElIcon :size="40"><UploadFilled /></ElIcon>
      <p class="drop-title">拖拽影像文件到此处，或点击选择</p>
      <p class="drop-hint">{{ hintText[modality] }}</p>
      <p class="drop-sub">上传前在本地验证影像类型，自动过滤其他模态与无效文件；进度见「序列核查」</p>
      <input ref="inputRef" type="file" multiple class="hidden-input" @change="onInputChange" />
    </div>

    <div class="pick-actions">
      <ElButton type="primary" :icon="UploadFilled" :disabled="busy" @click="onPick">选择文件</ElButton>
      <ElButton :icon="FolderOpened" :disabled="busy" @click="onPickFolder">选择文件夹</ElButton>
      <input ref="folderInputRef" type="file" multiple webkitdirectory class="hidden-input" @change="onFolderChange" />
    </div>

    <ElAlert v-if="skippedCount" :title="`已自动过滤 ${skippedCount} 个非 DICOM / NIfTI 格式的文件`" type="info" show-icon :closable="false" class="skip-alert" />

    <div v-if="files.length" class="file-list">
      <div class="file-list-head"><span>已选 {{ files.length }} 个文件</span><ElButton link type="primary" size="small" :disabled="busy" @click="files = []; skippedCount = 0">清空</ElButton></div>
      <div v-for="(file, index) in files.slice(0, 100)" :key="index" class="file-item">
        <span class="file-name">{{ file.webkitRelativePath || file.name }}</span>
        <span class="file-size">{{ humanSize(file.size) }}</span>
        <ElButton link type="danger" size="small" :disabled="busy" @click.stop="removeFile(index)">移除</ElButton>
      </div>
      <p v-if="files.length > 100" class="drop-sub">仅展示前 100 个文件，其余文件仍会验证并导入。</p>
    </div>

    <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false" class="upload-error" />

    <template #footer>
      <ElButton :disabled="busy" @click="visible = false">取消</ElButton>
      <ElButton type="primary" :loading="busy" :disabled="recordReadonly || !files.length" @click="submit">{{ busy ? phase : '保存导入' }}</ElButton>
    </template>
  </ElDialog>
</template>

<style scoped>
.drop-zone { border: 2px dashed #d0d7e2; border-radius: 8px; padding: 40px 20px; text-align: center; cursor: pointer; color: #667085; transition: border-color .15s, background .15s; }
.drop-zone:hover, .drop-zone.dragging { border-color: #2467b2; background: #f6faff; }
.drop-zone .el-icon { color: #9db4cf; }
.drop-title { margin: 12px 0 6px; font-size: 15px; font-weight: 500; color: #344054; }
.drop-hint { font-size: 12px; color: #667085; margin: 0; }
.drop-sub { font-size: 11px; color: #98a2b3; margin: 8px 0 0; }
.hidden-input { display: none; }
.pick-actions { display: flex; gap: 10px; margin-top: 14px; }
.skip-alert { margin-top: 12px; }
.file-list { margin-top: 16px; max-height: 200px; overflow-y: auto; border: 1px solid #edf0f4; border-radius: 6px; }
.file-list-head { display: flex; align-items: center; justify-content: space-between; padding: 8px 12px; font-size: 12px; color: #667085; border-bottom: 1px solid #f2f4f7; }
.file-item { display: flex; align-items: center; gap: 12px; padding: 8px 12px; border-bottom: 1px solid #f2f4f7; font-size: 12px; }
.file-item:last-child { border-bottom: 0; }
.file-name { flex: 1; color: #344054; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.file-size { color: #98a2b3; font-size: 11px; }
.upload-error { margin-top: 16px; }
</style>
