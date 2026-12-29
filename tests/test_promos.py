"""Offline v6 promo parity: frozen prices, capacity, durable free/paid isolation, and UI."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from commercial.core import CommercialCore
from commercial.tariffs import TariffError, Tariffs
from test_commercial_end_to_end import (
    ADMIN, MEMBER, FRIEND, STRANGER, Stack, Feed, callbacks, settings, refuse_network
)
from test_commercial_tariffs import publish, rig


def test_promo_consumption_frozen_capacity_release_and_replay(rig):
    core, provider, clock = rig
    store = Tariffs(core, manual_review_enabled=True)
    plan = publish(store, price=103)
    args = (plan['id'], plan['version'])
    with pytest.raises(TariffError): store.promos.create(4,'NO',5)
    for code, pct, limit, days in [('A?',5,1,1),('КИР',10,1,1),('OK',0,1,1),('OK',101,1,1),('OK',50,-1,1),('OK',10,2,-1)]:
        with pytest.raises(TariffError): store.promos.create(1,code,pct,limit,days)
    p = store.promos.create(1,'winter',50,1,2)
    assert store.quote(4,*args,'wInter')['price_minor']==52
    before=store.promos.card(1,p['id'])
    assert before['slots']==before['used']==0
    order=store.request(4,*args,'first',promo_code='winter')
    assert order['price_minor']==52 and order['promo_code']=='WINTER'
    assert order['base_price_minor']==103 and order['promo_percent']==50
    assert store.request(4,*args,'first',promo_code='WINTER')['id']==order['id']
    with pytest.raises(TariffError): store.request(4,*args,'first')
    with pytest.raises(TariffError): store.request(5,*args,'second',promo_code='winter')
    assert store.promos.card(1,p['id'])['slots']==1 and not provider.issued
    store.cancel(4,order['id'])
    assert store.promos.card(1,p['id'])['slots']==0
    order=store.request(5,*args,'reserved',promo_code='WINTER')
    store.reject(1,order['id'],'withdrawn')
    assert store.promos.card(1,p['id'])['slots']==0
    order=store.request(4,*args,'reserved-again',promo_code='WINTER')
    store.promos.change(1,p['id'],p['version'],'archived')
    with pytest.raises(TariffError): store.promos.create(1,'WINTER',80)
    clock[0]+=3*86400
    store.edit(1,*args,name='New',days=12,price_minor=99999,sort_order=0)
    asyncio.run(store.approve(1,order['id'],'test:paid-one'))
    assert store.order(4,order['id'])['price_minor']==52
    assert store.promos.card(1,p['id'])['used']==1
    assert store.growth.payment(1,4)['state']=='rewarded'
    with pytest.raises(TariffError): store.order(5,order['id'])


def test_expiry_pause_per_buyer_and_rounding(rig):
    core, _, clock=rig
    t=Tariffs(core,manual_review_enabled=True)
    plan=publish(t,price=1,days=1)
    args=plan['id'],plan['version']
    p=t.promos.create(1,'SMALL',99,0,1)
    assert t.quote(4,*args,'SMALL')['price_minor']==1
    paused=t.promos.change(1,p['id'],p['version'],'paused')
    with pytest.raises(TariffError): t.quote(4,*args,'small')
    with pytest.raises(TariffError): t.promos.change(1,p['id'],p['version'],'active')
    t.promos.change(1,p['id'],paused['version'],'active')
    order=t.request(4,*args,promo_code='SMALL')
    asyncio.run(t.approve(1,order['id'],'test:small'))
    with pytest.raises(TariffError): t.request(4,*args,promo_code='SMALL')
    assert t.quote(5,*args,'small')['price_minor']==1
    clock[0]+=86400
    with pytest.raises(TariffError): t.quote(5,*args,'small')


def test_full_discount_is_never_paid_never_self_granted(rig):
    core, provider, clock=rig
    t=Tariffs(core,manual_review_enabled=False)
    plan=publish(t,days=4)
    t.promos.create(1,'GIFT',100,1,0)
    args=plan['id'],plan['version']
    order=t.request(4,*args,promo_code='gift')
    rid=order['id']
    assert order['price_minor']==0 and not provider.issued
    with pytest.raises(TariffError): asyncio.run(t.approve_free(4,rid))
    with pytest.raises(TariffError): asyncio.run(t.retry(1,rid))
    core.cfg=replace(core.cfg,commercial_issuance=False)
    with pytest.raises(TariffError): asyncio.run(t.approve_free(1,rid))
    assert t.order(4,rid)['state']=='pending'
    core.cfg=replace(core.cfg,commercial_issuance=True)
    paid=Tariffs(core,manual_review_enabled=True)
    with pytest.raises(TariffError): asyncio.run(paid.approve(1,rid,'test:not-a-payment'))
    asyncio.run(t.approve_free(1,rid))
    assert t.order(4,rid)['receipt_digest'] is None
    assert t.growth.payment(1,4) is None and not core.own_link(3)
    assert core.expires(4)==clock[0]+4*86400
    result=asyncio.run(Tariffs(core,manual_review_enabled=False).approve_free(2,rid))
    assert result['state']=='approved' and len(provider.issued)==1
    with pytest.raises(TariffError): t.request(4,*args,promo_code='gift')
    future=paid.request(4,*args)
    with pytest.raises(TariffError): asyncio.run(paid.approve_free(1,future['id']))
    asyncio.run(paid.approve(1,future['id'],'test:real-first'))
    assert paid.growth.payment(1,4)['order_id']==future['id']
    assert core.expires(3)==clock[0]+7*86400


def test_promo_telegram_entrypoints_and_guards(tmp_path, refuse_network):
    async def scenario():
        stack=Stack(tmp_path)
        core=CommercialCore(settings(tmp_path,enroll=True,issue=True),stack.provider)
        feed=Feed(core)
        try:
            for uid in (ADMIN,MEMBER,FRIEND):
                await feed.send(uid,text='/start')
            t=Tariffs(core)
            pp=t.create(ADMIN,'Тест',2,10035)
            p=t.set_status(ADMIN,pp['id'],pp['version'],'published')
            assert 'p:list:0' in callbacks(await feed.send(ADMIN,cb='t:admin'))
            assert 'p:new' not in callbacks(await feed.send(FRIEND,cb='p:list:0'))
            await feed.send(FRIEND,cb='p:new')
            await feed.send(FRIEND,text='FAKE 100 0')
            assert t.promos.pages(ADMIN,0)[2]==0
            assert not callbacks(await feed.send(ADMIN,cb='p:new',group=True))
            assert 'p:new' in callbacks(await feed.send(ADMIN,cb='p:list:0'))
            await feed.send(ADMIN,cb='p:new')
            created=await feed.send(ADMIN,text='real20 20 1 1')
            assert any('REAL20' in str(getattr(x,'text','')) for x in created)
            choose=f"t:choose:{p['id']}:{p['version']}"
            enter=f"t:promo:{p['id']}:{p['version']}"
            assert enter in callbacks(await feed.send(FRIEND,cb=choose))
            await feed.send(FRIEND,cb=enter)
            quoted=await feed.send(FRIEND,text='real20')
            assert any('80,28 ₽' in str(getattr(x,'text','')) for x in quoted)
            orig=await feed.send(FRIEND,cb=choose)
            assert any('100,35 ₽' in str(getattr(x,'text','')) for x in orig)
            await feed.send(FRIEND,cb=enter)
            ok=next(c for c in callbacks(await feed.send(FRIEND,text='Real20')) if c.startswith('t:buy:xtr:'))
            await feed.send(FRIEND,cb=ok)
            r=t.history(FRIEND)[0][0]
            assert t.order(FRIEND,r['id'])['price_minor']==8028
            assert not stack.native.calls
        finally:
            await feed.close();core.close();await stack.close()
    asyncio.run(scenario())


def test_early_discount_only_for_completed_waitlist_first_paid_order(rig):
    core, provider, _ = rig
    t=Tariffs(core,manual_review_enabled=True)
    t.db.execute('CREATE TABLE extras_waitlist(uid INTEGER PRIMARY KEY,state TEXT,discount INTEGER)')
    t.db.executemany('INSERT INTO extras_waitlist VALUES(?,?,?)', [(4,'pending',25),(5,'done',25)])
    plan=publish(t,price=10000,days=1)
    args=plan['id'],plan['version']
    assert t.quote(4,*args)['price_minor']==10000
    assert t.quote(5,*args)['price_minor']==7500
    t.promos.create(1,'FREE',100)
    gift=t.request(5,*args,promo_code='free')
    asyncio.run(t.approve_free(1,gift['id']))
    assert t.quote(5,*args)['price_minor']==7500
    t.promos.create(1,'CUSTOM',10)
    assert t.quote(5,*args,'custom')['price_minor']==9000  # manual replaces, never stacks
    with pytest.raises(TariffError): t.request(5,*args,expected_price=10000)
    order=t.request(5,*args,expected_price=7500)
    assert order['early_percent']==25 and order['promo_code'] is None
    t.db.execute("UPDATE extras_waitlist SET discount=40 WHERE uid=5")
    assert t.order(5,order['id'])['price_minor']==7500
    asyncio.run(t.approve(1,order['id'],'test:early'))
    assert t.quote(5,*args)['price_minor']==10000
    assert t.order(5,gift['id'])['early_percent'] is None
