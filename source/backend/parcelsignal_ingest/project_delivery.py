"""Scheduled subscriber digests with a persistent outbox and bounded safe retries."""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import html
import io
import json
import os
from datetime import UTC,datetime,timedelta,time
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import requests
from psycopg.types.json import Jsonb

from . import accounts,db
from .project_search import ProjectFilters,where,ready
from .projects import ALERT_METADATA_FIELDS


class RetryableDeliveryError(RuntimeError):
    """Provider explicitly rejected the attempt before sending; safe to retry."""


class PermanentDeliveryError(RuntimeError):
    """Invalid payload or suppressed recipient; operator action is required."""


class AmbiguousDeliveryError(RuntimeError):
    """Acceptance is unknown; never resend without reconciliation."""


def email_configured():
    if os.environ.get('PARCELSIGNAL_DELIVERY_ENABLED','0') != '1' or not os.environ.get('PARCELSIGNAL_EMAIL_FROM'):
        return False
    provider=os.environ.get('PARCELSIGNAL_EMAIL_PROVIDER','brevo')
    if provider=='brevo': return bool(os.environ.get('PARCELSIGNAL_BREVO_API_KEY'))
    if provider=='cloudflare':
        return bool(os.environ.get('PARCELSIGNAL_CLOUDFLARE_EMAIL_URL') and os.environ.get('PARCELSIGNAL_CLOUDFLARE_EMAIL_TOKEN'))
    return False


def initialize(conn):
    conn.execute((Path(__file__).parent/'migrations/002_project_delivery.sql').read_text())


def next_run(frequency,local_time='09:00',weekday=4, *, now=None):
    now=now or datetime.now(UTC)
    if frequency=='manual': return None
    local=now.astimezone(ZoneInfo('America/Halifax'))
    hour,minute=map(int,str(local_time)[:5].split(':'))
    candidate=datetime.combine(local.date(),time(hour,minute),local.tzinfo)
    for _ in range(40):
        matches=frequency=='daily' or (frequency=='weekly' and candidate.weekday()==weekday) or (frequency=='monthly' and candidate.day==1)
        if matches and candidate>local:
            return candidate.astimezone(UTC)
        candidate+=timedelta(days=1)
    raise ValueError('Unsupported schedule')


def baseline(conn,request, *, now=None):
    """Called inside the saved-search transaction, under the collector publication lock."""
    conn.execute('SELECT pg_advisory_xact_lock(781943061)')
    last=conn.execute('SELECT COALESCE(max(event_id),0) FROM project_events').fetchone()[0] if ready(conn) else 0
    return last,next_run(request.frequency,request.delivery_time,request.delivery_weekday,now=now)


def subscriber(conn,email):
    row=conn.execute('SELECT subscription_status FROM users WHERE lower(email)=lower(%s)',(email,)).fetchone()
    return bool(row and row[0] in accounts.ACTIVE_SUBSCRIPTION_STATUSES)


def prepare(conn,search_id, *, now=None):
    now=now or datetime.now(UTC)
    with conn.transaction():
        conn.execute('SELECT pg_advisory_xact_lock(781943061)')
        saved=conn.execute('SELECT * FROM saved_searches WHERE saved_search_id=%s FOR UPDATE',(search_id,)).fetchone()
        if not saved or saved['paused'] or saved['search_type']=='property' or saved['frequency']=='manual' or not subscriber(conn,saved['account_email']):
            return None
        if saved['next_run_at'] and saved['next_run_at']>now:
            return None
        pending=conn.execute("SELECT delivery_id FROM project_deliveries WHERE saved_search_id=%s AND generation=%s AND status IN ('pending','failed','uncertain') LIMIT 1",(search_id,saved['generation'])).fetchone()
        if pending: return pending[0]
        filters=ProjectFilters.model_validate(dict(json.loads(saved['filters_json']),kind='planning' if saved['search_type']=='planning' else 'permit'))
        # Bound each event window, never truncate then advance past undispatched events.
        window=conn.execute('SELECT event_id FROM project_events WHERE event_id>%s ORDER BY event_id LIMIT 2000',(saved['last_event_id'],)).fetchall()
        upper=window[-1][0] if window else saved['last_event_id']
        after,after_params=where(filters,'e',data_column='after_data',fulltext=False)
        before,before_params=where(filters,'e',data_column='before_data',fulltext=False)
        clause=f'({after} OR ({before}))'
        kinds=['new'] if saved['changes']=='new_only' else ['changed'] if saved['changes']=='changed_only' else ['new','changed']
        events=conn.execute(f'''SELECT e.*,o.source_url,o.raw_attributes FROM project_events e JOIN project_observations o USING(observation_id)
            WHERE event_id>%s AND event_id<=%s AND e.kind=ANY(%s)
              AND NOT (e.kind='changed' AND e.changed_fields <@ %s::text[])
              AND {clause} ORDER BY event_id''',
            [saved['last_event_id'],upper,kinds,ALERT_METADATA_FIELDS,*after_params,*before_params]).fetchall()
        following=now if len(window)==2000 else next_run(saved['frequency'],saved['delivery_time'],saved['delivery_weekday'],now=now)
        if not events:
            conn.execute('UPDATE saved_searches SET last_event_id=%s,next_run_at=%s,last_run_at=%s,last_count=0 WHERE saved_search_id=%s',(upper,following,now.isoformat(),search_id))
            return None
        from .project_provenance import record_source_url
        items=[dict(e['after_data'],project_id=e['project_id'],event_id=e['event_id'],change=e['kind'],changed_fields=e['changed_fields'],source_url=record_source_url(e['source_url'],e['raw_attributes']),observed_at=e['occurred_at'].isoformat()) for e in events]
        digest=dict(name=saved['name'],recipient=saved['account_email'],items=items,next_run_at=following.isoformat(),channel=saved['alert'])
        id='digest_'+hashlib.sha256(f'{search_id}:{saved["generation"]}:{saved["last_event_id"]}:{upper}'.encode()).hexdigest()[:32]
        conn.execute('''INSERT INTO project_deliveries(delivery_id,saved_search_id,generation,account_email,start_event_id,end_event_id,status,payload,created_at)
            VALUES (%s,%s,%s,%s,%s,%s,'pending',%s,%s) ON CONFLICT DO NOTHING''',
            (id,search_id,saved['generation'],saved['account_email'],saved['last_event_id'],upper,Jsonb(digest),now))
        return id


def csv_bytes(items):
    out=io.StringIO()
    fields=['publisher_id','address','community','status','submitted_date','issued_date','estimated_project_value','net_new_units','total_end_units','description','change','changed_fields','source_url','observed_at']
    writer=csv.DictWriter(out,fieldnames=fields,extrasaction='ignore'); writer.writeheader()
    for item in items:
        values={k:(', '.join(v) if isinstance(v,list) else v) for k,v in item.items()}
        # Spreadsheet clients interpret attacker-controlled descriptions as formulas.
        values={k:("'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v) for k,v in values.items()}
        writer.writerow(values)
    return out.getvalue().encode('utf-8-sig')


def email_payload(payload):
    sender=os.environ.get('PARCELSIGNAL_EMAIL_FROM')
    if not sender: raise RuntimeError('PARCELSIGNAL_EMAIL_FROM is not configured')
    subject=f'ParcelSignal: {payload["name"]} — {len(payload["items"])} updates'
    subject=subject.replace('\r',' ').replace('\n',' ')[:998]
    lines=[subject,'']
    for item in payload['items'][:50]:
        lines.extend([f'{item["change"]}: {item["publisher_id"] or "Application"} · {item["address"]}',
                      f'{item["status"]} · changed: {", ".join(item["changed_fields"])}',item.get('source_url') or 'Source link unavailable',''])
    if len(payload['items'])>50: lines.append('Showing the first 50 updates. The attached CSV contains every update in this digest.\n')
    lines.append('Manage or pause alerts: ' + os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5173').rstrip('/') + '/saved\nVerify project details with the municipal source.')
    text='\n'.join(lines)
    return dict(from_=sender,to=[payload['recipient']],subject=subject,text=text,
                html='<pre>'+html.escape(text)+'</pre>',attachments=[dict(filename='parcelsignal-updates.csv',content=base64.b64encode(csv_bytes(payload['items'])).decode())])


def send_brevo(id,payload):
    key=os.environ.get('PARCELSIGNAL_BREVO_API_KEY')
    if not key: raise RuntimeError('PARCELSIGNAL_BREVO_API_KEY is not configured')
    from email.utils import parseaddr
    import uuid
    email=email_payload(payload)
    name,address=parseaddr(email['from_'])
    body=dict(sender={'email':address,'name':name or 'ParcelSignal'},to=[{'email':r} for r in email['to']],
        subject=email['subject'],textContent=email['text'],htmlContent=email['html'],
        attachment=[{'name':a['filename'],'content':a['content']} for a in email['attachments']],
        headers={'idempotencyKey':str(uuid.uuid5(uuid.NAMESPACE_URL,id))})
    response=requests.post('https://api.brevo.com/v3/smtp/email',json=body,
        headers={'api-key':key,'Accept':'application/json'},timeout=(10,30))
    result=response.json()
    if result.get('code')=='duplicate_parameter':
        # The same digest key was already processed inside Brevo's dedupe window.
        return 'brevo-idempotent:'+body['headers']['idempotencyKey']
    response.raise_for_status()
    if not result.get('messageId'): raise RuntimeError('Provider acknowledgement is missing')
    return result['messageId']


def send_cloudflare(id,payload):
    email=email_payload(payload)
    body=dict(id=id,to=payload['recipient'],subject=email['subject'],text=email['text'],html=email['html'],csv=email['attachments'][0]['content'])
    return send_cloudflare_message(body)


def send_cloudflare_message(body):
    url=os.environ.get('PARCELSIGNAL_CLOUDFLARE_EMAIL_URL','')
    token=os.environ.get('PARCELSIGNAL_CLOUDFLARE_EMAIL_TOKEN','')
    parsed=urlsplit(url)
    if parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment or len(token)<32:
        raise RetryableDeliveryError('Cloudflare gateway is not configured')
    if not os.environ.get('PARCELSIGNAL_EMAIL_FROM'): raise RetryableDeliveryError('Sender is not configured')
    if len(json.dumps(body).encode())>4*1024*1024: raise PermanentDeliveryError('Digest exceeds gateway size limit')
    response=requests.post(url,json=body,headers={'Authorization':'Bearer '+token,'Accept':'application/json'},timeout=(10,45),allow_redirects=False)
    try: result=response.json()
    except ValueError: raise AmbiguousDeliveryError('Gateway acknowledgement is unreadable') from None
    if not isinstance(result,dict): raise AmbiguousDeliveryError('Gateway acknowledgement is invalid')
    if response.status_code==200 and result.get('status')=='accepted' and isinstance(result.get('provider_id'),str) and result['provider_id']:
        return result['provider_id']
    # Only our authenticated gateway's explicit pre-send failures are retryable.
    if result.get('status')=='failed' and response.status_code in (401,404,503):
        raise RetryableDeliveryError(str(result.get('code','GatewayRejected')))
    if result.get('status')=='rejected' and response.status_code in (400,413,415,422):
        raise PermanentDeliveryError(str(result.get('code','InvalidPayload')))
    raise AmbiguousDeliveryError('Gateway outcome requires reconciliation')


def deliver(conn,id, *, sender=None,now=None):
    now=now or datetime.now(UTC)
    # Session lock survives transaction commits while the provider call is in flight.
    locked=conn.execute('SELECT pg_try_advisory_lock(hashtextextended(current_schema() || %s,0))',(id,)).fetchone()[0]
    if not locked: return 'busy'
    try:
        row=conn.execute('SELECT * FROM project_deliveries WHERE delivery_id=%s',(id,)).fetchone()
        if not row or row['status'] in ['accepted','workspace','cancelled','uncertain']: return row['status'] if row else 'missing'
        conn.execute('SELECT pg_advisory_lock(hashtextextended(current_schema() || %s,0))',(row['saved_search_id'],))
        saved=conn.execute('SELECT * FROM saved_searches WHERE saved_search_id=%s',(row['saved_search_id'],)).fetchone()
        if not saved or saved['paused'] or saved['generation']!=row['generation'] or not subscriber(conn,row['account_email']):
            conn.execute("UPDATE project_deliveries SET status='cancelled' WHERE delivery_id=%s",(id,)); return 'cancelled'
        email=row['payload']['channel']=='email'
        provider=row['delivery_provider'] or os.environ.get('PARCELSIGNAL_EMAIL_PROVIDER','brevo')
        if email and row['last_error']=='PermanentDeliveryError': return 'failed'
        if email and provider not in ('brevo','cloudflare'): return 'failed'
        # Brevo deduplicates within its 15-minute window; Cloudflare has no such guarantee.
        if email and provider=='brevo' and row['first_attempt_at'] and now-row['first_attempt_at']>=timedelta(minutes=14):
            conn.execute("UPDATE project_deliveries SET status='uncertain',last_error='Retry window expired; reconcile with provider before retrying' WHERE delivery_id=%s",(id,)); return 'uncertain'
        if row['last_attempt_at'] and now-row['last_attempt_at']<timedelta(seconds=min(3600,60*2**min(row['attempts'],6))): return 'backoff'
        # Commit an uncertain state BEFORE Cloudflare I/O. A crash after provider acceptance
        # must not make the next timer resend an already accepted message.
        conn.execute('''UPDATE project_deliveries SET attempts=attempts+1,first_attempt_at=COALESCE(first_attempt_at,%s),last_attempt_at=%s,
            delivery_provider=COALESCE(delivery_provider,%s),status=%s,last_error=%s WHERE delivery_id=%s''',
            (now,now,provider if email else 'workspace','uncertain' if email and provider=='cloudflare' else row['status'],
             'CloudflareSendInFlight' if email and provider=='cloudflare' else row['last_error'],id))
        try:
            send=sender or (send_cloudflare if provider=='cloudflare' else send_brevo)
            provider_id=send(id,row['payload']) if email else None
        except Exception as exc:
            status='uncertain' if email and provider=='cloudflare' and not isinstance(exc,(RetryableDeliveryError,PermanentDeliveryError)) else 'failed'
            conn.execute('UPDATE project_deliveries SET status=%s,last_error=%s WHERE delivery_id=%s',(status,type(exc).__name__,id))
            return status
        with conn.transaction():
            conn.execute("UPDATE project_deliveries SET status=%s,provider_id=%s,last_error=NULL WHERE delivery_id=%s",('accepted' if provider_id else 'workspace',provider_id,id))
            conn.execute('''UPDATE saved_searches SET last_event_id=%s,next_run_at=%s,last_run_at=%s,last_count=%s
                WHERE saved_search_id=%s AND generation=%s''',(row['end_event_id'],row['payload']['next_run_at'],now.isoformat(),len(row['payload']['items']),row['saved_search_id'],row['generation']))
        return 'accepted' if provider_id else 'workspace'
    finally:
        if 'row' in locals() and row:
            conn.execute('SELECT pg_advisory_unlock(hashtextextended(current_schema() || %s,0))',(row['saved_search_id'],))
        conn.execute('SELECT pg_advisory_unlock(hashtextextended(current_schema() || %s,0))',(id,))


def run(conn, *, dispatch=False):
    initialize(conn)
    from . import account_email
    account_email.initialize(conn)
    account_statuses = account_email.dispatch_pending(conn) if dispatch else []
    account_attention=conn.execute("SELECT count(*) FROM account_emails WHERE status IN ('uncertain','rejected') OR (status='failed' AND attempts>=5)").fetchone()[0]
    if not ready(conn): return dict(prepared=0,dispatched=0,account_email_statuses=account_statuses,needs_attention=account_attention)
    ids=conn.execute("SELECT saved_search_id FROM saved_searches WHERE paused=0 AND search_type<>'property'").fetchall()
    prepared=[id for row in ids if (id:=prepare(conn,row[0]))]
    statuses=[]
    pending=conn.execute("SELECT delivery_id,payload FROM project_deliveries WHERE status IN ('pending','failed') AND last_error IS DISTINCT FROM 'PermanentDeliveryError' ORDER BY created_at LIMIT 100").fetchall()
    statuses=[deliver(conn,row[0]) for row in pending if dispatch or row['payload']['channel']=='workspace only']
    attention=conn.execute("SELECT count(*) FROM project_deliveries WHERE status='uncertain' OR (status='failed' AND last_error='PermanentDeliveryError')").fetchone()[0]
    return dict(prepared=len(prepared),delivery_statuses=statuses,needs_attention=attention+account_attention,account_email_statuses=account_statuses)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dispatch',action='store_true',help='Deliver to configured provider; default only prepares the outbox')
    args=parser.parse_args()
    with db.connection() as conn: result=run(conn,dispatch=args.dispatch)
    print(json.dumps(result))
    raise SystemExit(1 if result.get('needs_attention') or any(s in ('failed','uncertain','rejected') for s in result.get('delivery_statuses',[])+result.get('account_email_statuses',[])) else 0)


if __name__=='__main__': main()
