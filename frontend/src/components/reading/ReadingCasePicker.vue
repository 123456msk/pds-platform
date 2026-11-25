<script setup lang="ts">
import { ref, watch, onBeforeUnmount } from 'vue'
import { isNavigationFailure, NavigationFailureType, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Search, ArrowLeft } from '@element-plus/icons-vue'
import { patientsApi } from '../../api/patients'
import type { ExaminationRecord, PatientRecord } from '../../types'
import ReadingSeriesPicker from './ReadingSeriesPicker.vue'

const visible = defineModel<boolean>({ default: false })
const router = useRouter()
const search = ref(''), patients = ref<PatientRecord[]>([]), total = ref(0), page = ref(1)
const patient = ref<PatientRecord>(), examinations = ref<ExaminationRecord[]>([]), examTotal = ref(0), examPage = ref(1)
const busy = ref(false), error = ref('')
const selectedExam = ref<ExaminationRecord>(), seriesPicker = ref(false)
let generation = 0
async function loadPatients(reset = false) {
  if (reset) page.value = 1
  const serial = ++generation; busy.value = true; error.value = ''
  try {
    const result = await patientsApi.list(search.value.trim(), page.value)
    if (serial === generation) { patients.value = result.items; total.value = result.total }
  } catch (cause) { if (serial === generation) error.value = (cause as Error).message }
  finally { if (serial === generation) busy.value = false }
}
async function selectPatient(value: PatientRecord, reset = true) {
  patient.value = value
  if (reset) examPage.value = 1
  const serial = ++generation; busy.value = true; error.value = ''; examinations.value = []
  try {
    const result = await patientsApi.examinations(value.id, examPage.value)
    if (serial === generation) { examinations.value = result.items; examTotal.value = result.total }
  } catch (cause) { if (serial === generation) error.value = (cause as Error).message }
  finally { if (serial === generation) busy.value = false }
}
function open(exam: ExaminationRecord) {
  selectedExam.value = exam; seriesPicker.value = true
}
async function openSeries(ids: number[]) {
  const exam = selectedExam.value
  if (!exam) return
  try {
    const failure = await router.push(`/patients/${exam.patient_id}/examinations/${exam.id}/reading?seriesIds=${ids.join(',')}`)
    if (!failure || isNavigationFailure(failure, NavigationFailureType.duplicated)) visible.value = false
  } catch { ElMessage.error('页面切换失败，请重试') }
}
watch(visible, value => { if (value && !patient.value) void loadPatients() })
onBeforeUnmount(() => { generation++ })
</script>

<template>
  <ReadingSeriesPicker v-model="seriesPicker" :examination-id="selectedExam?.id || 0" @selected="openSeries" />
  <ElDialog v-model="visible" title="打开患者检查" width="min(880px, 94vw)" destroy-on-close>
    <ElAlert v-if="error" :title="error" type="error" :closable="false" />
    <template v-if="!patient">
      <form class="picker-search" @submit.prevent="loadPatients(true)"><ElInput v-model="search" :prefix-icon="Search" placeholder="搜索患者姓名 / 编号" clearable aria-label="搜索患者" /><ElButton type="primary" native-type="submit" :loading="busy">查询</ElButton></form>
      <ElTable :data="patients" v-loading="busy" empty-text="暂无患者检查"><ElTableColumn prop="name" label="患者" /><ElTableColumn prop="patient_number" label="患者编号" /><ElTableColumn prop="exam_count" label="检查次数" width="100" /><ElTableColumn label="操作" width="110"><template #default="{ row }"><ElButton link type="primary" @click="selectPatient(row)">选择检查</ElButton></template></ElTableColumn></ElTable>
      <ElPagination v-model:current-page="page" :total="total" :page-size="10" layout="prev, pager, next" @current-change="loadPatients(false)" />
    </template>
    <template v-else>
      <div class="picker-search"><ElButton :icon="ArrowLeft" @click="patient = undefined; loadPatients()">患者列表</ElButton><strong>{{ patient.name }}</strong></div>
      <ElTable :data="examinations" v-loading="busy" empty-text="该患者暂无检查"><ElTableColumn prop="exam_number" label="检查编号" /><ElTableColumn prop="exam_date" label="检查日期" /><ElTableColumn label="操作" width="110"><template #default="{ row }"><ElButton link type="primary" @click="open(row)">进入阅片</ElButton></template></ElTableColumn></ElTable>
      <ElPagination v-model:current-page="examPage" :total="examTotal" :page-size="10" layout="prev, pager, next" @current-change="patient && selectPatient(patient, false)" />
    </template>
  </ElDialog>
</template>

<style scoped>
.picker-search{display:flex;align-items:center;gap:12px;margin-bottom:18px}.picker-search .el-input{max-width:400px}.el-pagination{justify-content:flex-end;margin-top:20px}
</style>
