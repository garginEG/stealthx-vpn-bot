import asyncio
from types import SimpleNamespace

import pytest

from commercial.client_extras import ClientExtras
from commercial.core import CommercialCore, CommercialSettings
from commercial.tariffs import Tariffs, TariffError
from test_commercial_tariffs import FakeProvider, publish, rig
from test_commercial_client import rig as dispatcher_rig, callbacks


def test_public(tmp_path):
    cfg = CommercialSettings.from_env(dict(FAMILY_ADMIN_IDS='1', FAMILY_DB_PATH=str(tmp_path/'db')))
    c = CommercialCore(cfg, FakeProvider())
    try:
        assert c.register(42)
        assert not c.user(42)['blocked']
        extras = ClientExtras(c)
        for _ in range(2):
            assert asyncio.run(extras.activate_trial(42))['status'] == 'granted'
        assert len(c.provider.issued) == 1
        assert c.own_link(42)
        with pytest.raises(PermissionError):
            asyncio.run(c.grant(42,42,30))
    finally:
        c.close()


def test_public_ui(tmp_path):
    async def run():
        core, bot, send = dispatcher_rig(tmp_path, True, True)
        core.provider = FakeProvider()
        try:
            home = (await send(555,'/start'))[-1]
            assert len(callbacks(home)) == 5 and 'ce:trial' in callbacks(home)
            assert 'c:sub' in callbacks((await send(555,cb='ce:trial:activate'))[-1])
            assert core.own_link(555)
            assert 'p:list:0' in callbacks((await send(101,cb='a:home'))[-1])
        finally:
            core.close()
            await bot.session.close()
    asyncio.run(run())


@pytest.mark.parametrize('method',['xtr','crypto','promo'])
def test_fulfillment(rig,monkeypatch,method):
    core, provider, _ = rig
    monkeypatch.setenv('STAR_KOPECKS','200')
    monkeypatch.setenv('CRYPTO_PAY_TOKEN','fake')
    monkeypatch.setenv('CRYPTO_PAY_ENABLED','1')
    t = Tariffs(core)
    plan = publish(t)
    t.promos.create(1,'DEMO',100 if method=='promo' else 10)
    r = t.request(5,plan['id'],plan['version'],promo_code='DEMO')
    rid = r['id']
    pay = t.checkout
    if method=='promo':
        asyncio.run(t.approve_free(1,rid))
    else:
        p = pay.begin(5,rid,method)
        with pytest.raises(TariffError):
            t.cancel(5,rid)
        if method=='xtr':
            msg = SimpleNamespace(invoice_payload=p['payload'],currency='XTR',total_amount=p['amount'])
            with pytest.raises(TariffError):
                pay.precheck(4,msg)
            msg.total_amount += 1
            with pytest.raises(TariffError):
                pay.precheck(5,msg)
            msg.total_amount -= 1
            for _ in range(2):
                asyncio.run(pay.credit(pay.precheck(5,msg),'xtr:test'))
        else:
            item = dict(invoice_id=123,bot_invoice_url='https://t.me/test',status='paid')
            async def api(action,**args):
                if action=='createInvoice':
                    item.update(args)
                    return item
                return dict(items=[item])
            pay.api = api
            asyncio.run(pay.create_crypto(p))
            item['payload']='wrong'
            assert not asyncio.run(pay.check(rid))
            item['payload']=p['payload']
            for _ in range(2):
                assert asyncio.run(pay.check(rid))
    assert t.order(5,rid)['state']=='approved'
    assert len(provider.issued)==1

@pytest.mark.parametrize('gift',[True,False])
def test_order_screen(tmp_path, monkeypatch, gift):
    monkeypatch.setenv('STAR_KOPECKS','175')
    monkeypatch.setenv('CRYPTO_PAY_TOKEN','fake')
    monkeypatch.setenv('CRYPTO_PAY_ENABLED','1')
    async def run():
        c, bot, send = dispatcher_rig(tmp_path)
        c.provider = FakeProvider()
        try:
            t = Tariffs(c)
            plan = t.create(101,'Тест',7,17500)
            plan = t.set_status(101,plan['id'],plan['version'],'published')
            await send(405,'/start')
            key = f"{plan['id']}:{plan['version']}"
            if gift:
                t.promos.create(101,'WELCOME',100,1)
                await send(405,cb='t:promo:'+key)
                msg = (await send(405,'WELCOME'))[-1]
            else:
                msg = (await send(405,cb='t:choose:'+key))[-1]
            ok = next(b for b in callbacks(msg) if b.startswith('t:ok:'))
            summary = (await send(405,cb=ok))[-1]
            if gift:
                assert c.own_link(405)
                await send(405,cb=ok)
                assert len(c.provider.issued)==1
            else:
                assert {'pay:xtr:1','pay:crypto:1'} <= set(callbacks(summary))
                invoice = (await send(405,cb='pay:xtr:1'))[-1]
                assert invoice.currency=='XTR' and invoice.prices[0].amount==100
                assert not c.provider.issued
        finally:
            c.close()
            await bot.session.close()
    asyncio.run(run())


def test_stars_telegram_updates(tmp_path, monkeypatch):
    from aiogram.types import Update
    from commercial.bot import dispatcher
    monkeypatch.setenv('STAR_KOPECKS','175')
    async def run():
        c, bot, _ = dispatcher_rig(tmp_path)
        c.provider = FakeProvider()
        dp = dispatcher(c)
        try:
            t = Tariffs(c)
            c.register(405)
            plan = t.create(101,'Тест',7,17500)
            plan = t.set_status(101,plan['id'],plan['version'],'published')
            order = t.request(405,plan['id'],plan['version'])
            p = t.checkout.begin(405,order['id'],'xtr')
            actor = {'id':405,'is_bot':False,'first_name':'Test'}
            data = dict(currency='XTR',total_amount=100,invoice_payload=p['payload'])
            query = {'from':actor,'id':'unique',**data}
            await dp.feed_update(bot,Update.model_validate(dict(update_id=11,pre_checkout_query=query)))
            assert bot.session.sent[-1].ok
            message = {'from':actor,'message_id':22,'date':1800000000,'chat':{'id':405,'type':'private'},
                       'successful_payment':dict(**data,telegram_payment_charge_id='unique',provider_payment_charge_id='')}
            for i in (12,13):
                await dp.feed_update(bot,Update.model_validate(dict(update_id=i,message=message)))
            assert c.own_link(405) and len(c.provider.issued)==1
        finally:
            c.close()
            await bot.session.close()
    asyncio.run(run())
