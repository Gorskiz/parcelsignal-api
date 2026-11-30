"""Owner-only endpoints; no subscription is required to administer the app."""
from datetime import datetime, UTC, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field

from . import map_usage, owner_admin, owner_reports, owner_billing


class InvitationInput(BaseModel):
    label: str = Field(min_length=1,max_length=120)
    email: str | None = Field(default=None,max_length=254)
    max_users: int = Field(default=1,ge=1,le=10000)
    duration_days: int = Field(default=30,ge=1,le=3650)
    expires_at: datetime = Field(default_factory=lambda: datetime.now(UTC)+timedelta(days=14))

class TokenInput(BaseModel):
    token: str = Field(min_length=32,max_length=128)

class GrantInput(BaseModel):
    expires_at: datetime | None = None

class ReportUpdate(BaseModel):
    status: Literal['new','in_progress','resolved','dismissed']
    note: str = Field(default='',max_length=4000)


def router(current_account):
    routes = APIRouter()

    def owner(response: Response, account=Depends(current_account)):
        if account['email'].lower() not in map_usage.owner_emails():
            raise HTTPException(status_code=403,detail='Owner access required.')
        response.headers['Cache-Control']='private, no-store'
        return account

    def run(operation, *args, **kwargs):
        try:
            return operation(*args,**kwargs)
        except ValueError as exc:
            raise HTTPException(status_code=400,detail=str(exc)) from exc

    @routes.get('/api/admin/overview')
    def overview(account=Depends(owner)):
        owner_reports.import_legacy()
        return owner_admin.overview()

    @routes.get('/api/admin/members')
    def members(q:str=Query('',max_length=200),status:str='all',page:int=Query(1,ge=1),page_size:int=Query(25,ge=1,le=100),account=Depends(owner)):
        return run(owner_admin.list_members,q,status,page,page_size)

    @routes.get('/api/admin/billing')
    def billing(account=Depends(owner)):
        return owner_billing.summary()

    @routes.get('/api/admin/invitations')
    def invitations(page:int=Query(1,ge=1),page_size:int=Query(25,ge=1,le=100),account=Depends(owner)):
        return owner_admin.list_invitations(page,page_size)

    @routes.post('/api/admin/invitations',status_code=201)
    def create(payload:InvitationInput,account=Depends(owner)):
        return run(owner_admin.create_invitation,account['email'],**payload.model_dump())

    @routes.post('/api/admin/invitations/{identifier}/revoke')
    def revoke(identifier:str,account=Depends(owner)):
        run(owner_admin.revoke_invitation,identifier,account['email'])
        return {'ok':True}

    @routes.put('/api/admin/members/{user_id}/grant')
    def grant(user_id:str,payload:GrantInput,account=Depends(owner)):
        run(owner_admin.set_grant,user_id,account['email'],payload.expires_at)
        return {'ok':True}

    @routes.post('/api/invitations/preview')
    def preview(payload:TokenInput,response:Response):
        response.headers['Cache-Control']='private, no-store'
        return run(owner_admin.invitation_info,payload.token)

    @routes.post('/api/invitations/accept')
    def accept(payload:TokenInput,response:Response,account=Depends(current_account)):
        response.headers['Cache-Control']='private, no-store'
        return run(owner_admin.accept_invitation,payload.token,account['email'])

    @routes.get('/api/admin/reports')
    def reports(q:str=Query('',max_length=200),status:str='all',category:str='all',email:str=Query('',max_length=254),page:int=Query(1,ge=1),page_size:int=Query(25,ge=1,le=100),account=Depends(owner)):
        return run(owner_reports.list_reports,q,status,category,page,page_size,email)

    @routes.get('/api/admin/reports/{identifier}')
    def report(identifier:str,account=Depends(owner)):
        return run(owner_reports.get_report,identifier)

    @routes.patch('/api/admin/reports/{identifier}')
    def patch(identifier:str,payload:ReportUpdate,account=Depends(owner)):
        return run(owner_reports.update_report,identifier,account['email'],payload.status,payload.note)

    @routes.get('/api/admin/reports/{identifier}/screenshot')
    def screenshot(identifier:str,account=Depends(owner)):
        data,mime = run(owner_reports.attachment,identifier)
        return Response(data,media_type=mime,headers={'Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff','Content-Security-Policy':"default-src 'none'",'Content-Disposition':'inline; filename="report.png"'})

    return routes
