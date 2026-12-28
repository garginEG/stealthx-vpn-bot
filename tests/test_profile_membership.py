"""Offline-only expanded profile tests. All accounts, tokens and nodes synthetic."""
import asyncio
import copy
import json
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit

import pytest

from family.gateway import Gateway, Panel, Problem, ok
from family.provider import FamilyProvider, PanelConfig, ProviderError
from test_family_gateway import Native
from test_commercial_core import FakeProvider
from commercial.core import CommercialCore, CommercialSettings


class ExpandableNative(Native):
    drop_ack = False
    refuse_attach = False

    async def __call__(self, role, method, path, body=None):
        if path.endswith('/attach'):
            self.calls.append((role,method,path))
            if self.refuse_attach:
                raise Problem(502)
            email = path.split('/')[0]
            row = self.rows[role,email]
            assert role == 'ru' and body == {'inboundIds':[7]}
            assert 7 not in row['inboundIds']
            row['inboundIds'].append(7)
            if self.drop_ack:
                self.drop_ack=False
                raise Problem(502)
            return ok()
        return await super().__call__(role,method,path,body)


class Stack:
    def __init__(self,tmp_path):
        self.native = ExpandableNative()
        self.panels = {k:Panel(f'https://{k}.example/ui',k+'a'*32,k+'b'*32,ids)
                       for k,ids in (('ru',(1,2)),('pl',(3,)))}
        self.db = str(tmp_path/'registry.db')
        self.gateway = self.provider = None

    async def start(self, extra=None):
        if self.provider is not None:
            await self.provider.close()
            await self.gateway.close()
        self.gateway = Gateway(self.panels,{'pl.example'},self.db,identity_secret='z'*40,
                               ru_extra_id=extra, max_days=5, upstream=self.native)
        self.provider = FamilyProvider(*[PanelConfig('https://gateway.example/'+role,
                             self.panels[role].scoped,self.panels[role].ids) for role in ('ru','pl')],
                            subscription_url_template='https://sub.example/s/{sub_id}',
                            subscription_hosts=('sub.example',),pl_node_hosts=('pl.example',),
                            identity_secret='z'*40,ru_extra_id=extra)
        self.provider._http = self.http

    async def http(self,method,url,token=None,body=None):
        path = urlsplit(url).path.strip('/')
        if token is None:
            rows = [(r,email) for (r,email),obj in self.native.rows.items() if r=='ru'
                    and path.split('/')[-1] == obj['client']['subId'] and obj['client']['enable']]
            assert len(rows)==1
            r,email = rows[0]
            local=(await self.native(r,'GET','links/'+email))['obj']
            partner=self.native.rows[r,email]['externalLinks'][0]['value']
            return '\n'.join([*local,partner]).encode()
        role,prefix,rel=path.partition('/panel/api/clients/')
        assert prefix
        try:
            response=await self.gateway.handle(role,method,rel,'Bearer '+token,
                         json.dumps(body).encode() if body is not None else b'')
        except Problem:
            raise ProviderError('test gateway refused') from None
        return json.dumps(response).encode()

    def row(self,role,ref):
        return self.native.rows[role,self.provider._identity(role,ref)['email']]

    def email(self,role,ref):
        return self.provider._identity(role,ref)['email']

    async def close(self):
        if self.provider is not None:
            await self.provider.close()
            await self.gateway.close()


def test_expanded_profile_migrates_existing_owned_only_preserves_state(tmp_path):
    async def run():
        s=Stack(tmp_path)
        try:
            await s.start()
            end=datetime.now(timezone.utc)+timedelta(days=2)
            a=await s.provider.issue('old-a',end)
            b=await s.provider.issue('old-b',end)
            manual=copy.deepcopy(s.row('ru','old-b'))
            s.native.rows['ru','manual-test']=manual
            # Nonzero limits are part of the compatibility/security boundary.
            s.row('ru','old-a')['client'].update(totalGB=5_000_000,limitIp=2,trafficReset=1)
            old_a=copy.deepcopy(s.row('ru','old-a'))
            old_b=copy.deepcopy(s.row('ru','old-b'))
            await s.start(7)
            assert await s.provider.sync_profiles('old-a',end,a)
            assert s.row('ru','old-a') == {**old_a,'inboundIds':[1,2,7]}
            assert s.row('ru','old-b') == old_b
            assert s.native.rows['ru','manual-test'] == manual
            assert await s.provider.sync_profiles('old-a',end,a)
            assert sum(p.endswith('/attach') for _,_,p in s.native.calls)==1
            c=await s.provider.issue('new-c',end)
            assert len({a,b,c})==3
            assert len({s.row('ru',r)['client']['uuid'] for r in ('old-a','old-b','new-c')})==3
            assert s.row('ru','new-c')['inboundIds']==[1,2,7]
            # Disable one old and one migrated identity independently.
            await s.provider.revoke('old-b')
            await s.provider.revoke('old-a')
            assert not s.row('ru','old-a')['client']['enable']
            assert not s.row('pl','old-a')['client']['enable']
            assert not s.row('ru','old-b')['client']['enable']
            assert s.row('ru','new-c')['client']['enable']
            assert s.native.rows['ru','manual-test']==manual
        finally:
            await s.close()
    asyncio.run(run())


def test_ambiguous_migration_readback_and_revoke_remain_safe(tmp_path):
    async def run():
        s=Stack(tmp_path)
        try:
            await s.start()
            end=datetime.now(timezone.utc)+timedelta(days=2)
            a=await s.provider.issue('old-ack',end)
            b=await s.provider.issue('old-refuse',end)
            await s.start(7)
            s.native.drop_ack=True
            with pytest.raises(ProviderError):
                await s.provider.sync_profiles('old-ack',end,a)
            assert s.row('ru','old-ack')['client']['enable']
            assert s.row('ru','old-ack')['inboundIds']==[1,2,7]
            await s.start(7)  # durable pending marker survives process restart
            assert await s.provider.sync_profiles('old-ack',end,a)
            assert sum(p.endswith('/attach') for _,_,p in s.native.calls)==1
            s.native.refuse_attach=True
            with pytest.raises(ProviderError):
                await s.provider.sync_profiles('old-refuse',end,b)
            assert s.row('ru','old-refuse')['inboundIds']==[1,2]
            assert s.row('ru','old-refuse')['client']['enable']
            await s.provider.revoke('old-refuse')
            assert not s.row('ru','old-refuse')['client']['enable']
            assert not s.row('pl','old-refuse')['client']['enable']
            with pytest.raises(ProviderError):
                await s.provider.sync_profiles('old-refuse',end,b)
            assert s.row('ru','old-ack')['client']['enable']
        finally:
            await s.close()
    asyncio.run(run())


def test_membership_authorization_and_expiry(tmp_path):
    async def run():
        s=Stack(tmp_path)
        try:
            await s.start()
            end=datetime.now(timezone.utc)+timedelta(days=1)
            url=await s.provider.issue('old',end)
            await s.start(7)
            before=copy.deepcopy(s.row('ru','old'))
            email=s.email('ru','old')
            auth='Bearer '+s.panels['ru'].scoped
            for role,path,data in [
                ('ru',email+'/attach',{'inboundIds':[7]}),
                ('ru',email+'/expandProfile',{'inboundIds':[8]}),
                ('ru',email+'/expandProfile',{'expiryTime':int(end.timestamp()*1000)+1}),
                ('ru',s.email('ru','unknown')+'/expandProfile',{'expiryTime':int(end.timestamp()*1000)}),
                ('pl',s.email('pl','old')+'/expandProfile',{'expiryTime':int(end.timestamp()*1000)})]:
                with pytest.raises(Problem):
                    await s.gateway.handle(role,'POST',path,auth,json.dumps(data).encode())
            assert s.row('ru','old')==before
            with pytest.raises(ProviderError):
                await s.provider.sync_profiles('old',end,url+'-wrong')
            assert s.row('ru','old')==before
            updated=end+timedelta(hours=1)
            assert await s.provider.issue('old',updated)==url
            for role in ('ru','pl'):
                assert s.row(role,'old')['client']['expiryTime']==int(updated.timestamp()*1000)
            assert s.row('ru','old')['inboundIds']==[1,2,7]
        finally:
            await s.close()
    asyncio.run(run())


def test_core_sync_does_not_regrant_or_resurrect_subscriptions(tmp_path):
    class ProfileProvider(FakeProvider):
        ru_extra_id=7
        def __init__(self):
            super().__init__()
            self.sync=[]
            self.fail=True
        async def sync_profiles(self,ref,expiry,url):
            self.sync.append((ref,int(expiry.timestamp()),url))
            if self.fail:
                raise OSError('synthetic error')
            return True

    async def run():
        p=ProfileProvider()
        now=[int(datetime.now(timezone.utc).timestamp())]
        cfg=CommercialSettings(frozenset({101}),tmp_path/'state')
        core=CommercialCore(cfg,p,lambda:now[0])
        try:
            from commercial.client_extras import ClientExtras
            core.register(202)
            core.register(303)
            core.register(404)
            await core.grant(101,202,2,'paid:202')
            assert (await ClientExtras(core).activate_trial(303))['status']=='granted'
            await core.grant(101,404,2,'paid:404')
            await core.block(101,404)
            refs={core._access(uid)['ref'] for uid in (202,303)}
            urls={core.own_link(uid) for uid in (202,303)}
            issued=list(p.issued)
            revoked=list(p.revoked)
            assert await core.reconcile()==2
            assert set(r[0] for r in p.sync)==refs
            assert set(r[2] for r in p.sync)==urls
            assert p.issued==issued and p.revoked==revoked
            p.fail=False
            assert await core.reconcile()==0
            attempts=len(p.sync)
            core.close()
            core=CommercialCore(cfg,p,lambda:now[0])
            assert await core.reconcile()==0
            assert len(p.sync)==attempts
            assert core.status(404)=='blocked'
        finally:
            core.close()
    asyncio.run(run())


def test_interrupted_legacy_issue_requires_full_membership_before_enabling(tmp_path):
    async def run():
        s=Stack(tmp_path)
        try:
            await s.start()
            end=datetime.now(timezone.utc)+timedelta(days=2)
            ms=int(end.timestamp()*1000)
            for ref in ('old-issuing','old-failure'):
                ident=s.provider._identity('ru',ref)
                await s.gateway.handle('ru','POST','add','Bearer '+s.panels['ru'].scoped,
                    json.dumps({'client':{**ident,'enable':False,'expiryTime':ms},
                                'inboundIds':[1,2]}).encode())
                s.row('ru',ref)['client']['limitIp']=2
            await s.start(7)
            s.native.refuse_attach=True
            with pytest.raises(ProviderError):
                await s.provider.issue('old-failure',end)
            assert not s.row('ru','old-failure')['client']['enable']
            assert s.row('ru','old-failure')['inboundIds']==[1,2]
            s.native.refuse_attach=False
            url=await s.provider.issue('old-issuing',end)
            assert url.endswith(s.row('ru','old-issuing')['client']['subId'])
            assert s.row('ru','old-issuing')['inboundIds']==[1,2,7]
            assert s.row('ru','old-issuing')['client']['limitIp']==2
            assert s.row('ru','old-issuing')['client']['expiryTime']==ms
            assert s.row('ru','old-issuing')['client']['enable']
        finally:
            await s.close()
    asyncio.run(run())
