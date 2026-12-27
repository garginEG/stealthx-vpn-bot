import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from commercial.core import CommercialCore, CommercialSettings, DAY
from commercial.growth import Growth, ReviewError
from commercial.tariffs import Tariffs, TariffError, money, rubles


class FakeProvider:
    def __init__(self):
        self.issued = []
        self.revoked = []
        self.fail_issue = False

    async def issue(self, ref, expiry):
        self.issued.append((ref, int(expiry.timestamp())))
        if self.fail_issue:
            raise OSError('synthetic outage')
        return 'https://vpn.test/s/' + ref

    async def revoke(self, ref):
        self.revoked.append(ref)


@pytest.fixture
def rig(tmp_path):
    p = FakeProvider()
    now = [1700000000]
    cfg = CommercialSettings(frozenset({1, 2}), frozenset({1, 2}), tmp_path/'family.db',
                             public_registration=True, commercial_issuance=True, max_days=90)
    core = CommercialCore(cfg, p, lambda: now[0])
    try:
        # Use 3 as inviter, and 4 and 5 as distinct invited and direct customers.
        assert core.register(3, 'a', 'Inviter')
        assert core.register(4, 'b', 'Invitee', 3)
        assert core.register(5, 'c', 'Direct')
        yield core, p, now
    finally:
        core.close()


def publish(catalog, name='Synthetic plan', days=30, price=12345, order=0):
    plan = catalog.create(1, name, days, price, order)
    return catalog.set_status(1, plan['id'], plan['version'], 'published')


def test_empty_catalog_and_versioned_archive(rig):
    core, p, _ = rig
    t = Tariffs(core, manual_review_enabled=False)
    assert t.catalog(4)[2] == 0
    assert t.staff_catalog(1)[2] == 0
    hidden = t.create(1, 'Future', 7, 2500)
    assert hidden['status'] == 'hidden'
    assert t.catalog(4)[2] == 0
    a = publish(t, 'A', 30, 29999, 2)
    b = publish(t, 'B', 7, 14990, 1)
    assert [r['id'] for r in t.catalog(4)[0]] == [b['id'], a['id']]
    updated = t.edit(1, a['id'], a['version'], name='Changed', days=10,price_minor=12050,sort_order=0)
    assert updated['version'] == a['version']+1
    assert t.catalog(4)[0][0]['price_minor'] == 12050
    with pytest.raises(TariffError):
        t.request(4, a['id'],a['version'])
    with pytest.raises(TariffError):
        t.edit(1, a['id'], a['version'], name='Stale', days=1,price_minor=1,sort_order=0)
    archived = t.set_status(1, a['id'],updated['version'],'archived')
    assert [r['id'] for r in t.catalog(4)[0]] == [b['id']]
    with pytest.raises(TariffError):
        t.set_status(1,a['id'],archived['version'],'published')
    assert not p.issued


def test_exact_price_validation_and_admin_checks(rig):
    core, _, _=rig
    t=Tariffs(core)
    assert rubles('20') == 2000
    assert rubles('12,3') == 1230
    assert rubles('12.03') == 1203
    assert money(123456) == '1 234,56 ₽'
    for value in ('0','0.001','-1','1e2','nan','100.999','12.','1 000'):
        with pytest.raises(TariffError): rubles(value)
    with pytest.raises(TariffError): t.create(3,'Spoof',30,100)
    for name, days, price, sort in [('',1,1,1),('a\nInjected',1,1,1),('a',91,1,0),('a',1,0,1),('a',True,1,0),('a',1,-1,1),('a',1,100,-1)]:
        with pytest.raises(TariffError): t.create(1,name,days,price,sort)
    assert t.staff_catalog(1)[2] == 0


def test_snapshot_ownership_cancellation_and_deduplication(rig):
    core,p,_=rig
    t=Tariffs(core)
    plan=publish(t)
    old=t.request(4,plan['id'],plan['version'],'request-a')
    assert old['price_minor']==12345 and old['days']==30
    assert t.request(4,plan['id'],plan['version'],'request-a')['id']==old['id']
    with pytest.raises(TariffError): t.request(5,plan['id'],plan['version'],'request-a')
    with pytest.raises(TariffError): t.request(4,plan['id'],plan['version'],'request-b')
    with pytest.raises(TariffError): t.order(5,old['id'])
    with pytest.raises(TariffError): t.cancel(5,old['id'])
    with pytest.raises(TariffError): t.reject(5,old['id'],'spoof')
    changed=t.edit(1,plan['id'],plan['version'],name='Changed',days=10,price_minor=5000,sort_order=1)
    t.set_status(1,plan['id'],changed['version'],'archived')
    frozen=t.order(4,old['id'])
    assert (frozen['name'],frozen['price_minor'],frozen['days'])==('Synthetic plan',12345,30)
    assert t.cancel(4,old['id'])['state']=='cancelled'
    assert t.request(4,plan['id'],plan['version'],'request-a')['state']=='cancelled'
    assert t.queue(1)[2]==0 and not p.issued


def test_verification_disabled_by_default_and_commercial_gate(rig):
    core,p,_=rig
    t=Tariffs(core,manual_review_enabled=False)
    plan=publish(t)
    r=t.request(4,plan['id'],plan['version'])
    with pytest.raises(TariffError): asyncio.run(t.approve(1,r['id'],'provider:unverified'))
    assert t.order(4,r['id'])['receipt_digest'] is None
    original=core.cfg
    core.cfg=replace(original,commercial_issuance=False)
    t.manual_review_enabled=True
    with pytest.raises(TariffError): asyncio.run(t.approve(1,r['id'],'provider:unverified'))
    assert t.order(4,r['id'])['state']=='pending'
    assert not p.issued


def test_approval_preserves_snapshot_and_rewards_only_first_payment(rig):
    core,p,_=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t)
    order=t.request(4,plan['id'],plan['version'])
    t.set_status(1,plan['id'],plan['version'],'archived')

    async def run():
        with pytest.raises(TariffError): await t.approve(5,order['id'],'ext:receipt-a')
        assert not p.issued
        result=await t.approve(1,order['id'],'ext:receipt-a')
        assert result['state']=='approved'
        assert core.expires(4)==core.clock()+30*DAY
        assert core.expires(3)==core.clock()+7*DAY
        assert t.growth.payment(1,4)['state']=='rewarded'
        # Retry or second admin confirmation does not extend buyer or inviter twice.
        assert (await t.approve(2,order['id'],'ext:receipt-a'))['state']=='approved'
        assert len(p.issued)==2
        newer=publish(t,'Other',7,78900)
        renewal=t.request(4,newer['id'],newer['version'])
        with pytest.raises(TariffError): await t.approve(2,renewal['id'],'ext:receipt-a')
        assert t.order(4,renewal['id'])['receipt_digest'] is None
        await t.approve(2,renewal['id'],'ext:receipt-b')
        assert core.expires(4)==core.clock()+37*DAY
        assert core.expires(3)==core.clock()+7*DAY and len(p.issued)==3
    asyncio.run(run())


def test_prior_payment_fingerprint_cannot_credit_order(rig):
    core,p,_=rig
    t=Tariffs(core,manual_review_enabled=True)
    t.db.execute("""INSERT INTO growth_payments(invitee,inviter,actor,receipt_digest,state,created,updated)
                  VALUES (5,NULL,1,?,'no_referral',0,0)""", (Growth.receipt_digest('legacy:payment'),))
    plan=publish(t)
    r=t.request(5,plan['id'],plan['version'])
    with pytest.raises(TariffError): asyncio.run(t.approve(1,r['id'],'legacy:payment'))
    assert t.order(5,r['id'])['state']=='pending' and not p.issued


def test_pending_restart_then_retry_once_and_final_referral(rig):
    core,p,now=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t)
    r=t.request(4,plan['id'],plan['version'])

    async def run():
        p.fail_issue=True
        with pytest.raises(TariffError): await t.approve(1,r['id'],'ext:receipt')
        ref,end=p.issued[-1]
        assert t.order(4,r['id'])['state']=='crediting'
        assert core.own_link(4) is None and t.growth.payment(1,4) is None
        now[0]+=DAY
        p.fail_issue=False
        assert await core.reconcile()==0
        # A newly constructed service represents process-local state loss.
        recovered=Tariffs(core,manual_review_enabled=True)
        assert (await recovered.retry(2,r['id']))['state']=='approved'
        assert p.issued[1]==(ref,end)
        assert core.expires(4)==end
        assert len(p.issued)==3
        assert recovered.growth.payment(1,4)['state']=='rewarded'
    asyncio.run(run())


def test_reward_failure_does_not_undo_buyer_grant(rig):
    core,p,now=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t)
    r=t.request(4,plan['id'],plan['version'])

    async def run():
        # Inviter is at duration cap. Buyer can still be credited, but bonus stays queued.
        await core.grant(1,3,90,'existing:inviter')
        await t.approve(1,r['id'],'ext:receipt')
        assert t.order(4,r['id'])['state']=='approved'
        assert t.growth.payment(1,4)['state']=='pending'
        assert core.expires(3)==now[0]+90*DAY
        assert len(p.issued)==2
        now[0]+=8*DAY
        await t.growth.reward(1,4)
        assert t.growth.payment(1,4)['state']=='rewarded'
        assert core.expires(3)==1700000000+97*DAY and len(p.issued)==3
    asyncio.run(run())


def test_intervening_grant_raises_cap_and_reserves_receipt(rig):
    core,p,_=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t)
    r=t.request(5,plan['id'],plan['version'])

    async def run():
        await core.grant(1,5,80)
        with pytest.raises(TariffError):
            await t.approve(1,r['id'],'ext:receipt-capped')
        assert t.order(5,r['id'])['state']=='review'
        assert t.order(5,r['id'])['receipt_digest'] is not None
        assert t.growth.payment(1,5) is None and len(p.issued)==1
        with pytest.raises(TariffError): t.cancel(5,r['id'])
        with pytest.raises(TariffError): t.reject(1,r['id'],'without verified resolution')
        assert t.reject(1,r['id'],'resolved externally',resolved=True)['state']=='rejected'
        with pytest.raises(TariffError): t.request(5,plan['id'],plan['version'])
    asyncio.run(run())


def test_concurrent_confirmation_both_actors_no_duplicate_credit(rig):
    core,p,_=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t)
    r=t.request(4,plan['id'],plan['version'])

    async def run():
        res=await asyncio.gather(t.approve(1,r['id'],'ext:parallel'),t.approve(2,r['id'],'ext:parallel'))
        assert {row['state'] for row in res}=={'approved'}
        assert core.expires(4)==core.clock()+30*DAY
        assert len(p.issued)==2
    asyncio.run(run())


def test_user_block_and_pending_state_prevent_unconfirmed_payment(rig):
    core,p,_=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t)
    r=t.request(4,plan['id'],plan['version'])

    async def run():
        await core.block(1,4)
        with pytest.raises(TariffError): t.catalog(4)
        with pytest.raises(TariffError): t.request(4,plan['id'],plan['version'])
        with pytest.raises(TariffError): t.order(4,r['id'])
        with pytest.raises(TariffError): await t.approve(1,r['id'],'ext:invalid')
        assert t.order(1,r['id'],staff=True)['state']=='pending'
        assert t.order(1,r['id'],staff=True)['receipt_digest'] is None and not p.issued
    asyncio.run(run())


def test_cancelled_intent_review_never_reuses_paid_digest(rig):
    core,p,_=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t)
    r=t.request(4,plan['id'],plan['version'])

    async def run():
        p.fail_issue=True
        with pytest.raises(TariffError): await t.approve(1,r['id'],'ext:receipt-cancelled')
        await core.block(1,4)
        assert not core.own_link(4)
        assert core.operation_state('purchase:'+str(r['id']))=='cancelled'
        with pytest.raises(TariffError): await t.retry(1,r['id'])
        assert t.order(1,r['id'],staff=True)['state']=='review'
        assert t.growth.payment(1,4) is None
        row=t.reject(2,r['id'],'resolved externally',resolved=True)
        assert row['state']=='rejected' and row['closed_by']==2
        await core.unblock(1,4)
        r2=t.request(4,plan['id'],plan['version'])
        p.fail_issue=False
        with pytest.raises(TariffError): await t.approve(2,r2['id'],'ext:receipt-cancelled')
        assert len(p.issued)==1 and core.own_link(4) is None
    asyncio.run(run())
