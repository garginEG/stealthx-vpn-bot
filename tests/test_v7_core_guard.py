"""Role and revocation boundary regression, using synthetic data only."""
import asyncio
from dataclasses import replace
from commercial.core import CommercialCore, CommercialSettings
from commercial.client_extras import ClientExtras
from commercial.admin_extras import AdminExtras
from commercial.giveaways import Giveaways
from test_commercial_core import FakeProvider

def test_pending_trial_cancels_during_maintenance(tmp_path):
    async def run():
        cfg = CommercialSettings(frozenset({101}), tmp_path/'s', True, True)
        now = [1_800_000_000]
        provider = FakeProvider()
        core = CommercialCore(cfg, provider, lambda: now[0])
        try:
            core.register(202)
            provider.fail_issue = True
            assert (await ClientExtras(core).activate_trial(202))['status'] == 'issuing'
            assert len(provider.issued) == 1
            core.close()
            provider.fail_issue = False
            core = CommercialCore(replace(cfg, commercial_issuance=False),provider,lambda:now[0])
            assert await core.reconcile() == 0
            assert core.operation_state('trial:v6:202') == 'cancelled'
            assert not core.own_link(202)
            assert len(provider.issued) == 1
        finally:
            core.close()
    asyncio.run(run())

def test_legacy_admin_may_manage_without_own_access(tmp_path):
    cfg = CommercialSettings(frozenset({101}), tmp_path/'s', True, True)
    core = CommercialCore(cfg,FakeProvider(),lambda:1_800_000_000)
    try:
        core.db.execute("INSERT INTO legacy.family_access(member,ref,expires,state) VALUES(?,?,1,'revoked')",(101,'old-admin'))
        assert core.status(101) == 'revoked'
        assert ClientExtras(core).setting_version(101) > 0
        AdminExtras(core).check(101,True)
        Giveaways(core).admin(101)
        assert not core.own_link(101)
    finally:
        core.close()

def test_legacy_admin_can_change_trial_duration_from_real_dispatcher(tmp_path):
    from test_commercial_end_to_end import ADMIN, Feed, Stack, callbacks, settings
    async def run():
        stack = Stack(tmp_path)
        core = CommercialCore(settings(tmp_path,enroll=True),stack.provider)
        feed = Feed(core)
        try:
            core.db.execute("UPDATE commercial_users SET family_only=1 WHERE uid=?",(ADMIN,))
            core.db.execute("INSERT INTO legacy.family_access(member,ref,expires,state) VALUES(?,?,1,'revoked')",(ADMIN,'legacy-admin'))
            assert core.status(ADMIN)=='revoked'
            view=await feed.send(ADMIN,text='/admin')
            assert 'ce:admin:trial:queue:0' in callbacks(view)
            view=await feed.send(ADMIN,cb='ce:admin:trial:queue:0')
            assert 'ce:admin:trial:edit' in callbacks(view)
            await feed.send(ADMIN,cb='ce:admin:trial:edit')
            view=await feed.send(ADMIN,text='5')
            token=next(c for c in callbacks(view) if c and c.startswith('ce:admin:trial:set:'))
            await feed.send(ADMIN,cb=token)
            assert ClientExtras(core).trial_days()==5
            assert not stack.native.calls and not core.own_link(ADMIN)
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(run())

def test_legacy_admin_other_menu_and_public_manual_request(tmp_path):
    from test_commercial_end_to_end import ADMIN, FRIEND, Feed, Stack, callbacks, settings
    async def run():
        stack = Stack(tmp_path)
        core = CommercialCore(settings(tmp_path,enroll=True),stack.provider)
        feed = Feed(core)
        try:
            core.db.execute("UPDATE commercial_users SET family_only=1 WHERE uid=?",(ADMIN,))
            core.db.execute("INSERT INTO legacy.family_access(member,ref,expires,state) VALUES(?,?,1,'revoked')",(ADMIN,'legacy-admin'))
            assert core.status(ADMIN)=='revoked'
            assert 'gw:new' in callbacks(await feed.send(ADMIN,cb='gw:admin'))
            assert await feed.send(ADMIN,cb='gw:new')
            assert callbacks(await feed.send(ADMIN,cb='x:admin'))
            await feed.send(FRIEND,text='/start')
            public_uid=987650
            await feed.send(public_uid,text='/start')
            offer=await feed.send(public_uid,cb='ce:trial')
            assert 'ce:trial:send' in callbacks(offer) and 'ce:trial:activate' not in callbacks(offer)
            await feed.send(public_uid,cb='ce:trial:send')
            assert ClientExtras(core).trial(public_uid)['status']=='pending'
            assert not stack.native.calls and not core.own_link(public_uid)
        finally:
            await feed.close()
            core.close()
            await stack.close()
    asyncio.run(run())

def test_public_trial_survives_restart(tmp_path):
    async def run():
        cfg=CommercialSettings(frozenset({101}), tmp_path/'s',True,True)
        provider=FakeProvider()
        core=CommercialCore(cfg,provider,lambda:1_800_000_000)
        try:
            assert core.register(303)
            core.close()
            core=CommercialCore(cfg,provider,lambda:1_800_000_000)
            assert (await ClientExtras(core).activate_trial(303))['status']=='granted'
            assert core.user(303)['family_only'] == 0
            assert core.own_link(303)
            core.close()
            core=CommercialCore(cfg,provider,lambda:1_800_000_000)
            await core.reconcile()
            assert core.own_link(303)
            assert core._access(303)['state']=='active'
        finally:
            core.close()
    asyncio.run(run())
