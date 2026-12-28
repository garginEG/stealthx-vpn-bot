"""V7 self-service trials, through real private dispatcher UI and durable fake gateway."""
import asyncio
from dataclasses import replace

import pytest

from commercial.client_extras import AccountError, ClientExtras
from commercial.core import CommercialCore, CommercialSettings, DAY
from test_commercial_core import FakeProvider
from test_commercial_client import callbacks, rig as dispatcher_rig


def test_trial_entrypoint_retries_confirmed_profile_without_admin(tmp_path):
    async def run():
        core, bot, send = dispatcher_rig(tmp_path, registration=True)
        provider = core.provider = FakeProvider()
        try:
            home = (await send(202, '/start'))[-1]
            assert 'ce:profile' in callbacks(home)
            profile = (await send(202, cb='ce:profile'))[-1]
            assert 'ce:trial' in callbacks(profile)
            offer = (await send(202, cb='ce:trial'))[-1]
            assert 'ce:trial:activate' in callbacks(offer) and '3 дн.' in offer.text
            assert not provider.issued
            active = (await send(202, cb='ce:trial:activate'))[-1]
            assert 'c:sub' in callbacks(active) and 'выдан' in active.text
            assert core.status(202) == 'active' and core.own_link(202)
            assert 'c:link' in callbacks((await send(202, cb='c:sub'))[-1])
            target = core.expires(202)
            await send(202, cb='ce:trial:activate')
            assert len(provider.issued) == 1 and core.expires(202) == target
            grants = core.db.execute('SELECT actor,uid,operation_id,days,state FROM commercial_grants').fetchall()
            assert [tuple(r) for r in grants] == [(202,202,'trial:v6:202',3,'done')]
            assert await send(303, '/start')
            assert 'ce:trial:activate' not in callbacks((await send(303, cb='ce:trial'))[-1])
            denied = (await send(303, cb='ce:trial:activate'))[-1]
            assert 'недоступен' in denied.text and 'ce:admin:trial:queue:0' not in callbacks(denied)
            assert not await send(303, cb='ce:trial:activate', chat=202)
            assert not await send(303, cb='ce:trial:activate', chat=-202, kind='group')
            assert not core.own_link(303) and ClientExtras(core).trial(303) is None
            assert len(provider.issued) == 1
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(run())


def test_parallel_claims_freeze_term_preserve_review_decision_and_no_referral(tmp_path):
    class Gateway(FakeProvider):
        def __init__(self):
            super().__init__()
            self.started, self.release = asyncio.Event(), asyncio.Event()

        async def issue(self, ref, end):
            self.started.set()
            await self.release.wait()
            return await super().issue(ref, end)

    async def run():
        now = [1_800_000_000]
        gateway = Gateway()
        cfg = CommercialSettings(frozenset({101}), frozenset({201,202,203,204,205,206}), tmp_path/'state')
        core = CommercialCore(cfg,gateway,lambda:now[0])
        try:
            store = ClientExtras(core)
            # Migrate an already requested, frozen V6 term only on explicit activation.
            assert store.request(202)['days'] == 3
            old = store.preview(101,202,'no')
            store.set_days(101,store.setting_version(101),5)
            first = asyncio.create_task(store.activate_trial(202))
            await gateway.started.wait()
            second = asyncio.create_task(store.activate_trial(202))
            with pytest.raises(AccountError):
                await store.confirm(101,old)
            gateway.release.set()
            assert [r['status'] for r in await asyncio.gather(first,second)] == ['granted']*2
            assert core.expires(202) == now[0]+3*DAY and len(gateway.issued)==1
            r = await store.activate_trial(201)
            assert r['days'] == 5 and core.expires(201) == now[0]+5*DAY
            await core.revoke(101,201)
            assert (await store.activate_trial(201))['status']=='granted' and not core.own_link(201)
            # Unrelated prior paid/manual access or a block cannot be extended by a free trial.
            await core.grant(101,203,2,'paid:203')
            with pytest.raises(AccountError):
                await store.activate_trial(203)
            await core.block(101,204)
            with pytest.raises(AccountError):
                await store.activate_trial(204)
            # No reversal of an existing moderator's decision.
            store.request(205)
            await store.confirm(101,store.preview(101,205,'no'))
            assert (await store.activate_trial(205))['status']=='rejected' and not core.own_link(205)
            assert core.db.execute("SELECT COUNT(*) FROM commercial_grants WHERE operation_id LIKE 'referral:%'").fetchone()[0]==0
            assert len(gateway.issued)==3
        finally:
            core.close()
    asyncio.run(run())


def test_restart_after_failed_provider_reuses_same_operation_ref_and_expiry(tmp_path):
    async def run():
        now = [1_800_000_000]
        cfg = CommercialSettings(frozenset({101}),frozenset({202}),tmp_path/'state', True, False)
        provider = FakeProvider()
        core = CommercialCore(cfg,provider,lambda:now[0])
        try:
            store = ClientExtras(core)
            provider.fail_issue=True
            assert (await store.activate_trial(202))['status']=='issuing'
            assert core.own_link(202) is None
            first = provider.issued[0]
            core.close(); now[0]+=90
            core=CommercialCore(cfg,provider,lambda:now[0]); store=ClientExtras(core)
            provider.fail_issue=False
            assert await core.reconcile()==0
            assert (await store.activate_trial(202))['status']=='granted'
            assert provider.issued==[first,first] and core.expires(202)==first[1]
            # Global administrative grants can be enabled independently; a public customer
            # still cannot acquire an unapproved trial via the private family gateway.
            core.close()
            core=CommercialCore(replace(cfg,commercial_issuance=True),provider,lambda:now[0])
            assert core.register(303,referrer=202)
            with pytest.raises(AccountError):
                await ClientExtras(core).activate_trial(303)
            assert core.operation_state('trial:v6:303') is None
        finally:
            core.close()
    asyncio.run(run())
