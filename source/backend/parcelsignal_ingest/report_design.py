"""One editorial document model rendered as HTML, PDF and editable Word."""
from html import escape
from io import BytesIO
import re

from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, KeepTogether

INK = '#20352E'
MUTED = '#586A62'
PAPER = '#FAF8F2'
LINE = '#D2DDD5'

CSS = """
*{box-sizing:border-box}body{margin:0;background:#eaece7;color:#20352e;font:15px/1.65 'Segoe UI',Arial,sans-serif}
.report{max-width:850px;margin:24px auto;background:#fffefa;padding:clamp(24px,6vw,64px)}
.eyebrow{font-size:11px;font-weight:700;letter-spacing:.16em;text-transform:uppercase;color:#586a62}
.cover{padding:0 0 36px;border-top:6px solid var(--accent)}.brand{display:flex;align-items:center;gap:16px;padding:24px 0 48px;font-weight:650}
.brand img{max-width:150px;max-height:64px;object-fit:contain}h1{font:normal clamp(32px,5vw,52px)/1.08 Georgia,serif;letter-spacing:-.035em;margin:14px 0 20px;overflow-wrap:anywhere}
.cover-subject{font-size:21px;line-height:1.4;margin:0 0 28px}.meta,.metrics{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:20px}
.meta span,.metrics span{display:block;font-size:11px;letter-spacing:.07em;text-transform:uppercase;color:#586a62}.meta strong{font-size:14px}.metrics{padding:24px;background:#edf3ee;margin:0 0 32px}.metrics strong{font-size:24px;line-height:1.4;font-variant-numeric:tabular-nums}
.contents{padding:24px 0;margin-bottom:32px;border-block:1px solid #d2ddd5}.contents ol{columns:2;padding-left:22px;margin-bottom:0}.contents a{color:#20352e;text-decoration:none}.contents a:hover{text-decoration:underline}
section.chapter{margin:38px 0}h2{font:normal 27px/1.2 Georgia,serif;margin:0 0 20px;break-after:avoid}h2 span{font:600 12px 'Segoe UI',Arial,sans-serif;color:#586a62;display:block;letter-spacing:.12em;margin-bottom:8px}h3{font-size:17px;break-after:avoid}p{max-width:70ch;white-space:pre-line;overflow-wrap:anywhere}a{color:#20352e;text-decoration:underline;overflow-wrap:anywhere}a:focus-visible{outline:3px solid #2f6f4f;outline-offset:4px}
.table-scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:12px;line-height:1.5;margin:18px 0}th{text-align:left;background:#edf3ee;font-size:11px;font-weight:700}td,th{padding:12px 10px;vertical-align:top;border-bottom:1px solid #d2ddd5;overflow-wrap:anywhere}tr:nth-child(even) td{background:#faf8f2}thead{display:table-header-group}.callout{border-left:3px solid var(--accent);padding:14px 20px;background:#faf8f2}.report-foot{font-size:11px;color:#586a62;padding-top:24px;border-top:1px solid #d2ddd5}
@media(max-width:540px){.report{margin:0}.meta{grid-template-columns:1fr}.metrics{gap:12px;padding:18px}.metrics strong{font-size:19px}.contents ol{columns:1}.brand{padding-bottom:32px}td,th{padding:9px 6px}}
@media print{body{background:white;font-size:10pt}.report{padding:0;margin:0;max-width:none}.cover{break-after:page}.contents a{text-decoration:none}.table-scroll{overflow:visible}section.chapter{margin:24px 0}h2,h3{break-after:avoid}tr{break-inside:avoid}@page{size:letter;margin:16mm}}
"""


def _paragraphs(body):
    return [line.strip() for line in str(body or '').split('\n') if line.strip()]


def html_report(model):
    from .comparables import _safe_hex_color, _safe_logo_data_url
    accent = '#' + _safe_hex_color(model.get('accent'))
    logo = _safe_logo_data_url(model.get('logo'))
    brand = (f'<img src="{logo}" alt="{escape(model["company"])} logo">' if logo else '') + escape(model['company'])
    parts = [f'<header class="cover"><div class="brand">{brand}</div><div class="eyebrow">Property research / comparable evidence</div><h1>{escape(model["title"])}</h1><p class="cover-subject">{escape(model["subject"])}</p><div class="meta">']
    for label, value in [('Prepared for', model['prepared_for']), ('Prepared by', model['prepared_by']), ('Effective date', model['effective'])]:
        parts.append(f'<div aria-label="{label} {escape(str(value or "Not provided"), quote=True)}"><span>{label}</span><strong>{escape(str(value or "Not provided"))}</strong></div>')
    parts.append('</div></header><div class="metrics">')
    for label, value in model.get('metrics', []):
        parts.append(f'<div><span>{escape(label)}</span><strong>{escape(str(value))}</strong></div>')
    parts.append('</div><nav class="contents" aria-label="Report contents"><div class="eyebrow">Report contents</div><ol>')
    for index, chapter in enumerate(model['chapters'], 1):
        parts.append(f'<li><a href="#chapter-{index}">{escape(chapter["heading"])}</a></li>')
    parts.append('</ol></nav>')
    for index, chapter in enumerate(model['chapters'], 1):
        parts.append(f'<section class="chapter" id="chapter-{index}"><h2><span>{index:02d} / EVIDENCE REPORT</span>{escape(chapter["heading"])}</h2>')
        for line in _paragraphs(chapter.get('body')):
            parts.append(f'<p>{escape(line)}</p>')
        if chapter.get('rows'):
            parts.append('<div class="table-scroll"><table><thead><tr>' + ''.join(f'<th scope="col">{escape(str(v))}</th>' for v in chapter['headers']) + '</tr></thead><tbody>')
            for row in chapter['rows']:
                parts.append('<tr>' + ''.join(f'<td>{escape(str(v)).replace(chr(10), "<br>")}</td>' for v in row) + '</tr>')
            parts.append('</tbody></table></div>')
        for label, url in chapter.get('links', []):
            if re.match(r'^https?://', str(url), re.I):
                parts.append(f'<p><a href="{escape(url, quote=True)}">{escape(label)}</a></p>')
        parts.append('</section>')
    parts.append('<footer class="report-foot">' + escape(model['qualification']) + '</footer>')
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>' + escape(model['title']) + '</title><style>' + CSS + '</style></head><body style="--accent:' + accent + '"><main class="report">' + ''.join(parts) + '</main></body></html>'


def pdf_report(model):
    from .comparables import _safe_hex_color, _reportlab_logo
    accent = colors.HexColor('#' + _safe_hex_color(model.get('accent')))
    ink = colors.HexColor(INK)
    body = ParagraphStyle('report-body', fontName='Helvetica', fontSize=10, leading=14, textColor=ink, spaceAfter=9, splitLongWords=True)
    small = ParagraphStyle('report-small', parent=body, fontSize=8, leading=11)
    title = ParagraphStyle('report-title', parent=body, fontName='Times-Roman', fontSize=38, leading=42, spaceAfter=20)
    subject_style = ParagraphStyle('report-subject', parent=body, fontSize=17, leading=23, spaceAfter=16)
    metric_style = ParagraphStyle('report-metric', parent=body, fontName='Times-Roman', fontSize=21, leading=25)
    heading = ParagraphStyle('report-heading', parent=body, fontName='Times-Roman', fontSize=23, leading=27, spaceBefore=20, spaceAfter=14, keepWithNext=True)
    def p(value, style=body):
        return Paragraph(escape(str(value)).replace('\n', '<br/>'), style)
    def table(headers, rows):
        widths = [528 / len(headers)] * len(headers)
        if len(headers) == 2: widths = [168, 360]
        if len(headers) == 4: widths = [210, 106, 106, 106]
        t = Table([[p(v, small) for v in headers]] + [[p(v, small) for v in r] for r in rows], colWidths=widths, repeatRows=1, hAlign='LEFT', splitInRow=1)
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#EDF3EE')),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor(PAPER)]),('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),10),('BOTTOMPADDING',(0,0),(-1,-1),10),('LINEBELOW',(0,0),(-1,0),1,accent)]))
        return t
    logo = _reportlab_logo(model.get('logo'))
    story = [logo, Spacer(1,20)] if logo else []
    story += [p(model['company']), Spacer(1,40), p('PROPERTY RESEARCH / COMPARABLE EVIDENCE', small), p(model['title'], title), p(model['subject'],subject_style), Spacer(1,24)]
    story.append(table(['Prepared for','Prepared by','Effective date'], [[model['prepared_for'],model['prepared_by'],model['effective']]]))
    metrics = Table([[p(label,small) for label,_ in model['metrics']],[p(value,metric_style) for _,value in model['metrics']]],colWidths=[528/len(model['metrics'])]*len(model['metrics']))
    metrics.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),colors.HexColor('#EDF3EE')),('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),10),('BOTTOMPADDING',(0,0),(-1,-1),10),('LEFTPADDING',(0,0),(-1,-1),12)]))
    story += [Spacer(1,24),metrics, Spacer(1,22), p(model['qualification'], small),p('Report contents',heading)]
    for index, chapter in enumerate(model['chapters'],1):
        story.append(p(f'{index:02d}   {chapter["heading"]}'))
    story.append(PageBreak())
    for index, chapter in enumerate(model['chapters'],1):
        block = [p(f'{index:02d}  /  {chapter["heading"]}', heading)]
        block.extend(p(line) for line in _paragraphs(chapter.get('body')))
        if chapter.get('rows'): block.append(table(chapter['headers'], chapter['rows']))
        # Keep short evidence sheets together; oversized tables still split with headers.
        story.append(KeepTogether(block))
        for label, url in chapter.get('links',[]):
            if re.match(r'^https?://', str(url), re.I):
                story.append(Paragraph(f'<link href="{escape(url,quote=True)}">{escape(label)}</link>', small))
    def footer(c, d):
        c.setStrokeColor(accent);c.line(42,34,570,34)
        c.setFillColor(colors.HexColor(MUTED));c.setFont('Helvetica',7)
        c.drawString(42,23,'Comparable evidence / '+str(model['effective']))
        c.drawRightString(570,23,f'{d.page:02d}')
    out = BytesIO()
    SimpleDocTemplate(out,pagesize=letter,leftMargin=42,rightMargin=42,topMargin=42,bottomMargin=48,title=model['title'],author=model['prepared_by']).build(story,onFirstPage=footer,onLaterPages=footer)
    return out.getvalue()


def docx_report(model):
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from .comparables import _safe_hex_color, _safe_logo_data_url
    import base64
    doc = Document(); sec = doc.sections[0]
    sec.page_width=Inches(8.5);sec.page_height=Inches(11)
    sec.left_margin=sec.right_margin=Inches(.6);sec.top_margin=sec.bottom_margin=Inches(.65)
    normal=doc.styles['Normal'];normal.font.name='Calibri';normal.font.size=Pt(10)
    normal.font.color.rgb=RGBColor.from_string(INK[1:]);normal.paragraph_format.space_after=Pt(8)
    normal.paragraph_format.line_spacing=1.15
    for name, size in [('Title',32),('Heading 1',23),('Heading 2',16)]:
        style=doc.styles[name];style.font.name='Georgia';style.font.size=Pt(size);style.font.color.rgb=RGBColor.from_string(INK[1:])
    logo=_safe_logo_data_url(model.get('logo'))
    if logo:
        raw=BytesIO(base64.b64decode(logo.split(',',1)[1]))
        # Word cannot decode WEBP; normalize accepted formats and discard corrupt images.
        from PIL import Image, UnidentifiedImageError
        try:
            with Image.open(raw) as image:
                image.thumbnail((600, 240))
                normalized=BytesIO();image.convert('RGBA').save(normalized,format='PNG');normalized.seek(0)
                doc.add_picture(normalized,width=Inches(min(1.5, image.width / max(image.height, 1) * .65)))
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            pass
    doc.add_paragraph(model['company']);doc.add_paragraph('PROPERTY RESEARCH / COMPARABLE EVIDENCE','Subtitle')
    doc.add_heading(model['title'],0);doc.add_paragraph(model['subject'],'Subtitle')
    for label, value in [('Prepared for',model['prepared_for']),('Prepared by',model['prepared_by']),('Effective date',model['effective'])]:doc.add_paragraph(f'{label}: {value}')
    def table(headers, rows):
        t=doc.add_table(rows=1,cols=len(headers));t.style='Light Shading Accent 1'
        for i,v in enumerate(headers):
            cell=t.rows[0].cells[i];cell.text=str(v)
            shading=OxmlElement('w:shd');shading.set(qn('w:fill'),'EDF3EE');cell._tc.get_or_add_tcPr().append(shading)
        repeat=OxmlElement('w:tblHeader');t.rows[0]._tr.get_or_add_trPr().append(repeat)
        for row in rows:
            cells=t.add_row().cells
            for i,v in enumerate(row):cells[i].text=str(v)
        return t
    table([v[0] for v in model['metrics']],[[v[1] for v in model['metrics']]])
    doc.add_paragraph(model['qualification']);doc.add_page_break();doc.add_heading('Report contents',1)
    for index, chapter in enumerate(model['chapters'],1):doc.add_paragraph(f'{index:02d}   {chapter["heading"]}')
    for index, chapter in enumerate(model['chapters'],1):
        doc.add_heading(f'{index:02d} / {chapter["heading"]}',1)
        for line in _paragraphs(chapter.get('body')):doc.add_paragraph(line)
        if chapter.get('rows'):table(chapter['headers'],chapter['rows'])
        for label,url in chapter.get('links',[]):doc.add_paragraph(label+'\n'+str(url))
    # Accent is a decorative line, never a text background with unknown contrast.
    border=OxmlElement('w:pBdr');bottom=OxmlElement('w:bottom');bottom.set(qn('w:val'),'single');bottom.set(qn('w:sz'),'16');bottom.set(qn('w:color'),_safe_hex_color(model.get('accent')));border.append(bottom)
    doc.paragraphs[0]._p.get_or_add_pPr().append(border)
    footer=sec.footer.paragraphs[0];footer.text='Comparable evidence / '+str(model['effective'])+'   /   '
    field=OxmlElement('w:fldSimple');field.set(qn('w:instr'),'PAGE');footer._p.append(field)
    out=BytesIO();doc.save(out);return out.getvalue()


def development_model(data):
    """Adapt development evidence to the same presentation without flattening its basis."""
    from .comparables import _comp_metric_pairs
    chapters = []
    if data.get('callouts'):
        chapters.append(dict(heading='Analyst callouts', body='\n'.join(data['callouts'])))
    if data.get('subject_rows'):
        chapters.append(dict(heading='Subject summary',headers=['Characteristic','Recorded value'],rows=data['subject_rows']))
    for group in data.get('groups') or []:
        chapters.append(dict(heading=group['label'],body=f'{len(group["comps"])} selected records in this evidence group.'))
        for comp in group['comps']:
            body='\n'.join(str(v) for v in [comp.get('place'),comp.get('basis'),'; '.join(comp.get('reasons') or []),'; '.join(comp.get('adjustment_flags') or []),('Agent remarks: '+comp['remarks']) if comp.get('remarks') else '',comp.get('appraiser_note'),'Source: '+str(comp.get('source') or 'Not supplied')] if v)
            if comp.get('sale_flags'):
                body += '\nTransaction qualifications: '+'; '.join(comp['sale_flags'])
            if comp.get('is_user_mls'):
                body += '\nUser-supplied MLS · '+str(comp.get('mls_number') or 'Number not supplied')
            permits = comp.get('permits') or []
            body += ''.join('\nPermit '+str(p['label'])+' · '+str(p.get('units') or 'Unknown')+' units · '+str(p.get('issued') or 'Date unavailable') for p in permits)
            chapters.append(dict(heading=f'{comp["idx"]:02d} · {comp["address"]}',body=body,headers=['Evidence','Recorded value'],rows=[('PID',comp.get('pid') or 'Not recorded')]+_comp_metric_pairs(comp),links=[(p['label'],p['url']) for p in permits if p.get('url')]))
    for section in data.get('prose_sections') or []:
        if section.get('key') == 'subject' and data.get('subject_rows'):continue
        chapters.append(dict(heading=section['heading'],body=section['body']))
    chapters.append(dict(heading='Sign-off',body='Prepared by '+str(data['prepared_by'])+'\nSignature: ____________________\nDate: ____________________'))
    return dict(title=data['title'],company=data['company'],subject='Subject · '+str(data['subject_line']),prepared_for=data['prepared_for'],prepared_by=data['prepared_by'],effective=data.get('effective_date') or 'Not specified',accent=data['accent'],logo=data.get('logo_data_url'),chapters=chapters,metrics=[(c['label'],c['value']) for c in data.get('metric_cards',[])],qualification='Development evidence supports professional analysis. Verify sale basis, unit denominators and permit status against the official sources before reliance.')
