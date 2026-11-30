"""Readable research documents, all derived from the exact saved snapshot."""
from io import BytesIO
from html import escape
import json
import re
from pathlib import Path
from uuid import uuid4
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak, KeepTogether
from reportlab.pdfgen import canvas
from reportlab.lib.utils import simpleSplit

INK='#20352E'; GREEN='#2F6F4F'; MUTED='#586A62'; PALE='#EDF3EE'
STATUS={'matched':'Record matched','no_matches':'No match in published data','no_match_in_published_coverage':'No match in published coverage','not_screened':'Not checked','not_checked':'Not checked','outside_coverage':'Outside coverage','coverage_unconfirmed':'Coverage unconfirmed','unavailable':'Unavailable'}

def text(v):
    if v is None or v=='': return 'Not recorded'
    if v in ('Y','N'): return 'Yes' if v=='Y' else 'No'
    return str(v)

def money(v): return f'${v:,.0f}' if isinstance(v,(int,float)) else 'Not recorded'

def assignment_lines(a):
    if not a:return []
    rows=[('File reference',a.get('fileRef')),('Effective date',a.get('effectiveDate')),('Appraiser notes',a.get('notes'))]
    rows.extend((label,value) for label,value in (a.get('income') or {}).items() if value)
    if a.get('reviewed'):rows.append(('Reviewed evidence',', '.join(a['reviewed'])))
    return [(label,text(value)) for label,value in rows if value]

def record_description(value):
    """Keep the appendix readable; raw machine structures remain in JSON."""
    if isinstance(value,dict):
        return '\n'.join(re.sub(r'(?<=[a-z])(?=[A-Z])',' ',str(k)).replace('_',' ').capitalize()+': '+record_description(v) for k,v in value.items() if v is not None and v!='')
    if isinstance(value,list):return '\n\n'.join(record_description(v) for v in value) or 'No records'
    return text(value)

def brief_sections(s):
    p=s['property']; a=s['assessment']; units=s.get('building',{}).get('units',{})
    facts=[('Property use',p['type']),('PID / assessment account',f'{p["pid"]} / {s.get("identifiers",{}).get("aan") or p["id"]}'),('Living / recorded building area',f'{p["bldArea"]:,} sq ft' if p['bldArea'] else 'Unavailable'),('Lot',f'{p["lot"]:g} acres'),('Year built',text(p['yearBuilt'] or None)),('Units / account basis',text(units.get('value'))+' · '+('Recorded; verify building basis' if units.get('available') else 'Identity / count unresolved')),('Current assessment',money(p['assessed'])+f' · {a.get("tax_year") or "year unavailable"}'),('Last recorded sale',money(p.get('latestSalePrice'))+f' · {p.get("latestSaleDate") or "date unavailable"}'),('Historic improvements','Not established by current records')]
    history=[(text(x.get('date')),x['kind'],text(x['label']),text(x.get('status'))) for x in s['timeline'][:5]]
    coverage=[(l['name'],STATUS.get(l.get('status'),text(l.get('status')))+(f' · {l.get("match_count",0)} observations' if l.get('status')=='matched' else ''),text(l.get('completed_at'))[:10]) for l in s['context']['layers']]
    constraints=[(r.get('label') or r.get('layer'),STATUS.get(r['status'],r['status'])) for r in s.get('risk_screening',[])]
    sources=[(r.get('label') or r['name'],r.get('as_of') or 'Download date unavailable',r.get('url')) for r in sorted(s.get('sources',[]),key=lambda r: (0 if r.get('name','').startswith('pvsc') else 1 if 'tax' in r.get('name','') else 2 if 'zoning' in r.get('name','') else 3 if 'permit' in r.get('name','') else 4))]
    return dict(facts=facts,history=history,coverage=coverage,constraints=constraints,sources=sources,verification=s['verification'])


def _footer(c,s,page):
    c.setStrokeColor(colors.HexColor('#D2DDD5')); c.line(36,35,576,35)
    c.setFont('Helvetica',7);c.setFillColor(colors.HexColor(MUTED))
    c.drawString(36,23,f'PID {s["property"]["pid"]} · {s["snapshot_id"]} · {s["generated_at"][:10]}')
    c.drawRightString(576,23,f'ParcelSignal research · {page}')


def brief_pdf(s):
    """Fixed two-page digest. Explicit limits point to the complete appendix."""
    out=BytesIO();c=canvas.Canvas(out,pagesize=letter);p=s['property']; sections=brief_sections(s)
    c.setTitle(f'Property brief · {p["address"]} · {s["snapshot_id"]}')
    def lines(value,x,y,width,size=9,limit=4):
        c.setFont('Helvetica',size);c.setFillColor(colors.HexColor(INK))
        raw=simpleSplit(str(value),'Helvetica',size,width)
        for line in raw[:limit]: c.drawString(x,y,line);y-=size+3
        if len(raw)>limit: c.drawString(x,y,'Continued in the full evidence appendix.');y-=size+3
        return y
    def heading(label,y):
        c.setFont('Helvetica-Bold',11);c.setFillColor(colors.HexColor(GREEN));c.drawString(36,y,label);return y-19
    def title(label):
        c.setFillColor(colors.HexColor(GREEN));c.rect(0,758,612,34,fill=1,stroke=0)
        c.setFillColor(colors.white);c.setFont('Helvetica-Bold',10);c.drawString(36,771,'PARCELSIGNAL  /  '+label)
    title('PROPERTY BRIEF')
    y=lines(p['address'],36,731,540,18,2);y=lines(f'{p["community"] or p["municipality"]} · recorded facts and research actions',36,y-3,540,9,2)
    assignment=s.get('assignment') or {}
    if assignment:
        y=lines(f'Assignment {assignment.get("fileRef") or "Reference not supplied"} · effective {assignment.get("effectiveDate") or "Not supplied"}',36,y-2,540,8,1)
    # Parcel outline, drawn from the same stored geometry as the screen.
    boundary=s.get('boundary'); rings=[]
    if boundary:
        geom=boundary.get('geometry',boundary)
        if geom.get('type')=='Polygon': rings=geom['coordinates']
        elif geom.get('type')=='MultiPolygon': rings=[ring for part in geom['coordinates'] for ring in part]
    polygon=[point for ring in rings for point in ring]
    for i,(label,value) in enumerate(sections['facts']):
        rowy=y-22-i*22;c.setFont('Helvetica',8);c.setFillColor(colors.HexColor(MUTED));c.drawString(36,rowy,label)
        lines(value,195,rowy,240 if polygon else 380,9,1)
    if polygon:
        xs=[a[0] for a in polygon];ys=[a[1] for a in polygon];scale=min(110/max(max(xs)-min(xs),.000001),125/max(max(ys)-min(ys),.000001))
        path=c.beginPath()
        for ring in rings:
            for i,(x,z,*_) in enumerate(ring):
                px=460+(x-min(xs))*scale;py=y-168+(z-min(ys))*scale
                if i==0:path.moveTo(px,py)
                else:path.lineTo(px,py)
            path.close()
        c.setStrokeColor(colors.HexColor(GREEN));c.setFillColor(colors.HexColor(PALE));c.drawPath(path,fill=1,stroke=1,fillMode=0)
        lines('Mapped parcel outline\nNot a survey',459,y-185,115,7,2)
    y-=235;y=heading('Needs verification',y)
    needs=sections['verification']
    if not needs:y=lines('No additional rule-based observations. Verify official records and property condition.',36,y,540,9,2)
    shown_needs=0
    for item in needs[:6]:
        if y<326: break
        c.setFont('Helvetica-Bold',9);c.setFillColor(colors.HexColor(INK));c.drawString(36,y,item['title']);y-=13
        y=lines(item['action'],36,y,540,8,2)-5
        shown_needs+=1
    if len(needs)>shown_needs:y=lines('Also verify: '+'; '.join(item['title'] for item in needs[shown_needs:])+'. Full actions are in the evidence appendix.',36,y,540,7,3)
    y=heading('Sales and changes · recent observations',min(y-6,270))
    shown_history=0
    for date,kind,label,status in sections['history']:
        if y<120: break
        y=lines(f'{date}  ·  {kind}: {label}  ·  {status}',36,y,540,8,2)-3
        shown_history+=1
    if shown_history<len(s['timeline']):y=lines('Further history is in the full evidence appendix.',36,y,540,7,1)
    if assignment.get('notes'):
        y=lines('Appraiser notes: '+assignment['notes'],36,y-3,540,7,2)
    lines('Current characteristics describe the assessment record today. Permit status does not prove completion. Full history and raw lineage are available in the appendix and snapshot JSON.',36,max(y-7,53),540,7,3)
    _footer(c,s,1);c.showPage();title('COVERAGE & SOURCES')
    y=heading('Public records · coverage of this snapshot',731)
    y=lines('Matches identify published observations. No match does not establish absence of a hazard or service. Distances are straight-line from the parcel boundary.',36,y,540,8,2)-9
    c.setFont('Helvetica-Bold',7.5);c.setFillColor(colors.HexColor(MUTED));c.drawString(41,y,'Published dataset');c.drawString(305,y,'Result');c.drawString(502,y,'Downloaded');y-=19
    for layer_index,(name,status,download) in enumerate(sections['coverage']):
        c.setFillColor(colors.HexColor(PALE));c.rect(36,y-7,540,16,fill=1,stroke=0)
        lines(name,41,y,255,7.5,1);lines(status,305,y,187,7,1);lines(download,502,y,70,7,1)
        source_url=s['context']['layers'][layer_index].get('source_url')
        if source_url:c.linkURL(source_url,(36,y-7,298,y+11),relative=0)
        y-=18
    y=heading('Other mapped constraints',y-9)
    for name,status in sections['constraints']:
        lines(name,36,y,300,7.5,1);lines(status,350,y,226,7.5,1);y-=13
    y=heading('Selected source register',y-8)
    for i,(name,download,url) in enumerate(sections['sources'][:5],1):
        if y<110:break
        y=lines(f'[{i}] {name} · downloaded {str(download)[:10]}',36,y,540,7,1)
        if url:c.linkURL(url,(36,y,576,y+12),relative=0)
    y=lines('Full source links, vintages, IDs, observations and nearby results are retained in the appendix / JSON. Bounded lookups may be partial; consult official inventories.',36,y-5,540,7,2)
    cap_y=y-6
    cap_end=lines(s['cap_note'],36,cap_y,540,7,3)
    c.linkURL(s['cap_url'],(36,cap_end+2,576,cap_y+8),relative=0)
    _footer(c,s,2);c.save();return out.getvalue()


def _styles():
    styles=getSampleStyleSheet();styles.add(ParagraphStyle(name='Cell',fontName='Helvetica',fontSize=8,leading=11,textColor=colors.HexColor(INK)))
    styles.add(ParagraphStyle(name='HeadCell',parent=styles['Cell'],fontName='Helvetica-Bold',textColor=colors.white))
    styles['Heading2'].textColor=colors.HexColor(GREEN);styles['Heading2'].keepWithNext=True
    return styles


def _table(headers,rows,widths,styles,accent=GREEN):
    def para(v,style):return Paragraph(escape(text(v)).replace('\n','<br/>'),style)
    data=[[para(v,styles['HeadCell']) for v in headers]]+[[para(v,styles['Cell']) for v in row] for row in rows]
    table=Table(data,colWidths=widths,repeatRows=1,hAlign='LEFT',splitInRow=1)
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor(accent)),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor(PALE)]),('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6)]))
    return table


def appendix_pdf(s):
    out=BytesIO();st=_styles();story=[Paragraph('Full evidence appendix',st['Title']),Paragraph(escape(s['property']['address']),st['Heading2'])]
    def section(title,headers,rows,widths):
        story.extend([Paragraph(title,st['Heading2']),_table(headers,rows or [['No records']+['']*(len(headers)-1)],widths,st),Spacer(1,12)])
    section('Subject and dates',['Field','Recorded value'],brief_sections(s)['facts'],[190,350])
    section('Verification actions',['Observation','Action / evidence'],[(r['title'],r['action']+' '+r['evidence']) for r in s['verification']],[150,390])
    section('Sales history · grouped observations',['Date / price','Basis and qualifications'],[(text(r.get('sale_date'))+' / '+money(r.get('sale_price')),r['identity_status']+'; '+', '.join(r['validity_flags'])+f'; {r["observation_count"]} source observations\n'+record_description(r['observations'])) for r in s['sales_history']],[120,420])
    section('Buildings · assessment account observations',['Observation','Recorded characteristics'],[(text(r.get('dwellingIndex')),record_description(r)) for r in s.get('building',{}).get('dwellings',[])],[80,460])
    section('Validated permit events',['Permit / relation','Record / lineage'],[(text(r.get('permit_number'))+' · '+r['relationship'],f'{text(r.get("issued_date"))} · {text(r.get("address"))} · PID {text(r.get("pid"))} · {text(r.get("type"))} · {text(r.get("status"))}\n'+record_description(r.get('observations'))) for r in s.get('permits',[])],[150,390])
    section('Unresolved permit relationships · excluded from subject counts',['Observation','Relationship'],[(text(r.get('permit_number')),text(r.get('address'))+' · published PID '+text(r.get('pid'))+' · '+r['relationship']) for r in s.get('possible_permits',[])],[150,390])
    section('Constraint coverage',['Layer','Status / qualification'],[(r.get('label') or r['layer'],STATUS.get(r['status'],r['status'])+' · '+text(r.get('detail'))) for r in s.get('risk_screening',[])],[200,340])
    for layer in s['context']['layers']:
        story.append(Paragraph(escape(layer['name']),st['Heading2']))
        note=f'{STATUS.get(layer.get("status"),text(layer.get("status")))} · {layer.get("match_count",0)} matches; showing {len(layer.get("records",[]))}. Vintage: {text(layer.get("vintage"))}. Downloaded: {text(layer.get("completed_at"))}. {layer["note"]}'
        story.append(Paragraph(escape(note),st['Cell']))
        for r in layer.get('records',[]):
            story.append(Paragraph(escape(f'ID {r["id"]} · {r["relation"]} · {r["distance_m"]} m straight-line · overlap {text(r.get("parcel_overlap_pct"))}%'),st['Heading3']))
            story.append(_table(['Field','Published value'],[(x['label'],x['value']) for x in r['fields']],[180,360],st))
            story.append(Paragraph(f'<link href="{escape(r["url"],quote=True)}">Official record</link>',st['Cell']))
        story.append(Paragraph(f'<link href="{escape(layer["source_url"],quote=True)}">Official dataset</link>',st['Cell']))
    if s.get('assignment'):
        section('Assignment decisions and appraiser inputs',['Appraiser input','Value'],assignment_lines(s['assignment']),[180,360])
    for title,key in [('Land use / planning','zoning_planning'),('Rental registry','rental_registry'),('CMHC area context / tax estimate','income_context')]:
        section(title,['Evidence','Recorded value'],[(str(k).replace('_',' ').capitalize(),record_description(v)) for k,v in (s.get(key) or {}).items() if v is not None],[160,380])
    story.append(Paragraph('Source register · download dates are separate from reference periods',st['Heading2']))
    for r in s.get('sources',[]):
        url=r.get('url');label=escape(text(r.get('label') or r.get('name')))
        story.append(Paragraph((f'<link href="{escape(url,quote=True)}">{label}</link>' if url else label)+' · '+escape(text(r.get('as_of'))),st['Cell']))
    story.append(Paragraph(escape(s['cap_note']),st['Cell']))
    SimpleDocTemplate(out,pagesize=letter,leftMargin=36,rightMargin=36,topMargin=36,bottomMargin=48).build(story,onFirstPage=lambda c,d:_footer(c,s,d.page),onLaterPages=lambda c,d:_footer(c,s,d.page))
    return out.getvalue()


def brief_docx(s):
    from docx import Document
    from docx.shared import Inches, Pt, RGBColor
    doc=Document();sec=doc.sections[0];sec.top_margin=sec.bottom_margin=Inches(.6)
    doc.styles['Normal'].font.name='Calibri';doc.styles['Normal'].font.size=Pt(9)
    sec.footer.paragraphs[0].text=f'PID {s["property"]["pid"]} · {s["snapshot_id"]} · {s["generated_at"][:10]}'
    doc.add_heading('Property research brief',0);doc.add_heading(s['property']['address'],1);parts=brief_sections(s)
    for name,key,headers in [('Recorded subject','facts',['Field','Value']),('Needs verification','verification',['Observation','Research action']),('Sales and changes','history',['Date','Kind','Record','Status']),('Public records coverage','coverage',['Source','Result','Downloaded']),('Other constraints','constraints',['Source','Result']),('Source register','sources',['Publisher','Downloaded','Link'])]:
        doc.add_heading(name,1);table=doc.add_table(rows=1,cols=len(headers));table.style='Light Shading Accent 1'
        for i,v in enumerate(headers):table.rows[0].cells[i].text=v
        rows=[(r['title'],r['action']+' '+r['evidence']) for r in parts[key]] if key=='verification' else parts[key]
        for row in rows:
            cells=table.add_row().cells
            for i,v in enumerate(row):cells[i].text=text(v)
    if s.get('assignment'):
        doc.add_heading('Assignment notes and inputs',1)
        for label,value in assignment_lines(s['assignment']):doc.add_paragraph(label+': '+value)
    doc.add_paragraph(s['cap_note']);doc.add_paragraph('Current assessment facts do not establish the asset as sold. Nearby records are context; distances are straight-line. Full lineage is retained in snapshot JSON and the evidence appendix.')
    out=BytesIO();doc.save(out);return out.getvalue()


def comparable_packet(subject, comparables, notes, report_dir, company_name, prepared_by='', prepared_for='', accent_color=None, logo_data_url=None):
    """Keep one evidence narrative across preview and downloadable formats."""
    from .report_design import html_report, pdf_report, docx_report
    from .comparables import _safe_hex_color
    effective = subject.get('effective_date') or 'Not specified'
    def value(v): return 'Not recorded' if v is None or v == '' else str(v)
    def sale(r):
        price = r.get('latest_sale_price') if r.get('latest_sale_price') is not None else r.get('latestSalePrice')
        return money(price), value(r.get('latest_sale_date') or r.get('latestSaleDate'))
    facts = [('Subject',subject.get('address') or subject.get('location')),('PID',subject.get('pid')),('Property use',subject.get('property_type')),('Municipality',subject.get('municipality')),('Effective date',effective),('Recorded area (sq ft)',subject.get('space_sqft')),('Lot (acres)',subject.get('acres')),('Year built',subject.get('year_built')),('Recorded / proposed units',subject.get('proposed_units'))]
    facts.extend((label,subject.get(key)) for label,key in [('Bedrooms','bedrooms'),('Bathrooms','bathrooms'),('Construction grade','construction_grade'),('Style','style')])
    chapters = [dict(heading='Subject property',headers=['Characteristic','Recorded value'],rows=[(label,value(v)) for label,v in facts],body='Current characteristics describe the assessment record today. They do not establish the condition of the property at a historic sale.')]
    chapters.append(dict(heading='Comparison overview',body=f'{len(comparables)} comparable records selected by the report author. Sale prices are recorded evidence, not an opinion of market value.',headers=['Property / PID','Recorded sale','Sale date','Area / lot'],rows=[(value(r.get('address'))+' / '+value(r.get('pid')),sale(r)[0],sale(r)[1],value(r.get('space_sqft'))+' sq ft / '+value(r.get('acres'))+' ac') for r in comparables]))
    for i,r in enumerate(comparables,1):
        details=[('Recorded sale',sale(r)[0]+' / '+sale(r)[1]),('Evidence status',value(r.get('evidence_quality') or r.get('match_quality'))),('Source',value(r.get('source'))),('PID / assessment account',value(r.get('pid'))+' / '+value(r.get('id'))),('Submarket / distance',value(r.get('community') or r.get('municipality'))+' / '+value(r.get('distance_km'))+' km straight-line'),('Year / style / grade',value(r.get('year_built'))+' / '+value(r.get('style'))+' / '+value(r.get('construction_grade'))),('Beds / baths / units',value(r.get('bedrooms'))+' / '+value(r.get('bathrooms'))+' / '+value(r.get('units')))]
        for key,diff in (r.get('differences') or {}).items():
            if not isinstance(diff,dict): continue
            delta=diff.get('absolute');change=f'{delta:+g}' if isinstance(delta,(int,float)) else value(delta)
            if key=='year_built':change+=' years'
            elif isinstance(diff.get('percent'),(int,float)):change+=f' ({diff["percent"]:+g}%)'
            details.append((key.replace('_',' ').capitalize(),f'Subject {value(diff.get("subject"))}; candidate {value(diff.get("candidate"))}; difference {change}'))
        body='Relevance '+value(r.get('score'))+'/100 (search ranking only).\n'+('; '.join(r.get('adjustment_flags') or []) or 'No further rule-based qualifications supplied.')+'\nAppraiser note: '+value(r.get('appraiser_note'))
        if r.get('source')=='user_mls':body+='\nUser-supplied MLS comparables: imported by the report author under their own MLS access; not public open-data evidence.'
        chapters.append(dict(heading=f'Property evidence {i:02d} · '+value(r.get('address')),body=body,headers=['Evidence','Detail'],rows=details))
    inputs=assignment_lines(subject.get('assignment'))
    chapters.append(dict(heading='Analyst notes and decisions',body=notes or 'No report-level notes supplied.',headers=['Assignment input','Value'],rows=inputs))
    snapshot=subject.get('research_snapshot')
    verification=['Verify property identity, historic improvements, condition and transaction terms before accepting a comparable.','Province-wide time index is coarse context and requires appraiser acceptance; it is not applied in this packet.']
    if snapshot:
        verification.extend(issue['title']+': '+issue['action']+' '+issue['evidence'] for issue in snapshot.get('verification',[]))
    chapters.append(dict(heading='Verification and sources',body='\n'.join(verification)))
    if snapshot:
        chapters.append(dict(heading='Subject public-record coverage',body='Snapshot '+snapshot['snapshot_id'],headers=['Published dataset','Result','Downloaded'],rows=brief_sections(snapshot)['coverage']))
        chapters.append(dict(heading='Subject source register',body='\n'.join(value(r.get('label') or r.get('name'))+' · record '+value(r.get('record'))+' · downloaded '+value(r.get('as_of')) for r in snapshot.get('sources',[])),links=[(value(r.get('label') or r.get('name')),r['url']) for r in snapshot.get('sources',[]) if r.get('url')]))
    qualification='Research evidence supports professional analysis. No automatic market value, rent, expense or capitalization conclusion is supplied.'
    model=dict(title='Comparable review',company=company_name,subject=value(subject.get('address') or subject.get('location')),prepared_by=prepared_by or 'Not provided',prepared_for=prepared_for or 'Not provided',effective=effective,accent=accent_color or GREEN,logo=logo_data_url,chapters=chapters,qualification=qualification,metrics=[('Selected evidence',str(len(comparables))),('Property use',value(subject.get('property_type'))),('Report basis','Recorded facts')])
    html=html_report(model)
    report_id=uuid4().hex;root=Path(report_dir);root.mkdir(parents=True,exist_ok=True);stem='comparable-review-'+report_id
    (root/(stem+'.pdf')).write_bytes(pdf_report(model));(root/(stem+'.docx')).write_bytes(docx_report(model));(root/(stem+'.html')).write_text(html,encoding='utf-8')
    (root/(stem+'.json')).write_text(json.dumps(dict(subject=subject,comparables=comparables,notes=notes),default=str),encoding='utf-8')
    result=dict(report_id=report_id,title=company_name+' Comparable review',sections=[dict(heading=c['heading'],body=c.get('body','')) for c in chapters],preview_text=notes or '',markdown=notes or '',html=html,filename=stem+'.pdf',download_url='/api/reports/download/'+stem+'.pdf',generator='editorial research packet',accent_color='#'+_safe_hex_color(accent_color or GREEN))
    for format in ('pdf','docx','html'):
        result[format+'_filename']=stem+'.'+format;result[format+'_download_url']='/api/reports/download/'+stem+'.'+format
    return result
