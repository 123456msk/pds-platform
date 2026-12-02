"""Report suggestions derived from the current patient results."""
from copy import deepcopy
import hashlib
import json

CASE_LABELS = {
    'unselected': '待医生确认',
    'malignant_without_biopsy': '免穿刺恶性',
    'benign_without_biopsy': '免穿刺良性',
    'biopsy_recommended': '建议穿刺',
}
PATIENT_EXPLANATIONS = {
    'unselected': '本次检查结果尚待医生综合评估。',
    'malignant_without_biopsy': '医生结合本次检查及临床资料，判断高度怀疑恶性，并决定目前不进行穿刺。影像和模型分析不等同于病理确诊，请按医生安排继续诊疗。',
    'benign_without_biopsy': '医生结合本次检查及临床资料，目前判断倾向良性，暂不进行穿刺。仍需按随访安排复查，检查结果发生变化时重新评估。',
    'biopsy_recommended': '医生建议通过穿刺进一步明确组织性质。影像上发现可疑区域并不等于已经确诊癌症，请与医生确认后续安排。',
}


def report_hotspot_revision(hotspots):
    if not hotspots:
        return None
    if hotspots.get('display_mode') == 'heatmap':
        return hotspots.get('review_revision') or hotspots.get('revision')
    return hotspots.get('review_revision') if hotspots.get('confirmed_at') else None


def evidence(db, exam, chain=None):
    from app.modules.analysis.hotspots import result_current
    from app.modules.analysis.workflow import current_jobs
    if chain is None:
        chain, _ = current_jobs(db, exam)
    prediction = chain.get('prediction')
    if prediction and prediction.status != 'succeeded':
        prediction = None
    hotspots = result_current(db, exam, chain=chain)
    return prediction, hotspots if report_hotspot_revision(hotspots) else None


def build_draft(db, exam):
    prediction, hotspots = evidence(db, exam)
    heatmap = bool(hotspots and hotspots.get('display_mode') == 'heatmap')
    # A continuous uptake map is not a lesion detector. Never recycle candidate
    # counts or physician grades from a preceding extraction into the new map.
    lesions = [] if heatmap else deepcopy([item for item in (hotspots or {}).get('candidates', []) if item.get('included')])
    zone_names = {'wg': '前列腺', 'pz': '外周带', 'tz': '移行带'}
    grade_names = {'unassessed': '待评估', 'low': '低度可疑', 'intermediate': '中度可疑', 'high': '高度可疑'}
    for lesion in lesions:
        lesion['location'] = zone_names.get(lesion['zone'], '前列腺')
        lesion['suspicion_label'] = grade_names.get(lesion['suspicion'], '待评估')
    probability = (prediction.result.get('prediction') or {}).get('probability_percent') if prediction else None
    source = {'alignment_job_id': hotspots.get('source_job_id') if hotspots else None,
              'hotspot_revision': report_hotspot_revision(hotspots),
              'prediction_job_id': prediction.id if prediction else None}
    # No clinically validated rule for waiving biopsy is installed. Do not turn
    # a brightness percentile or classifier probability into a medical cutoff.
    recommendation = 'biopsy_recommended' if any(item['suspicion'] in {'intermediate', 'high'} for item in lesions) else 'unselected'
    rationale = ('存在医生已确认的中/高度可疑靶点，建议进一步评估穿刺适应证。' if recommendation != 'unselected'
                 else '当前证据不足以自动推荐免穿刺；请结合 PSA、MRI、病史及适用条件由医生确认。')
    findings = '\n'.join(f"{item['id']}：{item['location']}，体积 {item['volume_mm3']:.1f} mm³，源 PET 峰值 {item['peak_value']:.2f}；医生评估{item['suspicion_label']}。" for item in lesions)
    locations = deepcopy([item for item in (hotspots or {}).get('targets', []) if item.get('included', True)]) if heatmap else []
    targets = '\n'.join(f"{item['id']}：({', '.join(f'{v:.1f}' for v in item['target_lps_mm'])}) mm。" for item in lesions)
    if heatmap:
        findings = ('PSMA PET 摄取分布已反向映射至 T2WI 的前列腺轮廓内，以连续热力图叠加显示。'
                    '颜色表示源 PET 摄取强弱，不代表病灶分级或良恶性结论。')
        if hotspots.get('empty_signal'):
            findings += '当前范围内没有可显示的有效摄取信号，这不代表排除病变。'
    result = {'mode': 'patient_results', 'source': 'confirmed-analysis-v1', 'evidence': source,
        'display_mode': 'heatmap' if heatmap else 'candidates',
        'heatmap': {'revision': hotspots.get('revision'), 'range': deepcopy(hotspots.get('heatmap_range')), 'default_slice': hotspots.get('default_slice', 0),
                    'empty_signal': bool(hotspots.get('empty_signal')), 'size': deepcopy(hotspots.get('mri_size'))} if heatmap else None,
        'notice': '来源于当前分析结果。PET 摄取分布和模型风险不能单独作为免穿刺或病理确诊依据。',
        'lesion_count': len(lesions), 'coordinate_system': 'T2WI LPS / mm', 'lesions': lesions,
        'targets': locations,
        'targets_status': (hotspots.get('targets_status', 'ready' if 'targets' in hotspots else 'pending')
                           if heatmap else 'ready' if hotspots and hotspots.get('confirmed_at') else 'pending'),
        'prediction_at': (prediction.finished_at.isoformat() if getattr(prediction, 'finished_at', None) else None),
        'probability_percent': probability, 'recommended_case': recommendation, 'recommendation_basis': rationale,
        'suggestions': {'findings': findings, 'recommendations': ('经医生核对的候选靶点（T2WI LPS / mm）：\n' + targets) if targets else ''}}
    # Location backfilling does not invalidate the heatmap revision. A separate
    # snapshot token lets reports explicitly adopt those newly derived points.
    result['snapshot_token'] = hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False,
        separators=(',', ':')).encode()).hexdigest()
    return result


def report_evidence_current(db, exam, report, *, chain=None):
    if not report:
        return True
    recorded = (report.document or {}).get('analysis_evidence')
    if not recorded:
        return True  # Existing manual reports have no model dependency.
    prediction, hotspots = evidence(db, exam) if chain is None else evidence(db, exam, chain)
    return (recorded.get('alignment_job_id') == (hotspots.get('source_job_id') if hotspots else None)
            and recorded.get('hotspot_revision') == report_hotspot_revision(hotspots)
            and recorded.get('prediction_job_id') == (prediction.id if prediction else None))
