"""Persistent owner feedback inbox with inert, re-encoded image attachments."""
from __future__ import annotations

import base64
import io
import json
import os
import warnings
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from PIL import Image
from . import owner_admin

STATUSES = {'new','in_progress','resolved','dismissed'}


def decode_screenshot(value):
    if not value:
        return None, None
    try:
        prefix, encoded = value.split(',', 1)
        if prefix not in {'data:image/png;base64','data:image/jpeg;base64','data:image/webp;base64'} or len(encoded)>3_000_000:
            raise ValueError()
        raw = base64.b64decode(encoded, validate=True)
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as source:
                if source.format not in {'PNG','JPEG','WEBP'} or source.width*source.height>16_000_000:
                    raise ValueError()
                source.thumbnail((2560,2560))
                out = io.BytesIO()
                source.convert('RGB').save(out, 'PNG')
                if out.tell()>6_000_000:
                    raise ValueError()
                return out.getvalue(), 'image/png'
    except Exception as exc:
        raise ValueError('Attach a valid PNG, JPEG or WebP screenshot under 2 MB.') from exc


def submit(report):
    image, mime = decode_screenshot(report.get('screenshot'))
    session = json.dumps(report.get('session_data') or {}, default=str)
    if len(session)>8000:
        session = json.dumps({'note':'Session context exceeded size limit'})
    identifier = str(uuid4())
    with owner_admin.connection() as con:
        con.execute('''INSERT INTO admin_reports(id,category,details,email,session_json,screenshot,screenshot_mime)
          VALUES (%s,%s,%s,%s,%s,%s,%s)''', (identifier,report['category'],report['details'],report.get('email'),session,image,mime))
    return {'status':'received','id':identifier}


def import_legacy(path=None):
    path = path or Path(os.environ.get('PARCELSIGNAL_FEEDBACK_HISTORY','feedback/reports.jsonl'))
    if not path.exists():
        return
    with owner_admin.connection() as con, con.transaction():
        con.execute('SELECT pg_advisory_xact_lock(76329303)')
        if con.execute('SELECT name FROM admin_imports WHERE name=%s', (str(path),)).fetchone():
            return
        skipped = 0
        with path.open(encoding='utf-8', errors='replace') as history:
            for line in history:
                try:
                    record = json.loads(line)
                    if not isinstance(record,dict) or not isinstance(record.get('timestamp'),str):
                        raise ValueError('Invalid historical record')
                    created = datetime.fromisoformat(record['timestamp'].replace('Z','+00:00'))
                    clean = lambda value, limit: str(value).replace('\x00','')[:limit]
                    identifier = clean(record['id'],100)
                    screenshot_size = int(record.get('screenshot_size') or 0)
                    if not identifier or not 0 <= screenshot_size <= 3_000_000:
                        raise ValueError('Invalid historical record')
                    session = json.dumps(record.get('session_data') or {},default=str)
                    if len(session)>8000:
                        session=json.dumps({'note':'Historical context exceeded size limit'})
                    values = (identifier, created, clean(record.get('category','other'),80),clean(record.get('details',''),8000),
                              clean(record['email'],254) if record.get('email') else None,session,screenshot_size)
                except (ValueError,KeyError,TypeError):
                    skipped += 1
                    continue
                con.execute('''INSERT INTO admin_reports(id,created_at,category,details,email,session_json,legacy_screenshot_size)
                  VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING''',
                  values)
        con.execute('INSERT INTO admin_imports(name) VALUES (%s) ON CONFLICT DO NOTHING', (str(path),))
        if skipped:
            print(f'[FEEDBACK] Skipped {skipped} malformed historical records.',flush=True)


def list_reports(q='', status='all', category='all', page=1, page_size=25, email=''):
    import_legacy()
    if status != 'all' and status not in STATUSES:
        raise ValueError('Unknown report status.')
    conditions, params = ['TRUE'], []
    if q:
        conditions.append('(details ILIKE %s OR email ILIKE %s)')
        term = '%'+q.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        params.extend([term,term])
    for column,value in [('status',status),('category',category),('email',email)]:
        if value and value!='all':
            conditions.append(f'{column}=%s')
            params.append(value)
    where = ' WHERE '+' AND '.join(conditions)
    with owner_admin.connection() as con:
        total = con.execute('SELECT count(*) FROM admin_reports'+where, params).fetchone()[0]
        rows = con.execute('''SELECT id,created_at,category,details,email,status,(screenshot IS NOT NULL) AS has_screenshot,
           legacy_screenshot_size FROM admin_reports'''+where+' ORDER BY created_at DESC,id LIMIT %s OFFSET %s', [*params,page_size,(page-1)*page_size]).fetchall()
    return {'items':[owner_admin.serialize(r) for r in rows], 'total':total}


def get_report(identifier):
    with owner_admin.connection() as con:
        row = con.execute('''SELECT id,created_at,category,details,email,status,session_json,legacy_screenshot_size,
           (screenshot IS NOT NULL) AS has_screenshot FROM admin_reports WHERE id=%s''', (identifier,)).fetchone()
        if not row:
            raise ValueError('Report not found.')
        notes = con.execute('SELECT body,actor,created_at FROM admin_report_notes WHERE report_id=%s ORDER BY created_at,id', (identifier,)).fetchall()
    result = owner_admin.serialize(row)
    try:
        result['session_data'] = json.loads(result.pop('session_json'))
    except ValueError:
        result['session_data'] = {'note':'Historical context unavailable'}
    return {**result, 'notes':[owner_admin.serialize(n) for n in notes]}


def attachment(identifier):
    with owner_admin.connection() as con:
        row = con.execute('SELECT screenshot,screenshot_mime FROM admin_reports WHERE id=%s', (identifier,)).fetchone()
        if not row or not row['screenshot']:
            raise ValueError('Screenshot not found.')
        return bytes(row['screenshot']), row['screenshot_mime']


def update_report(identifier, actor, status, note=''):
    if status not in STATUSES:
        raise ValueError('Unknown report status.')
    with owner_admin.connection() as con, con.transaction():
        if not con.execute('UPDATE admin_reports SET status=%s WHERE id=%s RETURNING id', (status, identifier)).fetchone():
            raise ValueError('Report not found.')
        if note.strip():
            con.execute('INSERT INTO admin_report_notes(id,report_id,body,actor) VALUES (%s,%s,%s,%s)', (str(uuid4()),identifier,note.strip()[:4000],actor))
        owner_admin.audit(con, actor, 'report.update', identifier)
    return get_report(identifier)
