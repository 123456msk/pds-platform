<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import WorkflowHeader from '../components/WorkflowHeader.vue'
import { formatPatientAge } from '../utils/patientAge'
import SimpleReportSections from '../components/SimpleReportSections.vue'
import { workflowApi, type Workflow } from '../api/workflow'
import { reportsApi, reportFields, type ClinicalReport, type ReportContent, type ReportAction, type AiDraft } from '../api/reports'
import { recordEditingState } from '../utils/recordEditing'
import { notifyStatisticsUpdated } from '../utils/statisticsUpdates'
const route = useRoute(), router = useRouter(), eid = Number(route.params.examinationId), archive = route.path.endsWith('/archive')
const header = ref<InstanceType<typeof WorkflowHeader>>(), state = ref<Workflow>(), record = ref<ClinicalReport>()
const reportNavigation = ref<HTMLElement>(), reportSheet = ref<HTMLElement>()
const reportScroller = computed(() => reportSheet.value?.closest<HTMLElement>('.app-content') ?? undefined)
const actionBarStyle = ref<{left:string;width:string}>()
watch(reportScroller, (root, _, onCleanup) => {
  if (!root) return
  const updateBounds = () => {
    const bounds = reportSheet.value?.getBoundingClientRect()
    if (!bounds) return
    actionBarStyle.value = {left:bounds.left+'px',width:bounds.width+'px'}
  }
  const observer = new ResizeObserver(updateBounds)
  observer.observe(root)
  updateBounds()
  onCleanup(() => observer.disconnect())
}, {flush:'post'})
function createReportContent(document: Partial<ReportContent> = {}): ReportContent {
  return {
    format:document.format,
    facility: document.facility || '',
    department: document.department || '',
    record_number: document.record_number || '',
    examination_item: document.examination_item || '',
    clinical_info: document.clinical_info || '',
    technique: document.technique || '',
    findings: document.findings || '',
    impression: document.impression || '',
    recommendations: document.recommendations || '',
    case_type:document.case_type || 'unselected',decision_basis:document.decision_basis || '',
    patient_summary:document.patient_summary || '',follow_up:document.follow_up || '',hotspot_revision:document.hotspot_revision || '',
    analysis_evidence:document.analysis_evidence ? {...document.analysis_evidence} : null,
    analysis_snapshot_token:document.analysis_snapshot_token || '',
  }
}
const content = ref<ReportContent>(createReportContent())
const aiResult = ref<AiDraft>()
const audience=ref<'doctor'|'patient'>('doctor')
const caseLabels={unselected:'待医生确认',malignant_without_biopsy:'免穿刺恶性',benign_without_biopsy:'免穿刺良性',biopsy_recommended:'建议穿刺'}
const patientExplanation:Record<string,string>={unselected:'本次检查结果尚待医生综合评估。',malignant_without_biopsy:'医生综合本次影像与临床资料，判断高度怀疑恶性并决定目前不进行穿刺。影像分析不等同于病理确诊，请按医生安排继续诊疗。',benign_without_biopsy:'医生综合检查和临床资料，目前判断倾向良性，暂不进行穿刺。仍需按计划复查，变化时重新评估。',biopsy_recommended:'医生建议通过穿刺进一步明确组织性质。可疑影像不等于已经确诊癌症，请与医生确认后续安排。'}
const openedAt = new Date().toISOString()
const risk = ref('unknown'), busy = ref(false), error = ref(''), saved = ref(''), reason = ref('')
const simple = computed(() => content.value.format === 'simple-v1')
const labels: Record<string, string> = { draft:'待完成', pending_review:'待完成', returned:'待完成', confirmed:'已完成', save:'保存', submit:'完成报告', finalize:'完成报告', approve:'完成报告', return:'继续编辑', amend:'继续编辑' }
const editable = computed(() => !archive && !recordEditingState.readonly.value && !record.value?.archived && ['draft','returned','pending_review'].includes(record.value?.status || 'draft'))
const dirty = computed(() => !!record.value && JSON.stringify([content.value,risk.value]) !== saved.value)
const unsaved = computed(() => dirty.value)
const locked = computed(() => busy.value || recordEditingState.readonly.value || !!record.value?.archived)
function accept(value: ClinicalReport) {
  record.value = value
  content.value = createReportContent(value.document)
  content.value.ai_demo = !!value.document.ai_demo
  if (value.document.format === 'simple-v1' && editable.value) {
    aiResult.value = value.recommendation
    content.value.analysis_snapshot_token = value.recommendation?.snapshot_token || ''
  } else {
    aiResult.value = value.document.ai_result || value.recommendation
  }
  risk.value = value.risk_level; saved.value = value.auto_filled ? '' : JSON.stringify([content.value,risk.value]); reason.value = ''; error.value = ''
}
async function reload() { if(dirty.value){try{await ElMessageBox.confirm('重新加载会放弃当前未保存的内容。','重新加载报告',{confirmButtonText:'重新加载',cancelButtonText:'继续编辑'})}catch{return}} busy.value=true; try { accept(await reportsApi.get(eid)) } catch(e) { error.value=(e as Error).message } finally { busy.value=false } }
function workflowLoaded(value: Workflow) {
  const previousReset = state.value?.report_reset_revision || 0
  state.value = value
  if ((value.report_reset_revision || 0) > previousReset && record.value) {
    // Deletion invalidates even an open report editor; do not keep old prose or
    // allow a stale draft to be saved back after its analysis has been removed.
    record.value = undefined; content.value = createReportContent(); aiResult.value = undefined
    risk.value = 'unknown'
    void reload()
  }
}
async function act(action: ReportAction) {
  if(locked.value || !record.value) return
  if(!simple.value && ['finalize','submit'].includes(action) && (content.value.case_type==='unselected' || !content.value.decision_basis?.trim())){ElMessage.warning('请选择报告情况并填写医生决策依据');return}
  busy.value=true
  try { accept(await reportsApi.update(eid,{revision:record.value.revision,action,reason:reason.value,...(action==='save'||action==='submit'||action==='finalize'?{document:content.value,risk_level:risk.value}:{})})); await header.value?.refresh(); ElMessage.success(labels[action]) }
  catch(e) { error.value=(e as Error).message } finally { busy.value=false }
}
async function useEvidence(){
  if(locked.value)return
  busy.value=true
  try{
    const generated=await reportsApi.aiDraft(eid)
    if(!generated.evidence.hotspot_revision && !generated.evidence.prediction_job_id){ElMessage.info('尚无可引用的分析结果');return}
    if(content.value.findings || content.value.recommendations){try{await ElMessageBox.confirm('将引用当前影像分析，替换影像所见和建议，保留医生结论及决策依据。','引用当前结果',{confirmButtonText:'引用',cancelButtonText:'取消'})}catch{return}}
    content.value.findings=generated.suggestions.findings || ''
    content.value.recommendations=generated.suggestions.recommendations || ''
    content.value.hotspot_revision=generated.evidence.hotspot_revision || ''
    content.value.analysis_evidence={...generated.evidence}
    content.value.analysis_snapshot_token=generated.snapshot_token || ''
    content.value.ai_demo=false;aiResult.value=generated
    if(content.value.case_type==='unselected')content.value.case_type=generated.recommended_case
  }catch(e){error.value=(e as Error).message}finally{busy.value=false}
}
function clearSample(){content.value.findings='';content.value.impression='';content.value.recommendations='';content.value.ai_demo=false;content.value.hotspot_revision='';ElMessage.info('样例内容已清空，请填写真实检查结果')}
async function exportPdf() {
  busy.value=true
  try {
    if ((!record.value?.id || dirty.value || (simple.value && content.value.analysis_snapshot_token !== record.value.document.analysis_snapshot_token)) && editable.value && record.value) {
      accept(await reportsApi.update(eid, { revision: record.value.revision, action: 'save', document: content.value, risk_level: risk.value }))
      await header.value?.refresh()
    }
    const response=await fetch(`/api/examinations/${eid}/clinical-report/pdf?revision=${record.value?.revision}&audience=${audience.value}`,{credentials:'same-origin'})
    if(!response.ok){const data=await response.json().catch(()=>({}));throw new Error(data.detail||'PDF 导出失败')}
    const url=URL.createObjectURL(await response.blob()),link=document.createElement('a')
    link.href=url;link.download=`report-${eid}-${audience.value}-v${record.value?.revision}.pdf`;link.click();setTimeout(()=>URL.revokeObjectURL(url),10000)
  } catch(e){error.value=(e as Error).message}finally{busy.value=false}
}
async function archiveReport(){if(locked.value || unsaved.value)return;busy.value=true;try{await workflowApi.action(eid,'workflow/archive');notifyStatisticsUpdated();await header.value?.refresh();await reload();ElMessage.success('检查已归档')}catch(e){error.value=(e as Error).message}finally{busy.value=false}}
async function unarchiveReport() {
  if (busy.value || recordEditingState.readonly.value || !record.value?.id) return
  busy.value = true
  try {
    await workflowApi.action(eid, 'workflow/unarchive', { report_id: record.value.id, revision: record.value.revision })
    notifyStatisticsUpdated()
    ElMessage.success('已取消归档，可重新编辑报告')
    if (archive) await router.replace(route.path.replace(/\/archive$/, '/report'))
    else { accept(await reportsApi.get(eid)); await header.value?.refresh() }
  } catch (e) { error.value = (e as Error).message }
  finally { busy.value = false }
}
function time(value?:string){return value?new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'待记录'}
function unload(event:BeforeUnloadEvent){if(unsaved.value){event.preventDefault();event.returnValue=''}}
onMounted(()=>{void reload();window.addEventListener('beforeunload',unload)})
onBeforeUnmount(()=>window.removeEventListener('beforeunload',unload))
onBeforeRouteLeave(async()=>{if(!unsaved.value)return true;try{await ElMessageBox.confirm('报告有未保存内容，离开将丢失本次修改。','离开报告',{confirmButtonText:'离开',cancelButtonText:'继续编辑',type:'warning'});return true}catch{return false}})
</script>
<template>
  <div class="report-page" :class="{'has-stepper':simple && record}">
  <WorkflowHeader ref="header" :current="archive?'archive':'report'" @loaded="workflowLoaded"/>
  <div class="report-workspace" :class="{'has-progress':simple && record}">
  <aside v-if="simple && record" ref="reportNavigation" class="report-progress" aria-label="报告进度" />
  <section ref="reportSheet" class="report-sheet" aria-label="报告内容" tabindex="0" v-loading="busy">
    <header class="sheet-header">
      <h1>前列腺多模态影像报告 · {{audience==='doctor'?'医生版':'患者版'}}</h1>
      <div class="header-actions"><ElRadioGroup v-model="audience" size="small"><ElRadioButton value="doctor">医生版</ElRadioButton><ElRadioButton value="patient">患者版</ElRadioButton></ElRadioGroup><span v-if="record?.archived || record?.status==='confirmed'" class="status-pill" :class="{complete:record?.status==='confirmed'}">{{record?.archived?'已归档':labels[record?.status||'draft']}}</span><ElButton :disabled="busy || !record || ((!record.id || dirty) && !editable)" @click="exportPdf">导出 PDF</ElButton></div>
      <div class="report-meta"><span>报告编号 <b>{{record?.patient.exam_number || '—'}}</b></span><span>生成时间 {{time(record?.document.author?.at || openedAt)}}</span><span>版本 {{record?.id ? record.revision : 0}}</span></div>
    </header>
    <div class="sheet-body">
      <ElAlert v-if="error" :title="error" type="error" :closable="false" show-icon/><ElButton v-if="error" class="retry" @click="reload">重新加载</ElButton>
      <template v-if="record">
        <ElAlert v-if="record.evidence_stale" title="报告引用的影像分析或模型结果已更新，请重新编辑、引用并确认。旧报告暂不能导出或归档。" type="warning" :closable="false"/>
        <ElAlert v-if="content.ai_demo" title="此报告含历史样例内容，不能直接作为正式报告。" type="warning" :closable="false"><ElButton v-if="editable" @click="clearSample">清空样例内容</ElButton></ElAlert>
        <SimpleReportSections v-if="simple" :patient="record.patient" :result="aiResult" :navigation-target="reportNavigation" :scroll-root="reportScroller"
          :can-locate="!record.evidence_stale && aiResult?.display_mode==='heatmap'" />
        <template v-else>
        <div class="identity-grid">
          <div><span>姓名</span><strong>{{record.patient.name}}</strong></div><div><span>性别 / 年龄</span><strong>{{({male:'男',female:'女',unknown:'未记录'} as Record<string,string>)[record.patient.sex] || record.patient.sex}} / {{ formatPatientAge(record.patient.age) }}</strong></div><div><span>检查日期</span><strong>{{record.patient.exam_date}}</strong></div><div><span>病历号</span><strong>{{content.record_number || record.patient.patient_number}}</strong></div>
        </div>
        <section class="report-section summary-section">
          <div class="section-heading"><h2>报告摘要</h2><span>OVERVIEW</span></div>
          <div class="summary-grid">
            <div class="summary-card"><span>检查项目</span><strong>{{content.examination_item || '待填写'}}</strong></div>
            <div class="summary-card"><span>{{aiResult?.display_mode === 'heatmap' ? '摄取分布' : '病灶标记'}}</span><strong>{{aiResult?.display_mode === 'heatmap' ? '连续热力图' : aiResult ? aiResult.lesion_count + ' 处' : '见影像所见'}}</strong></div>
            <div class="summary-card"><span>报告医师</span><strong>{{record.document.author?.name || record.operator?.name || '当前账号'}}</strong></div>
            <div class="summary-card"><span>所属科室</span><strong>{{content.department || '待填写'}}</strong></div>
          </div>
        </section>
        <section v-if="audience==='patient'" class="report-section patient-version">
          <h2>本次结果</h2><p>{{patientExplanation[content.case_type || 'unselected']}}</p>
          <h3>医生结论</h3><p>{{content.impression || '待医生填写'}}</p>
          <h3>给您的说明</h3><p>{{content.patient_summary || '请结合医生解释理解本次检查结果。'}}</p>
          <h3>下一步与复查随访安排</h3><p>{{content.follow_up || '待医生安排'}}</p>
        </section>
        <ElForm v-show="audience==='doctor'" label-position="top" :disabled="!editable || busy" class="report-form">
          <section class="report-section">
            <div class="section-heading"><h2>报告情况与决策依据</h2><ElButton :disabled="!editable || busy" @click="useEvidence">引用分析、热力图与靶点</ElButton></div>
            <p v-if="record.recommendation" class="recommendation">系统推荐：{{caseLabels[record.recommendation.recommended_case]}}。{{record.recommendation.recommendation_basis}}<span v-if="record.recommendation.probability_percent!==null"> 模型风险 {{record.recommendation.probability_percent.toFixed(1)}}%。</span></p>
            <ElFormItem label="医生确认的报告情况" required><ElSelect v-model="content.case_type"><ElOption v-for="(label,value) in caseLabels" :key="value" :label="label" :value="value"/></ElSelect></ElFormItem>
            <ElFormItem label="医生决策依据" required><ElInput v-model="content.decision_basis" type="textarea" :autosize="{minRows:2,maxRows:8}" maxlength="4000" placeholder="记录临床依据、适用条件及与系统建议不同时的理由"/></ElFormItem>
            <ElFormItem label="患者版结果说明"><ElInput v-model="content.patient_summary" type="textarea" :autosize="{minRows:2,maxRows:6}" maxlength="4000" placeholder="向患者解释本次结果和需要注意的事项"/></ElFormItem>
            <ElFormItem label="复查与随访安排"><ElInput v-model="content.follow_up" type="textarea" :autosize="{minRows:2,maxRows:6}" maxlength="4000" placeholder="复查项目、时间和需要提前就诊的情况"/></ElFormItem>
          </section>
          <section class="report-section">
            <div class="section-heading"><h2>检查信息</h2><span>EXAMINATION</span></div>
            <div class="details-grid">
              <ElFormItem label="医疗机构"><ElInput v-model="content.facility" maxlength="150" placeholder="填写医疗机构名称"/></ElFormItem>
              <ElFormItem label="科室"><ElInput v-model="content.department" maxlength="100" placeholder="所属科室"/></ElFormItem>
              <ElFormItem label="病历号"><ElInput v-model="content.record_number" maxlength="100" placeholder="病历号"/></ElFormItem>
              <ElFormItem label="检查项目" required><ElInput v-model="content.examination_item" maxlength="200" placeholder="检查项目"/></ElFormItem>
            </div>
            <div class="clinical-grid"><ElFormItem label="临床资料"><ElInput v-model="content.clinical_info" type="textarea" :autosize="{minRows:2,maxRows:8}" maxlength="4000" placeholder="填写临床资料、病史及检查目的"/></ElFormItem><ElFormItem label="检查方法"><ElInput v-model="content.technique" type="textarea" :autosize="{minRows:2,maxRows:8}" maxlength="4000" placeholder="填写扫描序列及检查方法"/></ElFormItem></div>
          </section>
          <section class="report-section">
            <div class="section-heading"><h2>影像所见</h2><span>FINDINGS</span></div>
            <ElInput v-model="content.findings" aria-label="影像所见" type="textarea" :autosize="{minRows:5,maxRows:20}" maxlength="12000" placeholder="填写影像所见、摄取分布及临床相关表现"/>
          </section>
          <section v-if="aiResult?.display_mode === 'heatmap' && content.analysis_evidence && aiResult.targets?.length" class="report-section">
            <div class="section-heading"><h2>热力图靶点位置</h2><span>T2WI LPS / mm</span></div>
            <ElTable :data="aiResult.targets" size="small">
              <ElTableColumn prop="id" label="编号" width="75" />
              <ElTableColumn label="MRI 层号" width="100"><template #default="{row}">{{row.slice + 1}}</template></ElTableColumn>
              <ElTableColumn label="映射 PET 摄取值" width="150"><template #default="{row}">{{row.peak_value.toFixed(2)}}</template></ElTableColumn>
              <ElTableColumn label="靶点坐标 / mm"><template #default="{row}">{{row.target_lps_mm.map((value:number)=>value.toFixed(1)).join(', ')}}</template></ElTableColumn>
            </ElTable>
            <p class="source-note">靶点用于高摄取区域定位，需医生核对；不表示恶性等级或穿刺决定。</p>
          </section>
          <section class="report-section impression-section">
            <div class="section-heading"><h2>诊断意见</h2><span>IMPRESSION</span></div>
            <ElInput v-model="content.impression" aria-label="诊断意见" type="textarea" :autosize="{minRows:3,maxRows:12}" maxlength="6000" placeholder="填写诊断意见"/>
            <div class="risk-field"><span>医生评估风险</span><ElSelect v-model="risk" aria-label="医生评估风险"><ElOption v-for="item in [{value:'unknown',label:'待评估'},{value:'low',label:'低风险'},{value:'medium',label:'中风险'},{value:'high',label:'高风险'}]" :key="item.value" v-bind="item"/></ElSelect></div>
          </section>
          <section class="report-section">
            <div class="section-heading"><h2>诊疗建议</h2><span>RECOMMENDATIONS</span></div>
            <ElInput v-model="content.recommendations" aria-label="诊疗建议" type="textarea" :autosize="{minRows:3,maxRows:12}" maxlength="4000" placeholder="填写进一步检查、诊疗或随访建议"/>
          </section>
        </ElForm>
        </template>
        <footer class="sheet-footer">
          <div class="signatures"><div><span>报告医师</span><strong>{{record.document.author?.name || record.operator?.name || '当前账号'}}</strong></div><div><span>完成时间</span><strong>{{record.document.finalized?.at || record.document.reviewer?.at ? time(record.document.finalized?.at || record.document.reviewer?.at) : '待完成'}}</strong></div><div><span>检查编号</span><strong>{{record.patient.exam_number}}</strong></div></div>
          <p v-if="content.ai_demo" class="source-note">样例数据，非患者实际分析结果；靶点坐标未绑定真实影像。</p>
          <div class="report-actions" :class="{fixed:simple}" :style="simple ? actionBarStyle : undefined" aria-label="报告操作">
            <span class="save-state" :class="{unsaved:unsaved}">{{dirty?'内容已填入，尚未保存':record.id?'修改已保存':'待保存'}}</span>
            <div class="action-buttons">
              <template v-if="!archive">
                <ElButton :disabled="!editable || locked" @click="act('save')">保存</ElButton>
                <ElButton type="primary" :disabled="!editable || locked || (simple && (aiResult?.probability_percent == null || aiResult.targets_status !== 'ready'))" @click="act('finalize')">{{ simple ? '提交' : '完成报告' }}</ElButton>
                <ElButton v-if="record.status==='confirmed'&&!record.archived" :disabled="locked" @click="act('amend')">重新编辑报告</ElButton>
              </template>
              <ElButton v-else-if="!record.archived && record.status!=='confirmed'" :disabled="busy" @click="router.push(route.path.replace(/\/archive$/,'/report'))">编辑报告</ElButton>
              <ElButton v-if="record.archived" type="primary" :disabled="busy||recordEditingState.readonly.value" @click="unarchiveReport">取消归档并编辑</ElButton>
              <ElButton v-else-if="archive" type="primary" :disabled="locked||unsaved||!state?.cards[3]?.enabled" @click="archiveReport">确认归档</ElButton>
              <ElButton v-else :disabled="busy||unsaved||!state?.cards[3]?.enabled" @click="router.push(route.path.replace(/\/report$/,'/archive'))">归档</ElButton>
            </div>
          </div>
        </footer>
        <ElCollapse v-if="audience==='doctor'" class="history"><ElCollapseItem title="修改记录" name="history"><ElEmpty v-if="!record.history.length" description="尚无保存记录"/><article v-for="entry in [...record.history].reverse()" :key="entry.revision"><b>V{{entry.revision}} · {{labels[entry.action]}}</b><span>{{entry.actor.name}} · {{time(entry.actor.at)}}</span><p v-if="entry.reason">{{entry.reason}}</p><details><summary>查看内容快照</summary><dl><template v-for="[key,label] in reportFields" :key="key"><dt>{{label}}</dt><dd>{{entry.after.document[key] || '未填写'}}</dd></template></dl></details></article></ElCollapseItem></ElCollapse>
      </template>
    </div>
  </section>
  </div>
  </div>
</template>
<style scoped>
/* The document expands with the page; the chapter navigation and action bar stay available. */
:global(.app-content:has(.report-page.has-stepper)){padding-bottom:0}
.report-page.has-stepper .report-sheet{margin-bottom:0;padding-bottom:90px}
.report-page.has-stepper .report-workspace{align-items:start}
.report-progress{max-height:calc(100dvh - 200px);overflow-y:auto}
.report-actions.fixed{position:fixed;bottom:0;z-index:50;box-sizing:border-box;min-height:76px;margin:0;padding:16px 24px;background:#fff;border:1px solid #dfe6ed;border-radius:0 0 12px 12px;box-shadow:none}
.report-sheet:focus-visible{outline:2px solid #3172b5;outline-offset:2px}
.patient-version p{white-space:pre-wrap;line-height:1.9}.recommendation{font-size:13px;line-height:1.7;color:#526579}.patient-version h3{font-size:15px;margin-top:24px}


.report-workspace{max-width:1360px;margin:0 auto;width:100%}.report-workspace.has-progress{display:grid;grid-template-columns:192px minmax(0,1fr);gap:24px;max-width:none;align-items:start}.report-progress{position:sticky;top:20px;min-width:0;align-self:start}.report-sheet{width:100%;min-width:0;max-width:1360px;margin:0 0 32px;background:#fff;border:1px solid #dfe6ed;border-radius:12px;box-shadow:0 12px 36px #223d5610;color:#213548;overflow:hidden}.sheet-header{padding:30px 34px 22px;border-bottom:1px solid #e9edf2;display:flex;align-items:center;justify-content:space-between;gap:20px;flex-wrap:wrap;background:linear-gradient(115deg,#fbfdff,#fff)}h1{font-size:23px;font-weight:650;margin:0;letter-spacing:.5px;color:#172d40}.header-actions{display:flex;gap:16px;align-items:center}.status-pill{font-size:12px;color:#768a9a;background:#f1f4f7;border:1px solid #e4eaf0;border-radius:20px;padding:5px 12px}.status-pill.complete{color:#237b69;background:#edf8f4;border-color:#d6ebe3}.report-meta{display:flex;flex-wrap:wrap;gap:10px 28px;width:100%;font-size:11px;color:#8293a2}.report-meta b{font-weight:400;color:#536b7e;margin-left:6px}.sheet-body{padding:26px 34px 0}.identity-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));border:1px solid #e6ebf0;border-radius:7px;overflow:hidden}.identity-grid>div{display:flex;gap:16px;padding:15px 17px;border-right:1px solid #e6ebf0;min-width:0;background:#fafbfd}.identity-grid>div:last-child{border:0}.identity-grid span{color:#7b8c9c;font-size:12px;white-space:nowrap}.identity-grid strong{font-size:13px;font-weight:500;overflow-wrap:anywhere}.report-section{margin-top:28px}.section-heading{display:flex;gap:12px;align-items:center;border-bottom:1px solid #edf0f4;padding-bottom:12px;margin-bottom:16px}.section-heading:before{content:'';display:block;width:3px;height:15px;background:#327c99;border-radius:2px}.section-heading h2{font-size:15px;font-weight:650;margin:0;letter-spacing:.4px}.section-heading>span{font-size:9px;letter-spacing:1.5px;color:#a0aebb;margin-left:auto}.summary-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}.summary-card{border:1px solid #e8edf1;border-radius:7px;padding:15px 18px;background:#f8fafb;min-width:0}.summary-card>span{font-size:11px;color:#8393a2;display:block;margin-bottom:8px}.summary-card strong{font-size:14px;font-weight:550;overflow-wrap:anywhere}.details-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:16px}.clinical-grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.report-form :deep(.el-form-item__label){font-size:12px;color:#748797;margin-bottom:7px}.report-form :deep(.el-form-item){margin-bottom:12px}.report-form :deep(.el-input__wrapper){box-shadow:0 0 0 1px #e3e9ef inset;background:#fcfdfe;border-radius:6px;padding:4px 12px}.report-form :deep(.el-textarea__inner){box-shadow:0 0 0 1px #e3e9ef inset;border-radius:7px;padding:14px 16px;line-height:1.95;font-size:13px;color:#334b60;background:#fcfdfe;resize:vertical}.report-form :deep(.el-textarea__inner:focus),.report-form :deep(.el-input__wrapper.is-focus){box-shadow:0 0 0 1px #5296b1 inset;background:white}.report-form :deep(.is-disabled .el-textarea__inner),.report-form :deep(.is-disabled .el-input__inner){color:#42576a;-webkit-text-fill-color:#42576a}.risk-field{display:flex;align-items:center;gap:20px;margin-top:14px}.risk-field>span{font-size:12px;color:#748797}.risk-field .el-select{width:150px}.sheet-footer{margin-top:32px;border-top:1px solid #e5ebf1;padding-top:22px}.signatures{display:grid;grid-template-columns:1fr 1fr 1.3fr;gap:20px}.signatures span{display:block;font-size:11px;color:#8c9ba8;margin-bottom:8px}.signatures strong{font-size:12px;font-weight:500;overflow-wrap:anywhere}.source-note{text-align:center;color:#8b98a4;font-size:11px;line-height:1.7;margin:24px 0 12px}.report-actions{display:flex;gap:12px;align-items:center;justify-content:space-between;margin:24px -34px 0;padding:18px 34px;background:#fafcfd;border-top:1px solid #edf1f5}.action-buttons{display:flex;gap:10px;flex-wrap:wrap}.action-buttons .el-button{margin:0}.save-state{font-size:11px;color:#7d9290}.save-state.unsaved{color:#9b8252}.report-sheet :deep(.el-button--primary){--el-button-bg-color:#235a73;--el-button-border-color:#235a73;--el-button-hover-bg-color:#30748f;--el-button-hover-border-color:#30748f}.history{border-top:0;margin-top:0}.history :deep(.el-collapse-item__header){font-size:12px;color:#7d8e9d}.history article{padding:12px 0;border-bottom:1px solid #edf0f4}.history article span{margin-left:18px;color:#718096}.history dl{overflow-wrap:anywhere;background:#f8fafc;padding:14px;max-height:360px;overflow:auto}.history dt{font-weight:600}.history dd{margin:4px 0 12px;white-space:pre-wrap}details{margin-top:10px}.retry{margin:12px 0}
@media(max-width:1000px){.details-grid,.identity-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.identity-grid>div{border-bottom:1px solid #e6ebf0}.summary-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.identity-grid>div:nth-child(2){border-right:0}}
@media(max-width:760px){.report-page.has-stepper .report-workspace{display:block}.report-progress{top:0;z-index:5;margin-bottom:14px;max-height:none}.report-actions.fixed{min-height:76px;padding:12px 18px;gap:8px}.report-page.has-stepper .report-sheet{padding-bottom:118px}}
@media(max-width:640px){.sheet-header{padding:22px 18px;gap:16px}.sheet-body{padding:18px 18px 0}h1{font-size:18px}.header-actions{width:100%;justify-content:flex-end}.report-meta{gap:8px;font-size:10px}.identity-grid>div{padding:12px 10px;gap:8px}.clinical-grid,.details-grid{grid-template-columns:1fr}.summary-grid{gap:8px}.summary-card{padding:12px}.section-heading>span{font-size:8px;letter-spacing:.5px}.signatures{grid-template-columns:1fr 1fr}.signatures>div:last-child{grid-column:1/-1}.report-actions{margin:20px -18px 0;padding:16px 18px;align-items:flex-start;flex-direction:column}.action-buttons{width:100%;justify-content:flex-end}.history article span{display:block;margin:8px 0}}
</style>
