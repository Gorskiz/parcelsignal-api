"""Versioned open-data API with revocable keys and account-wide atomic quotas."""
from __future__ import annotations

import hashlib
import secrets
from datetime import UTC,datetime,timedelta
from pathlib import Path
from typing import Annotated,Literal

from fastapi import APIRouter,Depends,Header,HTTPException,Query,Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel,Field

from . import db,accounts
from .project_search import ProjectFilters,search,ready

DAILY_LIMIT=1000
MINUTE_LIMIT=60


class PlanningFilters(ProjectFilters):
    kind: Literal['planning'] = 'planning'


def initialize(conn):
    conn.execute((Path(__file__).parent/'migrations/004_integration_api.sql').read_text())


def ensure(conn):
    if not conn.execute("SELECT 1 FROM information_schema.tables WHERE table_schema=current_schema() AND table_name='integration_keys'").fetchone():
        initialize(conn)


def issue(conn,email,name):
    ensure(conn)
    if conn.execute('SELECT count(*) FROM integration_keys WHERE account_email=%s AND revoked_at IS NULL AND expires_at>now()',(email,)).fetchone()[0]>=5:
        raise HTTPException(status_code=409,detail='Maximum of five active keys per account')
    token='ps_live_'+secrets.token_urlsafe(32)
    id='key_'+secrets.token_hex(12)
    now=datetime.now(UTC)
    conn.execute('''INSERT INTO integration_keys(key_id,account_email,name,token_hash,prefix,created_at,expires_at)
        VALUES (%s,%s,%s,%s,%s,%s,%s)''',(id,email,name,hashlib.sha256(token.encode()).hexdigest(),token[:16],now,now+timedelta(days=90)))
    return dict(key_id=id,key=token,expires_at=(now+timedelta(days=90)).isoformat(),note='Copy this key now. Only its hash is stored. Quotas are shared by all keys on your account.')


def authorize(x_api_key: Annotated[str | None,Header(alias='X-API-Key')]=None):
    if not x_api_key or len(x_api_key)>200:
        raise HTTPException(status_code=401,detail='A valid X-API-Key is required')
    now=datetime.now(UTC)
    with db.connection() as conn:
        ensure(conn)
        with conn.transaction():
            key=conn.execute('''SELECT k.*,u.subscription_status FROM integration_keys k JOIN users u ON u.email=k.account_email
                WHERE token_hash=%s AND revoked_at IS NULL AND expires_at>%s FOR UPDATE OF k''',
                (hashlib.sha256(x_api_key.encode()).hexdigest(),now)).fetchone()
            if not key or key['subscription_status'] not in accounts.ACTIVE_SUBSCRIPTION_STATUSES:
                raise HTTPException(status_code=401,detail='API key is invalid, expired, revoked, or membership is inactive')
            used={}
            for name,bucket,limit,retry in [('day',now.strftime('%Y-%m-%d'),DAILY_LIMIT,3600),('minute',now.strftime('%Y-%m-%dT%H:%M'),MINUTE_LIMIT,60)]:
                result=conn.execute('''INSERT INTO integration_usage(account_email,bucket,requests) VALUES (%s,%s,1)
                    ON CONFLICT(account_email,bucket) DO UPDATE SET requests=integration_usage.requests+1
                    WHERE integration_usage.requests<%s RETURNING requests''',(key['account_email'],bucket,limit)).fetchone()
                if not result:
                    raise HTTPException(status_code=429,detail=f'Account {name} API quota exceeded',headers={'Retry-After':str(retry)})
                used[name]=result[0]
            conn.execute('UPDATE integration_keys SET last_used_at=%s WHERE key_id=%s',(now,key['key_id']))
            conn.execute('DELETE FROM integration_usage WHERE account_email=%s AND bucket<%s',(key['account_email'],(now-timedelta(days=2)).strftime('%Y-%m-%d')))
    return dict(email=key['account_email'],used=used)


class KeyRequest(BaseModel):
    name: str=Field(min_length=1,max_length=80)


def router(subscriber,property_lookup):
    routes=APIRouter()

    @routes.post('/api/integration-keys')
    async def create_key(request:KeyRequest,account=Depends(subscriber)):
        def run():
            with db.connection() as conn:
                with conn.transaction():
                    conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || %s,0))',('keys:'+account['email'],))
                    return issue(conn,account['email'],request.name)
        return await run_in_threadpool(run)

    @routes.get('/api/integration-keys')
    async def list_keys(account=Depends(subscriber)):
        def run():
            with db.connection() as conn:
                ensure(conn)
                rows=conn.execute('SELECT key_id,name,prefix,created_at,expires_at,revoked_at,last_used_at FROM integration_keys WHERE account_email=%s ORDER BY created_at DESC',(account['email'],)).fetchall()
                return dict(results=[dict(r) for r in rows],limits=dict(per_day=DAILY_LIMIT,per_minute=MINUTE_LIMIT))
        return await run_in_threadpool(run)

    @routes.delete('/api/integration-keys/{key_id}')
    async def revoke_key(key_id:str,account=Depends(subscriber)):
        def run():
            with db.connection() as conn:
                ensure(conn)
                found=conn.execute('UPDATE integration_keys SET revoked_at=now() WHERE key_id=%s AND account_email=%s RETURNING key_id',(key_id,account['email'])).fetchone()
                if not found: raise HTTPException(status_code=404,detail='API key not found')
                return dict(revoked=True)
        return await run_in_threadpool(run)

    @routes.get('/v1/permits/search')
    async def permits(filters:Annotated[ProjectFilters,Query()],response:Response,access=Depends(authorize)):
        response.headers['X-RateLimit-Remaining-Day']=str(DAILY_LIMIT-access['used']['day'])
        response.headers['X-RateLimit-Remaining-Minute']=str(MINUTE_LIMIT-access['used']['minute'])
        def run():
            with db.connection() as conn:
                if not ready(conn): raise HTTPException(status_code=503,detail='Project baseline is not available')
                if filters.kind!='permit': raise HTTPException(status_code=422,detail='This endpoint searches permits; use /v1/planning/search for planning')
                return search(filters,conn)
        return await run_in_threadpool(run)

    @routes.get('/v1/planning/search')
    async def planning(filters:Annotated[PlanningFilters,Query()],access=Depends(authorize)):
        def run():
            with db.connection() as conn:
                if not ready(conn): raise HTTPException(status_code=503,detail='Project baseline is not available')
                return search(filters,conn)
        return await run_in_threadpool(run)

    @routes.get('/v1/properties/{pid}')
    async def property(pid:Annotated[str,PathPid],access=Depends(authorize)):
        return await run_in_threadpool(property_lookup,pid)

    @routes.get('/v1/coverage')
    async def coverage(access=Depends(authorize)):
        def run():
            from .project_search import freshness
            with db.connection() as conn:
                return dict(sources=freshness(conn),limitations='Coverage varies by source. A missing permit is not proof that work was unpermitted. Matching coverage is not matching accuracy.') if ready(conn) else dict(sources=[])
        return await run_in_threadpool(run)

    return routes


from fastapi import Path as ApiPath
PathPid=ApiPath(pattern=r'^\d{8}$')
