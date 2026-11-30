"""One-use account links and a durable Cloudflare transactional email outbox."""
from __future__ import annotations

import hashlib
import html
import os
import re
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from uuid import uuid4

from . import accounts, project_delivery


def enqueue(conn, email, subject, text, *, expires_at=None):
    id = 'account_' + uuid4().hex
    markup = re.sub(r'https://[^\s]+', lambda match: '<a href="'+match.group(0)+'">'+match.group(0)+'</a>', html.escape(text))
    conn.execute('''INSERT INTO account_emails(id,email,subject,text_body,html_body,expires_at)
        VALUES (%s,%s,%s,%s,%s,%s)''', (id,email,subject,text,'<p>'+markup.replace('\n','<br>')+'</p>',
        expires_at or datetime.now(UTC)+timedelta(hours=24)))
    return id


def request_token(email, purpose):
    email = accounts.normalize_email(email)
    if purpose not in ('reset', 'verify'): raise ValueError('Invalid token purpose')
    with accounts._users_db() as conn:
        with conn.transaction():
            user = conn.execute('SELECT * FROM users WHERE email=%s FOR UPDATE', (email,)).fetchone()
            if not user or (purpose=='verify' and user['email_verified_at']): return
            # Serialize per account and cap email requests to one per minute / five per hour.
            count = conn.execute('''SELECT count(*), max(created_at) FROM account_tokens
                WHERE email=%s AND purpose=%s AND created_at>now()-interval '1 hour' ''',(email,purpose)).fetchone()
            now = datetime.now(UTC)
            if count[0]>=5 or (count[1] and count[1]>now-timedelta(minutes=1)): return
            token = secrets.token_urlsafe(32)
            expires = now + (timedelta(minutes=30) if purpose=='reset' else timedelta(hours=24))
            conn.execute('UPDATE account_tokens SET used_at=%s WHERE email=%s AND purpose=%s AND used_at IS NULL', (now,email,purpose))
            subject = 'Reset your ParcelSignal password' if purpose=='reset' else 'Welcome to ParcelSignal — verify your email'
            conn.execute("UPDATE account_emails SET status='cancelled',text_body='',html_body='' WHERE email=%s AND subject=%s AND status IN ('pending','failed')",(email,subject))
            conn.execute('INSERT INTO account_tokens(token_hash,email,purpose,expires_at) VALUES (%s,%s,%s,%s)',
                (hashlib.sha256(token.encode()).hexdigest(),email,purpose,expires))
            base = os.environ.get('APP_BASE_URL','http://127.0.0.1:5173').rstrip('/')
            # Fragments keep secrets out of HTTP access logs and referrer headers.
            path = 'reset-password' if purpose=='reset' else 'verify-email'
            link = f'{base}/{path}#'+urlencode({'token':token})
            subject = 'Reset your ParcelSignal password' if purpose=='reset' else 'Welcome to ParcelSignal — verify your email'
            text = (f'Reset your password using this link (expires in 30 minutes):\n{link}\n\nIf you did not request this, ignore this email.'
                if purpose=='reset' else f'Welcome to ParcelSignal! Verify your email using this link (expires in 24 hours):\n{link}\n\nManage your profile, membership and password: {base}/account\nManage or pause permit alerts: {base}/saved')
            return enqueue(conn,email,subject,text,expires_at=expires)


def consume_token(token, purpose, password=None):
    if not token or len(token)>200: raise accounts.AccountValidationError('This link is invalid or expired. Request a new one.')
    hashed = hashlib.sha256(token.encode()).hexdigest()
    with accounts._users_db() as conn:
        with conn.transaction():
            # Match the request lock order to avoid reset/resend deadlocks.
            entry = conn.execute('SELECT email FROM account_tokens WHERE token_hash=%s AND purpose=%s',(hashed,purpose)).fetchone()
            if not entry: raise accounts.AccountValidationError('This link is invalid or expired. Request a new one.')
            conn.execute('SELECT email FROM users WHERE email=%s FOR UPDATE',(entry['email'],))
            row = conn.execute('''UPDATE account_tokens SET used_at=now() WHERE token_hash=%s AND purpose=%s
                AND used_at IS NULL AND expires_at>now() RETURNING email''',(hashed,purpose)).fetchone()
            if not row: raise accounts.AccountValidationError('This link is invalid or expired. Request a new one.')
            email = row['email']
            if purpose=='reset':
                accounts.validate_signup(email,password or '')
                conn.execute('UPDATE users SET password_hash=%s,session_version=session_version+1,updated_at=%s WHERE email=%s',
                    (accounts.hash_password(password),accounts._now_iso(),email))
                conn.execute("UPDATE account_tokens SET used_at=now() WHERE email=%s AND purpose='reset' AND used_at IS NULL",(email,))
                enqueue(conn,email,'Your ParcelSignal password changed','Your password was changed and existing sessions were signed out. If this was not you, reset your password immediately: ' + os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5173').rstrip('/') + '/forgot-password')
            else:
                conn.execute('UPDATE users SET email_verified_at=%s,updated_at=%s WHERE email=%s',(accounts._now_iso(),accounts._now_iso(),email))
            return email


def change_password(email, current, password):
    accounts.validate_signup(email,password)
    with accounts._users_db() as conn:
        with conn.transaction():
            user = conn.execute('SELECT * FROM users WHERE email=%s FOR UPDATE',(email,)).fetchone()
            if not user or not accounts.verify_password(current,user['password_hash']):
                raise accounts.AccountValidationError('Current password is incorrect.')
            conn.execute('UPDATE users SET password_hash=%s,session_version=session_version+1,updated_at=%s WHERE email=%s',
                (accounts.hash_password(password),accounts._now_iso(),email))
            conn.execute("UPDATE account_tokens SET used_at=now() WHERE email=%s AND purpose='reset' AND used_at IS NULL",(email,))
            enqueue(conn,email,'Your ParcelSignal password changed','Your password was changed. Other sessions were signed out. If this was not you, reset your password: ' + os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5173').rstrip('/') + '/forgot-password')


def initialize(conn):
    if not conn.execute("SELECT to_regclass(format('%I.account_emails', current_schema()))").fetchone()[0]:
        from pathlib import Path
        conn.execute((Path(__file__).parent/'migrations/005_account_email.sql').read_text())


def dispatch_pending(conn):
    initialize(conn)
    if not project_delivery.email_configured() or os.environ.get('PARCELSIGNAL_EMAIL_PROVIDER')!='cloudflare': return []
    conn.execute("UPDATE account_emails SET status='expired' WHERE expires_at<=now() AND status IN ('pending','failed')")
    conn.execute("UPDATE account_emails SET text_body='',html_body='' WHERE expires_at<=now() AND text_body<>''")
    rows = conn.execute("""SELECT id FROM account_emails WHERE status IN ('pending','failed') AND attempts<5
        AND (attempted_at IS NULL OR attempted_at<now()-interval '5 minutes') ORDER BY created_at LIMIT 50""").fetchall()
    statuses=[]
    for row in rows:
        id=row['id']
        if not conn.execute('SELECT pg_try_advisory_lock(hashtextextended(current_schema() || %s,0))',(id,)).fetchone()[0]: continue
        try:
            # Commit uncertain before the network call: a crash must never resend a reset email.
            message=conn.execute("""UPDATE account_emails SET status='uncertain',attempts=attempts+1,attempted_at=now()
                WHERE id=%s AND status IN ('pending','failed') AND expires_at>now() RETURNING *""",(id,)).fetchone()
            conn.commit()
            if not message: continue
            try:
                provider_id=project_delivery.send_cloudflare_message(dict(id=id,to=message['email'],subject=message['subject'],text=message['text_body'],html=message['html_body']))
                status,error='accepted',None
            except Exception as exc:
                provider_id=None
                status='failed' if isinstance(exc,project_delivery.RetryableDeliveryError) else 'rejected' if isinstance(exc,project_delivery.PermanentDeliveryError) else 'uncertain'
                error=type(exc).__name__
            conn.execute('''UPDATE account_emails SET status=%s,provider_id=%s,last_error=%s,
                text_body=CASE WHEN %s='accepted' THEN '' ELSE text_body END,
                html_body=CASE WHEN %s='accepted' THEN '' ELSE html_body END WHERE id=%s''',(status,provider_id,error,status,status,id))
            conn.commit()
            statuses.append(status)
        finally:
            conn.execute('SELECT pg_advisory_unlock(hashtextextended(current_schema() || %s,0))',(id,))
    return statuses


def dispatch():
    with accounts._users_db() as conn: return dispatch_pending(conn)
