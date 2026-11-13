<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ArrowRight, Plus, RefreshRight } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { storageApi } from '../api/storage'
import type { StorageVolume } from '../types'

const volumes = ref<StorageVolume[]>([])
const loading = ref(false)
const error = ref('')
const adding = ref(false)
const saving = ref(false)
const form = reactive({ volume_id: '', root: '', label: '' })

async function load() {
  loading.value = true; error.value = ''
  try { const data = await storageApi.volumes(); volumes.value = data.items }
  catch (e) { error.value = (e as Error).message }
  finally { loading.value = false }
}

function openAdd() {
  form.volume_id = ''; form.root = ''; form.label = ''
  adding.value = true
}

async function submit() {
  if (!form.volume_id.trim() || !form.root.trim()) { ElMessage.warning('请填写卷 ID 与存储路径'); return }
  saving.value = true
  try {
    await storageApi.create({ volume_id: form.volume_id.trim(), root: form.root.trim(), label: form.label.trim() })
    ElMessage.success('存储卷已登记')
    adding.value = false
    await load()
  } catch (e) { ElMessage.error((e as Error).message) }
  finally { saving.value = false }
}

function humanSize(bytes: number | null) {
  if (bytes === null || bytes === undefined) return '未知'
  if (bytes < 1024) return `${bytes} B`
  const units = ['KB', 'MB', 'GB', 'TB']
  let value = bytes / 1024, i = 0
  while (value >= 1024 && i < units.length - 1) { value /= 1024; i++ }
  return `${value.toFixed(1)} ${units[i]}`
}

onMounted(load)
</script>
<template>
  <div class="page-breadcrumb">系统管理 <ElIcon><ArrowRight /></ElIcon><span>存储位置</span></div>
  <div class="page-heading"><div><h1>存储位置</h1><p>影像文件按「卷 + 相对路径」组织，可在此登记新的磁盘目录以扩容。</p></div><div class="heading-actions"><ElButton type="primary" :icon="Plus" @click="openAdd">新增存储位置</ElButton></div></div>

  <ElAlert title="当前影像默认写入 v01 卷；新增卷登记后即可在后续扩容时使用，无需改动代码或数据库结构。" type="info" show-icon :closable="false" class="page-alert" />

  <section class="content-panel" aria-label="存储卷列表">
    <div class="panel-title"><h2>存储卷列表 <span>{{ volumes.length }}</span></h2><ElButton :icon="RefreshRight" :loading="loading" @click="load">刷新</ElButton></div>
    <ElAlert v-if="error" :title="error" type="error" show-icon :closable="false"><template #default><ElButton link type="primary" @click="load">重新加载</ElButton></template></ElAlert>
    <ElTable v-else :data="volumes" v-loading="loading" row-key="id" class="case-table" empty-text="暂无存储卷">
      <ElTableColumn prop="id" label="卷 ID" width="120">
        <template #default="{row}"><ElTag :type="row.id==='v01'?'primary':'info'" size="small">{{ row.id }}</ElTag></template>
      </ElTableColumn>
      <ElTableColumn prop="label" label="名称" min-width="140"><template #default="{row}">{{ row.label || '—' }}</template></ElTableColumn>
      <ElTableColumn prop="root" label="磁盘路径" min-width="260" show-overflow-tooltip />
      <ElTableColumn label="磁盘可用空间" min-width="140"><template #default="{row}">{{ humanSize(row.disk_free_bytes) }}</template></ElTableColumn>
      <ElTableColumn label="说明" min-width="140"><template #default="{row}">{{ row.id==='v01'?'默认卷（当前写入位置）':'备用卷' }}</template></ElTableColumn>
    </ElTable>
  </section>

  <ElDialog v-model="adding" title="新增存储位置" width="min(480px, 95vw)" destroy-on-close>
    <ElForm label-position="top">
      <ElFormItem label="卷 ID" required><ElInput v-model="form.volume_id" placeholder="如 v02，字母或数字开头，仅含字母/数字/下划线/短横线" :maxlength="20" /></ElFormItem>
      <ElFormItem label="磁盘路径" required><ElInput v-model="form.root" placeholder="如 D:\pds\imaging\v02，需为已存在且可写的目录" /></ElFormItem>
      <ElFormItem label="名称（可选）"><ElInput v-model="form.label" placeholder="如 扩容磁盘 A" :maxlength="80" /></ElFormItem>
    </ElForm>
    <template #footer><ElButton @click="adding=false">取消</ElButton><ElButton type="primary" :loading="saving" @click="submit">登记</ElButton></template>
  </ElDialog>
</template>
