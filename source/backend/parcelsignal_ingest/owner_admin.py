"""Owner reporting, invitations and independent free beta entitlements."""
from __future__ import annotations

import hashlib
import secrets
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from . import accounts, db


def initialize(con):
    if not con.execute("SELECT to_regclass(format('%I.admin_invitations', current_schema()))").fetchone()[0]:
        with con.transaction():
            con.execute('SELECT pg_advisory_xact_lock(76329302)')
            con.execute((Path(__file__).parent / 'migrations/009_owner_admin.sql').read_text())


@contextmanager
def connection():
    with accounts._users_db() as con:
        initialize(con)
        yield con


def audit(con, actor, action, target):
    con.execute('INSERT INTO admin_audit(actor,action,target) VALUES (%s,%s,%s)', (actor, action, target))


def stamp(value):
    return value.isoformat() if isinstance(value, datetime) else value


def serialize(row):
    return {key: stamp(value) for key, value in dict(row).items()}


def access_for(user_id):
    with connection() as con:
        row = con.execute('SELECT expires_at FROM beta_grants WHERE user_id=%s AND revoked_at IS NULL AND expires_at>now()', (user_id,)).fetchone()
        return {'expires_at': stamp(row['expires_at'])} if row else None


def create_invitation(actor, *, label, email, max_users, duration_days, expires_at):
    email = accounts.normalize_email(email) if email else None
    if email and (not accounts.EMAIL_RE.match(email) or max_users != 1):
        raise ValueError('An email-bound invitation must have a valid email and one user.')
    if expires_at.tzinfo is None or expires_at <= datetime.now(UTC):
        raise ValueError('Choose a future link expiry with a timezone.')
    if not 1 <= max_users <= 10000 or not 1 <= duration_days <= 3650:
        raise ValueError('Choose a valid user limit and access duration.')
    token, identifier = secrets.token_urlsafe(32), str(uuid4())
    with connection() as con, con.transaction():
        row = con.execute('''INSERT INTO admin_invitations(id,token_hash,label,email,max_users,duration_days,expires_at,created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,label,email,max_users,duration_days,expires_at,created_at,revoked_at''',
            (identifier, hashlib.sha256(token.encode()).hexdigest(), label.strip()[:120], email, max_users, duration_days, expires_at, actor)).fetchone()
        audit(con, actor, 'invitation.create', identifier)
    return {**serialize(row), 'token': token, 'redeemed': 0}


def list_invitations(page=1, page_size=25):
    with connection() as con:
        total = con.execute('SELECT count(*) FROM admin_invitations').fetchone()[0]
        rows = con.execute('''SELECT i.id,i.label,i.email,i.max_users,i.duration_days,i.expires_at,i.created_at,i.revoked_at,
            (SELECT count(*) FROM admin_redemptions r WHERE r.invitation_id=i.id) AS redeemed
            FROM admin_invitations i ORDER BY created_at DESC,id LIMIT %s OFFSET %s''', (page_size, (page-1)*page_size)).fetchall()
        activity = _invitation_accounts(con, [r['id'] for r in rows])
    return {'items': [{**serialize(r), 'accounts': activity.get(r['id'], [])} for r in rows], 'total': total}


def _invitation_accounts(con, identifiers):
    """Current saved work, attributed through redemption rather than browser analytics.

    Tables absent in an older installation return unavailable counts, not zero.
    Counts include existing work when a member accepts another invitation.
    """
    if not identifiers:
        return {}
    metrics = []
    for table, column in (('appraisal_assignments', 'assignments'),
                          ('saved_searches', 'saved_searches'), ('export_jobs', 'exports')):
        present = con.execute("SELECT to_regclass(format('%%I.%%I',current_schema(),%s::text))", (table,)).fetchone()[0]
        # Table and column names above are a fixed allowlist, never request input.
        metrics.append(f'(SELECT count(*) FROM {table} w WHERE w.account_email=u.email) AS {column}'
                       if present else f'NULL::bigint AS {column}')
    records = con.execute('''SELECT r.invitation_id,u.user_id,u.email,u.name,
        r.redeemed_at,r.expires_at,''' + ','.join(metrics) + '''
        FROM admin_redemptions r JOIN users u ON u.user_id=r.user_id
        WHERE r.invitation_id=ANY(%s) ORDER BY r.redeemed_at,u.user_id''', (identifiers,)).fetchall()
    result = {}
    for record in records:
        item = serialize(record)
        identifier = item.pop('invitation_id')
        result.setdefault(identifier, []).append(item)
    return result


def revoke_invitation(identifier, actor):
    with connection() as con, con.transaction():
        if not con.execute('UPDATE admin_invitations SET revoked_at=coalesce(revoked_at,now()) WHERE id=%s RETURNING id', (identifier,)).fetchone():
            raise ValueError('Invitation not found.')
        audit(con, actor, 'invitation.revoke', identifier)


def invitation_info(token):
    with connection() as con:
        row = con.execute('SELECT label,email,duration_days,expires_at,revoked_at FROM admin_invitations WHERE token_hash=%s', (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        _validate_invitation(row)
        return {'label': row['label'], 'duration_days': row['duration_days'], 'expires_at': stamp(row['expires_at']), 'email_bound': bool(row['email'])}


def _validate_invitation(row):
    if not row:
        raise ValueError('Invitation not found. Ask the owner for a new link.')
    if row['revoked_at']:
        raise ValueError('This invitation has been revoked.')
    if row['expires_at'] <= datetime.now(UTC):
        raise ValueError('This invitation has expired.')


def accept_invitation(token, email):
    with connection() as con, con.transaction():
        row = con.execute('SELECT * FROM admin_invitations WHERE token_hash=%s FOR UPDATE', (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        _validate_invitation(row)
        if row['email'] and row['email'] != accounts.normalize_email(email):
            raise ValueError('Sign in with the email this invitation was created for.')
        user = con.execute('SELECT user_id FROM users WHERE email=%s', (accounts.normalize_email(email),)).fetchone()
        if not user:
            raise ValueError('Create an account before accepting this invitation.')
        previous = con.execute('SELECT expires_at FROM admin_redemptions WHERE invitation_id=%s AND user_id=%s', (row['id'], user['user_id'])).fetchone()
        if previous:
            return {'expires_at': stamp(previous['expires_at']), 'already_accepted': True}
        used = con.execute('SELECT count(*) FROM admin_redemptions WHERE invitation_id=%s', (row['id'],)).fetchone()[0]
        if used >= row['max_users']:
            raise ValueError('This invitation has reached its user limit.')
        expiry = datetime.now(UTC) + timedelta(days=row['duration_days'])
        con.execute('INSERT INTO admin_redemptions(invitation_id,user_id,expires_at) VALUES (%s,%s,%s)', (row['id'], user['user_id'], expiry))
        con.execute('''INSERT INTO beta_grants(user_id,expires_at,updated_by) VALUES (%s,%s,%s)
            ON CONFLICT(user_id) DO UPDATE SET expires_at=CASE WHEN beta_grants.revoked_at IS NULL
                THEN greatest(beta_grants.expires_at,excluded.expires_at) ELSE excluded.expires_at END,
            revoked_at=NULL,updated_at=now(),updated_by=excluded.updated_by''', (user['user_id'], expiry, email))
        audit(con, email, 'invitation.accept', row['id'])
        return {'expires_at': stamp(expiry), 'already_accepted': False}


def set_grant(user_id, actor, expires_at):
    if expires_at is not None and (expires_at.tzinfo is None or expires_at <= datetime.now(UTC)):
        raise ValueError('Choose a future access expiry with a timezone.')
    with connection() as con, con.transaction():
        if not con.execute('SELECT user_id FROM users WHERE user_id=%s', (user_id,)).fetchone():
            raise ValueError('Member not found.')
        if expires_at:
            con.execute('''INSERT INTO beta_grants(user_id,expires_at,updated_by) VALUES (%s,%s,%s)
                ON CONFLICT(user_id) DO UPDATE SET expires_at=excluded.expires_at,revoked_at=NULL,updated_at=now(),updated_by=excluded.updated_by''', (user_id, expires_at, actor))
        else:
            con.execute('UPDATE beta_grants SET revoked_at=now(),updated_at=now(),updated_by=%s WHERE user_id=%s', (actor, user_id))
        audit(con, actor, 'grant.set' if expires_at else 'grant.revoke', user_id)


_MEMBERS = '''SELECT u.user_id,u.email,u.name,u.organization,u.created_at,u.email_verified_at,
 u.stripe_customer_id,u.subscription_id,u.subscription_status,u.subscription_amount_cents,
 u.subscription_currency,u.subscription_current_period_end,u.subscription_cancel_at_period_end,
 g.expires_at AS beta_expires_at
 FROM users u LEFT JOIN beta_grants g ON g.user_id=u.user_id AND g.revoked_at IS NULL AND g.expires_at>now()'''
_PAYING = "u.subscription_status='active' AND u.subscription_id IS NOT NULL AND u.subscription_amount_cents>0"
_FILTERS = {
 'all':'TRUE', 'paying':_PAYING, 'free_beta':'g.user_id IS NOT NULL',
 'no_access':"u.subscription_status NOT IN ('active','trialing') AND g.user_id IS NULL",
 'canceling':'u.subscription_cancel_at_period_end=1 AND u.subscription_status IN (\'active\',\'trialing\')',
 'canceled':"u.subscription_status='canceled'", 'past_due':"u.subscription_status='past_due'",
}


def list_members(q='', status='all', page=1, page_size=25):
    if status not in _FILTERS:
        raise ValueError('Unknown member filter.')
    search = '%' + q.replace('\\','\\\\').replace('%','\\%').replace('_','\\_') + '%'
    where = f" WHERE ({_FILTERS[status]}) AND (u.email ILIKE %s OR u.name ILIKE %s OR u.organization ILIKE %s)"
    with connection() as con:
        total = con.execute('SELECT count(*) FROM ('+_MEMBERS+where+') m', (search,search,search)).fetchone()[0]
        rows = con.execute(_MEMBERS+where+' ORDER BY u.created_at DESC,u.user_id LIMIT %s OFFSET %s', (search,search,search,page_size,(page-1)*page_size)).fetchall()
    return {'items':[serialize(r) for r in rows], 'total': total}


def overview():
    with connection() as con:
        row = con.execute(f'''SELECT count(*) AS signups,
          count(*) FILTER(WHERE {_PAYING}) AS paying,
          count(*) FILTER(WHERE g.user_id IS NOT NULL) AS free_beta,
          count(*) FILTER(WHERE {_FILTERS['canceling']}) AS canceling,
          count(*) FILTER(WHERE {_FILTERS['canceled']}) AS canceled,
          count(*) FILTER(WHERE {_FILTERS['past_due']}) AS past_due
          FROM users u LEFT JOIN beta_grants g ON g.user_id=u.user_id AND g.revoked_at IS NULL AND g.expires_at>now()''').fetchone()
        mrr = con.execute(f'''SELECT coalesce(u.subscription_currency,'unknown') AS currency,
          sum(u.subscription_amount_cents) AS amount_cents,
          sum(CASE WHEN u.subscription_cancel_at_period_end=1 THEN u.subscription_amount_cents ELSE 0 END) AS at_risk_cents
          FROM users u WHERE {_PAYING} GROUP BY u.subscription_currency''').fetchall()
        reports = con.execute("SELECT count(*) FROM admin_reports WHERE status IN ('new','in_progress')").fetchone()[0]
    return {**dict(row), 'mrr':[dict(r) for r in mrr], 'open_reports':reports, 'as_of':datetime.now(UTC).isoformat()}
