"""A4 clinical report with embedded Chinese font and explicit review state."""
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from io import BytesIO
import os
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as PdfImage


@lru_cache(maxsize=1)
def font():
    candidates = [os.getenv('PDS_REPORT_FONT', ''), '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc', 'C:/Windows/Fonts/simhei.ttf']
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            pdfmetrics.registerFont(TTFont('ReportChinese', candidate, subfontIndex=0))
            return 'ReportChinese'
    raise RuntimeError('缺少报告中文字体，请安装 fonts-wqy-zenhei 或设置 PDS_REPORT_FONT')


def local_time(value):
    if not value:
        return '未记录'
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M')


def render_report(record, audience='doctor', target_images=None):
    from .ai_draft import CASE_LABELS, PATIENT_EXPLANATIONS
    if audience not in {'doctor', 'patient'}:
        raise ValueError('Unknown report audience')
    doc, patient = record['document'], record['patient']
    family = font()
    body = ParagraphStyle('body', fontName=family, fontSize=10.5, leading=17, wordWrap='CJK', spaceAfter=7)
    heading = ParagraphStyle('heading', parent=body, fontSize=11, leading=18, spaceBefore=10, keepWithNext=True, textColor=colors.HexColor('#24384a'))
    title = ParagraphStyle('title', parent=body, fontSize=18, leading=26, alignment=TA_CENTER, spaceAfter=12)
    small = ParagraphStyle('small', parent=body, fontSize=9, leading=14)

    def p(value, style=body):
        return Paragraph(escape(str(value or '未填写')).replace('³', '3').replace('\n', '<br/>'), style)

    completed = record['status'] == 'confirmed'
    state = '已完成' if completed else '未完成'
    story = ([p(doc['facility'], title)] if doc.get('facility') else [])
    audience_label = '医生版' if audience == 'doctor' else '患者版'
    case_type = doc.get('case_type', 'unselected')
    heatmap = (doc.get('ai_result') or {}).get('display_mode') == 'heatmap'
    story.extend([p('前列腺多模态影像报告 · ' + audience_label, title),
                  p(f"{state}　　报告版本：{record['revision']}　　检查号：{patient['exam_number']}", small)])
    sex = {'male': '男', 'female': '女', 'unknown': '未记录'}.get(patient.get('sex'), patient.get('sex', '未记录'))
    age = '未填写' if patient.get('age') is None else f"{patient['age']}岁"
    rows = [[p(f"姓名：{patient['name']}"), p(f"性别：{sex}"), p(f"年龄：{age}")],
            [p(f"病历号：{doc.get('record_number', '')}"), p(f"科室：{doc.get('department', '')}"), p(f"检查日期：{patient['exam_date']}")]]
    table = Table(rows, colWidths=[60*mm, 52*mm, 58*mm])
    table.setStyle(TableStyle([('VALIGN', (0,0), (-1,-1), 'TOP'), ('LINEBELOW', (0,-1), (-1,-1), .6, colors.HexColor('#aab4bf')),
                              ('LEFTPADDING', (0,0), (-1,-1), 0), ('BOTTOMPADDING', (0,0), (-1,-1), 5)]))
    story.extend([table, Spacer(1, 4*mm)])
    if doc.get('format') == 'simple-v1':
        result = doc.get('ai_result') or {}
        psa, ratio = patient.get('psa'), patient.get('ft_psa')
        story.extend([p('基本信息', heading),
                      p(f"tPSA：{str(psa) + ' ng/mL' if psa is not None else '未提供'}　　f/tPSA：{ratio if ratio is not None else '未提供'}")])
        probability = result.get('probability_percent')
        story.extend([p('风险评估', heading), p(f'模型预测的前列腺癌概率 {probability:.2f}%' if probability is not None else '待风险评估')])
        if result.get('prediction_at'):
            story.append(p('分析时间：' + local_time(result['prediction_at']), small))
        entries = result.get('targets' if heatmap else 'lesions') or []
        story.append(p('靶点推荐列表', heading))
        if result.get('targets_status') != 'ready':
            story.append(p('靶点分析尚未完成'))
        elif not entries:
            story.append(p('本次分析未生成靶点'))
        else:
            story.append(p(f'共 {len(entries)} 个靶点'))
            if audience == 'doctor':
                for item in entries:
                    coords = ', '.join(f'{v:.1f}' for v in item['target_lps_mm'])
                    layer = str(item['slice'] + 1) if item.get('slice') is not None else '未记录'
                    story.append(p(f"{item['id']}　分析 MRI 第 {layer} 层　LPS ({coords}) mm　峰值摄取 {item['peak_value']:.2f}"))
            else:
                story.append(p('供医生结合其他检查复核。'))
        story.extend([p('医生意见', heading), p(doc.get('impression') or '待医生填写')])
        if doc.get('patient_summary'):
            story.extend([p('给患者的说明', heading), p(doc['patient_summary'])])
        story.extend([p('随访安排', heading), p(doc.get('follow_up') or '待医生填写')])
    else:
        story.extend([p('医生确认的报告情况', heading), p(CASE_LABELS.get(case_type, '待医生确认'))])
        fields = ([('examination_item','检查项目'), ('clinical_info','临床资料'), ('technique','检查方法'),
                   ('findings','影像所见'), ('impression','诊断意见'), ('decision_basis','临床决策依据'),
                   ('recommendations','诊疗建议' if heatmap else '建议与靶点坐标'), ('follow_up','随访安排')]
                  if audience == 'doctor' else [('examination_item','本次检查'), ('patient_summary','结果说明')])
        if audience == 'patient':
            story.extend([p('这次结果意味着什么', heading), p(PATIENT_EXPLANATIONS.get(case_type, PATIENT_EXPLANATIONS['unselected'])),
                          p('医生结论', heading), p(doc.get('impression')),
                          p('下一步与复查随访安排', heading), p(doc.get('follow_up') or '待医生安排')])
        for key, label in fields:
            story.append(p(label, heading))
            value = doc.get(key) or ('未提供' if key == 'clinical_info' else '无' if key == 'recommendations' else '未填写')
            story.extend(p(line) for line in value.splitlines() if line.strip())
        targets = [] if heatmap else (doc.get('ai_result') or {}).get('lesions') or []
        positions = [item for item in (doc.get('ai_result') or {}).get('targets', []) if item.get('included', True)] if heatmap else []
        if audience == 'doctor' and positions:
            story.append(p('热力图靶点位置 · T2WI LPS / mm', heading))
            rows = [[p('编号',small),p('MRI 层号',small),p('映射摄取值',small),p('靶点坐标 / mm',small)]]
            for target in positions:
                rows.append([p(target['id'],small),p(str(target['slice'] + 1),small),
                    p(f"{target['peak_value']:.2f}",small),p(', '.join(f'{value:.1f}' for value in target['target_lps_mm']),small)])
            table = Table(rows, colWidths=[17*mm,28*mm,38*mm,87*mm], repeatRows=1)
            table.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('BACKGROUND',(0,0),(-1,0),colors.HexColor('#edf2f6')),
                ('LINEBELOW',(0,0),(-1,-1),.3,colors.HexColor('#d9e1e7')),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
            story.extend([table,p('位置用于高摄取区域定位，需医生核对；不表示恶性等级或穿刺决定。摄取值为映射后的 PET 数值。',small)])
        if audience == 'doctor' and targets:
            story.append(p('已核对靶点 · T2WI LPS / mm', heading))
            target_rows = [[p('编号',small),p('分区 / 评估',small),p('体积 / mm3',small),p('靶点坐标',small)]]
            for target in targets:
                target_rows.append([p(target['id'],small),p(f"{target.get('location','')} / {target.get('suspicion_label','待评估')}",small),
                    p(f"{target.get('volume_mm3',0):.1f}",small), p(', '.join(f'{v:.1f}' for v in target['target_lps_mm']),small)])
            target_table = Table(target_rows, colWidths=[17*mm,52*mm,28*mm,73*mm],repeatRows=1)
            target_table.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('BACKGROUND',(0,0),(-1,0),colors.HexColor('#edf2f6')),
                ('LINEBELOW',(0,0),(-1,-1),.3,colors.HexColor('#d9e1e7')),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
            story.extend([target_table, p('热点为摄取候选，映射位置经医生核对；不等同于病理诊断。',small)])
    if target_images:
        from PIL import Image
        image_heatmap = any(item.get('display_mode') == 'heatmap' for item, _ in target_images)
        story.append(p('PSMA 摄取热力图' if image_heatmap else '热点定位图' if audience == 'doctor' else '影像标记说明', heading))
        for offset in range(0, len(target_images), 2):
            cells = []
            for target, payload in target_images[offset:offset+2]:
                with Image.open(BytesIO(payload)) as image:
                    width, height = image.size
                scale = min(78*mm/width, 70*mm/height)
                caption = ((f"{target['target_id']} · " if target.get('target_id') else '') + f"前列腺 Mask 内摄取分布 · T2WI 第 {target['slice']+1} 层" if target.get('display_mode') == 'heatmap'
                           else f"{target['id']} · T2WI 第 {target['slice']+1} 层")
                cell = [PdfImage(BytesIO(payload), width=width*scale, height=height*scale), p(caption, small)]
                if target.get('display_mode') == 'heatmap':
                    if target.get('empty_signal'):
                        cell.append(p('当前范围内没有可显示的有效摄取信号，不代表排除病变。', small))
                    else:
                        limits = target.get('heatmap_range')
                        interval = f"（{limits[0]:.4g} 至 {limits[1]:.4g}）" if limits and len(limits) == 2 else ''
                        cell.append(p(f'蓝、青、绿、黄、红对应源 PET 摄取值由低至高{interval}；未换算为 SUV。', small))
                cells.append(cell)
            if len(cells) == 1:
                cells.append('')
            images = Table([cells], colWidths=[85*mm,85*mm])
            images.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP')]))
            story.append(images)
        story.append(p('颜色展示前列腺 Mask 内的连续 PET 摄取分布，不代表病灶分级或病理确诊。' if image_heatmap
                       else '彩色区域是经医生核对的 PET 摄取热点位置，不表示病理确诊。',small))
    author = doc.get('author', {})
    finalized = doc.get('finalized') or doc.get('reviewer') or {}
    story.extend([Spacer(1, 7*mm), p(f"报告医师：{author.get('name', '未记录')}　　报告时间：{local_time(author.get('at'))}"),
                  p(f"完成时间：{local_time(finalized.get('at'))}"),
                  p('报告人信息由当前账号自动记录。', small)])
    if not completed:
        story.append(p('本报告尚未完成。', heading))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont(family, 8)
        canvas.setFillColor(colors.HexColor('#64748b'))
        canvas.drawString(20*mm, 14*mm, f"{patient['exam_number']} / V{record['revision']} / {state} / {audience_label}")
        canvas.drawRightString(A4[0]-20*mm, 14*mm, f'第 {document.page} 页')
        if doc.get('ai_demo'):
            canvas.setFont(family, 7)
            canvas.drawCentredString(A4[0]/2, 9*mm, '样例数据，非患者实际分析结果；靶点坐标未绑定真实影像。')
        canvas.restoreState()

    output = BytesIO()
    SimpleDocTemplate(output, pagesize=A4, leftMargin=20*mm, rightMargin=20*mm, topMargin=16*mm,
                      bottomMargin=23*mm, title='前列腺多模态 AI 诊断报告单', author=author.get('name', '')).build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
