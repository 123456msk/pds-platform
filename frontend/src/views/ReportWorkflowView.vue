<script setup lang="ts">
import {ref} from 'vue'
import {useRoute,useRouter} from 'vue-router'
import {ElMessage} from 'element-plus'
import WorkflowHeader from '../components/WorkflowHeader.vue'
import {workflowApi,type Workflow} from '../api/workflow'
import { recordEditingState } from '../utils/recordEditing'
const recordReadonly = recordEditingState.readonly
const route=useRoute(),router=useRouter(),eid=Number(route.params.examinationId),archive=route.path.endsWith('/archive')
const header=ref<InstanceType<typeof WorkflowHeader>>(),state=ref<Workflow>(),summary=ref(''),risk=ref('unknown'),busy=ref(false)
let reportId:number|undefined
function loaded(value:Workflow){state.value=value;if(value.report?.id!==reportId){reportId=value.report?.id;summary.value=value.report?.summary||'';risk.value=value.report?.risk_level||'unknown'}}
async function save(){if(recordReadonly.value)return;busy.value=true;try{await workflowApi.action(eid,archive?'workflow/archive':'workflow/report',archive?undefined:{summary:summary.value,risk_level:risk.value});await header.value?.refresh();ElMessage.success(archive?'检查已归档':'报告已确认')}catch(e){ElMessage.error((e as Error).message)}finally{busy.value=false}}
</script>
<template><WorkflowHeader ref="header" :current="archive?'archive':'report'" @loaded="loaded"/><section class="content-panel report" v-if="state"><h2>{{archive?'检查归档':'诊断报告'}}</h2><ElEmpty v-if="!state.report" description="请先完成并确认风险预测"/><template v-else><ElAlert v-if="!state.cards[2]?.enabled" title="上游结果需要重新确认，当前报告不能用于归档" type="warning" :closable="false"/><ElForm label-position="top" :disabled="recordReadonly||archive||state.archived"><ElFormItem label="报告内容"><ElInput v-model="summary" type="textarea" :rows="10" maxlength="20000"/></ElFormItem><ElFormItem label="医生评估风险"><ElSelect v-model="risk"><ElOption v-for="o in [{v:'unknown',n:'待评估'},{v:'low',n:'低风险'},{v:'medium',n:'中风险'},{v:'high',n:'高风险'}]" :key="o.v" :value="o.v" :label="o.n"/></ElSelect></ElFormItem></ElForm><p>分析结果、三个分区 mask 和所用模型版本随检查保留。</p><ElButton type="primary" :loading="busy" :disabled="recordReadonly||busy||state.archived||!state.cards[archive?3:2]?.enabled||!summary.trim()" @click="save">{{archive?(state.archived?'已归档':'确认归档'):'确认报告'}}</ElButton><ElButton v-if="!archive" :disabled="!state.cards[3]?.enabled" @click="router.push(route.path.replace(/\/report$/,'/archive'))">进入归档</ElButton><div v-for="(job,phase) in state.stages" :key="phase" class="artifacts"><h3>{{phase==='segmentation'?'分割':phase==='alignment'?'对齐':'预测'}}产物</h3><a v-for="a in job.result.artifacts" :key="a.id" :href="`/api/analysis-jobs/${job.id}/artifacts/${a.id}`">{{a.filename}}　</a></div></template></section></template>
<style scoped>.report{padding:24px}.report h2{margin-top:0;font-size:20px}.report p{font-size:13px;color:#7d8ba0}.artifacts{margin-top:24px}.artifacts h3{font-size:15px}.artifacts a{font-size:13px;color:#2467b2}</style>
